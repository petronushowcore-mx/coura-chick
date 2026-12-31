"""Break one decision at a time in disposable copies and require its named check to fail."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"

WAKE = [
    ('wake_after_deadline', 'if key in self.deadlines and now >= self.deadlines[key]:', 'if False:'),
    ('replaced_claim', 'need(claim.read_bytes() == expected, "claim_changed")', 'pass'),
    ('journal_stat_error', 'self.rescan = now + 60', 'self.rescan = now + 90'),
    ('racing_claim', 'raise Hold("already_attempted") from None', 'return'),
    ('claim_commit_order', 'os.fsync(f.fileno())', 'pass'),
    ('handler_recovery', 'need(handler == "registered", handler)', 'pass'),
    ('temp_second_item', '"queue_changed", "active_or_interrupted"', '"active_or_interrupted"'),
    ('transient_database', 'isinstance(err, (sqlite3.OperationalError, OSError))', 'isinstance(err, OSError)'),
    ('retry_is_bounded', 'now + RETRY_WINDOW', 'now + 1200'),
    ('retry_respects_new_turn', '"active_or_interrupted", "rollout_changed"', '"rollout_changed"'),
    ('recheck_on_retry', 'isinstance(err, (sqlite3.OperationalError, OSError))', 'isinstance(err, sqlite3.OperationalError)'),
    ('event_rotation', 'log.replace(root / "events.jsonl.1")', 'log.replace(root / "events.jsonl.1")\n                (root / "events.jsonl.2").touch()'),
    ('scan_diagnostics', 'scan, events = "journal_busy", []', 'scan, events = "ok", []'),
    ('clock_delta', 'abs(delta) <= 120000', 'abs(delta) < 120000'),
    ('sender_filter', 'need(senders is None or event.sender in senders, "sender_filtered")\n    details', 'need(True, "sender_filtered")\n    details'),
    ('filter_change', 'action != "stop" and sender_filter(config) != senders', 'False'),
    ('unknown_payload_fields', 'set(message) == {"client_id", "content"}', 'set(message) >= {"client_id", "content"}'),
    ("shell_handoff", "done.set_result(os.startfile(uri))", "done.set_result(None)"),
    ('exact_once', 'if fingerprint(claim) is not None:\n        raise Hold("already_attempted")', 'if fingerprint(claim) is not None:\n        return'),
    ("full_minute", "IDLE_MS = 60_000", "IDLE_MS = 59_999"),
    ("late_input", 'available(root)\n        need(idle() >= IDLE_MS, "user_busy")', 'available(root)'),
    ("active", '"task_started", "turn_aborted"', '"turn_aborted"'),
    ("abort", '"turn_aborted", "turn_started"', '"turn_started"'),
    ("newer", 'epoch(row["timestamp"]) <= placed', 'True'),
    ("incomplete", 'need(stream.read(1) == b"\\n", "incomplete_tail")',
     'if stream.read(1) != b"\\n":\n            stream.seek(0)\n            pos = stream.read().rfind(b"\\n") + 1'),
    ("archived", "archived=0 AND archived_at", "archived_at"),
    ("wrong_profile", "re.fullmatch(name, path.name) and path.is_absolute()", "path.is_absolute()"),
    ("second_item", "len(rows) == 1 and rows[0][0] == item", "rows[0][0] == item"),
    ("foreign_thread_untouched", 'client, created, path, sig = inspect(event, details)',
     'if len(pending()) > 1:\n            return\n        client, created, path, sig = inspect(event, details)'),
    ("changed_text", "== event.text_sha256", "!= ''"),
    ("attachment", "len(content) == 1", "len(content) >= 1"),
    ("revision", "created == updated", "True"),
    ("dispatch_race", "need(exact_item(event) == (client, created)", "need(True"),
    ("turn_race", "and fingerprint(path) == sig, \"rollout_changed\")\n            if", ", \"rollout_changed\")\n            if"),
    ("edit_race", "exact_item(event) == (client, created)", "exact_item(event)[1] == created"),
    ("pause_race", 'available(root)\n        need(idle() >= IDLE_MS, "user_busy")', 'need(idle() >= IDLE_MS, "user_busy")'),
    ("journal_released_before_shell", '(launch or shell_open)("codex://threads/" + event.thread)',
     'with recheck(courier, event):\n            (launch or shell_open)("codex://threads/" + event.thread)'),
    ("busy_recheck", "interval=5", "interval=60"),
    ("busy_arrival", "self.rescan = now + 1", "self.rescan = now + 60"),
    ("profile_changed", "if profile:\n            profile()", "if False:\n            profile()"),
    ("uninstall_missing_config", "return uninstall(config)", "return {}"),
    ("shell_timeout", 'raise Hold("open_unknown") from error', 'return'),
    ("receipt_changed", "with recheck(courier, event):", "if True:"),
    ("lost_reply", 'raise Hold("open_failed") from err', 'claim.unlink()\n        raise Hold("open_failed") from err'),
    ("evidence", 'message.get("client_id") == client', 'True'),
    ("event_and_readback", "now + GRACE", "now + 1"),
    ("stop_resume_check", "stop.touch()", "pass"),
]
if WINDOWS:
    WAKE.append(("windows_notification_and_rearm", "return ix\n", "return None\n"))

DELIVERY = [
    ('multiple_no_start_attempts', 'for refusal in prior:', 'if len(prior) > 2:\n        return False\n    for refusal in prior:'),
    ('bad_attempt_inside_mixed_history', 'refusal["status"] == "REFUSED"', 'refusal["status"] in ("REFUSED", "OUTCOME_UNKNOWN")'),
    ('history_is_local_but_attempt_ids_are_global', 'attempts[refusal["attempt"]] == width', 'attempts[refusal["attempt"]] >= width'),
    ('sender_is_bound_to_the_successful_pair', 'attempt, digest, placed, result["sender"])', 'attempt, digest, placed)'),
    ('direct_task_labels', 'fields.add("logical")', 'fields.add("task_id")'),
    ('unverified_task_labels_and_host_facts', 'return _send_options_from_args(args) == {"logical": metadata}', 'return bool(metadata)'),
    ('no_start_before_real_receipt', 'width = 1 if request is None else 2', 'width = 2'),
    ('prior_unknown_refusal_and_item_are_held', ' and refusal["queue_item_id"] is None', ''),
    ('only_contention_is_retryable', 'raise JournalBusy("Coura journal busy")', 'raise ValueError("Coura journal busy")'),
    ('exact_native_notice_and_lock_lifetime', 'yield events', 'locks.close()\n        yield events'),
    ('native_id_and_configured_recipient_are_required', 'if thread in targets and isinstance(item, str)', 'if isinstance(item, str)'),
    ('paused_file_inbox_is_never_an_ordinary_native_placement', 'if (not candidates or courier.codex_mailbox is not False',
     'if courier.codex_mailbox and candidates:\n        courier.inbox.change_pause(courier.resolve("codex:" + next(iter(candidates))[1]), resume=True)\n    if (not candidates or courier.codex_mailbox is not False'),
    ('incomplete_ambiguous_and_mechanical_attempts', 'items[item] == 1', 'items[item] >= 1'),
    ('refused_unknown_and_unverified_receipts', 'result["status"] != "QUEUED"', 'result["status"] not in ("QUEUED", "OUTCOME_UNKNOWN")'),
    ('copy_and_body_digest_must_agree', 'not re.fullmatch("[0-9a-f]{64}", digest)', 'len(digest) != 64'),
    ('recheck_rejects_stale_event_or_new_hold', 'if events != [event]:', 'if not events:'),
    ('corrupt_or_busy_journal_never_allows_opening', 'object_pairs_hook=unique_object', 'object_pairs_hook=dict'),
    ('handoff_failure_propagates_and_releases_lock', 'raise ValueError("Coura delivery changed")\n        yield event',
     'raise ValueError("Coura delivery changed")\n        try:\n            yield event\n        except OSError:\n            return'),
]

STARTUP = [
    ('profile_alias', 'config = Path(config).absolute()', 'config = Path(config).resolve()'),
    ('handler_packaged_or_delegated', 'for field in (21, 18, 2):', 'for field in (18, 2):'),
    ('handler_executable_and_recovery', 'for field in (21, 18, 2):', 'for field in (21, 18):'),
    ('handler_missing_requires_absence', '0x80070483, 0x80070002, 0x80070003', '0x80070483, 0x80070002'),
    ('handler_uncertain_query', 'code == 0 and value.value.strip()', 'code == 0 and value.value'),
    ('round_trip_and_exact_arguments', 'str(config), "wake", "watch"]', 'str(config), "wake", "check"]'),
    ('foreign_shortcut_is_never_opened_by_shell', 'if not any(spec["description"].encode(enc) in data for enc in ("utf-16le", "ascii")):', 'if not data:'),
    ('different_profile_and_edited_arguments', '_verify(staged, spec, create=False)', 'pass'),
    ('competing_install_does_not_replace_first_writer', 'os.link(staged, path)', 'os.replace(staged, path)'),
    ('failed_creation_leaves_no_shortcut', '_verify(staged, spec, create=True)', 'try:\n                _verify(staged, spec, create=True)\n            except OSError:\n                pass'),
    ('missing_profile_and_environment_expansion', 'for path in (python, entry, config)', 'for path in (python, entry)'),
    ('directory_is_preserved', 'result = dict(shortcut=str(path), config=str(config))', 'result = dict(shortcut=str(path), config=str(config))\n    if path.is_dir():\n        return dict(result, status="already_installed")'),
]
if WINDOWS:
    STARTUP.extend([
        ('absent_shortcut_rejects_invalid_handle', 'if handle == wintypes.HANDLE(-1).value:', 'if not handle:'),
        ('windows_shortcut_in_temporary_folder', 'ole = ctypes.WinDLL("ole32")',
         'if create:\n        path.write_text(str(spec), encoding="utf-8")\n        return\n    ole = ctypes.WinDLL("ole32")'),
        ('changed_bytes_prevent_handle_deletion', 'if stream.read(_LIMIT + 1) != expected:', 'if not stream.read(_LIMIT + 1):'),
    ])


def run():
    env = os.environ.copy()
    if env.get("CHICK_COURA_SOURCE"):
        env["CHICK_COURA_SOURCE"] = str(Path(env["CHICK_COURA_SOURCE"]).resolve())
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "tests").mkdir()
        for src in [*ROOT.glob("*.py"), *(ROOT / "tests").glob("check_*.py")]:
            (base / src.relative_to(ROOT)).write_bytes(src.read_bytes())
        for part, cases in (("wake", WAKE), ("startup", STARTUP), ("delivery", DELIVERY)):
            target = base / ("chick_" + part + ".py")
            original = target.read_text(encoding="utf-8")

            def trial(source, marker=None):
                target.write_text(source, encoding="utf-8")
                cmd = [sys.executable, "-B", "-X", "utf8", "tests/check_" + part + ".py", "-v"]
                if marker:
                    cmd.extend(["-k", "test_" + marker])
                res = subprocess.run(cmd, env=env, cwd=base, capture_output=True, encoding="utf-8", timeout=70)
                log = res.stdout + res.stderr
                if not marker:
                    if res.returncode or "\nOK" not in log:
                        raise RuntimeError(log)
                elif (res.returncode != 1 or "FAIL: test_" + marker + " " not in log
                      or "AssertionError" not in log or "ERROR:" in log or "Ran 1 test " not in log):
                    failures.append((marker, log))
                else:
                    print("detected", marker, flush=True)

            trial(original)
            trial(original.replace("import sys\n", "import sys as sys\n").replace("import json\n", "import json as json\n"))
            for name, old, new in cases:
                if original.count(old) != 1 or old == new:
                    failures.append((name, "anchor count " + str(original.count(old))))
                else:
                    trial(original.replace(old, new), name)
            target.write_text(original, encoding="utf-8")
    if failures:
        for name, why in failures:
            print("unexpected", name, why, flush=True)
        raise RuntimeError(f"{len(failures)} checks failed")
    print(f"OK {len(WAKE)+len(DELIVERY)+len(STARTUP)} mutations, baseline and neutral controls")


if __name__ == "__main__":
    run()
