"""Optional contract checks against a host's actual batch inbox and RPC client.

Set CHICK_BATCH_SOURCE to the directory containing both host modules. The
transport here owns only a synthetic queue. Nothing connects to a server.
"""
from contextlib import contextmanager
from hashlib import sha256
import os
import shutil
import threading
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from check_attention import courier
from chick_retire import BatchMonitor, Owner, acknowledge_batch, monitor_host

host = Path(os.environ["CHICK_BATCH_SOURCE"]).resolve(strict=True)
sys.path.insert(0, str(host))
import ack_hold_owner_rpc as rpc
import mail_batch_core as core
import wake_peer as wake
import ack_hold_intent as intents

if any(Path(module.__file__).resolve().parent != host for module in (rpc, core, wake, intents)):
    raise RuntimeError("Host library mismatch")


def append(path, data):
    with path.open("ab") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


class BatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.thread, self.item, self.other = (str(uuid4()) for _ in range(3))
        self.recipient = "codex:" + self.thread
        self.sender = "codex:" + str(uuid4())
        self.first, self.late = uuid4().hex, uuid4().hex
        self.box = core.Mailbox(self.root / "box.jsonl", self.recipient, lock=courier.file_lock, append=append)
        self.notice = self.box.put(self.first, self.sender, "case", "body", direct_wake=True)
        self.text = "[stamp] body + suffix"
        self.digest = sha256(self.text.encode()).hexdigest()
        self.plan = dict(letter_id=self.first, attempt_id=self.notice, owner_route="native",
                         owner_profile="profile", input_sha256=self.digest,
                         input_frame=dict(prefix="[stamp] ", suffix=" + suffix"))
        self.box.reserve(self.notice, route="codex-queue", actor=self.sender,
                         expected_ready_source=self.box.ready_wake_source(self.notice), placement_plan=self.plan)
        self.box.outcome(self.notice, route="codex-queue", actor=self.sender, status="queued",
                         receipt=self.item, input_sha256=self.digest, revision=0)
        self.calls, self.hold, self.fault = [], None, None
        self.present = True
        self.guarded = False
        self.reminders = []
        self.assertEqual(self.box.put(self.late, self.sender, "case", "second"), self.notice)
        self.batch = self.box.snapshot()["batch"]
        self.read = {i: dict(status="read", receipt="read " + i) for i in [self.first, self.late]}

    @contextmanager
    def guard(self):
        with courier.file_lock(self.root / "recipient"), courier.file_lock(self.root / "reminders"):
            self.guarded = True
            try:
                yield
            finally:
                self.guarded = False

    def transport(self, request, remaining):
        p = request["params"]
        method = request["method"].split("/")[-1]
        self.calls.append(method)
        state = self.box._load()
        if (not self.guarded or p["threadId"] != self.thread or set(state["letters"]) != state["acked"]
                or remaining <= 0):
            raise AssertionError("Owner contacted without full read or guard")
        if method == "lookupMailPlacementReceipt":
            self.assertEqual(p["attemptId"], self.notice)
            self.assertEqual(p["stampedText"], self.text)
            result = dict(placementReceipt=dict(threadId=self.thread, noticeId=self.notice, attemptId=self.notice,
                                                 queuedSubmissionId=self.item, revision=0,
                                                 inputSha256=self.digest, payloadSha256="a" * 64))
        elif method == "list":
            def row(item, text):
                return dict(id=item, revision=0, clientUserMessageId=str(uuid4()),
                            input=[dict(type="text", text=text, text_elements=[])])
            data = [row(self.other, self.text)]
            if self.present:
                data.append(row(self.item, self.text))
                if self.fault == "changed" and "prepareAck" in self.calls:
                    data[-1]["revision"] = 1
            result = dict(data=data, nextCursor="next" if self.fault == "page" and not self.present else None)
        else:
            self.assertEqual(p["queuedSubmissionId"], self.item)
            self.assertEqual(p["expectedRevision"], 0)
            if method == "inspectAckHold":
                result = dict(p, state=self.hold)
            elif method == "inspectStart":
                result = dict(p, acceptedTurnId="proof" if self.fault == "dispatched" else None)
            elif method == "prepareAck":
                if self.fault in ("claimed", "dispatched", "changed"):
                    return dict(id=request["id"], result=dict(operationId=p["operationId"], state=None))
                if self.fault == "deny":
                    return dict(id=request["id"], error=dict(code=-32602, message="refused"))
                if self.fault == "stale":
                    return dict(id=request["id"], result=dict(operationId=str(uuid4()), state="prepared"))
                self.assertIsNone(self.hold)
                self.hold = "prepared"
                if self.fault == "lost_prepare":
                    raise TimeoutError()
                result = dict(operationId=p["operationId"], state=self.hold)
            elif method == "resolveAck":
                self.assertEqual(p["decision"], "commit")
                self.assertEqual(self.hold, "prepared")
                self.present = False
                self.hold = "removed"
                if self.fault == "lost":
                    raise TimeoutError()
                result = dict(operationId=p["operationId"], state=self.hold)
            else:
                raise AssertionError("Unexpected method")
        return {"id": request["id"], "result": result}

    def run_ack(self, results=None, batch=None):
        owner = Owner(self.thread, "native", "profile", rpc.AckHoldOwnerRpc(self.transport, 5), lambda: True)
        return acknowledge_batch(self.box, batch or self.batch, self.read if results is None else results,
                                 guard=self.guard, load_reminders=lambda: self.reminders, log=self.root / "out.jsonl", owner=owner)

    def test_owner_claim(self):
        self.fault = "claimed"
        item = self.run_ack()["items"][0]
        self.assertEqual(item["status"], "not_prepared", item)
        self.assertIsNone(item["pending_check"])
        self.assertNotIn("resolveAck", self.calls)

    def test_owner_acceptance(self):
        self.fault = "dispatched"
        item = self.run_ack()["items"][0]
        self.assertEqual(item["status"], "started", item)
        self.assertEqual(item["turn"], "proof")
        self.assertNotIn("resolveAck", self.calls)

    def test_owner_edit(self):
        self.fault = "changed"
        item = self.run_ack()["items"][0]
        self.assertEqual(item["status"], "not_prepared", item)
        self.assertEqual(item["pending_check"], "old_item_revision_mismatch")
        self.assertNotIn("resolveAck", self.calls)

    def observe(self):
        def factory():
            return Owner(self.thread, "native", "profile", rpc.AckHoldOwnerRpc(self.transport, 5), lambda: True)
        return BatchMonitor(self.box, guard=self.guard, load_reminders=lambda: self.reminders,
                            owner_factory=factory, directory=self.root / "monitor")

    def read_now(self):
        self.box.ack(self.batch, reader=self.recipient, results=self.read)

    def test_monitor_new_read(self):
        monitor = self.observe()
        self.box.snapshot()
        self.assertEqual(monitor.poll(), [])
        self.assertFalse(self.box._load()["acked"])
        self.read_now()
        result = monitor.poll()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["items"][0]["status"], "removed", result)
        self.assertEqual(self.observe().poll(), [])
        self.assertEqual(self.calls.count("resolveAck"), 1)

    def test_no_historical_sweep(self):
        self.read_now()
        self.assertEqual(self.observe().poll(), [])
        self.assertEqual(self.calls, [])

    def test_monitor_mailbox_replaced(self):
        monitor = self.observe()
        self.read_now()
        content = self.box.path.read_bytes()
        self.box.path.write_bytes(content.replace(b"case", b"else", 1))
        with self.assertRaises(courier.Refused):
            monitor.poll()
        self.assertFalse(self.calls)

    def test_monitor_restart(self):
        self.fault = "lost"
        monitor = self.observe()
        self.read_now()
        reports = monitor.poll()
        self.assertEqual(len(reports), 1)
        first = reports[0]["items"][0]
        self.assertEqual(first["status"], "commit_unconfirmed", first)
        self.read_now()
        second = self.observe().poll()
        self.assertEqual(len(second), 1)
        result = second[0]["items"][0]
        self.assertEqual(result["status"], "removed", second)
        self.assertEqual(result["operation_id"], first["operation_id"])
        self.assertEqual(self.calls.count("resolveAck"), 1)
        self.assertEqual(self.observe().poll(), [])

    def test_monitor_prepare(self):
        self.fault = "lost_prepare"
        monitor = self.observe()
        self.read_now()
        reports = monitor.poll()
        self.assertEqual(len(reports), 1)
        first = reports[0]["items"][0]
        self.assertEqual(first["status"], "prepare_unconfirmed", first)
        result = self.observe().poll()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["items"][0]["status"], "removed")
        self.assertEqual(self.calls.count("prepareAck"), 1)

    def test_incompatible_host(self):
        with self.assertRaisesRegex(courier.Refused, "unsupported_host"):
            monitor_host(object(), self.root, self.thread, rpc=self.transport, rpc_type=rpc.AckHoldOwnerRpc,
                         route="native", profile="profile", history=None, authorized=lambda: True)
        self.assertFalse(self.calls)

    def attach(self, *, permit=True, record=False):
        self.state = self.root / "wake"
        history = intents.OwnerIntentHistory.provision_new(self.state, owner_route="native", owner_profile="profile")
        _, box = wake.codex_mailbox(self.thread, self.state)
        shutil.copyfile(self.box.path, box.path)
        self.box, self.guarded = box, True
        if record:
            intents.record_prepare_intent(history.journal, lock=wake.file_lock, append=history.append_intent_locked,
                                         recipient=self.recipient, reader=self.recipient,
                                         batch=self.batch, results=self.read,
                                         placement=dict(thread_id=self.thread, notice_id=self.notice,
                                                        queue_item_id=self.item, revision=0, input_sha256=self.digest),
                                         owner_route="native", owner_profile="profile")
        return monitor_host(wake, self.state, self.thread, rpc=self.transport, rpc_type=rpc.AckHoldOwnerRpc,
                            route="native", profile="profile", history=history, authorized=lambda: permit)

    def test_host_auto(self):
        monitor = self.attach()
        done = threading.Event()
        reports = []

        def publish(report):
            reports.append(report)
            done.set()

        worker = threading.Thread(target=monitor.run, args=(done, publish), kwargs=dict(interval=0.02), daemon=True)
        worker.start()
        try:
            self.assertFalse(wake.batch_ack(self.thread, self.batch, self.read, state=self.state))
            self.assertTrue(done.wait(5))
        finally:
            done.set()
            worker.join(6)
        self.assertFalse(worker.is_alive())
        self.assertEqual(reports[0].get("ack"), "durable", reports)
        self.assertEqual(reports[0]["items"][0]["status"], "removed", reports)
        self.assertEqual(self.calls.count("resolveAck"), 1)

    def test_host_denied(self):
        monitor = self.attach(permit=False)
        self.read_now()
        result = monitor.poll()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["items"][0]["status"], "owner_not_authorized", result)
        self.assertFalse(self.calls)

    def test_host_intent(self):
        monitor = self.attach(record=True)
        self.read_now()
        result = monitor.poll()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["items"][0]["status"], "host_intent_exists", result)
        self.assertFalse(self.calls)

    def test_exact_join_and_replay(self):
        first = self.run_ack()
        self.assertEqual(first["items"][0]["status"], "removed", first)
        self.assertEqual(first["items"][0]["letter_ids"], sorted(self.read))
        self.assertFalse(self.present)
        self.assertEqual(self.run_ack()["items"][0]["status"], "removed")
        self.assertEqual(self.calls.count("resolveAck"), 1)

    def test_subset_then_remainder(self):
        partial = self.run_ack({self.first: self.read[self.first]})
        self.assertEqual(partial["items"][0]["status"], "partial_ack", partial)
        self.assertFalse(self.calls)
        later = self.box.snapshot()
        self.assertEqual([r["id"] for r in later["letters"]], [self.late])
        final = self.run_ack({self.late: self.read[self.late]}, later["batch"])
        self.assertEqual(final["items"][0]["status"], "removed", final)

    def test_blocked_is_not_read(self):
        self.read[self.late]["status"] = "blocked"
        self.assertEqual(self.run_ack()["items"][0]["status"], "partial_ack")
        self.assertFalse(self.calls)
        self.assertTrue(self.present)

    def test_arrival_after_snapshot(self):
        third = uuid4().hex
        self.box.put(third, self.sender, "case", "third")
        result = self.run_ack()["items"][0]
        self.assertEqual(result["status"], "partial_ack")
        self.assertIn(third, result["letter_ids"])
        self.assertFalse(self.calls)

    def test_arrival_before_recheck(self):
        original = self.box.ack
        third = uuid4().hex

        def ack(*args, **kwargs):
            original(*args, **kwargs)
            self.box.put(third, self.sender, "case", "third")
        with patch.object(self.box, "ack", ack):
            self.assertEqual(self.run_ack()["items"][0]["status"], "unread_remainder")
        self.assertFalse(self.calls)
        final = self.run_ack({third: dict(status="read", receipt="read third")}, self.box.snapshot()["batch"])
        self.assertEqual(final["items"][0]["status"], "removed", final)
        self.assertEqual(final["items"][0]["batch"], self.batch)

    def test_receipt_sync_failure(self):
        self.box.ack(self.batch, reader=self.recipient, results=self.read)
        with patch.object(core.os, "fsync", side_effect=OSError("unsynced")):
            result = self.run_ack()
        self.assertEqual(result["items"][0]["reason"], "ACK_FSYNC_UNCONFIRMED")
        self.assertEqual(result["ack"], "unconfirmed")
        self.assertFalse(self.calls)

    def test_lost_and_paginated(self):
        self.fault = "lost"
        self.assertEqual(self.run_ack()["items"][0]["status"], "commit_unconfirmed")
        self.fault = "page"
        self.assertEqual(self.run_ack()["items"][0]["status"], "absence_unconfirmed")
        self.fault = None
        self.assertEqual(self.run_ack()["items"][0]["status"], "removed")
        self.assertEqual(self.calls.count("resolveAck"), 1)

    def test_explicit_refusal(self):
        self.fault = "deny"
        self.assertEqual(self.run_ack()["items"][0]["status"], "refused")
        self.assertTrue(self.present)
        self.assertNotIn("resolveAck", self.calls)

    def test_different_operation(self):
        self.fault = "stale"
        self.assertEqual(self.run_ack()["items"][0]["reason"], "owner_correlation_changed")
        self.assertTrue(self.present)
        self.assertNotIn("resolveAck", self.calls)

    def test_reused_receipt(self):
        self.reminders = [dict(side="codex", id=self.thread, route="codex-mailbox", result="reminded",
                               key="remind:" + self.notice, notice=self.notice, queue_item=self.item,
                               detail=f"Queued message {self.item} for thread {self.thread}.")]
        self.assertEqual(self.run_ack()["items"][0]["status"], "unverified_binding")
        self.assertFalse(self.calls)

    def test_unknown_letter(self):
        self.read[uuid4().hex] = {"status": "read", "receipt": "foreign"}
        self.assertEqual(self.run_ack()["ack"], "unconfirmed")
        self.assertFalse(self.calls)
        self.assertFalse(self.box._load()["acked"])


if __name__ == "__main__":
    unittest.main()
