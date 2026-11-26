from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from telethon.tl import types

import api
import telegram_core


class DirectMessageChangeTests(unittest.IsolatedAsyncioTestCase):
    def snapshot(self, mid, chat=11):
        return SimpleNamespace(id=mid, date=datetime.now(timezone.utc), edit_date=datetime.now(timezone.utc),
                               chat_id=chat, message="white", out=False, media=None,
                               reply_to=SimpleNamespace(reply_to_msg_id=3))

    async def test_only_the_allowed_chat_produces_edits_and_delete_notices_are_id_only(self):
        core = telegram_core.TelegramCore()
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "agent").mkdir()
            (path / "agent/config.json").write_text('{"allowed_chats":[{"chat_id":11}]}')
            with patch.object(telegram_core, "SKILL_DIR", path):
                for chat in (22, 11):
                    message = self.snapshot(5,chat)
                    message.peer_id = types.PeerUser(chat)
                    await core._capture_dm_change(types.UpdateEditMessage(message, pts=1, pts_count=1))
        await core._capture_dm_change(types.UpdateDeleteMessages([5], pts=2, pts_count=1))
        sync = core.dm_changes("", 0)
        self.assertEqual([item["kind"] for item in sync["changes"]], ["edit", "delete"])
        self.assertEqual(sync["changes"][0]["message"]["reply_to"], 3)
        self.assertEqual(sync["changes"][1]["ids"], [5])
        self.assertNotIn("message", sync["changes"][1])
        self.assertEqual(core.dm_changes(sync["epoch"], sync["cursor"])["changes"], [])

    async def test_exact_lookup_matches_chat_and_does_not_mark_read(self):
        core = telegram_core.TelegramCore()
        core.client = AsyncMock()
        core.client.get_input_entity.return_value = types.InputPeerUser(11,100)
        core.client.get_messages.return_value = [None, self.snapshot(5), self.snapshot(6,22)]
        snapshots = await core.message_snapshots(11,[4,5,6])
        self.assertEqual([row["msg_id"] for row in snapshots],[5])
        self.assertEqual(snapshots[0]["text"], "white")
        self.assertIsNotNone(snapshots[0]["edit_date"])
        core.client.send_read_acknowledge.assert_not_awaited()

    async def test_capture_read_provides_type_for_missing_message(self):
        handler = AsyncMock(side_effect=telegram_core.IncomingMessageMissing())
        with patch.object(api.telegram, "mark_read", handler):
            response = TestClient(api.app).post("/chats/11/read",json={"max_id":7,"capture_message":True})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "incoming_message_missing")
