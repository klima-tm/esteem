from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
import unittest
from fastapi.testclient import TestClient
from telethon.tl.types import User,Channel,ChatPhotoEmpty
import telegram_core as tc
import api

class MarkReadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.entity=User(id=11,first_name='test')
        self.core=object.__new__(tc.TelegramCore)
        self.core._wait_for_rate_limit=AsyncMock()
        self.core.client=SimpleNamespace(get_entity=AsyncMock(return_value=self.entity),
            get_messages=AsyncMock(return_value=SimpleNamespace(id=7,chat_id=11,out=False)),
            send_read_acknowledge=AsyncMock(return_value=True))
    async def test_explicit_max_id_only(self):
        result=await self.core.mark_read(11,7)
        self.assertEqual(result,{'read_through_message_id':7,'acknowledged':True})
        self.core.client.send_read_acknowledge.assert_awaited_once_with(self.entity,max_id=7)
    async def test_invalid_all_messages_or_foreign_outgoing_message_rejected(self):
        for mid in [0,-1,True,'7']:
            with self.assertRaises(ValueError):await self.core.mark_read(11,mid)
        for msg in [None,SimpleNamespace(id=7,chat_id=33,out=False),SimpleNamespace(id=7,chat_id=11,out=True),SimpleNamespace(id=8,chat_id=11,out=False)]:
            self.core.client.get_messages.return_value=msg
            with self.assertRaises(ValueError):await self.core.mark_read(11,7)
        self.core.client.send_read_acknowledge.assert_not_called()
    async def test_unconfirmed_receipt_is_an_error(self):
        self.core.client.send_read_acknowledge.return_value=False
        with self.assertRaises(RuntimeError):await self.core.mark_read(11,7)
    async def test_http_positive_integer_boundary(self):
        client=TestClient(api.app);handler=AsyncMock(return_value={'read_through_message_id':7,'acknowledged':True})
        with patch.object(api.telegram,'mark_read',handler):
            self.assertEqual(client.post('/chats/11/read',json={'max_id':7}).status_code,200)
            handler.assert_awaited_once_with('11',7)
            for mid in [0,-1,True,'7']:
                self.assertEqual(client.post('/chats/11/read',json={'max_id':mid}).status_code,422)

class VoicePlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.entity=User(id=11,first_name='test')
        self.core=object.__new__(tc.TelegramCore)
        self.core._wait_for_rate_limit=AsyncMock()
        attr=type('DocumentAttributeAudio',(),{'voice':True,'duration':8})()
        self.media=type('MessageMediaDocument',(),{'document':SimpleNamespace(
            mime_type='audio/ogg',size=100,attributes=[attr])})()
        self.unplayed=SimpleNamespace(id=7,chat_id=11,out=False,media=self.media,media_unread=True)
        self.played=SimpleNamespace(**{**vars(self.unplayed),'media_unread':False})
        self.core.client=AsyncMock()
        self.core.client.get_entity.return_value=self.entity
        self.core.client.get_messages.side_effect=[self.unplayed,self.played]
    async def test_early_played_receipt_follows_read_by_two_seconds(self):
        self.core.client.send_read_acknowledge.return_value=True
        events=[];now=[1000.0]
        async def read(*args,**kwargs):events.append(('read',now[0]));return True
        async def sleep(delay):
            self.assertEqual(delay,2.0);now[0]+=delay
        async def played(request):events.append(('played',now[0]))
        self.core.client.send_read_acknowledge.side_effect=read
        self.core.client.side_effect=played
        with patch.object(tc.asyncio,'sleep',side_effect=sleep),patch.object(tc.time,'time',side_effect=lambda:now[0]):
            result=await self.core.mark_read(11,7,play_voice_after_read=True)
        self.assertEqual(events,[('read',1000.0),('played',1002.0)])
        self.assertEqual(result['read_at'],1000.0)
        self.assertEqual(result['played_at'],1002.0)
        self.assertEqual(result['played_message_id'],7)
        self.core._wait_for_rate_limit.assert_awaited_once()
        self.assertEqual(self.core.client.get_entity.await_count,1)

    async def test_early_receipt_failure_does_not_discard_successful_read(self):
        self.core.client.send_read_acknowledge.return_value=True
        self.core.client.side_effect=TimeoutError()
        with patch.object(tc.asyncio,'sleep',new=AsyncMock()):
            result=await self.core.mark_read(11,7,play_voice_after_read=True)
        self.assertTrue(result['acknowledged']);self.assertNotIn('played_at',result)

    async def test_nonvoice_has_no_playback_delay(self):
        self.unplayed.media=None
        self.core.client.send_read_acknowledge.return_value=True
        with patch.object(tc.asyncio,'sleep',new=AsyncMock()) as sleep:
            result=await self.core.mark_read(11,7,play_voice_after_read=True)
        sleep.assert_not_called();self.core.client.assert_not_called()
        self.assertNotIn('played_message_id',result)

    async def test_read_endpoint_passes_opt_in_and_rejects_non_boolean(self):
        handler=AsyncMock(return_value={'read_through_message_id':7,'acknowledged':True})
        with patch.object(api.telegram,'mark_read',handler):
            client=TestClient(api.app)
            response=client.post('/chats/11/read',json={'max_id':7,'play_voice_after_read':True})
            self.assertEqual(response.status_code,200)
            handler.assert_awaited_once_with('11',7,play_voice_after_read=True)
            self.assertEqual(client.post('/chats/11/read',json={'max_id':7,'play_voice_after_read':'true'}).status_code,422)

    async def test_marks_contents_only_for_exact_voice_and_verifies_result(self):
        self.assertEqual(await self.core.mark_voice_played(11,7),{'played_message_id':7,'acknowledged':True})
        request=self.core.client.call_args.args[0]
        self.assertIsInstance(request,tc.functions.messages.ReadMessageContentsRequest)
        self.assertEqual(request.id,[7]);self.assertEqual(self.core.client.get_messages.await_count,2)
        self.core.client.send_read_acknowledge.assert_not_called()
    async def test_already_played_is_idempotent(self):
        self.core.client.get_messages.side_effect=[self.played]
        await self.core.mark_voice_played(11,7)
        self.core.client.assert_not_called()
    async def test_missing_foreign_outgoing_and_nonvoice_are_rejected(self):
        for msg in [None,SimpleNamespace(**{**vars(self.unplayed),'chat_id':33}),
                    SimpleNamespace(**{**vars(self.unplayed),'out':True}),
                    SimpleNamespace(**{**vars(self.unplayed),'id':8}),
                    SimpleNamespace(**{**vars(self.unplayed),'media':None})]:
            self.core.client.get_messages.side_effect=[msg]
            with self.assertRaises(ValueError):await self.core.mark_voice_played(11,7)
        for mid in [0,-1,True,'7']:
            with self.assertRaises(ValueError):await self.core.mark_voice_played(11,mid)
        self.core.client.assert_not_called()
    async def test_unconfirmed_played_state_is_not_success(self):
        for after in [None,self.unplayed]:
            self.core.client.get_messages.side_effect=[self.unplayed,after]
            with self.assertRaises(RuntimeError):await self.core.mark_voice_played(11,7)
    async def test_supergroup_uses_channel_scoped_method(self):
        self.entity=Channel(id=22,title='test',photo=ChatPhotoEmpty(),date=None)
        self.core.client.get_entity.return_value=self.entity
        self.unplayed.chat_id=self.played.chat_id=tc.utils.get_peer_id(self.entity)
        await self.core.mark_voice_played(self.unplayed.chat_id,7)
        request=self.core.client.call_args.args[0]
        self.assertIsInstance(request,tc.functions.channels.ReadMessageContentsRequest)
        self.assertEqual(request.id,[7]);self.assertEqual(request.channel,self.entity)
    async def test_endpoint_uses_validated_handler(self):
        handler=AsyncMock(return_value={'played_message_id':7,'acknowledged':True})
        with patch.object(api.telegram,'mark_voice_played',handler):
            result=TestClient(api.app).post('/chats/11/messages/7/voice-played',json={})
            self.assertEqual(result.status_code,200);handler.assert_awaited_once_with('11',7)
        with patch.object(api.telegram,'mark_voice_played',AsyncMock(side_effect=ValueError('Invalid target'))):
            self.assertEqual(TestClient(api.app).post('/chats/11/messages/7/voice-played',json={}).status_code,400)

if __name__=='__main__':unittest.main()
