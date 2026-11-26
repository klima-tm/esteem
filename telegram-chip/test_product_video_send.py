"""Connector tests use an isolated cache and a fake Telegram sender."""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from telethon.types import PeerUser
import api
import telegram_core as core


class ProductVideoSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        project = Path(self.temp.name)
        self.cache = project/'photos/state/video-cache'
        self.cache.mkdir(parents=True)
        file_patch = patch.object(core,'__file__',str(project/'telegram-chip/telegram_core.py'))
        file_patch.start()
        self.addCleanup(file_patch.stop)
        self.body = b'clip bytes from the approved file'
        self.digest = hashlib.sha256(self.body).hexdigest()
        self.path = self.cache/(self.digest+'.mp4')
        self.path.write_bytes(self.body)
        self.connector = object.__new__(core.TelegramCore)
        self.connector._check_message_rate_limit = AsyncMock()
        self.connector._wait_for_rate_limit = AsyncMock()
        self.connector._ensure_may_write = AsyncMock()
        self.connector.client = AsyncMock()
        self.connector.client.get_entity.return_value = PeerUser(11)
        self.connector.client.get_messages.return_value = SimpleNamespace(id=3,out=False,chat_id=11)

    async def test_approved_bytes_sent_as_playable_video_with_reply_reference(self):
        async def send(peer, video, **options):
            self.assertEqual(video.read(),self.body)
            self.assertTrue(options['supports_streaming'])
            self.assertEqual(options['reply_to'],3)
            self.assertEqual(options['attributes'][0].duration,2.5)
            return SimpleNamespace(id=12)
        self.connector.client.send_file.side_effect = send
        result = await self.connector.send_product_video(11,self.digest,'Видео',3,2.5,320,180)
        self.assertEqual(result,{'message_id':12})

    async def test_changed_file_never_uploads(self):
        self.path.write_bytes(b'changed')
        with self.assertRaises(core.ProductVideoUnavailable):
            await self.connector.send_product_video(11,self.digest,'Видео',3,2.5,320,180)
        self.connector.client.send_file.assert_not_called()

    async def test_foreign_or_outgoing_message_cannot_trigger_send(self):
        self.connector.client.get_messages.return_value = SimpleNamespace(id=3,out=False,chat_id=22)
        with self.assertRaises(core.SendRefusedError):
            await self.connector.send_product_video(11,self.digest,'Видео',3,2.5,320,180)
        self.connector.client.send_file.assert_not_called()

    async def test_timeout_is_not_retried(self):
        self.connector.client.send_file.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.connector.send_product_video(11,self.digest,'Видео',3,2.5,320,180)
        self.connector.client.send_file.assert_awaited_once()

    def test_endpoint_reports_clear_pre_send_failure(self):
        with patch.object(api.telegram,'send_product_video',AsyncMock(side_effect=core.ProductVideoUnavailable)):
            result = TestClient(api.app).post('/messages/send-product-video',json={
                'chat_id':11,'reply_to':3,'digest':self.digest,'caption':'Видео','duration':2.5,'width':320,'height':180})
        self.assertEqual(result.status_code,422)
        self.assertEqual(result.json()['detail'],{'code':'product_video_unavailable','sent':False})
