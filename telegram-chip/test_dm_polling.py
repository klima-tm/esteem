from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest
from unittest.mock import AsyncMock, patch

from telethon.tl import functions, types

import telegram_core


def message(mid, chat=11):
    return SimpleNamespace(id=mid, date=datetime(2026, 12, 13, 10, 0, mid, tzinfo=timezone.utc), message="hi",
                           out=False, media=None, reply_to=None, sender=None, peer_id=types.PeerUser(chat))


class PollTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.core = telegram_core.TelegramCore()
        self.core._wait_for_rate_limit = AsyncMock()
        self.live = {11: [message(1)], 22: [message(2, 22)]}
        users = {i: types.User(id=i, first_name="Client") for i in self.live}
        self.core.client = AsyncMock()
        self.core.client.get_dialogs.side_effect = lambda **k: [
            SimpleNamespace(entity=users[i], date=self.live[i][0].date, message=self.live[i][0]) for i in users]
        self.core.client.get_entity.side_effect = lambda peer: users[peer.user_id]
        self.core.client.get_messages.side_effect = lambda entity, **k: self.live[entity.id]

    async def poll(self, since=0):
        chats = json.loads(await self.core.poll_new_dms(since, 50))
        return {chat["chat_id"]: [m["msg_id"] for m in chat["messages"]] for chat in chats}

    async def test_only_the_updated_chat_is_read_again(self):
        self.assertEqual(await self.poll(), {11: [1], 22: [2]})
        self.core.client.get_messages.reset_mock()
        self.assertEqual(await self.poll(), {11: [1], 22: [2]})
        self.core.client.get_messages.assert_not_awaited()
        self.live[11].insert(0, message(3))
        await self.core._capture_dm_change(types.UpdateNewMessage(message(3), pts=1, pts_count=1))
        self.assertEqual(await self.poll(), {11: [3, 1], 22: [2]})
        self.assertEqual(self.core.client.get_messages.await_count, 1)
        self.assertEqual(self.core.client.get_dialogs.await_count, 1)

    async def test_missed_update_is_found_by_the_periodic_scan(self):
        await self.poll()
        self.live[22].insert(0, message(4, 22))
        self.core._dm_cache["at"] -= telegram_core.FULL_DM_SCAN_SECONDS
        self.core.client.get_messages.reset_mock()
        self.assertEqual(await self.poll(), {11: [1], 22: [4, 2]})
        self.assertEqual(self.core.client.get_messages.await_count, 1)  # The unchanged chat is reused.

    async def test_failed_chat_is_retried_on_the_next_poll(self):
        await self.poll()
        self.core._dirty_dms.add(11)
        good = self.core.client.get_messages.side_effect
        self.core.client.get_messages.side_effect = TimeoutError()
        self.assertEqual((await self.poll())[11], [1])
        self.live[11].insert(0, message(5))
        self.core.client.get_messages.side_effect = good
        self.assertEqual((await self.poll())[11], [5, 1])

    async def test_since_filter_applies_to_cached_messages(self):
        await self.poll()
        self.assertEqual(await self.poll(message(1).date.timestamp()), {22: [2]})


class ClearHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        (Path(temp.name) / "agent").mkdir()
        (Path(temp.name) / "agent/config.json").write_text('{"reset_clears_history":true,"reset_allowed_chat_ids":[11]}')
        patcher = patch.object(telegram_core, "SKILL_DIR", Path(temp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.core = telegram_core.TelegramCore()
        self.core._wait_for_rate_limit = AsyncMock()
        self.core.client = AsyncMock()
        self.core.client.get_messages.return_value = []

    async def test_other_chats_and_groups_are_refused(self):
        for chat, error in ((22, PermissionError), (-100123, ValueError), ("11", ValueError)):
            with self.assertRaises(error):
                await self.core.clear_private_history(chat, 7)
        self.core.client.assert_not_awaited()

    async def test_deletes_for_both_sides_up_to_the_reset_in_batches(self):
        self.core.client.side_effect = [SimpleNamespace(offset=3), SimpleNamespace(offset=0)]
        await self.core.clear_private_history(11, 7)
        requests = [call.args[0] for call in self.core.client.await_args_list]
        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertIsInstance(request, functions.messages.DeleteHistoryRequest)
            self.assertEqual((request.max_id, request.revoke, request.just_clear), (7, True, False))

    async def test_leftover_messages_are_an_error(self):
        self.core.client.return_value = SimpleNamespace(offset=0)
        self.core.client.get_messages.return_value = [SimpleNamespace(id=5)]
        with self.assertRaises(RuntimeError):
            await self.core.clear_private_history(11, 7)


class ReadConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def read(self, *positions):
        core = telegram_core.TelegramCore()
        core._wait_for_rate_limit = AsyncMock()
        core._show_online = AsyncMock()
        core._read_position = AsyncMock(side_effect=positions)
        core.client = AsyncMock()
        core.client.get_entity.return_value = types.User(id=11, first_name="Client")
        core.client.get_messages.return_value = SimpleNamespace(
            id=7, chat_id=11, out=False, media=None, date=datetime.now(timezone.utc), edit_date=None,
            message="hi", reply_to=None)
        try:
            return await core.mark_read(11, 7, capture_message=True), core
        except RuntimeError as exc:
            return exc, core

    async def test_receipt_is_repeated_until_telegram_stores_it(self):
        result, core = await self.read(6, 7)
        self.assertTrue(result["acknowledged"])
        self.assertEqual(core.client.send_read_acknowledge.await_count, 2)
        core._show_online.assert_awaited_once()

    async def test_unregistered_receipt_is_an_error(self):
        result, _ = await self.read(6, 6)
        self.assertIsInstance(result, RuntimeError)


if __name__ == "__main__":
    unittest.main()
