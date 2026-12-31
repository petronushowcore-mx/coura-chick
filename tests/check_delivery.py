"""Offline Coura queue checks. The command runner only records its arguments."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from check_attention import courier
from chick_delivery import Delivery, JournalBusy, deliveries, recheck


THREAD = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
ITEM = "33333333-3333-4333-8333-333333333333"
PENDING = {(ITEM, THREAD)}
STAMP = "2026-01-02T03:04:05Z"


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "journal.jsonl"
        self.calls = []
        self.names = {"desk": courier.Address("codex", THREAD)}
        self.queue = courier.CodexQueue(["fixture"], runner=self.echo)
        self.host = courier.Courier(self.path.parent, self.names, queue=self.queue)

    def echo(self, command, timeout):
        self.calls.append(command)
        return 0, f"Queued message {ITEM} for thread {THREAD}.".encode(), b""

    def place(self):
        with patch.object(courier, "now", return_value=STAMP):
            receipt = self.host.send("desk", "review", "writer", "Read café\nwith care.")
        self.assertEqual(receipt.status, "QUEUED")
        return list(courier.records(self.path))

    def write(self, rows):
        data = "".join(json.dumps(row) + "\n" for row in rows)
        self.path.write_bytes(data.encode("utf-8"))

    def retry_history(self, pattern):
        """Use Coura's real runner up to process creation for every queued attempt."""
        self.write([])
        missing = courier.Courier(self.path.parent, self.names)
        native = courier.Courier(self.path.parent, self.names,
                                 queue=courier.CodexQueue([sys.executable]))

        def accepted(argv, **kwargs):
            kwargs["stdout"].write(f"Queued message {ITEM} for thread {THREAD}.".encode())
            return SimpleNamespace(wait=lambda timeout: 0)

        with patch.object(courier, "now", return_value=STAMP):
            for kind in pattern:
                # S fails before reservation. R fails after REQUESTED.
                host = missing if kind == "S" else native
                with patch.object(courier.subprocess, "Popen", side_effect=OSError("offline")) as spawn:
                    self.assertEqual(host.send("desk", "review", "writer").status, "REFUSED")
                    self.assertEqual(spawn.call_count, int(kind == "R"))
            with patch.object(courier.subprocess, "Popen", side_effect=accepted) as spawn:
                self.assertEqual(native.send("desk", "review", "writer").status, "QUEUED")
                self.assertEqual(spawn.call_count, 1)
        rows = list(courier.records(self.path))
        self.assertEqual(len(rows), len(pattern) + pattern.count("R") + 2)
        self.assertEqual(sum(r.get("dispatch") == "NOT_STARTED" for r in rows), len(pattern))
        return rows

    def test_multiple_no_start_attempts(self):
        for pattern in ("SS", "RR", "SR", "RS", "SRRSRSSR", "RS" * 8):
            with self.subTest(pattern=pattern):
                rows = self.retry_history(pattern)
                found = deliveries(self.host, PENDING)
                self.assertEqual([event.letter for event in found], [rows[-1]["attempt"]])
                with recheck(self.host, found[0]) as confirmed:
                    self.assertEqual(confirmed, found[0])

    def test_bad_attempt_inside_mixed_history(self):
        first, request, refusal, last, req, done = self.retry_history("SRS")
        for change in (dict(status="OUTCOME_UNKNOWN"), dict(dispatch="POSSIBLE"),
                       dict(status="QUEUED", queue_item_id=OTHER), dict(recipient_id=THREAD),
                       dict(sender="other"), dict(attempt="0" * 32), dict(held_status="REFUSED"),
                       dict(ts="bad stamp"), dict(detail=None),
                       dict(stage_letter_id="stage"), dict(logical={}), dict(queue_item_id=OTHER)):
            with self.subTest(change=change):
                self.write([first, request, dict(refusal, **change), last, req, done])
                self.assertEqual(deliveries(self.host, PENDING), [])
        for middle in ([request], [request, last, refusal], [request, request, refusal],
                       [dict(request, id=OTHER), refusal], [request, dict(refusal, key="other")]):
            self.write([first, *middle, req, done])
            self.assertEqual(deliveries(self.host, PENDING), [])

    def test_history_is_local_but_attempt_ids_are_global(self):
        first, request, refusal, last, req, done = self.retry_history("SRS")
        unrelated = dict(first, id=OTHER, attempt="9" * 32)
        rows = [first, request, unrelated, refusal, last, req, done]
        self.write(rows)
        self.assertEqual(len(deliveries(self.host, PENDING)), 1)
        for reused in (first, request, last, req):
            unrelated["attempt"] = reused["attempt"]
            self.write(rows)
            self.assertEqual(deliveries(self.host, PENDING), [])

    def test_sender_is_bound_to_the_successful_pair(self):
        req, done = self.place()
        event, = deliveries(self.host, PENDING)
        self.assertEqual(event.sender, "writer")
        self.write([dict(row, sender="other") for row in (req, done)])
        with self.assertRaises(ValueError), recheck(self.host, event):
            self.fail("sender changed before handoff")

    def test_exact_native_notice_and_lock_lifetime(self):
        request, final = self.place()
        before = self.path.read_bytes()
        body = self.calls[0][-1]
        self.assertEqual(body, "Check review from writer. Read café\nwith care.")
        event = Delivery(THREAD, ITEM, request["attempt"], sha256(body.encode()).hexdigest(),
                         datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp(), "writer")
        self.assertNotIn("observer_body", final)
        self.assertEqual(deliveries(self.host, PENDING), [event])
        with self.assertRaises(FrozenInstanceError):
            event.item = OTHER
        with recheck(self.host, event) as confirmed:
            self.assertEqual(confirmed, event)
            with courier.try_file_lock(self.path) as acquired:
                self.assertFalse(acquired)
        with courier.try_file_lock(self.path) as acquired:
            self.assertTrue(acquired)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(self.calls), 1)

    def test_native_id_and_configured_recipient_are_required(self):
        self.assertEqual(deliveries(self.host, PENDING), [])
        self.assertFalse(self.path.exists())
        self.place()
        for pending in (set(), {(ITEM, OTHER)}, {(OTHER, THREAD)}):
            self.assertEqual(deliveries(self.host, pending), [])
        for host in (courier.Courier(self.path.parent, {}, queue=self.queue),
                     courier.Courier(self.path.parent, self.names),
                     courier.Courier(self.path.parent, self.names, codex_mailbox=True),
                     courier.Courier(self.path.parent, {"other": courier.Address("claude", THREAD)},
                                     queue=self.queue)):
            self.assertEqual(deliveries(host, PENDING), [])

    def test_paused_file_inbox_is_never_an_ordinary_native_placement(self):
        local = courier.Courier(self.path.parent, self.names, codex_mailbox=True)
        self.assertEqual(local.send("desk", "review", "writer").status, "STORED")
        target = self.names["desk"]
        letter, = local.inbox.read_batch(target)
        local.inbox.change_pause(target, letter["id"])
        before = local.inbox.read_batch(target, paused=True)
        self.assertTrue(before)
        self.assertEqual(deliveries(local, PENDING), [])
        self.assertEqual(deliveries(self.host, PENDING), [])
        self.assertEqual(local.inbox.read_batch(target, paused=True), before)
        self.assertEqual(self.calls, [])

    def test_incomplete_ambiguous_and_mechanical_attempts(self):
        req, done = self.place()
        for rows in ([req], [done], [done, req], [req, done, done],
                     [req, done, dict(done, id=OTHER, attempt="9" * 32)],
                     [req, done, dict(req, key="another")],
                     [req, done, dict(req, attempt="a" * 32)],
                     [dict(req, stage_notice_key="stage"), dict(done, stage_notice_key="stage")],
                     [dict(req, stage_batch_sha256="b" * 64), dict(done, stage_batch_sha256="b" * 64)]):
            with self.subTest(rows=len(rows), first=rows[0]["status"]):
                self.write(rows)
                self.assertEqual(deliveries(self.host, PENDING), [])

    def test_refused_unknown_and_unverified_receipts(self):
        req, done = self.place()
        for field, value in (("status", "OUTCOME_UNKNOWN"), ("status", "REFUSED"),
                             ("status", "STORED"), ("status", "THREAD_ACCEPTED"),
                             ("held_status", "REFUSED"), ("dispatch", "NOT_STARTED"),
                             ("recipient_id", OTHER), ("sender", "another"),
                             ("attempted_body_sha256", "0" * 64), ("attempt", "1" * 32),
                             ("read", "READ"), ("ts", "2026-01-02T03:04:04Z"),
                             ("observer_body", "edited")):
            with self.subTest(field=field, value=value):
                self.write([req, dict(done, **{field: value})])
                self.assertEqual(deliveries(self.host, PENDING), [])

    def test_copy_and_body_digest_must_agree(self):
        req, done = self.place()
        expected = deliveries(self.host, PENDING)
        self.write([req, dict(done, observer_body=self.calls[0][-1])])
        self.assertEqual(deliveries(self.host, PENDING), expected)
        for field, value in (("attempt", "bad"), ("attempted_body_sha256", "X" * 64)):
            self.write([dict(r, **{field: value}) for r in (req, done)])
            self.assertEqual(deliveries(self.host, PENDING), [])

    def test_recheck_rejects_stale_event_or_new_hold(self):
        req, done = self.place()
        event, = deliveries(self.host, PENDING)
        for stale in (replace(event, item=OTHER), replace(event, thread=OTHER),
                      replace(event, letter="a" * 32), replace(event, text_sha256="b" * 64),
                      replace(event, placed=event.placed + 1)):
            with self.assertRaises(ValueError), recheck(self.host, stale):
                self.fail("stale event passed")
        self.write([req, done, dict(req, attempt="b" * 32, status="OUTCOME_UNKNOWN")])
        with self.assertRaises(ValueError), recheck(self.host, event):
            self.fail("superseded event passed")

    def test_corrupt_or_busy_journal_never_allows_opening(self):
        self.place()
        event, = deliveries(self.host, PENDING)
        with courier.file_lock(self.path):
            with self.assertRaises(ValueError), recheck(self.host, event):
                self.fail("journal busy")
        original = self.path.read_bytes()
        for tail in (b'{', b'[]\n', b'{"a":1,"a":2}\n', b' ' * courier.MAX_RECORD + b'{}\n'):
            self.path.write_bytes(original + tail)
            with self.assertRaises(ValueError), recheck(self.host, event):
                self.fail("journal corrupt")

    def test_handoff_failure_propagates_and_releases_lock(self):
        self.place()
        event, = deliveries(self.host, PENDING)
        with self.assertRaisesRegex(OSError, "handoff"), recheck(self.host, event):
            raise OSError("handoff")
        self.assertEqual(deliveries(self.host, PENDING), [event])

    def test_direct_task_labels(self):
        args = SimpleNamespace(task_id="task", conversation_id="room", message_id="msg",
                               reply_to="previous", cause="review", local_task="local")
        token = courier._DISPATCH.set(courier._send_options_from_args(args))
        try:
            req, done = self.place()
        finally:
            courier._DISPATCH.reset(token)
        expected = Delivery(THREAD, ITEM, req["attempt"], done["attempted_body_sha256"],
                            datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp(), "writer")
        self.assertEqual(deliveries(self.host, PENDING), [expected])
        for labels in (SimpleNamespace(task_id="task"), SimpleNamespace(local_task="local")):
            extra = courier._send_options_from_args(labels)
            self.write([dict(row, **extra) for row in (req, done)])
            self.assertEqual(deliveries(self.host, PENDING), [expected])

    def test_unverified_task_labels_and_host_facts(self):
        req, done = self.place()
        valid = courier._send_options_from_args(SimpleNamespace(task_id="task"))["logical"]
        for bad in (dict(valid, sender_supplied_signed=True), dict(valid, sender_supplied_signed=0),
                    dict(valid, sender_supplied={}), dict(valid, extra=True),
                    dict(valid, sender_supplied={"unknown": "value"}),
                    dict(valid, sender_supplied={"task_id": "x" * 257}),
                    dict(valid, sender_supplied={"task_id": "two\nlines"}),
                    dict(valid, local_task="")):
            self.write([dict(row, logical=bad) for row in (req, done)])
            self.assertEqual(deliveries(self.host, PENDING), [])
        self.write([dict(req, logical=valid), dict(done, logical=dict(valid, local_task="new"))])
        self.assertEqual(deliveries(self.host, PENDING), [])
        self.write([dict(row, logical=valid, facts={}) for row in (req, done)])
        self.assertEqual(deliveries(self.host, PENDING), [])

    def test_no_start_before_real_receipt(self):
        # The public transport writes only the refusal if no queue exists.
        missing = courier.Courier(self.path.parent, self.names)
        with patch.object(courier, "now", return_value=STAMP):
            self.assertEqual(missing.send("desk", "review", "writer").status, "REFUSED")
        refused, req, done = self.place()
        self.assertEqual(refused["dispatch"], "NOT_STARTED")
        expected = deliveries(self.host, PENDING)
        self.assertEqual(len(expected), 1)
        self.assertEqual(expected[0].letter, req["attempt"])
        # A failed process start also has a reservation for that attempt.
        reservation = {k: refused[k] for k in req}
        reservation["status"] = "REQUESTED"
        self.write([reservation, refused, req, done])
        self.assertEqual(deliveries(self.host, PENDING), expected)
        with recheck(self.host, expected[0]) as confirmed:
            self.assertEqual(confirmed, expected[0])

    def test_prior_unknown_refusal_and_item_are_held(self):
        req, done = self.place()
        refused = dict(done, status="REFUSED", dispatch="NOT_STARTED", queue_item_id=None,
                       recipient_id=None, attempt="9" * 32)
        for unexpected in (dict(refused, status="OUTCOME_UNKNOWN"), dict(refused, dispatch="POSSIBLE"),
                           dict(refused, queue_item_id=OTHER), dict(refused, attempt=req["attempt"]),
                           dict(refused, attempt="unspecified"), dict(refused, recipient_id=THREAD)):
            self.write([unexpected, req, done])
            self.assertEqual(deliveries(self.host, PENDING), [])
        for prefix in ([req, refused], [refused, refused],
                       [dict(req, attempt=refused["attempt"], sender="other"), refused]):
            self.write(prefix + [req, done])
            self.assertEqual(deliveries(self.host, PENDING), [])

    def test_only_contention_is_retryable(self):
        self.place()
        event, = deliveries(self.host, PENDING)
        with courier.file_lock(self.path):
            with self.assertRaises(ValueError) as busy:
                deliveries(self.host, PENDING)
            self.assertIsInstance(busy.exception, JournalBusy)
            with self.assertRaises(ValueError) as held, recheck(self.host, event):
                self.fail("journal busy")
            self.assertIsInstance(held.exception, JournalBusy)
        self.assertEqual(deliveries(self.host, PENDING), [event])
        self.path.write_bytes(b"{")
        with self.assertRaises(ValueError) as corrupt:
            deliveries(self.host, PENDING)
        self.assertNotIsInstance(corrupt.exception, JournalBusy)


if __name__ == "__main__":
    unittest.main()
