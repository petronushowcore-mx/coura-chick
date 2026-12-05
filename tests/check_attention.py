"""Offline attention checks against installed Coura or CHICK_COURA_SOURCE."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

CHICK_ROOT = Path(__file__).resolve().parents[1]
CHICK_CLI = CHICK_ROOT / "chick.py"
sys.path.insert(0, str(CHICK_ROOT))

core_source = os.environ.get("CHICK_COURA_SOURCE")
expected_core = None
if core_source is not None:
    checkout = Path(core_source).resolve()
    expected_core = checkout / "courier.py"
    if not core_source.strip() or not expected_core.is_file():
        raise SystemExit("CHICK_COURA_SOURCE must name a checkout containing courier.py")
    sys.path.insert(0, str(checkout))

import courier
from coura_attention import (VIEW_SCHEMA, confirm_notice, hook_notice, read_status,
                             reserve_notice, run_cli)

COURA_CLI = Path(courier.__file__).resolve()
if expected_core is not None and COURA_CLI != expected_core.resolve():
    raise SystemExit("Imported courier.py from outside CHICK_COURA_SOURCE")


CODEX = "codex:11111111-1111-4111-8111-111111111111"
CLAUDE = "claude:22222222-2222-4222-8222-222222222222"
NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
AT = "2026-11-30T11:57:00Z"


def view(recipient, *ids):
    return {"schema": VIEW_SCHEMA, "recipient": recipient,
            "letters": [{"id": ident, "stored_at": AT} for ident in ids]}


def status(recipient, *ids):
    return read_status(recipient, view(recipient, *ids), now=NOW)


def event(recipient, name="PostToolUse"):
    return {"hook_event_name": name, "session_id": recipient.split(":", 1)[1]}


def cli_command(entry, *args):
    # Give the child the exact same source without a PYTHONPATH override.
    bootstrap = (
        "import runpy, sys\n"
        "core, chick, entry, *args = sys.argv[1:]\n"
        "sys.path[:0] = [core, chick]\n"
        "sys.argv = [entry, *args]\n"
        "runpy.run_path(entry, run_name='__main__')\n"
    )
    return [sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap,
            str(COURA_CLI.parent), str(CHICK_ROOT), str(entry), *args]


class AttentionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "attention.sqlite3"

    def test_window_reports_refusal_and_recovers_on_a_later_refresh(self):
        from courier import NotStarted, Refused
        from coura_attention_window import show_window

        data = view(CODEX, "legacy")
        data["letters"][0]["stored_at"] = None
        readings = iter((
            Refused("inbox busy"),
            read_status(CODEX, data, now=NOW),
            NotStarted("configured reader did not start"),
            status(CODEX),
        ))

        def read():
            result = next(readings)
            if isinstance(result, Exception):
                raise result
            return result

        labels, snapshots, pending = [], [], []

        class FakeText:
            def __init__(self, _root):
                labels.append(self)

            def set(self, value):
                self.value = value

        def schedule(_delay, callback):
            snapshots.append(tuple(label.value for label in labels[1:]))
            pending.append(callback)

        def mainloop():
            for _ in range(3):
                pending.pop(0)()

        root = SimpleNamespace(title=lambda _text: None, resizable=lambda *_sizes: None,
                               after=schedule, mainloop=mainloop, destroy=lambda: None)
        widget = lambda *args, **kwargs: SimpleNamespace(pack=lambda **options: None)
        tk = SimpleNamespace(Tk=lambda: root, StringVar=FakeText,
                             ttk=SimpleNamespace(Frame=widget, Label=widget))
        with patch.dict(sys.modules, {"tkinter": tk}):
            self.assertEqual(show_window(read), 0)
        self.assertEqual(snapshots, [
            ("Unread: unavailable", "Oldest age: unavailable"),
            ("Unread: 1", "Oldest age: unavailable"),
            ("Unread: unavailable", "Oldest age: unavailable"),
            ("Unread: 0", "Oldest age: none"),
        ])

    @unittest.skipIf(os.name == "nt", "POSIX creation permissions")
    def test_new_attention_ledger_is_private_with_a_permissive_umask(self):
        path = self.state.parent / "attention" / self.state.name
        previous_umask = os.umask(0)
        try:
            self.assertIsNotNone(reserve_notice(path, status(CODEX, "letter")))
        finally:
            os.umask(previous_umask)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_age_comes_from_oldest_letter_and_legacy_age_is_unknown(self):
        data = view(CODEX, "a", "b")
        data["letters"][1]["stored_at"] = "2026-11-30T11:59:50Z"
        self.assertEqual(read_status(CODEX, data, now=NOW).oldest_age_seconds, 180)
        data["letters"][0]["stored_at"] = None
        self.assertIsNone(read_status(CODEX, data, now=NOW).oldest_age_seconds)

    def test_removal_is_not_new_mail_and_a_deferred_letter_stays_visible(self):
        self.assertTrue(reserve_notice(self.state, status(CODEX, "a", "b")))
        self.assertFalse(reserve_notice(self.state, status(CODEX, "b")))
        self.assertEqual(status(CODEX, "b").count, 1)
        self.assertTrue(reserve_notice(self.state, status(CODEX, "b", "c")))
        self.assertFalse(reserve_notice(self.state, status(CODEX, "c", "b")))

    def test_restart_and_concurrent_hooks_do_not_duplicate_notice(self):
        view = status(CODEX, "a")
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: bool(reserve_notice(self.state, view)), range(2)))
        self.assertEqual(sorted(outcomes), [False, True])
        self.assertFalse(reserve_notice(Path(str(self.state)), view))

    def test_notice_is_one_context_on_the_right_native_event(self):
        for recipient, other in ((CLAUDE, CODEX), (CODEX, CLAUDE)):
            def never_read():
                self.fail("unselected native event caused a mailbox read")
            self.assertEqual(hook_notice(event(other), recipient, never_read, self.state), {})
            self.assertEqual(hook_notice(event(recipient, "Stop"), recipient,
                                         never_read, self.state), {})
            load = lambda: status(recipient, "first", "second")
            output = hook_notice(event(recipient), recipient, load, self.state)
            notice = output["hookSpecificOutput"]
            self.assertEqual(notice["hookEventName"], "PostToolUse")
            self.assertIn("2 unread", notice["additionalContext"])
            self.assertIn("180s", notice["additionalContext"])
            self.assertNotIn("first", notice["additionalContext"])
            self.assertEqual(hook_notice(event(recipient), recipient, load, self.state), {})

    def test_expected_reply_can_promote_a_previously_offered_letter_and_retry_once(self):
        for recipient in (CODEX, CLAUDE):
            with self.subTest(recipient=recipient):
                data = view(recipient, "reply")
                load = lambda: read_status(recipient, data, now=NOW)
                offer = lambda t: hook_notice(event(recipient), recipient, load, self.state, now=t)
                ordinary = offer(0)["hookSpecificOutput"]["additionalContext"]
                self.assertNotIn("--shown", ordinary)
                data["expected_reply_ids"] = ["reply"]
                first = offer(1)["hookSpecificOutput"]["additionalContext"]
                self.assertIn("An expected reply is available.", first)
                self.assertEqual(offer(60), {})
                retry = offer(61)["hookSpecificOutput"]["additionalContext"]
                self.assertIn("An expected reply is available.", retry)
                self.assertNotEqual(first, retry)
                self.assertEqual(offer(240), {})

    def test_confirmation_is_exact_recipient_bound_and_suppresses_retry(self):
        data = view(CODEX, "reply")
        data["expected_reply_ids"] = ["reply"]
        load = lambda: read_status(CODEX, data, now=NOW)
        first = reserve_notice(self.state, load(), now=0)
        self.assertFalse(confirm_notice(self.state, CLAUDE, first.expected_token))
        self.assertFalse(confirm_notice(self.state, CODEX, "0" * 32))
        self.assertTrue(confirm_notice(self.state, CODEX, first.expected_token))
        self.assertTrue(confirm_notice(self.state, CODEX, first.expected_token))
        self.assertIsNone(reserve_notice(self.state, load(), now=60))
        self.assertEqual(load().ids, ("reply",))

    def test_new_mail_remains_visible_without_spending_an_existing_retry(self):
        data = view(CODEX, "reply")
        data["expected_reply_ids"] = ["reply"]
        load = lambda: read_status(CODEX, data, now=NOW)
        first = reserve_notice(self.state, load(), now=0)
        data["letters"].append({"id": "later", "stored_at": AT})
        self.assertIsNone(reserve_notice(self.state, load(), now=10).expected_token)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: reserve_notice(self.state, load(), now=60), range(2)))
        self.assertEqual(sum(bool(outcome and outcome.expected_token) for outcome in outcomes), 1)
        self.assertTrue(confirm_notice(self.state, CODEX, first.expected_token))

    def test_expected_replies_must_be_a_unique_subset_of_the_unread_snapshot(self):
        data = view(CODEX, "reply")
        for invalid in (["other"], ["reply", "reply"], [{"id": "reply"}], "reply"):
            with self.subTest(invalid=invalid):
                data["expected_reply_ids"] = invalid
                with self.assertRaises(ValueError):
                    read_status(CODEX, data, now=NOW)

    def test_invalid_view_is_not_treated_as_an_empty_mailbox(self):
        for data in (view(CLAUDE, "a"), view(CODEX, "a", "a"), []):
            with self.assertRaises(ValueError):
                read_status(CODEX, data, now=NOW)
        self.assertFalse(self.state.exists())


class InboxAttentionTest(unittest.TestCase):
    def setUp(self):
        from courier import Address, Inbox
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.inbox = Inbox(self.root)
        self.target = Address(*CLAUDE.split(":", 1))

    def test_exact_ack_preserves_arrivals_and_repeated_reads_until_ack(self):
        from courier import Refused
        put = lambda text: self.inbox(self.target, text, lambda: None)
        put("same text")
        first = self.inbox.read_batch(self.target)[0]
        self.assertEqual(self.inbox.read_batch(self.target), [first])
        put("same text")
        pending = self.inbox.attention_rows(self.target)
        self.assertEqual(len(pending), 2)
        self.assertNotEqual(pending[0]["id"], pending[1]["id"])
        self.assertEqual(set(pending[0]), {"id", "stored_at"})
        with self.assertRaises(Refused):
            self.inbox.ack_batch(self.target, [pending[1]["id"]])
        self.assertEqual(len(self.inbox.attention_rows(self.target)), 2)
        self.assertEqual(self.inbox.ack_batch(self.target, [first["id"]]), 1)
        self.assertEqual(self.inbox.attention_rows(self.target), pending[1:])
        with self.assertRaises(Refused):
            self.inbox.ack_batch(self.target, [first["id"]])

    def test_pause_survives_restart_and_allows_later_ack(self):
        from courier import Inbox, Refused
        put = lambda text: self.inbox(self.target, text, lambda: None)
        put("A")
        first = self.inbox.read_batch(self.target)[0]
        address = CLAUDE
        state = self.root / "attention.sqlite3"

        def offer(inbox):
            current = {"schema": VIEW_SCHEMA, "recipient": address,
                       "letters": inbox.attention_rows(self.target)}
            return hook_notice(event(address), address,
                               lambda: read_status(address, current), state)

        self.assertTrue(offer(self.inbox))
        self.assertEqual(self.inbox.change_pause(self.target, first["id"]), [first["id"]])
        paused = Inbox(self.root)
        self.assertEqual(paused.read_batch(self.target, paused=True), [first])
        self.assertEqual(paused.read_batch(self.target), [])
        self.assertEqual(offer(paused), {})
        self.assertFalse(paused.watch(self.target, timeout=0))
        with self.assertRaises(Refused):
            paused.ack_batch(self.target, [first["id"]])
        put("B")
        second = paused.read_batch(self.target)[0]
        self.assertEqual(second["line"], "B")
        self.assertTrue(offer(paused))
        self.assertEqual(paused.ack_batch(self.target, [second["id"]]), 1)
        restarted = Inbox(self.root)
        self.assertEqual(restarted.change_pause(self.target, first["id"], resume=True),
                         [first["id"]])
        self.assertEqual(restarted.read_batch(self.target), [first])
        self.assertTrue(offer(restarted))
        self.assertEqual(offer(restarted), {})
        self.assertEqual(restarted.ack_batch(self.target, [first["id"]]), 1)
        self.assertEqual(restarted.read_batch(self.target), [])

    def test_resume_all_is_recipient_scoped_and_preserves_order(self):
        from courier import Address, Inbox, Refused
        inbox = Inbox(self.root, codex_mailbox=True)
        other = Address("codex", self.target.identity)
        for text in ("A", "B", "C"):
            inbox(self.target, text, lambda: None)
        inbox(other, "D", lambda: None)
        a, b, c = inbox.read_batch(self.target)
        d = inbox.read_batch(other)[0]
        with self.assertRaises(Refused):
            inbox.change_pause(self.target, d["id"])
        for target, row in ((self.target, a), (self.target, c), (other, d)):
            inbox.change_pause(target, row["id"])
        self.assertEqual(inbox.ack_batch(self.target, [b["id"]]), 1)
        self.assertEqual(inbox.change_pause(self.target, resume=True), [a["id"], c["id"]])
        self.assertEqual(inbox.read_batch(self.target), [a, c])
        self.assertEqual(inbox.read_batch(other), [])
        self.assertEqual(inbox.read_batch(other, paused=True), [d])
        self.assertEqual(inbox.change_pause(self.target, resume=True), [])

    def test_show_uses_the_same_held_cursor(self):
        for text in ("A", "B"):
            self.inbox(self.target, text, lambda: None)
        a, b = self.inbox.read_batch(self.target)
        self.inbox.change_pause(self.target, a["id"])
        output = io.StringIO()
        count = self.inbox.show(self.target, out=output, text=True)
        self.assertEqual(count, 1)
        self.assertEqual(output.getvalue(), b["line"] + "\n")
        self.assertEqual(self.inbox.read_batch(self.target, paused=True), [a])
        self.inbox.change_pause(self.target, resume=True)
        self.assertEqual(self.inbox.read_batch(self.target), [a])

    def test_codex_file_mailbox_cli_keeps_a_sleeping_letter_unread(self):
        from courier import Address, Courier
        identity = CODEX.split(":", 1)[1]
        config = self.root / "coura.json"
        config.write_text(json.dumps({"state_dir": "mail", "codex_mailbox": True,
                                     "recipients": {"recipient": {"client": "codex",
                                                                  "id": identity}}}),
                          encoding="utf-8")
        def call(*args, payload=None):
            cli = CHICK_CLI if args[0] == "attention" else COURA_CLI
            result = subprocess.run(
                cli_command(cli, "--config", str(config), *args),
                input=payload, capture_output=True, text=True, encoding="utf-8", timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        stored = call("send", "recipient", "--key", "pause-example", "--sender", "test",
                      "--note", "keep for later")
        self.assertEqual(stored["status"], "STORED")
        letter = call("inbox-read", "recipient")["letters"][0]
        ident = letter["id"]
        call("inbox-pause", "recipient", "--id", ident)
        self.assertEqual(call("inbox-read", "recipient")["letters"], [])
        self.assertEqual(call("attention", "recipient")["count"], 0)
        self.assertEqual(call("attention", "recipient", "--hook", payload=json.dumps(event(CODEX))), {})
        self.assertEqual(call("inbox-read", "recipient", "--paused")["letters"], [letter])
        self.assertEqual(call("inbox-resume", "recipient", "--all")["ids"], [ident])
        self.assertEqual(call("inbox-read", "recipient")["letters"], [letter])
        self.assertIn("1 unread", call("attention", "recipient", "--hook",
                      payload=json.dumps(event(CODEX)))["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(call("inbox-ack", "recipient", "--read", ident)["ids"], [ident])
        self.assertEqual(Courier.from_config(config).inbox.read_batch(Address("codex", identity)), [])

    def test_local_hook_flush_serializes_with_pause(self):
        from threading import Event
        from courier import Courier, Refused, file_lock
        instance = Courier(self.root, {"recipient": self.target})
        params = SimpleNamespace(reader=None, hook=True, shown=None, window=False)
        self.inbox(self.target, "A", lambda: None)
        first = self.inbox.read_batch(self.target)[0]
        reached, release = Event(), Event()

        class Output(io.StringIO):
            def flush(self):
                reached.set()
                if not release.wait(5):
                    raise AssertionError("hook publication was not released")

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(run_cli, instance, self.target, params,
                                 io.BytesIO(json.dumps(event(CLAUDE)).encode()), Output(),
                                 io.StringIO())
            try:
                self.assertTrue(reached.wait(5))
                with self.assertRaises(Refused):
                    with file_lock(self.inbox.paths(self.target)["offset"], wait=False):
                        self.fail("pause can overtake a selected hook notice")
            finally:
                release.set()
            self.assertEqual(result.result(timeout=5), 0)
        self.inbox.change_pause(self.target, first["id"])
        output = io.StringIO()
        run_cli(instance, self.target, params, io.BytesIO(json.dumps(event(CLAUDE)).encode()),
                output, io.StringIO())
        self.assertEqual(json.loads(output.getvalue()), {})

    def test_interrupted_ack_leaves_a_readable_and_retryable_cursor(self):
        import courier

        self.inbox(self.target, "first", lambda: None)
        first = self.inbox.read_batch(self.target)[0]
        self.inbox(self.target, "later", lambda: None)
        offset = self.inbox.paths(self.target)["offset"]
        replace = courier.os.replace

        def fail_offset_write(source, destination):
            if destination == offset:
                raise OSError("simulated interruption before committing the cursor")
            return replace(source, destination)

        with patch("courier.os.replace", side_effect=fail_offset_write):
            with self.assertRaises(OSError):
                self.inbox.ack_batch(self.target, [first["id"]])
        self.assertEqual(self.inbox.read_batch(self.target)[0], first)
        self.assertEqual(self.inbox.ack_batch(self.target, [first["id"]]), 1)
        self.assertEqual([row["line"] for row in self.inbox.read_batch(self.target)], ["later"])

    def test_legacy_cursor_keeps_its_position_when_next_ack_migrates(self):
        self.inbox(self.target, "already read", lambda: None)
        paths = self.inbox.paths(self.target)
        with paths["jsonl"].open("rb") as stream:
            stream.readline()
            prior = self.inbox.fingerprint(stream, stream.tell())
        paths["offset"].write_text(str(prior["offset"]), encoding="utf-8")
        paths["identity"].write_text(json.dumps(prior), encoding="utf-8")
        self.inbox(self.target, "unread", lambda: None)
        second = self.inbox.read_batch(self.target)
        self.assertEqual([row["line"] for row in second], ["unread"])
        self.assertEqual(self.inbox.ack_batch(self.target, [second[0]["id"]]), 1)
        self.assertGreater(json.loads(paths["offset"].read_text())["offset"], prior["offset"])
        self.assertEqual(self.inbox.read_batch(self.target), [])

    def test_busy_mailbox_defers_notice_without_waiting_or_reserving(self):
        from courier import file_lock

        self.inbox(self.target, "unread", lambda: None)
        paths = self.inbox.paths(self.target)
        product = SimpleNamespace(inbox=self.inbox, state=self.root)
        options = SimpleNamespace(reader=None, hook=True, window=False, shown=None)

        def hook():
            input_data = io.StringIO(json.dumps(event(CLAUDE)))
            output, error = io.StringIO(), io.StringIO()
            self.assertEqual(run_cli(product, self.target, options, input_data, output, error), 0)
            return json.loads(output.getvalue()), error.getvalue()

        for kind in ("offset", "jsonl"):
            with self.subTest(lock=kind), file_lock(paths[kind]), patch(
                    "courier.time.sleep", side_effect=AssertionError("hook waited for a lock")):
                notice, diagnostic = hook()
                self.assertEqual(notice, {})
                self.assertIn("attention unavailable", diagnostic)
        self.assertIn("hookSpecificOutput", hook()[0])
        self.assertEqual(hook()[0], {})

    def test_configured_reader_reap_timeout_defers_hook_and_recovers(self):
        reader = self.root / "reader.json"
        reader.write_text(json.dumps({"argv": [sys.executable], "timeout": 1}), encoding="utf-8")
        product = SimpleNamespace(state=self.root)
        options = SimpleNamespace(reader=reader, hook=True, window=False, shown=None)
        waits = []

        class StuckReader:
            def wait(self, *, timeout):
                waits.append(timeout)
                raise subprocess.TimeoutExpired("reader", timeout)

            def kill(self):
                waits.append("kill")

        def hook():
            output, error = io.StringIO(), io.StringIO()
            self.assertEqual(run_cli(product, self.target, options,
                                     io.StringIO(json.dumps(event(CLAUDE))), output, error), 0)
            return json.loads(output.getvalue()), error.getvalue()

        with patch("courier.subprocess.Popen", return_value=StuckReader()):
            try:
                notice, diagnostic = hook()
            except subprocess.TimeoutExpired:
                self.fail("reader's second wait escaped the hook")
        self.assertEqual(waits, [1, "kill", 2])
        self.assertEqual(notice, {})
        self.assertIn("attention unavailable", diagnostic)
        self.assertFalse((self.root / "attention" / "offered.sqlite3").exists())

        data = json.dumps(view(CLAUDE, "later")).encode("utf-8")
        with patch("courier.run_command", return_value=(0, data, b"")):
            self.assertIn("hookSpecificOutput", hook()[0])
            self.assertEqual(hook()[0], {})

    def test_notification_failure_preserves_a_single_readable_letter(self):
        from courier import Courier, records

        courier = Courier(self.root, {"reader": self.target})
        paths = courier.inbox.paths(self.target)
        original_touch = Path.touch
        signal_attempts = []

        def fail_signal(path, *args, **kwargs):
            if path == paths["ring"]:
                signal_attempts.append(path)
                self.assertEqual(len(paths["jsonl"].read_bytes().splitlines()), 1)
                raise OSError("the notification signal could not be written")
            return original_touch(path, *args, **kwargs)

        with patch.object(Path, "touch", fail_signal):
            receipt = courier.send("reader", "lost-signal", "fixture", "the original letter")
            duplicate = courier.send("reader", "lost-signal", "fixture", "the original letter")
        self.assertEqual(receipt.status, "STORED")
        self.assertIn("notification signal could not be updated", receipt.detail)
        self.assertEqual(duplicate.status, "SKIPPED")
        self.assertEqual(duplicate.held_status, "STORED")
        self.assertEqual(signal_attempts, [paths["ring"]])
        self.assertFalse(paths["ring"].exists())
        journal = list(records(self.root / "journal.jsonl"))
        self.assertEqual(journal[-1]["detail"], receipt.detail)
        letters = courier.inbox.read_batch(self.target)
        self.assertEqual([letter["line"] for letter in letters],
                         ["Check lost-signal from fixture. the original letter"])
        self.assertEqual(courier.inbox.ack_batch(self.target, [letters[0]["id"]]), 1)
        self.assertEqual(courier.inbox.read_batch(self.target), [])

    def test_refused_stage_consumes_bound_lens(self):
        from courier import Address, Courier, Refused, bind_lens

        native = Address(*CODEX.split(":", 1))
        sender = Courier(self.root, {"reader": self.target, "native": native},
                         lenses={"critic": "Read the evidence carefully."})
        bind_lens(sender, "critic")
        _, refused = sender.send_stage("native", "builder", "stage", "1", "result.json", "Completed")
        self.assertEqual(refused.status, "REFUSED")
        self.assertEqual(sender.send("reader", "after-native", "builder", "Checkpoint").status, "STORED")
        self.assertNotIn("Requested mode from sender", self.inbox.read_batch(self.target)[0]["line"])
        bind_lens(sender, "critic")
        with self.assertRaises(Refused):
            sender.send_stage("reader", "builder", "stage", "1", "bad\npath", "Completed")
        self.assertEqual(sender.send("reader", "ordinary", "builder", "Checkpoint").status, "STORED")
        self.assertNotIn("Requested mode from sender", self.inbox.read_batch(self.target)[1]["line"])
        bind_lens(sender, "critic")
        _, stored = sender.send_stage("reader", "builder", "stage", "1", "result.json", "Completed")
        self.assertEqual(stored.status, "STORED")
        self.assertIn("Requested mode from sender", self.inbox.read_batch(self.target)[2]["line"])

    def test_inbox_output_failure_keeps_committed_receipt(self):
        from courier import main

        config = self.root / "coura.json"
        config.write_text(json.dumps({"state_dir": str(self.root), "recipients": {
            "reader": {"client": "claude", "id": self.target.identity},
        }}), encoding="utf-8")

        class FailingOutput(io.StringIO):
            def __init__(self, fail_on):
                super().__init__()
                self.fail_on = fail_on

            def write(self, text):
                if self.fail_on == "write":
                    raise OSError("closed receipt")
                return super().write(text)

            def flush(self):
                if self.fail_on == "flush":
                    raise OSError("output did not flush")
                super().flush()

        def run(args, fail_on):
            stderr = io.StringIO()
            with patch("sys.stdout", FailingOutput(fail_on)), patch("sys.stderr", stderr):
                code = main(["--config", str(config), *args])
            self.assertEqual(code, 1)
            return json.loads(stderr.getvalue())

        self.inbox(self.target, "Stored", lambda: None)
        ident = self.inbox.read_batch(self.target)[0]["id"]
        for command, option, counter, fail_on, active, paused in (
            ("inbox-pause", "--id", "paused", "write", [], [ident]),
            ("inbox-resume", "--id", "resumed", "flush", [ident], []),
            ("inbox-ack", "--read", "read", "write", [], []),
        ):
            with self.subTest(command=command):
                observed = run([command, "reader", option, ident], fail_on)
                self.assertEqual(observed["status"], "INBOX_OUTPUT_FAILED")
                self.assertEqual(observed["inbox_receipt"], {counter: 1, "ids": [ident]})
                self.assertEqual([row["id"] for row in self.inbox.read_batch(self.target)], active)
                self.assertEqual([row["id"] for row in self.inbox.read_batch(self.target, paused=True)], paused)
        genuine_refusal = run(["inbox-pause", "reader", "--id", ident], "write")
        self.assertEqual(genuine_refusal["status"], "REFUSED")
        self.assertNotIn("inbox_receipt", genuine_refusal)

    def test_completed_stage_has_one_letter_per_revision_and_refuses_conflicts(self):
        from courier import Courier

        sender = Courier(self.root, {"reviewer": self.target})
        args = ("reviewer", "builder", "project/step-2", "7", "report.json", "Completed")
        key, stored = sender.send_stage(*args)
        duplicate_key, duplicate = Courier(self.root, sender.recipients).send_stage(*args)
        _, other = sender.send_stage(*args[:-1], "Different result")
        self.assertEqual((duplicate_key, duplicate.status, duplicate.held_status),
                         (key, "SKIPPED", "STORED"))
        self.assertEqual((stored.status, stored.signal), ("STORED", "RING_UPDATED"))
        self.assertEqual(other.status, "REFUSED")
        letters = sender.inbox.read_batch(self.target)
        self.assertEqual(len(letters), 1)
        self.assertEqual(json.loads(letters[0]["line"].partition(". ")[2]),
                         {"stage_id": "project/step-2", "revision": "7",
                          "evidence": "report.json", "result": "Completed"})
        next_key, next_revision = sender.send_stage(*args[:3], "8", *args[4:])
        self.assertNotEqual(next_key, key)
        self.assertEqual(next_revision.status, "STORED")
        self.assertEqual(len(sender.inbox.read_batch(self.target)), 2)

    def test_completed_stages_with_one_revision_have_distinct_keys(self):
        from courier import Courier

        sender = Courier(self.root, {"reviewer": self.target})
        args = ("reviewer", "builder", "project/step-2", "7", "report.json", "Completed")
        key, stored = sender.send_stage(*args)
        second_key, second = sender.send_stage(*args[:2], "project/step-3", *args[3:])
        self.assertEqual(stored.status, "STORED")
        self.assertEqual(second.status, "STORED")
        self.assertNotEqual(second_key, key)
        retry_key, retry = sender.send_stage(*args)
        self.assertEqual((retry_key, retry.status), (key, "SKIPPED"))
        self.assertEqual(len(sender.inbox.read_batch(self.target)), 2)

    def test_completed_stage_conflicts_in_each_payload_field(self):
        from courier import Courier

        sender = Courier(self.root, {"reviewer": self.target})
        args = ("reviewer", "builder", "project/step-2", "7", "report.json", "Completed")
        key, stored = sender.send_stage(*args)
        self.assertEqual(stored.status, "STORED")
        original, = sender.inbox.read_batch(self.target)
        for index, value in ((1, "other-builder"), (4, "other-report.json"), (5, "Different result")):
            with self.subTest(field=index):
                conflict = args[:index] + (value,) + args[index+1:]
                conflict_key, rejected = sender.send_stage(*conflict)
                self.assertEqual((conflict_key, rejected.status), (key, "REFUSED"))
                self.assertEqual(sender.inbox.read_batch(self.target), [original])

    def test_completed_stage_survives_unknown_signal_pause_and_exact_ack(self):
        from courier import Courier

        sender = Courier(self.root, {"reviewer": self.target})
        paths = sender.inbox.paths(self.target)
        args = ("reviewer", "builder", "project/step-2", "7", "report.json", "Completed")
        real_touch = Path.touch
        ring_attempts = []

        def lost_signal(path, *args, **kwargs):
            if path == paths["ring"]:
                ring_attempts.append(path)
                self.assertEqual(len(paths["jsonl"].read_bytes().splitlines()), 1)
                raise OSError("Unconfirmed ring")
            return real_touch(path, *args, **kwargs)

        with patch.object(Path, "touch", lost_signal):
            _, stored = sender.send_stage(*args)
            _, duplicate = sender.send_stage(*args)
        self.assertEqual((stored.status, stored.signal, stored.as_dict()["read"]),
                         ("STORED", "RING_UNCONFIRMED", "UNMEASURED"))
        self.assertEqual((duplicate.status, duplicate.signal), ("SKIPPED", "RING_UNCONFIRMED"))
        self.assertEqual(ring_attempts, [paths["ring"]])

        inbox = Courier(self.root, sender.recipients).inbox
        letter, = inbox.read_batch(self.target)
        identity = letter["id"]
        inbox.change_pause(self.target, identity)

        def offer():
            rows = inbox.attention_rows(self.target)
            snapshot = {"schema": VIEW_SCHEMA, "recipient": CLAUDE, "letters": rows}
            return hook_notice(event(CLAUDE), CLAUDE, lambda: read_status(CLAUDE, snapshot, now=NOW),
                               self.root / "stage-attention.json")

        self.assertEqual(offer(), {})
        self.assertEqual(inbox.change_pause(self.target, identity, resume=True), [identity])
        self.assertIn("1 unread", offer()["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(offer(), {})
        self.assertEqual(inbox.read_batch(self.target), [letter])
        self.assertEqual(inbox.ack_batch(self.target, [identity]), 1)
        self.assertEqual(inbox.read_batch(self.target), [])

    def test_completed_stage_with_lost_final_receipt_never_resignals(self):
        from courier import Courier, append_record

        sender = Courier(self.root, {"reviewer": self.target})
        journal = self.root / "journal.jsonl"
        args = ("reviewer", "builder", "project/step-2", "7", "report.json", "Completed")
        final_attempts = []
        ring = sender.inbox.paths(self.target)["ring"]
        real_touch = Path.touch
        ring_attempts = []

        def track_touch(path, *args, **kwargs):
            if path == ring:
                ring_attempts.append(path)
            return real_touch(path, *args, **kwargs)

        def lost_final(path, row, *args, **kwargs):
            if path == journal and row.get("status") == "STORED":
                final_attempts.append(row)
                raise OSError("Final journal append unavailable")
            return append_record(path, row, *args, **kwargs)

        with patch("courier.append_record", lost_final), patch.object(Path, "touch", track_touch):
            key, first = sender.send_stage(*args)
            duplicate_key, duplicate = Courier(self.root, sender.recipients).send_stage(*args)
        self.assertEqual(first.status, "OUTCOME_UNKNOWN")
        self.assertEqual((duplicate_key, duplicate.status, duplicate.held_status),
                         (key, "SKIPPED", "REQUESTED"))
        self.assertEqual(len(final_attempts), 1)
        self.assertEqual(ring_attempts, [ring])
        letter, = sender.inbox.read_batch(self.target)
        self.assertEqual(sender.inbox.ack_batch(self.target, [letter["id"]]), 1)

    def test_completed_stage_refuses_native_queue_before_dispatch(self):
        from courier import Address, Courier

        target = Address(*CODEX.split(":", 1))
        queue_calls = []

        def queue(*args):
            queue_calls.append(args)
            raise AssertionError("Native queue cannot store this submission")

        sender = Courier(self.root, {"reviewer": target}, queue=queue)
        _, receipt = sender.send_stage("reviewer", "builder", "stage", "7", "report.json", "Done")
        self.assertEqual(receipt.status, "REFUSED")
        self.assertEqual(queue_calls, [])
        self.assertFalse((self.root / "journal.jsonl").exists())

    def test_cli_shown_does_not_read_or_ack_the_inbox(self):
        self.inbox(self.target, "reply", lambda: None)
        current = self.inbox.read_batch(self.target)
        data = view(CLAUDE, current[0]["id"])
        data["expected_reply_ids"] = [current[0]["id"]]
        product = SimpleNamespace(inbox=self.inbox, state=self.root)
        options = SimpleNamespace(reader="reader.json", hook=True, window=False, shown=None)
        with patch("coura_attention._configured_view", return_value=data):
            out = io.StringIO()
            self.assertEqual(run_cli(product, self.target, options,
                                     io.StringIO(json.dumps(event(CLAUDE))), out, io.StringIO()), 0)
        context = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
        token = context.partition("--shown ")[2].split(".", 1)[0]
        self.assertTrue(token)
        options = SimpleNamespace(reader=None, hook=False, window=False, shown=token)
        out = io.StringIO()
        with patch.object(self.inbox, "attention_rows", side_effect=AssertionError("mailbox read")):
            self.assertEqual(run_cli(product, self.target, options, None, out, io.StringIO()), 0)
        self.assertEqual(json.loads(out.getvalue()), {"notice": "confirmed"})
        self.assertEqual(self.inbox.read_batch(self.target), current)

    def test_split_cli_binds_the_external_reader_without_acknowledging_mail(self):
        from chick import main

        self.inbox(self.target, "fixture reply", lambda: None)
        original = self.inbox.read_batch(self.target)
        paths = self.inbox.paths(self.target)
        original_mail = paths["jsonl"].read_bytes()
        config = self.root / "coura.json"
        config.write_text(json.dumps({"state_dir": str(self.root), "recipients": {
            "reader": {"client": "claude", "id": self.target.identity},
        }}), encoding="utf-8")
        reader = self.root / "reader.json"
        reader.write_text(json.dumps({"argv": [sys.executable], "timeout": 1}), encoding="utf-8")
        ident = original[0]["id"]
        mailbox_view = view(CLAUDE, ident)
        mailbox_view["expected_reply_ids"] = [ident]

        def read(argv, timeout, request):
            self.assertEqual(argv, [str(Path(sys.executable).resolve())])
            self.assertEqual(timeout, 1)
            self.assertEqual(json.loads(request), {"schema": VIEW_SCHEMA, "recipient": CLAUDE})
            return 0, json.dumps(mailbox_view).encode("utf-8"), b""

        def call(*options, payload=None):
            out, err = io.StringIO(), io.StringIO()
            stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))
            with (patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", out),
                  patch.object(sys, "stderr", err)):
                result = main(["--config", str(config), "attention", "reader",
                               "--reader", str(reader), *options])
            self.assertEqual(result, 0, err.getvalue())
            self.assertEqual(err.getvalue(), "")
            return json.loads(out.getvalue())

        with patch("courier.run_command", side_effect=read) as configured_reader:
            self.assertEqual(call()["recipient"], CLAUDE)
            self.assertFalse((self.root / "attention").exists())
            self.assertEqual(call("--hook", payload=event(CODEX)), {})
            self.assertEqual(configured_reader.call_count, 1)
            offered = call("--hook", payload=event(CLAUDE))["hookSpecificOutput"]["additionalContext"]
            token = offered.partition("--shown ")[2].split(".", 1)[0]
            self.assertTrue(token)
            self.assertEqual(call("--shown", token), {"notice": "confirmed"})
            self.assertEqual(configured_reader.call_count, 2)
        self.assertEqual(paths["jsonl"].read_bytes(), original_mail)
        self.assertFalse(paths["offset"].exists())
        self.assertEqual(self.inbox.read_batch(self.target), original)

    def test_mcp_keeps_the_combined_claude_cursor_on_failure_and_retry(self):
        from coura_mcp import Adapter
        from courier import Courier

        product = Courier(self.root, {"reader": self.target})
        adapter = Adapter(product, 4096, 30, 60, None)
        self.inbox(self.target, "already read", lambda: None)
        first = self.inbox.read_batch(self.target)[0]
        self.inbox.ack_batch(self.target, [first["id"]])
        self.inbox(self.target, "keep for retry", lambda: None)
        paths = self.inbox.paths(self.target)
        before = paths["offset"].read_bytes()
        replace = os.replace

        def interrupt(source, destination):
            if Path(destination) == paths["offset"]:
                raise OSError("cannot commit the combined cursor")
            return replace(source, destination)

        with patch("courier.os.replace", side_effect=interrupt):
            with self.assertRaises(OSError):
                adapter.read_inbox({"recipient": "reader"})
        self.assertEqual(paths["offset"].read_bytes(), before)
        self.assertFalse(paths["identity"].exists())
        self.assertEqual([row["line"] for row in self.inbox.read_batch(self.target)], ["keep for retry"])
        self.assertTrue(adapter.read_inbox({"recipient": "reader"})["structuredContent"]["cursor_advanced"])
        self.assertGreater(json.loads(paths["offset"].read_bytes())["offset"], json.loads(before)["offset"])
        self.assertFalse(paths["identity"].exists())
        self.assertEqual(self.inbox.read_batch(self.target), [])

    def test_window_cli_reports_unavailable_tk_and_display(self):
        from chick import main

        config = self.root / "coura-window.json"
        config.write_text(json.dumps({
            "state_dir": str(self.root),
            "recipients": {"reader": {"client": "claude", "id": self.target.identity}},
        }), encoding="utf-8")
        command = ["--config", str(config), "attention", "reader"]

        class NoDisplay(Exception):
            pass

        def unavailable_display():
            raise NoDisplay("synthetic display failure")

        displayless_tk = SimpleNamespace(Tk=unavailable_display, TclError=NoDisplay, ttk=object())
        cases = (
            ("missing_tk", None, "requires Python with Tk support"),
            ("unavailable_display", displayless_tk, "could not initialize Tk on a graphical display"),
        )
        for cause, tkinter, message in cases:
            with self.subTest(cause=cause):
                out, err = io.StringIO(), io.StringIO()
                with (patch.dict(sys.modules, {"tkinter": tkinter}),
                      patch.object(sys, "stdout", out), patch.object(sys, "stderr", err)):
                    result = main(command + ["--window"])
                self.assertEqual(result, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(message, err.getvalue())
                self.assertIn("without --window", err.getvalue())
                self.assertNotIn("synthetic display failure", err.getvalue())

        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(sys.modules, {"tkinter": None}),
              patch.object(sys, "stdout", out), patch.object(sys, "stderr", err)):
            result = main(command)
        self.assertEqual(result, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(json.loads(out.getvalue())["count"], 0)

    def test_direct_cli_hook_defers_on_a_busy_inbox_then_shows_the_letter(self):
        from courier import file_lock

        config = self.root / "coura.json"
        config.write_text(json.dumps({
            "state_dir": str(self.root),
            "recipients": {"reader": {"client": "claude", "id": self.target.identity}},
        }), encoding="utf-8")
        self.inbox(self.target, "direct CLI letter", lambda: None)
        command = cli_command(CHICK_CLI, "--config", str(config),
                              "attention", "reader", "--hook")

        def invoke():
            return subprocess.run(command, input=json.dumps(event(CLAUDE)), text=True,
                                  capture_output=True, timeout=15)

        with file_lock(self.inbox.paths(self.target)["offset"]):
            busy = invoke()
        self.assertEqual(busy.returncode, 0, busy.stderr)
        self.assertEqual(json.loads(busy.stdout), {})
        self.assertIn("Coura attention unavailable on this event", busy.stderr)
        free = invoke()
        self.assertEqual(free.returncode, 0, free.stderr)
        self.assertIn("1 unread", json.loads(free.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(len(self.inbox.read_batch(self.target)), 1)

    def test_incomplete_tail_is_unknown_not_empty(self):
        from courier import Refused
        self.inbox(self.target, "stored before incomplete tail", lambda: None)
        with self.inbox.paths(self.target)["jsonl"].open("ab") as stream:
            stream.write(b'{"ts":')
        with self.assertRaises(Refused):
            self.inbox.attention_rows(self.target)
        self.assertEqual(len(self.inbox.unread(self.target)[0]), 1)


if __name__ == "__main__":
    unittest.main()
