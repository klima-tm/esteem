from datetime import datetime, timezone
import unittest
import test_bridge as helpers
from test_bridge import FakeChip, message


def edited(mid, text, stamp=1000, at=1005, **fields):
    return {**message(mid, text, stamp=stamp), "edit_date": datetime.fromtimestamp(at, timezone.utc).isoformat(),
            **fields}


class HistoryChip(FakeChip):
    def __init__(self):
        super().__init__()
        self.live = {}
        self.changes = []
        self.failed = set()
        self.reads = []

    def read_message(self, chat, mid):
        self.reads.append(mid)
        snapshot = self.snapshots(chat, [mid]).get(mid)
        return {"message": snapshot} if snapshot else None

    def snapshots(self, chat, ids):
        if self.failed.intersection(ids):
            raise TimeoutError()
        return {mid: self.live[mid] for mid in ids if mid in self.live}

    def message_changes(self, epoch, cursor):
        return {"epoch": "test", "cursor": len(self.changes), "changes": self.changes[cursor:]}


class MessageHistoryTests(unittest.TestCase):
    create_worker = helpers.BridgeTests.create_worker
    status = helpers.BridgeTests.status

    def setUp(self):
        helpers.BridgeTests.setUp(self)
        self.config.update(sync_message_history=True, mark_read_enabled=True, engagement_delay_seconds=6)
        self.chip = HistoryChip()
        self.worker = self.create_worker()

    def feed(self, *messages):
        self.chip.chats = [{"chat_id": 11, "messages": list(messages)}]
        self.chip.live.update({m["msg_id"]: m for m in messages})

    def add_edit(self, snapshot, seen_at):
        self.chip.live[snapshot["msg_id"]] = snapshot
        self.chip.changes.append({"kind": "edit", "chat_id": 11, "message": snapshot, "seen_at": seen_at})

    def add_delete(self, mid, seen_at):
        self.chip.live.pop(mid, None)
        self.chip.changes.append({"kind": "delete", "ids": [mid], "seen_at": seen_at})

    def test_typing_never_starts_before_the_read_tick(self):
        typing = []
        self.config.update(typing_enabled=True)
        self.chip.set_typing = lambda chat, active: typing.append(active)
        confirm, failures = self.chip.read_message, [TimeoutError(), TimeoutError()]
        def read(chat, mid):
            if failures:
                raise failures.pop()
            return confirm(chat, mid)
        self.chip.read_message = read
        self.feed(message(1, "Здравствуйте"))
        for now in (1006, 1007):
            self.now = now
            self.worker.tick()
            self.assertEqual((typing, self.chip.sent), ([], []))
        self.now = 1008
        self.worker.tick()
        self.assertTrue(typing[0])
        self.assertEqual(len(self.chip.sent), 1)

    def test_message_already_read_in_telegram_is_captured_only_by_bot(self):
        self.feed({**message(1, "До открытия"), "unread": False})
        self.worker.tick()
        self.assertEqual(self.worker.history(11), [])
        self.assertEqual(self.worker.db.execute("SELECT text FROM reply_jobs").fetchone()[0], "")
        self.assertEqual(self.chip.reads, [])
        self.now = 1006
        self.worker.tick()
        self.assertEqual(self.chip.reads, [1])
        self.assertEqual(self.chip.sent, [(11, 1, "reply: До открытия")])

    def test_exact_missing_unread_message_unblocks_next_reply_without_storing_text(self):
        self.feed(message(1, "Don't retain"), message(2, "answer this"))
        self.worker.tick()
        del self.chip.live[1]
        self.now = 1006
        self.worker.tick()
        self.assertEqual(self.status(1), "withdrawn")
        self.assertEqual(self.chip.sent, [(11, 2, "reply: answer this")])
        self.assertNotIn("Don't retain", "\n".join(self.worker.db.iterdump()))

    def test_temporary_lookup_failure_does_not_withdraw(self):
        self.feed(message(1, "keep pending"))
        self.chip.failed = {1}
        self.now = 1006
        self.worker.tick()
        self.assertEqual(self.status(1), "received")
        self.chip.failed.clear()
        self.worker.tick()
        self.assertEqual(len(self.chip.sent), 1)

    def test_edit_before_bot_reads_keeps_only_current_version(self):
        self.feed(message(1, "black"))
        self.worker.tick()
        self.add_edit(edited(1, "white"), 1005)
        self.now = 1006
        self.worker.tick()
        self.assertEqual(self.chip.sent, [(11, 1, "reply: white")])
        self.assertNotIn("black", "\n".join(self.worker.db.iterdump()))
        self.assertEqual(self.worker.db.execute("SELECT count(*) FROM telegram_message_changes").fetchone()[0], 0)

    def test_edit_is_a_separate_dated_entry_preserving_original_and_no_duplicate_reply(self):
        self.feed(message(1, "black"))
        self.now = 1006
        self.worker.tick()
        self.feed(message(2, "message in between", out=True, stamp=1008))
        self.add_edit(edited(1, "white", at=1010), 1011)
        self.now = 1011
        self.worker.tick()
        self.worker = self.create_worker()
        self.worker.tick()
        history = self.worker.history(11)
        self.assertEqual(history[0]["text"], "black")
        self.assertEqual(history[-2]["text"], "message in between")
        self.assertIn('"current_text": "white"', history[-1]["text"])
        change = self.worker.db.execute("SELECT * FROM telegram_message_changes").fetchone()
        self.assertEqual((change["message_id"],change["happened_at"],change["observed_at"]), (1,1010,1011))
        self.assertEqual(len(self.chip.sent), 1)
        self.assertEqual(self.worker.db.execute("SELECT count(*) FROM telegram_message_changes").fetchone()[0], 1)

    def test_deleted_read_message_keeps_transcript_but_cancels_draft(self):
        self.config["reply_min_delay_seconds"] = 30
        self.feed(message(1, "First choice"))
        self.now = 1006
        self.worker.tick()
        self.assertEqual(self.status(1), "generated")
        self.add_delete(1, 1010)
        self.now = 1040
        self.worker.tick()
        self.assertEqual(self.status(1), "withdrawn")
        self.assertEqual(self.worker.history(11)[0]["text"], "First choice")
        self.assertIn("was deleted", self.worker.history(11)[-1]["text"])
        self.assertEqual(self.chip.sent, [])

    def test_outgoing_text_survives_telegram_deletion(self):
        self.feed(message(10, "Original sent text", out=True))
        self.worker.tick()
        self.add_delete(10, 1001)
        self.feed()
        self.worker.tick()
        self.assertEqual(self.worker.history(11), [{"role":"assistant", "text":"Original sent text"}])

    def test_reply_to_old_message_resolves_live_edit_and_saves_the_note(self):
        self.feed(message(1, "black"))
        self.now = 1006
        self.worker.tick()
        self.feed(*[message(i, str(i), out=True, stamp=1006+i) for i in range(2,22)])
        self.worker.tick()
        followup = {**message(22, "I changed this", stamp=1030), "reply_to": 1}
        self.feed(followup)
        self.chip.live[1] = edited(1, "white", at=1029)
        self.now = 1036
        self.worker.tick()
        history, _ = self.model.calls[-1]
        self.assertIn('"telegram_text": "white"', history[-1]["text"])
        self.assertIn('"first_captured_text": "black"', history[-1]["text"])
        self.assertEqual(self.worker.db.execute("SELECT current_text FROM telegram_message_changes").fetchone()[0], "white")

    def test_feed_edit_during_generation_invalidates_draft_before_send(self):
        self.feed(message(1, "black"))
        self.now = 1006
        def generate(history, text):
            self.add_edit(edited(1, "white", at=1007), 1007)
            return "stale draft"
        reply = self.model.reply
        self.model.reply = generate
        self.worker.tick()
        self.assertEqual(self.status(1), "received")
        self.assertEqual(self.chip.sent, [])
        self.model.reply = reply
        self.now = 1008
        self.worker.tick()
        self.assertEqual(self.chip.sent, [(11, 1, "reply: white")])

    def test_summarized_message_keeps_original_and_later_edit_is_summarized_separately(self):
        self.feed(message(1, "black"))
        self.now = 1006
        self.worker.tick()
        def backfill(first, last, base):
            self.feed(*[message(i, str(i), out=True, stamp=base+i) for i in range(first,last)])
            self.worker.tick()
        self.model.summarize = lambda previous, batch: "black"
        backfill(2, 21, 1010)
        self.assertEqual(self.worker.memory_context(11,100)[0], "black")
        self.add_edit(edited(1, "white", at=1050), 1051)
        self.now = 1051
        self.worker.tick()
        observed = []
        def merge(previous, batch):
            observed.extend(batch)
            return "Originally black, later changed to white. Current choice is white."
        self.model.summarize = merge
        backfill(21, 42, 1050)
        summary, _ = self.worker.memory_context(11,100)
        self.assertIn("Originally black", summary)
        self.assertTrue(any('"previous_text": "black", "current_text": "white"' in item["text"] for item in observed))
        self.assertEqual(self.worker.db.execute("SELECT text FROM messages WHERE message_id=1").fetchone()[0], "black")
        self.assertTrue(self.worker.db.execute("SELECT 1 FROM conversation_memory_items WHERE cursor < 0").fetchone())

    def test_reset_drops_timeline_and_acknowledges_only_once(self):
        self.config["reset_allowed_chat_ids"] = [11]
        self.feed(message(1, "black"))
        self.now = 1006
        self.worker.tick()
        self.add_edit(edited(1, "white", at=1010), 1010)
        self.feed(message(201, "/reset", stamp=1011))
        self.now = 1011
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.worker.history(11), [])
        self.assertEqual(len(self.chip.sent), 2)
        self.assertEqual(self.chip.sent[-1][1], 201)
