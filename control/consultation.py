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
        UPDATE consultation_deliveries SET status='uncertain' WHERE status='sending';
        UPDATE team_jobs SET status='received' WHERE status='working';
        ''')
        cols={r[1] for r in self.db.execute('PRAGMA table_info(requests)')}
        for col,decl in [('revision','INTEGER NOT NULL DEFAULT 0'),('photos_json',"TEXT NOT NULL DEFAULT '[]'")]:
            if col not in cols:self.db.execute('ALTER TABLE requests ADD COLUMN '+col+' '+decl)
        if 'audience' not in {r[1] for r in self.db.execute('PRAGMA table_info(consultation_deliveries)')}:
            self.db.execute("ALTER TABLE consultation_deliveries ADD COLUMN audience TEXT NOT NULL DEFAULT 'customer'")
        self.db.execute('INSERT OR IGNORE INTO thread_links SELECT group_mid,id FROM requests WHERE group_mid IS NOT NULL')
        self.db.commit()

    def state(self,p):
        with self.lock:
            result=super().state(p)
            channel,chat=self.identity(p)
            reset=self.db.execute('SELECT value FROM meta WHERE key=?',('context_reset:'+channel+':'+chat,)).fetchone()
            rows=self.db.execute("SELECT * FROM requests WHERE channel=? AND chat=? AND created>? ORDER BY id DESC LIMIT 3",(channel,chat,reset[0] if reset else 0)).fetchall()
            result['consultations']=[{'id':r['id'],'department':self.departments().get(r['department'],'старший менеджер'),
                'question':r['question'],'status':r['status'],'team_history':self.thread(r['id'])[-16:]} for r in rows]
            return result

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
            r=dict(r);team=self.thread(rid)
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
                'question':r['question'],'initial_context':initial,'customer_history':native or central,
                'team_history':team,'available_photos':json.loads(r['photos_json']),'previous_deliveries':delivered[::-1]}

    def request(self,p):
        channel,chat=self.identity(p);source=str(p['source']);kind=p.get('kind')
        if kind not in ('specialist','human'):raise ValueError('Invalid handoff kind')
        question=str(p.get('question','')).strip()[:2000]
        if not question:raise ValueError('Empty question')
        department=p.get('department','senior')
        if department not in self.departments():department='senior'
        with self.lock:
            r=self.db.execute("SELECT * FROM requests WHERE channel=? AND chat=? AND (status IN ('notifying','notified','discussing','taken','uncertain') OR source=?) ORDER BY id DESC LIMIT 1",(channel,chat,source)).fetchone()
            if r:return self.receipt(r)
            summary=p.get('summary','')
            if not isinstance(summary,str) or len(summary)>80000:raise ValueError('Context too large')
            photos=p.get('photos',[])
            if not isinstance(photos,list) or len(photos)>5:raise ValueError('Invalid photos')
            with self.db:
                cur=self.db.execute("INSERT INTO requests(channel,chat,source,kind,question,summary,status,created,department,photos_json) VALUES(?,?,?,?,?,?,'notifying',?,?,?)",(channel,chat,source,kind,question,summary,self.clock(),department,json.dumps(photos,ensure_ascii=False)))
                rid=cur.lastrowid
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
                    if context['previous_deliveries']:self.db.execute("UPDATE requests SET status='answered' WHERE id=?",(rid,))
                return
            key='consultation:'+str(rid)+':'+str(revision)
            previous=self.db.execute('SELECT status FROM consultation_deliveries WHERE key=?',(key,)).fetchone()
            if previous:
                with self.db:self.db.execute("UPDATE team_jobs SET status='review' WHERE request_id=?",(rid,))
                return
            # Reserve the delivery before the network operation. Unknown outcomes are never replayed.
            with self.db:self.db.execute('INSERT INTO consultation_deliveries(key,request_id,revision,channel,chat,text,status,receipt,audience) VALUES(?,?,?,?,?,?,?,NULL,?)',(key,rid,revision,r['channel'],r['chat'],decision['message'],'sending','customer' if decision['action']=='answer' else 'team'))
            lease=secrets.token_hex(16)
            if decision['action']=='answer':
                with self.db:self.db.execute('INSERT INTO sends VALUES(?,?,?,?)',(lease,r['channel'],r['chat'],self.clock()))
        try:
            if decision['action']=='answer':
                receipt=self.send(r['channel'],r['chat'],decision['message'],key)
            else:
                parent=context['team_history'][-1]['message_id'] if context['team_history'] else r['group_mid']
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
                self.db.execute('UPDATE requests SET status=? WHERE id=?',('discussing' if latest['revision']!=revision else 'answered',rid))
                self.db.execute("UPDATE conversations SET mode=CASE WHEN mode='human' THEN mode ELSE 'active' END WHERE channel=? AND chat=?",(r['channel'],r['chat']))
            else:
                self.db.execute('INSERT INTO team_messages VALUES(?,?,?,?,?,?,NULL)',(int(receipt),rid,'agent','Esteem',self.clock(),decision['message']))
                self.db.execute('INSERT OR IGNORE INTO thread_links VALUES(?,?)',(int(receipt),rid))
            self.db.execute('UPDATE team_jobs SET status=?,due=? WHERE request_id=?',('received' if latest['revision']!=revision else 'done',self.clock()+2,rid))
        if decision['action']=='answer':
            sent_id=str(receipt)
            match=re.fullmatch(r'Message sent successfully\. Message ID: (\d+)',sent_id)
            if match:sent_id=match[1]
            self.event({'channel':r['channel'],'chat':r['chat'],'mid':sent_id,'text':decision['message'],'outgoing':True})

    def worker(self):
        while True:
            if not self.run_once():time.sleep(1)
