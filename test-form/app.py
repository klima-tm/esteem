"""Private test form -> local request -> one first-contact conversation; optional CRM."""
import hashlib,hmac,html,http.server,importlib.util,json,logging,os,re,secrets,sqlite3,sys,threading,time,uuid
from pathlib import Path
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
ROOT=Path(__file__).resolve().parent
ESTEEM=ROOT.parent
sys.path.insert(0,str(ESTEEM/'photos'))
import product_photos
LOG=logging.getLogger('esteem.form')
SOURCE='esteem-sandbox-form-v1'

def validate(data):
    name=str(data.get('name','')).strip();phone=str(data.get('phone','')).strip();inquiry=str(data.get('inquiry','')).strip()
    if not 1<=len(name)<=100:raise ValueError('Укажите имя, до 100 символов.')
    phone=re.sub(r'[\s()-]','',phone)
    if not re.fullmatch(r'\+\d{8,15}',phone):raise ValueError('Номер нужен в международном формате: +7…')
    if not 1<=len(inquiry)<=1500:raise ValueError('Опишите заявку, до 1500 символов.')
    return {'name':name,'phone':phone,'inquiry':inquiry}

class Flow:
    def __init__(self,path,crm,generate,attempt):
        self.path=path;self.crm=crm;self.generate=generate;self.attempt=attempt
        with self.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS jobs(
              id TEXT PRIMARY KEY,payload TEXT,status TEXT,deal_id INTEGER,opening TEXT,
              channel TEXT,receipt TEXT,error TEXT,created REAL,send INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS attempts(job_id TEXT,channel TEXT,status TEXT,detail TEXT,PRIMARY KEY(job_id,channel));''')
            db.execute("UPDATE jobs SET status='review',error='Operation interrupted; manual check required' WHERE status IN ('creating_crm','sending')")
    @contextmanager
    def db(self):
        c=sqlite3.connect(self.path,timeout=30);c.row_factory=sqlite3.Row
        try:
            with c:yield c
        finally:c.close()
    def submit(self,key,data,send=True):
        if not re.fullmatch(r'[a-f0-9-]{36}',key):raise ValueError('Invalid submission ID')
        payload=json.dumps(validate(data),ensure_ascii=False,sort_keys=True)
        with self.db() as db:
            old=db.execute('SELECT payload,send FROM jobs WHERE id=?',(key,)).fetchone()
            if old and (old['payload']!=payload or old['send']!=int(send)):raise ValueError('Submission ID already used; open a new request')
            db.execute("INSERT OR IGNORE INTO jobs VALUES (?,?,'queued',NULL,NULL,NULL,NULL,NULL,?,?)",(key,payload,time.time(),int(send)))
        return key
    def get(self,key):
        with self.db() as db:
            row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
            if not row:return None
            result=dict(row);result.pop('payload')
            result['attempts']=[dict(x) for x in db.execute('SELECT channel,status,detail FROM attempts WHERE job_id=?',(key,))]
            return result
    def update(self,key,**values):
        with self.db() as db:db.execute('UPDATE jobs SET '+','.join(k+'=?' for k in values)+' WHERE id=?',(*values.values(),key))
    def verify(self,deal_id,key,phone):
        d=self.crm.call('crm.deal.get',{'id':deal_id})
        if (d.get('ORIGINATOR_ID')!=SOURCE or d.get('ORIGIN_ID')!=key or d.get('UF_CRM_ESTEEM_TEST_PHONE')!=phone):
            raise PermissionError('Sandbox record identity mismatch')
        return d
    def sync(self,key,status,channel=None):
        if self.crm is None:return
        j=self.get(key)
        if not j['deal_id']:return
        with self.db() as db:p=json.loads(db.execute('SELECT payload FROM jobs WHERE id=?',(key,)).fetchone()[0])
        self.verify(j['deal_id'],key,p['phone'])
        self.crm.call('crm.deal.update',{'id':j['deal_id'],'fields':{'UF_CRM_ESTEEM_AI_STATUS':status}})
        detail='Esteem sandbox: '+status
        if channel:detail+='; channel='+channel
        self.crm.call('crm.timeline.comment.add',{'fields':{'ENTITY_ID':j['deal_id'],'ENTITY_TYPE':'deal','COMMENT':detail}})
    def process(self,key):
        from errors import Offline,Unavailable
        with self.db() as db:row=db.execute('SELECT * FROM jobs WHERE id=?',(key,)).fetchone()
        if not row or row['status'] not in ('queued','recorded','generating'):return
        p=json.loads(row['payload'])
        try:
            if self.crm is not None and row['deal_id'] is None:
                self.update(key,status='creating_crm')
                deal=int(self.crm.call('crm.deal.add',{'fields':{'TITLE':'[TEST] '+p['name'],'CATEGORY_ID':0,
                    'ORIGINATOR_ID':SOURCE,'ORIGIN_ID':key,'UF_CRM_ESTEEM_TEST_PHONE':p['phone'],
                    'UF_CRM_ESTEEM_TEST_INQUIRY':p['inquiry'],'UF_CRM_ESTEEM_AI_STATUS':'Заявка получена',
                    'COMMENTS':'Тестовая заявка из отдельной формы Esteem. Не производственный сайт.\n'+p['inquiry']}}))
                self.update(key,deal_id=deal,status='recorded')
            j=self.get(key)
            if self.crm is not None:self.verify(j['deal_id'],key,p['phone'])
            if not row['send']:
                self.update(key,status='saved',error=None);self.sync(key,'Только сохранено; сообщение не отправлялось');return
            opening=j['opening']
            if not opening:
                self.update(key,status='generating');opening=self.generate(p)
                if not isinstance(opening,str) or not opening.strip() or len(opening)>16000:raise ValueError('Invalid opening message')
                caption,_=product_photos.unpack_reply(opening)
                if not caption.strip() or len(caption)>3000:raise ValueError('Invalid opening caption')
                self.update(key,opening=opening,status='recorded')
            for channel in ('telegram','whatsapp','max'):
                with self.db() as db:old=db.execute('SELECT status FROM attempts WHERE job_id=? AND channel=?',(key,channel)).fetchone()
                if old:
                    if old[0] in ('unavailable','offline'):continue
                    raise RuntimeError('An earlier send needs review')
                self.update(key,status='sending',channel=channel)
                with self.db() as db:db.execute("INSERT INTO attempts VALUES (?,?,'sending','')",(key,channel))
                try:receipt=self.attempt(channel,p['phone'],opening,'form:'+key+':'+channel)
                except Unavailable as exc:
                    outcome='offline' if isinstance(exc,Offline) else 'unavailable'
                    with self.db() as db:db.execute("UPDATE attempts SET status=?,detail=? WHERE job_id=? AND channel=?",(outcome,str(exc)[:160],key,channel))
                    self.update(key,status='recorded');continue
                self.update(key,status='sent',receipt=str(receipt),error=None)
                with self.db() as db:db.execute("UPDATE attempts SET status='sent',detail=? WHERE job_id=? AND channel=?",(str(receipt),key,channel))
                # A CRM write failure after send must never trigger another send.
                try:self.sync(key,'Первое сообщение отправлено (доставка не подтверждена)',channel)
                except Exception as exc:self.update(key,error='Message sent; CRM status sync pending: '+type(exc).__name__)
                return
            offline=[a['channel'] for a in self.get(key)['attempts'] if a['status']=='offline']
            # A skipped channel was never checked, so the contact is not proven unreachable.
            if offline:raise RuntimeError('No message sent; channel offline: '+', '.join(offline))
            self.update(key,status='unavailable');self.sync(key,'Контакт недоступен во всех каналах')
        except Exception as exc:
            self.update(key,status='review',error=type(exc).__name__+': '+str(exc)[:180])
            try:self.sync(key,'Требуется проверка; автоматический повтор остановлен')
            except Exception:pass
            LOG.warning('Submission %s requires review (%s)',key,type(exc).__name__)
    def run(self):
        # Requests that arrive together are prepared side by side, each by one worker.
        active=set();pool=ThreadPoolExecutor(3)
        def work(key):
            try:self.process(key)
            except Exception:LOG.exception('Submission %s failed',key)
            finally:active.discard(key)
        while True:
            with self.db() as db:keys=[r[0] for r in db.execute("SELECT id FROM jobs WHERE status IN ('queued','recorded','generating') ORDER BY created")]
            for key in keys:
                if key not in active:
                    active.add(key);pool.submit(work,key)
            time.sleep(1)

def serve(flow,token):
    prefix='/t/'+token
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def respond(self,status,data,kind='application/json; charset=utf-8'):
            body=data.encode() if isinstance(data,str) else json.dumps(data,ensure_ascii=False).encode()
            self.send_response(status);self.send_header('Content-Type',kind);self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','no-referrer');self.send_header('X-Content-Type-Options','nosniff');self.send_header('X-Frame-Options','DENY');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def do_GET(self):
            if self.path==prefix or self.path==prefix+'/':
                self.respond(200,(ROOT/'index.html').read_text().replace('__TOKEN__',token),'text/html; charset=utf-8');return
            if self.path.startswith(prefix+'/jobs/'):
                key=self.path.split('/')[-1]
                if not re.fullmatch(r'[a-f0-9-]{36}',key):self.respond(404,{});return
                result=flow.get(key)
                if result and result.get('opening'):
                    opening=result['opening']
                    if opening.startswith(product_photos.PREFIX):
                        prepared=json.loads(opening[len(product_photos.PREFIX):])
                        result['opening']=prepared['text']
                        result['photo_count']=len(prepared['photos'])
                if flow.crm is not None and result and result.get('deal_id'):result['deal_url']='https://b24-9hav3x.bitrix24.ru/crm/deal/details/'+str(result['deal_id'])+'/'
                self.respond(200 if result else 404,result or {});return
            self.respond(404,{'error':'Not found'})
        def do_POST(self):
            if self.path!=prefix+'/submit' or not hmac.compare_digest(self.headers.get('X-Test-Token',''),token):self.respond(403,{'error':'Access denied'});return
            if self.headers.get('Origin'):
                from urllib.parse import urlsplit
                if urlsplit(self.headers['Origin']).netloc!=self.headers.get('Host'):self.respond(403,{'error':'Origin mismatch'});return
            try:
                n=int(self.headers.get('Content-Length',0))
                if not 0<n<=12000:raise ValueError('Invalid request size')
                p=json.loads(self.rfile.read(n));key=flow.submit(str(p.get('id','')),p)
                self.respond(202,{'id':key})
            except ValueError as exc:self.respond(400,{'error':str(exc)})
            except Exception:self.respond(500,{'error':'Server error; do not resubmit until checked'})
    http.server.ThreadingHTTPServer(('127.0.0.1',3020),Handler).serve_forever()

if __name__=='__main__':
    os.umask(0o077);logging.basicConfig(level=logging.INFO)
    sys.path.insert(0,str(ESTEEM/'bitrix'))
    crm=None
    if os.environ.get('ESTEEM_TEST_FORM_CRM_ENABLED','0')=='1':
        from sandbox_client import Client
        crm=Client.from_env()
    LOG.info('Test form CRM integration %s','enabled' if crm is not None else 'disabled')
    from channels import attempt
    spec=importlib.util.spec_from_file_location('esteem_engine',ESTEEM/'telegram-chip/agent/bridge.py')
    engine=importlib.util.module_from_spec(spec);spec.loader.exec_module(engine)
    config=json.loads((ESTEEM/'telegram-chip/agent/config.json').read_text());model=engine.CodexChat(config)
    def generate(p):
        return model.opening_for_lead(p)
    flow=Flow(ROOT/'submissions.sqlite3',crm,generate,attempt)
    token=(ROOT/'access-token').read_text().strip()
    threading.Thread(target=flow.run,daemon=True).start()
    serve(flow,token)
