"""Offline checks with the pinned Coura file inbox and an in-memory queue."""
import io
import json
from hashlib import sha256
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4, UUID

from check_attention import courier
import chick
from chick_retire import Owner, acknowledge, bound_stage_queue


def reply(state=None, reason=None):
    return SimpleNamespace(state=state, reason=reason)


class Queue:
    """The owner keeps a placement receipt even after an edit or a start."""

    def __init__(self):
        self.items = {}
        self.originals = {}
        self.holds = {}
        self.calls = []
        self.turn = None
        self.fault = None
        self.allowed = True
        self.manual = str(uuid4())
        self.items[self.manual] = (1, "manual")

    def place_original_mail(self, thread, notice, text, budget):
        item = str(uuid4())
        self.items[item] = (1, text)
        self.originals[notice] = dict(thread_id=thread, notice_id=notice, attempt_id=notice,
                                     queue_item_id=item, input_sha256=sha256(text.encode()).hexdigest(),
                                     payload_sha256="b" * 64, revision=1)
        return item, f"Queued message {item} for thread {thread}.", 1

    def lookup_mail_placement_receipt(self, **lookup):
        self.calls.append("lookup")
        if self.fault == "legacy":
            return None
        row = dict(self.originals[lookup["notice_id"]])
        if self.fault == "wrong":
            row["queue_item_id"] = self.manual
        if self.fault == "boolean":
            row["revision"] = True
        return row

    def inspect(self, **hold):
        self.calls.append("inspect")
        state = self.holds.get(hold["operation_id"])
        if self.fault == "unsupported":
            return SimpleNamespace(proof=None, reason="owner_inspect_unsupported")
        if state is None:
            return SimpleNamespace(proof=None, reason="owner_ack_hold_absent")
        return SimpleNamespace(proof=SimpleNamespace(**hold, state=state))

    def check_old_pending(self, *, thread_id, queue_item_id, revision, input_sha256):
        self.calls.append("list")
        if self.fault == "incomplete" and queue_item_id not in self.items:
            return "old_item_list_unverified"
        row = self.items.get(queue_item_id)
        if row is None:
            return "old_item_not_observed"
        if row[0] != revision:
            return "old_item_revision_mismatch"
        if sha256(row[1].encode()).hexdigest() != input_sha256:
            return "old_item_input_mismatch"
        return None

    def inspect_start(self, **subject):
        self.calls.append("start_receipt")
        if self.turn:
            return SimpleNamespace(proof=SimpleNamespace(**subject, accepted_turn_id=self.turn))
        return SimpleNamespace(proof=None, reason="owner_start_unobserved")

    def prepare(self, **hold):
        self.calls.append("prepare")
        item = hold["queue_item_id"]
        if self.fault == "refused":
            return reply(reason="owner_prepare_refused")
        if self.fault == "start":
            self.turn = "accepted-turn"
        if self.fault == "edit":
            self.items[item] = (2, "edited by user")
        if self.turn or item not in self.items:
            return reply("notPending")
        if self.items[item][0] != hold["revision"]:
            return reply("revisionChanged")
        self.holds[hold["operation_id"]] = "prepared"
        if self.fault == "prepare_lost":
            return reply(reason="owner_transport_unconfirmed")
        return reply("prepared")

    def resolve(self, *, decision, **hold):
        self.calls.append(decision)
        operation = hold["operation_id"]
        if decision != "commit" or self.holds[operation] != "prepared":
            raise ValueError("unprepared")
        if self.fault != "still_present":
            del self.items[hold["queue_item_id"]]
        self.holds[operation] = "removed"
        if self.fault == "commit_lost":
            return reply(reason="owner_transport_unconfirmed")
        return reply("removed")


class RetirementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.target = courier.Address("codex", str(uuid4()))
        thread = self.target.identity
        self.queue = Queue()
        self.owner = Owner(thread, "local", "test", self.queue, lambda: self.queue.allowed)
        other = courier.Address("codex", str(uuid4()))
        self.config = self.root / "profile.json"
        self.config.write_text(json.dumps({"state_dir": str(self.root), "codex_mailbox": True,
                                           "recipients": {"recipient": {"client": "codex", "id": thread}}}),
                               encoding="utf-8")
        self.sender = "codex:" + str(uuid4())
        self.c = courier.Courier(
            self.root, {"requested": other, "recipient": self.target}, codex_mailbox=True,
            mechanical_stage={"requested": "codex:" + other.identity, "recipient": "codex:" + thread},
            mechanical_queue=bound_stage_queue(self.root, self.owner))
        _, stored = self.c.send_stage("codex:" + other.identity, self.sender, "step", "v1",
                                      "proof.json", "Done", mechanical=True)
        self.assertEqual(stored.native_signal["status"], "QUEUED", stored)
        self.item = stored.native_signal["queue_item_id"]
        self.inbox = self.c.inbox
        self.ids = [row["id"] for row in self.inbox.read_batch(self.target)]
        self.assertEqual(len(self.ids), 1)
        self.assertEqual(stored.native_signal["letter_id"], self.ids[0])
        queued, = [r for r in courier.records(self.root / "journal.jsonl") if r["status"] == "QUEUED"]
        self.notice = str(UUID(hex=queued["attempt"]))
        self.assertEqual(self.queue.originals[self.notice]["queue_item_id"], self.item)

    def ack(self, fault=None):
        self.queue.fault = fault
        report = acknowledge(self.c, self.target, self.ids, owner=self.owner)
        self.assertEqual(report["ack"], "durable")
        result, = report["items"]
        self.assertEqual(self.queue.items[self.queue.manual], (1, "manual"))
        return result

    def test_exact_and_replay(self):
        before = self.inbox.paths(self.target)["jsonl"].read_bytes()
        first = self.ack()
        self.assertEqual(first["status"], "removed", first)
        self.assertEqual(first["letter_ids"], self.ids)
        self.assertEqual(first["queue_item_id"], self.item)
        self.assertEqual(self.queue.calls, ["lookup", "inspect", "list", "prepare", "commit", "list"])
        self.assertNotIn(self.item, self.queue.items)
        self.assertEqual(self.inbox.paths(self.target)["jsonl"].read_bytes(), before)
        second = self.ack()
        self.assertEqual(second["operation_id"], first["operation_id"])
        self.assertEqual(second["status"], "removed")
        self.assertEqual(self.queue.calls.count("commit"), 1)

    def test_wrong_read_or_wrong_recipient(self):
        with self.assertRaises(courier.Refused):
            acknowledge(self.c, self.target, ["a" * 64], owner=self.owner)
        self.assertEqual(self.inbox.read_batch(self.target)[0]["id"], self.ids[0])
        self.owner = Owner(str(uuid4()), "local", "test", self.queue, lambda: True)
        self.assertEqual(self.ack()["status"], "owner_mismatch")
        self.assertFalse(self.queue.calls)

    def test_unread_and_paused(self):
        self.inbox(self.target, "later", lambda: None)
        later = self.inbox.read_batch(self.target)[-1]["id"]
        self.assertEqual(self.ack()["status"], "unread_remainder")
        self.assertEqual([r["id"] for r in self.inbox.read_batch(self.target)], [later])
        self.inbox.change_pause(self.target, later)
        self.assertEqual(self.ack()["status"], "unread_remainder")
        self.assertFalse(self.queue.calls)

    def test_pause(self):
        self.queue.allowed = False
        self.assertEqual(self.ack()["status"], "owner_not_authorized")
        self.assertFalse(self.queue.calls)

    def test_legacy_and_foreign_receipts(self):
        for fault, status in [("legacy", "unverified_placement"), ("wrong", "unverified_placement"),
                              ("boolean", "unverified_revision"), ("unsupported", "inspection_unconfirmed")]:
            with self.subTest(fault=fault):
                self.assertEqual(self.ack(fault)["status"], status)
        self.assertNotIn("prepare", self.queue.calls)

    def test_edited_same_text_or_same_revision(self):
        self.queue.items[self.item] = (2, self.queue.items[self.item][1])
        self.assertEqual(self.ack()["reason"], "old_item_revision_mismatch")
        self.queue.items[self.item] = (1, "manual replacement")
        self.assertEqual(self.ack()["reason"], "old_item_input_mismatch")
        self.assertNotIn("prepare", self.queue.calls)

    def test_edit_race(self):
        self.assertEqual(self.ack("edit")["status"], "revisionChanged")
        self.assertEqual(self.queue.items[self.item], (2, "edited by user"))
        self.assertNotIn("commit", self.queue.calls)

    def test_start_race_retains_row(self):
        self.assertEqual(self.ack("start")["status"], "started")
        self.assertEqual(self.queue.turn, "accepted-turn")
        self.assertIn(self.item, self.queue.items)
        self.assertNotIn("commit", self.queue.calls)

    def test_absence_without_receipt(self):
        del self.queue.items[self.item]
        self.assertEqual(self.ack()["status"], "already_absent")
        self.assertNotIn("prepare", self.queue.calls)

    def test_lost_commit_needs_inspection(self):
        self.assertEqual(self.ack("commit_lost")["status"], "commit_unconfirmed")
        self.assertNotIn(self.item, self.queue.items)
        self.assertEqual(self.ack()["status"], "removed")
        self.assertEqual(self.queue.calls.count("commit"), 1)

    def test_lost_prepare(self):
        self.assertEqual(self.ack("prepare_lost")["status"], "prepare_unconfirmed")
        self.assertEqual(self.ack()["status"], "removed")
        self.assertEqual(self.queue.calls.count("prepare"), 1)

    def test_recover_after_other_ack(self):
        lost = self.ack("prepare_lost")
        self.inbox(self.target, "later", lambda: None)
        later = self.inbox.read_batch(self.target)[0]["id"]
        self.assertEqual(self.ack()["status"], "unread_remainder")
        self.assertNotIn("commit", self.queue.calls)
        report = acknowledge(self.c, self.target, [later], owner=self.owner)
        item, = report["items"]
        self.assertEqual(item["status"], "removed")
        self.assertEqual(item["batch"], lost["batch"])
        self.assertEqual(self.queue.calls.count("prepare"), 1)

    def test_recover_cursor_gap(self):
        def append(path, row):
            if row["status"] == "read":
                raise OSError("no receipt")
            return courier.append_record(path, row)
        with patch("chick_retire.append_record", append):
            report = acknowledge(self.c, self.target, self.ids, owner=self.owner)
        self.assertEqual(report["ack"], "unconfirmed")
        self.assertFalse(self.queue.calls)
        self.assertFalse(self.inbox.read_batch(self.target))
        self.assertEqual(self.ack()["status"], "removed")

    def test_unbound_legacy_command(self):
        path = self.root / "attention" / self.target.identity / "placement.jsonl"
        path.rename(path.with_suffix(".offline"))
        self.assertEqual(self.ack()["status"], "unverified_placement")
        self.assertFalse(self.queue.calls)
        self.assertIn(self.item, self.queue.items)

    def test_refused(self):
        self.assertEqual(self.ack("refused")["status"], "refused")
        self.assertIn(self.item, self.queue.items)
        self.assertNotIn("commit", self.queue.calls)

    def test_incomplete_readback(self):
        self.assertEqual(self.ack("incomplete")["status"], "absence_unconfirmed")
        self.assertEqual(self.ack()["status"], "removed")
        self.assertEqual(self.queue.calls.count("commit"), 1)

    def test_positive_reply_insufficient(self):
        self.assertEqual(self.ack("still_present")["status"], "absence_unconfirmed")

    def test_cli_no_owner_then_recover(self):
        argv = ["--config", str(self.config), "ack", "recipient", "--read", *self.ids]
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(chick.main(argv), 2)
            result = json.loads(out.getvalue())
        self.assertEqual(result["ack"], "durable")
        self.assertEqual(result["items"][0]["status"], "owner_unavailable")
        self.assertFalse(self.inbox.read_batch(self.target))
        self.assertEqual(self.ack()["status"], "removed")


if __name__ == "__main__":
    unittest.main()
