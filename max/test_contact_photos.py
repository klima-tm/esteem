"""Exercise the local MAX first-contact adapter with a fake connection and sender."""
import asyncio
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import max_contact_api as api
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'photos'))
import product_photos as lib

class ContactPhotosTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_first_album_is_persisted_and_never_resent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);(base/'token').write_text('test-token')
            (base/'config').write_text(json.dumps({'allowed_contacts':[{'user_id':2}],'activated_at':0}))
            db=sqlite3.connect(':memory:',check_same_thread=False);db.row_factory=sqlite3.Row
            self.addCleanup(db.close)
            db.execute('CREATE TABLE history(chat_id INTEGER,message_id INTEGER,role TEXT,text TEXT,PRIMARY KEY(chat_id,message_id))')
            replies=SimpleNamespace(db=db,config={'expected_sender_id':1},allowed={},contact_activation={})
            client=SimpleNamespace(me=SimpleNamespace(contact=SimpleNamespace(id=1)),
                search_by_phone=AsyncMock(return_value=SimpleNamespace(id=2)),get_chat_id=Mock(return_value=3),
                send_message=AsyncMock(return_value=SimpleNamespace(id=40)))
            ready=asyncio.Event();ready.set();classes=[]
            def fake_server(address,handler):
                classes.append(handler);return SimpleNamespace(serve_forever=lambda:None)
            def local_path(value):
                if str(value)=='/root/projects/esteem/control/token':return base/'token'
                if str(value)=='/root/projects/esteem/max/auto_reply.json':return base/'config'
                return Path(value)
            photos=[{'path':f'/cache/{i}.jpg'} for i in range(5)]
            raw=lib.pack_reply('Примеры BMW X5',[dict(p,id=str(i),tags=['mats','bmw']) for i,p in enumerate(photos)])
            payload={'phone':'+12025550123','message':raw,'request_id':'form:test:max'}
            route='/contact'
            def request():
                handler=classes[0].__new__(classes[0]);body=json.dumps(payload).encode()
                handler.path=route;handler.headers={'Authorization':'Bearer test-token','Content-Length':str(len(body))}
                handler.rfile=io.BytesIO(body);handler.wfile=io.BytesIO()
                handler.send_response=Mock();handler.send_header=Mock();handler.end_headers=Mock()
                handler.do_POST()
                return json.loads(handler.wfile.getvalue())
            with patch.object(api,'Path',side_effect=local_path),patch.object(api,'ThreadingHTTPServer',side_effect=fake_server), \
                 patch.object(lib,'unpack_reply',return_value=('Примеры BMW X5',photos)), \
                 patch.dict(sys.modules,{'pymax':SimpleNamespace(Photo=lambda **kw:kw)}):
                api.install(client,replies,ready)
                first=await asyncio.to_thread(request)
                second=await asyncio.to_thread(request)
                client.send_message.assert_awaited_once_with(chat_id=3,text='Примеры BMW X5',attachments=photos)
                route='/handoff-answer'
                payload={'chat_id':3,'message':'Уточнили стоимость','request_id':'consultation:test'}
                client.send_message.return_value=SimpleNamespace(id=41)
                answer=await asyncio.to_thread(request)
                self.assertEqual(answer,{'success':True,'message_id':41})
                self.assertEqual(client.send_message.call_count,2)
                client.send_message.assert_awaited_with(chat_id=3,text='Уточнили стоимость')
            self.assertEqual(first,{'success':True,'message_id':40});self.assertEqual(second,first)
            stored=db.execute("SELECT text FROM history WHERE role='assistant'").fetchone()[0]
            self.assertIn('bmw',stored);self.assertNotIn('/cache',stored)

if __name__=='__main__':unittest.main()
