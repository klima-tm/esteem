from concurrent.futures import ThreadPoolExecutor
import threading
import time
import unittest

import test_bridge as helpers
import test_message_history as history
from bridge import Bridge
from test_bridge import FakeModel, message


class BlockingModel(FakeModel):
    """Holds the reply to messages starting with "slow" until released."""
    def __init__(self):
        super().__init__()
        self.started, self.release = threading.Event(), threading.Event()

    def reply(self, previous, text):
        if text.startswith("slow"):
            self.started.set()
            self.release.wait(5)
        return super().reply(previous, text)


class ParallelTests(unittest.TestCase):
    status = helpers.BridgeTests.status

    def setUp(self):
        helpers.BridgeTests.setUp(self)
        self.config.update(allowed_chats=[{"chat_id": 11}, {"chat_id": 33}], reset_allowed_chat_ids=[11],
                           sync_message_history=True, mark_read_enabled=True)
        self.chip, self.model = history.HistoryChip(), BlockingModel()
        self.executor = ThreadPoolExecutor(4)
        self.addCleanup(self.executor.shutdown)
        self.addCleanup(self.model.release.set)
        self.worker = self.create_worker()

    def create_worker(self):
        return Bridge(self.config, self.chip, self.model, clock=lambda: self.now,
                      executor=getattr(self, "executor", None))

    def feed(self, *messages, other=()):
        self.chip.chats = [{"chat_id": 11, "messages": list(messages)}, {"chat_id": 33, "messages": list(other)}]
        self.chip.live = {m["msg_id"]: m for m in [*messages, *other]}

    def until(self, condition):
        deadline = time.time() + 5
        while time.time() < deadline:
            if condition():
                return
            self.worker.tick()
            time.sleep(0.01)
        self.fail("condition was not reached")

    def sent(self):
        return [item[:2] for item in self.chip.sent]

    def test_slow_chat_does_not_hold_up_another(self):
        self.feed(message(1, "slow"), message(3, "next"), other=[message(2, "quick")])
        self.worker.tick()
        self.assertTrue(self.model.started.wait(5))
        self.until(lambda: (33, 2) in self.sent())
        self.assertEqual(self.sent(), [(33, 2)])
        self.model.release.set()
        self.until(lambda: (11, 3) in self.sent())
        self.assertEqual(self.sent(), [(33, 2), (11, 1), (11, 3)])
        self.assertEqual([text for _, text in self.model.calls].count("slow"), 1)

    def test_edit_during_generation_is_answered_with_the_new_text(self):
        self.feed(message(1, "slow"))
        self.worker.tick()
        self.assertTrue(self.model.started.wait(5))
        self.now = 1010
        changed = history.edited(1, "new text", at=1009)
        self.chip.live[1] = changed
        self.chip.changes.append({"kind": "edit", "chat_id": 11, "message": changed, "seen_at": 1010})
        self.worker.tick()
        self.model.release.set()
        self.until(lambda: self.chip.sent)
        self.assertEqual(self.chip.sent, [(11, 1, "reply: new text")])

    def test_reset_during_generation_drops_the_old_reply(self):
        self.config["reset_clears_history"] = True
        cleared = []
        self.chip.clear_history = lambda *args: cleared.append(args)
        self.feed(message(1, "slow"))
        self.worker.tick()
        self.assertTrue(self.model.started.wait(5))
        self.feed(message(1, "slow"), message(2, "/reset", stamp=1001))
        self.worker.tick()
        self.assertEqual(cleared, [])
        self.model.release.set()
        self.until(lambda: cleared)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(cleared, [(11, 2)])
        self.assertEqual(self.chip.sent, [])
        self.assertEqual(self.worker.history(11), [])

    def test_failure_in_one_chat_is_contained(self):
        self.chip.verify_sender = lambda expected: (_ for _ in ()).throw(RuntimeError("offline"))
        self.feed(message(1, "hello"))
        self.worker.tick()
        self.until(lambda: not self.worker._busy)
        self.assertEqual(self.chip.sent, [])
        del self.chip.verify_sender
        self.until(lambda: self.sent() == [(11, 1)])


if __name__ == "__main__":
    unittest.main()
