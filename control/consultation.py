"""Durable, versioned internal discussions linked to exactly one customer chat."""
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from handoff_service import Store,LOG,BASE

OPEN=('notified','discussing')

class ConsultationStore(Store):
    def __init__(self,path,config,notify,send,reasoner,group_send,transcribe,clock=time.time,parent_lookup=None):
        super().__init__(path,config,notify,send,clock)
        self.reasoner=reasoner;self.group_send=group_send;self.transcribe=transcribe
        self.parent_lookup=parent_lookup
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS team_messages(
          message_id INTEGER PRIMARY KEY,request_id INTEGER,role TEXT,author TEXT,stamp REAL,text TEXT,voice TEXT);
        CREATE TABLE IF NOT EXISTS thread_links(message_id INTEGER PRIMARY KEY,request_id INTEGER);
        CREATE TABLE IF NOT EXISTS team_jobs(request_id INTEGER PRIMARY KEY,status TEXT,due REAL,attempts INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS consultation_deliveries(
          key TEXT PRIMARY KEY,request_id INTEGER,revision INTEGER,channel TEXT,chat TEXT,text TEXT,status TEXT,receipt TEXT);
        CREATE TABLE IF NOT EXISTS request_followups(
          id INTEGER PRIMARY KEY,request_id INTEGER,channel TEXT,chat TEXT,source TEXT,kind TEXT,question TEXT,
          department TEXT,status TEXT,group_mid INTEGER,created REAL,UNIQUE(channel,chat,source));
        UPDATE consultation_deliveries SET status='uncertain' WHERE status='sending';
        UPDATE team_jobs SET status='received' WHERE status='working';
        ''')
        cols={r[1] for r in self.db.execute('PRAGMA table_info(requests)')}
        for col,decl in [('revision','INTEGER NOT NULL DEFAULT 0'),('photos_json',"TEXT NOT NULL DEFAULT '[]'")]:
            if col not in cols:self.db.execute('ALTER TABLE requests ADD COLUMN '+col+' '+decl)
        if 'audience' not in {r[1] for r in self.db.execute('PRAGMA table_info(consultation_deliveries)')}:
            self.db.execute("ALTER TABLE consultation_deliveries ADD COLUMN audience TEXT NOT NULL DEFAULT 'customer'")
        if 'covers' not in {r[1] for r in self.db.execute('PRAGMA table_info(consultation_deliveries)')}:
            # Question ids resolved by a customer message. Older answers always covered the whole request.
            self.db.execute("ALTER TABLE consultation_deliveries ADD COLUMN covers TEXT NOT NULL DEFAULT '[]'")
            self.db.execute("UPDATE consultation_deliveries SET covers='[0]' WHERE audience='customer'")
        for (fid,) in self.db.execute("SELECT id FROM request_followups WHERE status='sending'").fetchall():self._mark_followup(fid,'uncertain')
        self.db.execute('INSERT OR IGNORE INTO thread_links SELECT group_mid,id FROM requests WHERE group_mid IS NOT NULL')
        self.db.commit()

    def state(self,p):
        with self.lock:
            result=super().state(p)
            channel,chat=self.identity(p)
            reset=self.db.execute('SELECT value FROM meta WHERE key=?',('context_reset:'+channel+':'+chat,)).fetchone()
            rows=self.db.execute("SELECT * FROM requests WHERE channel=? AND chat=? AND created>? ORDER BY id DESC LIMIT 3",(channel,chat,reset[0] if reset else 0)).fetchall()
            result['consultations']=[{'id':r['id'],'department':self.departments().get(r['department'],'старший менеджер'),
                'question':r['question'],'status':r['status'],
                # A finished discussion has nothing pending, even if staff replied to the customer themselves.
                'questions':[{'question':q['question'],'kind':q['kind'],'department':q['department'],'posted_to_team':q['posted_to_team'],
                    'pending':r['status'] not in ('answered','closed') and not q['answered']} for q in self.questions(r['id'])],
                'team_history':self.thread(r['id'])[-16:]} for r in rows]
            if result['mode']=='waiting_human':
                ack=self.db.execute('''SELECT f.source FROM request_followups f JOIN requests r ON r.id=f.request_id
                    WHERE f.channel=? AND f.chat=? AND f.kind='human' AND f.status='sent'
                    AND r.status IN ('notified','discussing') ORDER BY f.id DESC LIMIT 1''',(channel,chat)).fetchone()
                if ack:result['ack_source']=ack[0]
            return result

    def questions(self,rid):
        # Id 0 is the original question; later ones use their follow-up id.
        # Only a confirmed customer message can mark a question as answered.
        r=self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
        covered={q for (ids,) in self.db.execute("""SELECT covers FROM consultation_deliveries
            WHERE request_id=? AND audience='customer' AND status='sent'""",(rid,)) for q in json.loads(ids)}
        later=self.db.execute("SELECT * FROM request_followups WHERE request_id=? AND status IN ('sent','uncertain') ORDER BY id",(rid,))
        return [{'id':qid,'kind':q['kind'],'question':q['question'],
                 'department':self.departments().get(q['department'],'старший менеджер'),
                 'posted_to_team':q['group_mid'] is not None,'answered':qid in covered}
                for qid,q in [(0,r),*((f['id'],f) for f in later)]]

    def reset(self,p):
        channel,chat=self.identity(p)
        with self.lock,self.db:
            self._reset_conversation(channel,chat)
            self.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',('context_reset:'+channel+':'+chat,self.clock()))
            self.db.execute("UPDATE team_jobs SET status='done' WHERE request_id IN (SELECT id FROM requests WHERE channel=? AND chat=?)",(channel,chat))
            self.db.execute('UPDATE requests SET revision=revision+1 WHERE channel=? AND chat=?',(channel,chat))
        return {'cleared':True}

    def event(self,p):
        with self.lock:
            channel,chat=self.identity(p)
            existed=self.db.execute('SELECT 1 FROM events WHERE channel=? AND chat=? AND mid=?',(channel,chat,str(p['mid']))).fetchone()
            result=super().event(p)
            if not existed and not p.get('outgoing'):
                with self.db:self.db.execute("UPDATE requests SET revision=revision+1 WHERE channel=? AND chat=? AND status IN ('notified','discussing')",(channel,chat))
            return result

    def thread(self,rid):
        return [dict(r) for r in self.db.execute('SELECT message_id,role,author,stamp,text,voice FROM team_messages WHERE request_id=? ORDER BY stamp,message_id',(rid,))]

    def link(self,mid,rid):
        with self.lock,self.db:self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(int(mid),rid))

    def request_for_message(self,mid):
        with self.lock:
            row=self.db.execute('SELECT request_id FROM thread_links WHERE message_id=?',(mid,)).fetchone()
            return row[0] if row else None

    def context(self,rid):
        with self.lock:
            r=self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
            if not r:raise ValueError('Unknown request')
            r=dict(r);team=self.thread(rid);questions=self.questions(rid)
            delivered=[dict(x) for x in self.db.execute("SELECT revision,text,receipt FROM consultation_deliveries WHERE request_id=? AND status='sent' AND audience='customer' ORDER BY rowid DESC LIMIT 5",(rid,))]
            central=super().state({'channel':r['channel'],'chat':r['chat']})['context']
        try:initial=json.loads(r['summary'])
        except (ValueError,TypeError):initial={'note':'Legacy context; use current history instead.'}
        native=[]
        # Preserve conversation authors/order, including manual replies, without publishing a transcript.
        try:
            if r['channel']=='telegram':
                path=BASE/'telegram-chip/agent/state/conversations.sqlite3'
                with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as db:
                    rows=db.execute('SELECT message_id,role,date_ts,text FROM messages WHERE chat_id=? ORDER BY message_id DESC LIMIT 40',(r['chat'],)).fetchall()
                    native=[{'message_id':m,'role':role,'stamp':stamp,'text':text} for m,role,stamp,text in rows[::-1]]
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='telegram_message_changes'").fetchone():
                        changes = db.execute(
                            '''SELECT c.id,c.message_id,c.kind,c.happened_at,c.observed_at,c.previous_text,c.current_text,
                                      m.date_utc
                               FROM telegram_message_changes c JOIN messages m USING(chat_id,message_id)
                               WHERE c.chat_id=? ORDER BY COALESCE(c.happened_at,c.observed_at) DESC,c.id DESC LIMIT 40''',
                            (r['chat'],)).fetchall()
                        native.extend({'message_id': f'timeline:{cid}', 'role': 'user',
                                       'stamp': edited or seen, 'original_message_id': mid,
                                       'original_sent_at': sent, 'changed_at': edited, 'observed_at': seen,
                                       'change_type': kind, 'previous_text': previous, 'current_text': current}
                                      for cid,mid,kind,edited,seen,previous,current,sent in reversed(changes))
                    native.sort(key=lambda item: item['stamp'] or 0)
                    native = native[-40:]
        except sqlite3.Error:LOG.warning('Native history temporarily unavailable')
        return {'request_id':rid,'revision':r['revision'],'department':self.departments().get(r['department'],'старший менеджер'),
                'question':r['question'],'questions':questions,'initial_context':initial,'customer_history':native or central,
                'team_history':team,'available_photos':json.loads(r['photos_json']),'previous_deliveries':delivered[::-1]}

    def request(self,p):
        channel,chat=self.identity(p);source=str(p['source']);kind=p.get('kind')
        if kind not in ('specialist','human'):raise ValueError('Invalid handoff kind')
        question=str(p.get('question','')).strip()[:2000]
        if not question:raise ValueError('Empty question')
        department=p.get('department','senior')
        if department not in self.departments():department='senior'
        summary=p.get('summary','')
        if not isinstance(summary,str) or len(summary)>80000:raise ValueError('Context too large')
        photos=p.get('photos',[])
        if not isinstance(photos,list) or len(photos)>5:raise ValueError('Invalid photos')
        with self.lock:
            # The same customer message never posts twice, even if the model words its question differently.
            r=self.db.execute('SELECT * FROM requests WHERE channel=? AND chat=? AND source=?',(channel,chat,source)).fetchone()
            if r:return self.receipt(r)
            f=self.db.execute('SELECT * FROM request_followups WHERE channel=? AND chat=? AND source=?',(channel,chat,source)).fetchone()
            if f:return self.followup_receipt(f)
            r=self.db.execute("SELECT * FROM requests WHERE channel=? AND chat=? AND status IN ('notifying','notified','discussing','taken','uncertain') ORDER BY id DESC LIMIT 1",(channel,chat)).fetchone()
            if r:
                with self.db:
                    fid=self.db.execute("INSERT INTO request_followups(request_id,channel,chat,source,kind,question,department,status,created) VALUES(?,?,?,?,?,?,?,'sending',?)",(r['id'],channel,chat,source,kind,question,department,self.clock())).lastrowid
            else:
                with self.db:
                    cur=self.db.execute("INSERT INTO requests(channel,chat,source,kind,question,summary,status,created,department,photos_json) VALUES(?,?,?,?,?,?,'notifying',?,?,?)",(channel,chat,source,kind,question,summary,self.clock(),department,json.dumps(photos,ensure_ascii=False)))
                    rid=cur.lastrowid
        if r:return self._post_followup(fid,r,summary,photos)
        try:result=self.notify(rid,channel,chat,question,summary,photos,self.departments()[department])
        except Exception:
            with self.lock,self.db:self.db.execute("UPDATE requests SET status='uncertain' WHERE id=?",(rid,))
            LOG.exception('Consultation notification failed or uncertain; no blind retry')
        else:
            mid=result['message_id'] if isinstance(result,dict) else result
            with self.lock,self.db:
                self.db.execute("UPDATE requests SET group_mid=?,status='notified' WHERE id=?",(mid,rid))
                self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(mid,rid))
                self.db.execute("INSERT INTO conversations(channel,chat,mode) VALUES(?,?,?) ON CONFLICT(channel,chat) DO UPDATE SET mode=CASE WHEN mode='human' THEN mode ELSE excluded.mode END",(channel,chat,'waiting_human' if kind=='human' else 'waiting'))
                if isinstance(result,dict):
                    self.db.execute('INSERT OR IGNORE INTO team_messages VALUES(?,?,?,?,?,?,NULL)',(mid,rid,'agent','Esteem',self.clock(),result['text']))
                    for attached in result.get('attachments',[]):self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(attached,rid))
        with self.lock:return self.receipt(self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone())

    def _mark_followup(self,fid,status,mid=None):
        # A new revision makes any answer being drafted right now take this question into account.
        self.db.execute('UPDATE requests SET revision=revision+1 WHERE id=(SELECT request_id FROM request_followups WHERE id=?)',(fid,))
        self.db.execute('UPDATE request_followups SET status=?,group_mid=? WHERE id=?',(status,mid,fid))

    def followup_receipt(self,f):
        department=f['department'] if f['department'] in self.departments() else 'senior'
        return {'id':f['request_id'],'notified':f['status']=='sent','department':department,
                'department_label':self.departments()[department]}

    def _post_followup(self,fid,r,summary,photos):
        # One discussion per customer: staff replies are accepted only on the latest request,
        # so a second request would cut off answers to the first.
        rid=r['id']
        with self.lock:f=self.db.execute('SELECT * FROM request_followups WHERE id=?',(fid,)).fetchone()
        # If the first post was never confirmed, the team may not have seen it: restate it here.
        restate=r['status']=='uncertain' and r['group_mid'] is None
        try:
            result=self.notify(rid,f['channel'],f['chat'],f['question'],summary,photos,self.followup_receipt(f)['department_label'],
                               followup={'kind':f['kind'],'reply_to':r['group_mid'],'restate_original':restate})
        except Exception:
            with self.lock,self.db:self._mark_followup(fid,'uncertain')
            LOG.exception('Follow-up notification failed or uncertain for request %s; no blind retry',rid)
        else:
            mid=result['message_id'] if isinstance(result,dict) else result
            with self.lock,self.db:
                self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(mid,rid))
                if isinstance(result,dict):
                    self.db.execute('INSERT OR IGNORE INTO team_messages VALUES(?,?,?,?,?,?,NULL)',(mid,rid,'agent','Esteem',self.clock(),result['text']))
                    for attached in result.get('attachments',[]):self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(attached,rid))
                self._mark_followup(fid,'sent',mid)
                reset=self.db.execute('SELECT value FROM meta WHERE key=?',('context_reset:'+f['channel']+':'+f['chat'],)).fetchone()
                if not (reset and reset[0]>=f['created']):
                    # The discussion may have been answered or closed while this was being posted.
                    self.db.execute("UPDATE requests SET status='notified' WHERE id=? AND status IN ('answered','closed')",(rid,))
                    if restate:self.db.execute("UPDATE requests SET status='notified',group_mid=COALESCE(group_mid,?) WHERE id=? AND status='uncertain'",(mid,rid))
                    self.db.execute('''INSERT INTO conversations(channel,chat,mode) VALUES(?,?,?) ON CONFLICT(channel,chat) DO UPDATE
                        SET mode=CASE WHEN mode='human' OR (mode='waiting_human' AND excluded.mode='waiting') THEN mode ELSE excluded.mode END''',
                        (f['channel'],f['chat'],'waiting_human' if f['kind']=='human' else 'waiting'))
        with self.lock:return self.followup_receipt(self.db.execute('SELECT * FROM request_followups WHERE id=?',(fid,)).fetchone())

    def receive(self,event):
        # Identity comes from Telegram, never the transcript or model output.
        if event.get('group')!=self.config['group_id'] or event.get('sender') not in self.config['manager_ids']:
            raise PermissionError('Unauthorized employee')
        mid=int(event['id']);text=(event.get('text') or '').strip()
        command=re.fullmatch(r'/(takeover|resume)(?:\s*)',text)
        rid=self.request_for_message(event.get('reply_to'))
        if rid is None and event.get('reply_to') and self.parent_lookup:
            trail=[];parent=event['reply_to']
            for _ in range(5):
                trail.append(parent)
                parent=self.parent_lookup(parent)
                if not parent:break
                rid=self.request_for_message(parent)
                if rid is not None:
                    for ancestor in trail:self.link(ancestor,rid)
                    break
        if rid is None:
            return 'Ответьте на сообщение нужного обсуждения, чтобы я понял, к какому клиенту относится ответ.' if text.startswith(('/answer','/takeover','/resume')) else None
        if command:
            with self.lock:r=self.db.execute('SELECT group_mid FROM requests WHERE id=?',(rid,)).fetchone()
            return super().command({**event,'reply_to':r['group_mid']})
        if text.startswith('/') and not re.match(r'^/answer(?:\s|$)',text):return None
        text=re.sub(r'^/answer(?:\s+|$)','',text).strip()
        voice=event.get('voice')
        if not text and not voice:return None
        with self.lock:
            r=self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
            if self.db.execute('SELECT 1 FROM team_messages WHERE message_id=?',(mid,)).fetchone():return None
            latest=self.db.execute('SELECT id FROM requests WHERE channel=? AND chat=? ORDER BY id DESC LIMIT 1',(r['channel'],r['chat'])).fetchone()[0]
            if latest!=rid or r['status']=='closed':
                return 'Это обсуждение уже завершено. Ответьте на актуальный запрос по этому клиенту.' if text.startswith('/') else None
            with self.db:
                self.db.execute('INSERT INTO team_messages VALUES(?,?,?,?,?,?,?)',(mid,rid,'employee',event.get('author') or str(event['sender']),event.get('stamp') or self.clock(),text,json.dumps(voice) if voice else None))
                self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(mid,rid))
                self.db.execute('UPDATE requests SET revision=revision+1 WHERE id=?',(rid,))
                mode=self.db.execute('SELECT mode FROM conversations WHERE channel=? AND chat=?',(r['channel'],r['chat'])).fetchone()
                if mode and mode[0]=='human':return 'Сохранил информацию. Клиенту автоматически не отправляю: диалог в ручном режиме.'
                if self.db.execute("SELECT 1 FROM consultation_deliveries WHERE request_id=? AND status='uncertain' AND audience='customer'",(rid,)).fetchone():
                    return 'Сохранил информацию. Предыдущая отправка не подтверждена: проверьте клиентский чат и используйте /takeover или /resume. Повторно автоматически не отправляю.'
                self.db.execute("UPDATE requests SET status='discussing' WHERE id=?",(rid,))
                self.db.execute("INSERT INTO team_jobs VALUES(?,'received',?,0) ON CONFLICT(request_id) DO UPDATE SET status='received',due=excluded.due,attempts=0",(rid,self.clock()+2))
        return None

    def run_once(self):
        with self.lock:
            job=self.db.execute("SELECT * FROM team_jobs WHERE status='received' AND due<=? ORDER BY due LIMIT 1",(self.clock(),)).fetchone()
            if not job:return False
            rid=job['request_id']
            with self.db:self.db.execute("UPDATE team_jobs SET status='working' WHERE request_id=?",(rid,))
        try:
            self._process(rid)
        except Exception:
            LOG.exception('Consultation processing failed for request %s',rid)
            with self.lock,self.db:
                attempts=job['attempts']+1
                self.db.execute('UPDATE team_jobs SET status=?,attempts=?,due=? WHERE request_id=?',('received' if attempts<3 else 'review',attempts,self.clock()+15*attempts,rid))
            if attempts>=3:
                self.report_failure(rid)
        return True

    def report_failure(self,rid,text=None):
        with self.lock:
            r=self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
            key='review:'+str(rid)+':'+str(r['revision'])
            if self.db.execute('SELECT 1 FROM consultation_deliveries WHERE key=?',(key,)).fetchone():return
            text=text or 'Не получилось обработать ответ. Если это голосовое, пожалуйста, повторите его текстом в ответ на это сообщение. Клиенту ничего не отправлял.'
            with self.db:self.db.execute("INSERT INTO consultation_deliveries(key,request_id,revision,channel,chat,text,status,receipt,audience) VALUES(?,?,?,?,?,?,?,NULL,'team')",(key,rid,r['revision'],r['channel'],r['chat'],text,'sending'))
        try:mid=self.group_send(text,r['group_mid'])
        except Exception:
            with self.lock,self.db:self.db.execute("UPDATE consultation_deliveries SET status='uncertain' WHERE key=?",(key,))
        else:
            self.link(mid,rid)
            with self.lock,self.db:self.db.execute("UPDATE consultation_deliveries SET status='sent',receipt=? WHERE key=?",(str(mid),key))

    def _process(self,rid):
        context=self.context(rid)
        for msg in context['team_history']:
            if msg['voice']:
                # Voice credentials and actual Telegram media stay outside the model.
                try:transcript=self.transcribe(msg['message_id'],json.loads(msg['voice']))
                except Exception:
                    with self.lock,self.db:
                        attempts=self.db.execute('SELECT attempts FROM team_jobs WHERE request_id=?',(rid,)).fetchone()[0]
                        if attempts>=2:
                            self.db.execute("UPDATE team_messages SET role='employee_unavailable',text=?,voice=NULL WHERE message_id=?",((msg['text']+'\n[Голосовое не удалось распознать; нужен повтор текстом.]').strip(),msg['message_id']))
                    raise
                with self.lock,self.db:
                    self.db.execute('UPDATE team_messages SET text=?,voice=NULL WHERE message_id=?',((msg['text']+'\n'+transcript).strip(),msg['message_id']))
        context=self.context(rid);revision=context['revision']
        if any(m['voice'] for m in context['team_history']):
            with self.lock,self.db:self.db.execute("UPDATE team_jobs SET status='received',due=? WHERE request_id=?",(self.clock()+2,rid))
            return
        with self.lock:
            r=self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
            state=super().state({'channel':r['channel'],'chat':r['chat']})
            if r['status'] not in OPEN or state['mode']=='human':
                with self.db:self.db.execute("UPDATE team_jobs SET status='done' WHERE request_id=?",(rid,))
                return
            if self.db.execute("SELECT 1 FROM consultation_deliveries WHERE request_id=? AND status='uncertain' AND audience='customer'",(rid,)).fetchone():
                with self.db:self.db.execute("UPDATE team_jobs SET status='review' WHERE request_id=?",(rid,))
                return
        decision=self.reasoner.evaluate(context)
        with self.lock:
            r=self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
            state=super().state({'channel':r['channel'],'chat':r['chat']})
            if r['revision']!=revision:
                with self.db:self.db.execute("UPDATE team_jobs SET status='received',due=? WHERE request_id=?",(self.clock()+2,rid))
                return
            if r['status'] not in OPEN or state['mode']=='human':
                with self.db:self.db.execute("UPDATE team_jobs SET status='done' WHERE request_id=?",(rid,))
                return
            if decision['action']=='silent':
                with self.db:
                    self.db.execute("UPDATE team_jobs SET status='done' WHERE request_id=?",(rid,))
                    if all(q['answered'] for q in self.questions(rid)):
                        self.db.execute("UPDATE requests SET status='answered' WHERE id=?",(rid,))
                return
            key='consultation:'+str(rid)+':'+str(revision)
            previous=self.db.execute('SELECT status FROM consultation_deliveries WHERE key=?',(key,)).fetchone()
            if previous:
                with self.db:self.db.execute("UPDATE team_jobs SET status='review' WHERE request_id=?",(rid,))
                return
            # Reserve the delivery before the network operation. Unknown outcomes are never replayed.
            answering=decision['action']=='answer'
            with self.db:self.db.execute('INSERT INTO consultation_deliveries(key,request_id,revision,channel,chat,text,status,receipt,audience,covers) VALUES(?,?,?,?,?,?,?,NULL,?,?)',(key,rid,revision,r['channel'],r['chat'],decision['message'],'sending','customer' if answering else 'team',json.dumps(decision['answers'] if answering else [])))
            lease=secrets.token_hex(16)
            if decision['action']=='answer':
                with self.db:self.db.execute('INSERT INTO sends VALUES(?,?,?,?)',(lease,r['channel'],r['chat'],self.clock()))
        parent=context['team_history'][-1]['message_id'] if context['team_history'] else r['group_mid']
        try:
            if decision['action']=='answer':
                receipt=self.send(r['channel'],r['chat'],decision['message'],key)
            else:
                receipt=self.group_send(decision['message'],parent)
        except Exception:
            with self.lock,self.db:
                self.db.execute("UPDATE consultation_deliveries SET status='uncertain' WHERE key=?",(key,))
                self.db.execute("UPDATE team_jobs SET status='review' WHERE request_id=?",(rid,))
            LOG.exception('Consultation delivery uncertain for %s; no retry',key)
            self.report_failure(rid,'Не удалось подтвердить отправку. Проверьте клиентский чат перед продолжением; автоматического повтора не будет.')
            return
        finally:
            if decision['action']=='answer':self.end_send({'token':lease})
        with self.lock,self.db:
            self.db.execute("UPDATE consultation_deliveries SET status='sent',receipt=? WHERE key=?",(str(receipt),key))
            # Do not swallow employee messages arriving while the network request was in flight.
            latest=self.db.execute('SELECT revision,status FROM requests WHERE id=?',(rid,)).fetchone()
            if decision['action']=='answer':
                # Questions this message did not cover stay open. Leave a discussion taken over or closed meanwhile alone.
                pending=[q for q in self.questions(rid) if not q['answered']]
                if latest['status'] in OPEN:
                    self.db.execute('UPDATE requests SET status=? WHERE id=?',('discussing' if pending or latest['revision']!=revision else 'answered',rid))
                    if not any(q['kind']=='human' for q in pending):
                        self.db.execute("UPDATE conversations SET mode=CASE WHEN mode='human' THEN mode ELSE ? END WHERE channel=? AND chat=?",('waiting' if pending else 'active',r['channel'],r['chat']))
            else:
                self.db.execute('INSERT INTO team_messages VALUES(?,?,?,?,?,?,NULL)',(int(receipt),rid,'agent','Esteem',self.clock(),decision['message']))
                self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(int(receipt),rid))
            self.db.execute('UPDATE team_jobs SET status=?,due=? WHERE request_id=?',('received' if latest['revision']!=revision else 'done',self.clock()+2,rid))
        if decision['action']=='answer':
            sent_id=str(receipt)
            match=re.fullmatch(r'Message sent successfully\. Message ID: (\d+)',sent_id)
            if match:sent_id=match[1]
            self.event({'channel':r['channel'],'chat':r['chat'],'mid':sent_id,'text':decision['message'],'outgoing':True})
            if decision.get('team_message'):self._ask_team(rid,revision,decision['team_message'],parent)

    def _ask_team(self,rid,revision,text,parent):
        # What is still missing, asked after the confirmed information has reached the customer.
        key='consultation:'+str(rid)+':'+str(revision)+':team'
        with self.lock:
            r=self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
            mode=super().state({'channel':r['channel'],'chat':r['chat']})['mode']
            # Anything newer is already queued for a fresh decision.
            if r['revision']!=revision or r['status'] not in OPEN or mode=='human':return
            with self.db:self.db.execute("INSERT INTO consultation_deliveries(key,request_id,revision,channel,chat,text,status,receipt,audience) VALUES(?,?,?,?,?,?,'sending',NULL,'team')",(key,rid,revision,r['channel'],r['chat'],text))
        try:mid=int(self.group_send(text,parent))
        except Exception:
            with self.lock,self.db:self.db.execute("UPDATE consultation_deliveries SET status='uncertain' WHERE key=?",(key,))
            LOG.exception('Team follow-up uncertain for %s; no retry',key)
            self.report_failure(rid,'Клиенту ответил, но не удалось подтвердить отправку уточняющего вопроса в эту группу. Часть вопросов клиента ещё открыта.')
            return
        with self.lock,self.db:
            self.db.execute("UPDATE consultation_deliveries SET status='sent',receipt=? WHERE key=?",(str(mid),key))
            self.db.execute('INSERT OR IGNORE INTO team_messages VALUES(?,?,?,?,?,?,NULL)',(mid,rid,'agent','Esteem',self.clock(),text))
            self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(mid,rid))

    def worker(self):
        while True:
            if not self.run_once():time.sleep(1)
