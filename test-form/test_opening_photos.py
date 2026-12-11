"""First-contact albums stay idempotent and preserve uncertain-send boundaries."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import telegram_funnel
from app import Flow
import product_photos as lib

class OpeningPhotoTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        config=self.root/'telegram-chip/agent/config.json';config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'expected_sender_id':22,'allowed_chats':[]}))
        cache=self.root/'photos/state/photo-cache';cache.mkdir(parents=True)
        self.photos=[]
        for i in range(5):
            path=cache/(f'{i:064x}'+'.jpg');path.write_bytes(b'photo')
            self.photos.append({'id':str(i),'path':str(path),'tags':['mats','bmw']})
        self.raw=lib.pack_reply('Здравствуйте\nЯ консультант Esteem.Pro\n\nКакого цвета салон?',self.photos)
        self.body={'phone':'+12025550123','message':self.raw,'request_id':'form:test:telegram'}
        for obj,key,value in [(telegram_funnel,'ROOT',self.root),(lib,'STATE',self.root/'photos/state')]:
            p=patch.object(obj,key,value);p.start();self.addCleanup(p.stop)
        self.tg=SimpleNamespace(client=AsyncMock(),send_photo_album=AsyncMock(
            return_value={'message_ids':[40,41,42,43,44],'grouped_id':9}),
            _wait_for_rate_limit=AsyncMock(),_check_message_rate_limit=AsyncMock())
        self.tg.client.get_me.return_value=SimpleNamespace(id=22)
        self.tg.client.return_value=SimpleNamespace(users=[SimpleNamespace(id=11)])
        app=FastAPI();telegram_funnel.install(app,self.tg);self.client=TestClient(app)
    def test_album_is_the_first_contact_and_duplicate_request_never_resends(self):
        first=self.client.post('/funnel/contact',json=self.body)
        second=self.client.post('/funnel/contact',json=self.body)
        self.assertEqual(first.status_code,200);self.assertEqual(first.json(),second.json())
        self.assertEqual(first.json()['message_ids'],[40,41,42,43,44])
        self.tg.send_photo_album.assert_awaited_once_with(11,[p['path'] for p in self.photos],
            caption=json.loads(self.raw[len(lib.PREFIX):])['text'],allow_first_contact=True)
        self.tg.client.send_message.assert_not_awaited()
    def test_uncertain_album_stays_uncertain_and_never_resends(self):
        self.tg.send_photo_album.side_effect=TimeoutError()
        first=self.client.post('/funnel/contact',json=self.body)
        second=self.client.post('/funnel/contact',json=self.body)
        self.assertEqual(first.json()['status'],'uncertain');self.assertEqual(second.json(),first.json())
        self.tg.send_photo_album.assert_awaited_once()
    def test_unknown_vehicle_text_contact_still_works(self):
        self.tg.client.send_message.return_value=SimpleNamespace(id=30)
        response=self.client.post('/funnel/contact',json={**self.body,'message':'Для какого автомобиля подбираем ковры?'})
        self.assertEqual(response.json()['status'],'sent')
        self.tg.send_photo_album.assert_not_awaited()
    def test_form_persists_entire_album_before_send_and_reuses_after_restart(self):
        calls=[]
        data={'name':'Тест','phone':'+12025550123','inquiry':'Ковры BMW X5'}
        key='12345678-1234-1234-1234-123456789012'
        path=self.root/'form.db'
        def attempt(*args):calls.append(args);return 'receipt'
        flow=Flow(path,None,lambda _:self.raw,attempt)
        flow.submit(key,data);flow.process(key)
        self.assertEqual(calls[0][2],self.raw)
        self.assertEqual(flow.get(key)['opening'],self.raw)
        restarted=Flow(path,None,lambda _:self.fail('regenerated'),attempt);restarted.process(key)
        self.assertEqual(len(calls),1)

if __name__=='__main__':unittest.main()
