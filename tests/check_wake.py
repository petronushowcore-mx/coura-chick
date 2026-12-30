"""Temporary Coura profile, real local SQLite fixtures and a captured URI."""
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from check_attention import courier
import chick
import chick_wake as w


class WakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = self.home = Path(tmp.name)
        self.root = home / "state/chick-wake"
        self.root.mkdir(parents=True)
        self.q = home / "queue_1.sqlite"
        self.db = home / "state_5.sqlite"
        for guard in (patch.object(w, "home", return_value=home),
                      patch.object(w.os, "startfile", create=True, side_effect=AssertionError("real UI"))):
            guard.start()
            self.addCleanup(guard.stop)
        self.t, self.i, self.c = (str(uuid4()) for _ in range(3))
        self.config = home / "profile.json"
        self.config.write_text(json.dumps(dict(state_dir="state", codex_queue_command=["fixture"],
                                             recipients=dict(desk=dict(client="codex", id=self.t)))), encoding="utf-8")
        self.host = courier.Courier.from_config(self.config)
        self.host.queue.runner = self.echo
        self.path = home / "sessions/2026/01/01" / ("rollout-2026-01-01T00-00-00-" + self.t + ".jsonl")
        self.path.parent.mkdir(parents=True)
        self.end("task_complete")
        self.sql(self.db, "CREATE TABLE threads(id, rollout_path, archived, archived_at, source, originator,"
                 " agent_path, attached_thread_parent_id)")
        self.sql(self.db, "INSERT INTO threads VALUES(?,?,0,NULL,'vscode','Codex Desktop',NULL,NULL)",
                 self.t, str(self.path))
        self.sql(self.q, "CREATE TABLE queued_items(id,thread_id,created_at_ms,updated_at_ms,payload_json)")
        self.links = []
        self.claim = self.root / (self.i + ".once")
        self.journal = self.host.state / "journal.jsonl"
        self.send()

    def send(self):
        reply = self.host.send("desk", "review", "writer", "Please read the draft.")
        self.assertEqual(reply.status, "QUEUED")
        self.event, = w.placements(self.host)

    def echo(self, command, timeout):
        self.text = command[-1]
        self.payload = dict(UserInput=dict(client_id=self.c, content=[dict(type="text", text=self.text,
                                                                         text_elements=[])]))
        now = int(time.time() * 1000)
        self.sql(self.q, "INSERT INTO queued_items VALUES(?,?,?,?,?)", self.i, self.t, now, now,
                 json.dumps(self.payload))
        return 0, f"Queued message {self.i} for thread {self.t}.".encode(), b""

    def sql(self, path, sql, *args):
        with closing(sqlite3.connect(path)) as db:
            db.execute(sql, args)
            db.commit()

    def end(self, kind, at="2020-01-01T00:00:00Z", **extra):
        with self.path.open("ab") as f:
            f.write(json.dumps(dict(type="event_msg", timestamp=at, payload=dict(type=kind, **extra))).encode() + b"\n")

    def go(self, idle=lambda: 60000):
        return w.activate(self.host, self.root, self.event, idle=idle, launch=self.links.append)

    def held(self, reason, idle=lambda: 60000):
        with self.assertRaisesRegex(w.Hold, reason):
            self.go(idle)
        self.assertFalse(self.links)
        self.assertFalse(self.claim.exists())

    def test_exact_once(self):
        files = [self.path, self.q, self.db, self.journal]
        before = [p.read_bytes() for p in files]
        self.assertEqual(self.go(), self.c)
        with self.assertRaisesRegex(w.Hold, "already_attempted"):
            self.go()
        self.assertEqual(self.links, ["codex://threads/" + self.t])
        self.assertEqual([p.read_bytes() for p in files], before)
        self.assertNotIn(self.text, (self.root / "events.jsonl").read_text())

    def test_full_minute(self):
        self.held("user_busy", lambda: 59999)

    def test_late_input(self):
        self.held("user_busy", iter([60000, 0]).__next__)

    def test_active(self):
        self.end("task_started")
        self.held("active_or_interrupted")

    def test_abort(self):
        self.end("turn_aborted")
        self.held("active_or_interrupted")

    def test_newer(self):
        self.end("task_complete", at="2099-01-01T00:00:00Z")
        self.held("newer_turn")

    def test_incomplete(self):
        with self.path.open("ab") as f:
            f.write(b'{"type":')
        self.held("incomplete_tail")

    def test_archived(self):
        self.sql(self.db, "UPDATE threads SET archived=1")
        self.held("not_desktop")

    def test_wrong_profile(self):
        other = self.path.with_name("rollout-2026-01-01T00-00-00-" + str(uuid4()) + ".jsonl")
        other.write_bytes(self.path.read_bytes())
        self.sql(self.db, "UPDATE threads SET rollout_path=?", str(other))
        self.held("rollout_mismatch")

    def test_second_item(self):
        self.sql(self.q, "INSERT INTO queued_items VALUES('manual',?,0,0,'{}')", self.t)
        self.held("queue_changed")

    def test_foreign_thread_untouched(self):
        self.sql(self.q, "INSERT INTO queued_items VALUES('manual','other',0,0,'{}')")
        self.go()
        self.assertIn(("manual", "other"), w.pending())
        self.assertEqual(self.links, ["codex://threads/" + self.t])

    def test_changed_text(self):
        self.payload["UserInput"]["content"][0]["text"] += " "
        self.sql(self.q, "UPDATE queued_items SET payload_json=?", json.dumps(self.payload))
        self.held("text_changed")

    def test_attachment(self):
        self.payload["UserInput"]["content"].append(dict(type="image"))
        self.sql(self.q, "UPDATE queued_items SET payload_json=?", json.dumps(self.payload))
        self.held("input_changed")

    def test_revision(self):
        self.sql(self.q, "UPDATE queued_items SET updated_at_ms=updated_at_ms+1")
        self.held("revision_changed")

    def test_dispatch_race(self):
        def dispatch():
            self.sql(self.q, "DELETE FROM queued_items")
            return 60000
        self.held("queue_changed", dispatch)

    def test_turn_race(self):
        def start():
            self.end("task_started")
            return 60000
        self.held("rollout_changed", start)

    def test_edit_race(self):
        def edit():
            self.payload["UserInput"]["client_id"] = str(uuid4())
            self.sql(self.q, "UPDATE queued_items SET payload_json=?", json.dumps(self.payload))
            return 60000
        self.held("client_changed", edit)

    def test_pause_race(self):
        def stop():
            (self.root / "STOP").touch()
            return 60000
        self.held("stopped", stop)

    def test_journal_released_before_shell(self):
        def launch(link):
            with courier.try_file_lock(self.journal) as acquired:
                self.assertTrue(acquired)
                self.links.append(link)
        w.activate(self.host, self.root, self.event, idle=lambda: 60000, launch=launch)
        self.assertEqual(len(self.links), 1)

    def test_busy_arrival(self):
        job = w.Listener(self.host, self.root, idle=lambda: 60000, launch=self.links.append)
        with patch.object(w.time, "monotonic", return_value=1) as clock:
            with courier.file_lock(self.journal):
                self.assertEqual(job.tick(), 1)
            self.assertFalse(self.claim.exists())
            clock.return_value += 1
            self.assertEqual(job.tick(), 12)
            clock.return_value += 12
            job.tick()
            self.assertEqual(self.links, ["codex://threads/" + self.t])

    def test_busy_recheck(self):
        job = w.Listener(self.host, self.root, idle=lambda: 60000, launch=self.links.append)
        with patch.object(w.time, "monotonic", return_value=1) as clock:
            job.tick()
            clock.return_value += 12
            with courier.file_lock(self.journal):
                self.assertEqual(job.tick(), 5)
            self.assertFalse(self.claim.exists())
            clock.return_value += 5
            job.tick()
            self.assertEqual(len(self.links), 1)

    def test_profile_changed(self):
        def watch(host, root, path, profile):
            path.write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "profile changed"):
                w.activate(host, root, self.event, idle=lambda: 60000,
                           launch=self.links.append, profile=profile)
        with patch.object(sys, "platform", "win32"), patch.dict(os.environ, CODEX_HOME=str(self.home)), \
                patch.object(w, "watch", side_effect=watch):
            w.run(self.config, "watch")
        self.assertFalse(self.claim.exists())
        self.assertFalse(self.links)

    def test_uninstall_missing_config(self):
        self.config.unlink()
        with patch.object(sys, "platform", "win32"), patch("chick_startup.uninstall", return_value={}) as remove:
            self.assertEqual(w.run(self.config, "uninstall"), {})
            remove.assert_called_once_with(self.config)

    def test_shell_handoff(self):
        with patch.object(w.os, "startfile", side_effect=self.links.append):
            w.activate(self.host, self.root, self.event, idle=lambda: 60000)
        self.assertEqual(self.links, ["codex://threads/" + self.t])

    def test_shell_timeout(self):
        with patch.object(w, "Thread"), patch.object(w.Future, "result", side_effect=w.FutureTimeout):
            with self.assertRaisesRegex(w.Hold, "open_unknown"):
                w.activate(self.host, self.root, self.event, idle=lambda: 60000)
        self.assertTrue(self.claim.exists())

    def test_receipt_changed(self):
        self.journal.write_bytes(b"")
        with self.assertRaises(ValueError):
            self.go()
        self.assertFalse(self.links)

    def test_lost_reply(self):
        def lost(link):
            self.links.append(link)
            raise TimeoutError
        with self.assertRaisesRegex(w.Hold, "open_failed"):
            w.activate(self.host, self.root, self.event, idle=lambda: 60000, launch=lost)
        with self.assertRaisesRegex(w.Hold, "already_attempted"):
            self.go()
        self.assertEqual(len(self.links), 1)

    def test_evidence(self):
        self.sql(self.q, "DELETE FROM queued_items")
        self.assertEqual(w.evidence(self.event, self.c), dict(message_seen=False, pending=False))
        mentioned = str(uuid4())
        self.end("item_completed", thread_id=self.t,
                 item=dict(type="UserMessage", client_id=self.c, content=[dict(text=mentioned)]))
        self.assertFalse(w.evidence(self.event, mentioned)["message_seen"])
        self.assertEqual(w.evidence(self.event, self.c), dict(message_seen=True, pending=False))

    def test_event_and_readback(self):
        saved = self.journal.read_bytes()
        self.journal.unlink()
        idle = iter([10000, 60000, 60000, 60000])
        job = w.Listener(self.host, self.root, idle=idle.__next__, launch=self.links.append)
        with patch.object(w.time, "monotonic", return_value=1) as clock:
            self.assertIsNone(job.tick())
            self.journal.write_bytes(saved)
            self.assertEqual(job.tick(), 12)
            clock.return_value += 12
            self.assertEqual(job.tick(), 50)
            self.assertFalse(self.links)
            clock.return_value += 50
            self.assertEqual(job.tick(), 20)
            self.assertEqual(self.links, ["codex://threads/" + self.t])
            self.sql(self.q, "DELETE FROM queued_items")
            self.end("item_completed", thread_id=self.t, item=dict(type="UserMessage", client_id=self.c))
            clock.return_value += 20
            self.assertIsNone(job.tick())
            self.assertIsNone(job.tick())
            self.assertEqual(len(self.links), 1)
        log = (self.root / "events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(r)["status"] for r in log], ["observed", "open_requested", "readback"])

    def test_stop_resume_check(self):
        def call(action):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(chick.main(["--config", str(self.config), "wake", action]), 0)
            return json.loads(out.getvalue())

        with patch.object(sys, "platform", "win32"), patch.dict(os.environ, CODEX_HOME=str(self.home)), \
                patch.object(w, "idle_ms", return_value=0):
            self.assertEqual(call("check")["items"][0]["status"], "eligible")
            self.assertEqual(call("stop")["status"], "stop_requested")
            self.assertTrue(call("check")["stopped"])
            self.held("stopped")
            self.assertEqual(call("resume")["status"], "enabled")
            self.assertFalse(call("check")["stopped"])
        self.assertFalse(self.links)

    @unittest.skipUnless(sys.platform == "win32", "Windows directory notifications")
    def test_windows_notification_and_rearm(self):
        self.assertGreaterEqual(w.idle_ms(), 0)
        with w.changes([self.host.state, self.root]) as wait:
            with self.journal.open("ab") as f:
                f.write(b"\n")
            self.assertEqual(wait(5), 0)
            with self.journal.open("ab") as f:
                f.write(b"more\n")
            self.assertEqual(wait(5), 0)
            (self.root / "STOP").touch()
            seen = [wait(5)]
            if seen[0] == 0:
                seen.append(wait(5))
            self.assertIn(1, seen)
            self.assertTrue((self.root / "STOP").exists())


if __name__ == "__main__":
    unittest.main()
