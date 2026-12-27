"""Exercise the retirement rules on isolated copies, including neutral controls."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
# Each row breaks one decision and names the test expected to observe it.
CASES = [
    ("exact_and_replay", "if state is None:\n        mismatch", "if state in (None, 'removed'):\n        mismatch"),
    ("wrong_read_or_wrong_recipient", "owner.thread_id != thread", "False"),
    ("unread_and_paused", "elif unread:", "elif rows:"),
    ("pause", "if owner.allowed() is not True:", "if False:"),
    ("legacy_and_foreign_receipts", 'or placement.get("queue_item_id") != item', ""),
    ("edited_same_text_or_same_revision", 'reason=mismatch)', 'reason="old_item_revision_mismatch")'),
    ("edit_race", '("released", "revisionChanged")', '("released",)'),
    ("start_race_retains_row", 'if state == "notPending":', 'if False:'),
    ("absence_without_receipt", 'return _started(api, subject, "already_absent")', 'return dict(status="removed")'),
    ("lost_commit_needs_inspection", 'return dict(status="commit_unconfirmed", reason=response.reason)',
     'return dict(status="removed")'),
    ("lost_prepare", 'else "prepare_unconfirmed"', 'else "refused"'),
    ("recover_after_other_ack", "waiting = _waiting(log, thread)\n                placements",
     "waiting = {}\n                placements"),
    ("recover_cursor_gap", 'if intent not in receipts:', 'if intent in receipts:\n                raise OSError("gap")\n            if intent not in receipts:'),
    ("unbound_legacy_command", "if len(rows) != 1 or any", "if len(rows) == 0:\n        return _retire(owner, event, lookup, log)\n    if len(rows) != 1 or any"),
    ("refused", 'response.reason == "owner_prepare_refused"', "False"),
    ("incomplete_readback", 'if after != "old_item_not_observed":', 'if after is None:'),
    ("positive_reply_insufficient", 'if after != "old_item_not_observed":', 'if after and after != "old_item_not_observed":'),
    ("cli_no_owner_then_recover", 'return "owner_unavailable"', 'return "unverified_placement"'),
]

HOST_CASES = [
    ("owner_claim", 'if response.reason == "owner_operation_not_observed":', 'if False:'),
    ("owner_acceptance", 'started = _started(api, subject, "not_prepared")', 'started = dict(status="not_prepared")'),
    ("owner_edit", 'pending_check=api.check_old_pending(**checked)', 'pending_check=None'),
    ("monitor_new_read", 'if event.get("kind") != "read":', 'if True:'),
    ("no_historical_sweep", 'self._advance(data)\n            else:', 'self._advance(b"")\n            else:'),
    ("monitor_mailbox_replaced", 'raise Refused("Mailbox prefix changed")', 'return len(data)'),
    ("monitor_restart", '("prepare_unconfirmed", "commit_unconfirmed")', '("prepare_unconfirmed",)'),
    ("monitor_prepare", '("preparing", "prepare_unconfirmed")', '("preparing",)'),
    ("incompatible_host", 'raise Refused("unsupported_host")', 'return None'),
    ("host_auto", 'publish(report)', 'publish(dict(status="silent"))'),
    ("host_denied", 'authorized() is True and', ''),
    ("host_intent", 'owner.prior_intent(**wake) is not None', 'False'),
    ("exact_join_and_replay", "letter_ids=sorted(members)", "letter_ids=sorted(n['members'])"),
    ("subset_then_remainder", "if not read.intersection(members):", "if not read.intersection(n['members']):"),
    ("blocked_is_not_read", 'return dict(status="partial_ack")', 'return dict(status="removed")'),
    ("arrival_after_snapshot", "letter_ids=sorted(members)", "letter_ids=sorted(read)"),
    ("arrival_before_recheck", 'if set(state["letters"]) != state["acked"] or box._ordinary(state) is not None:',
     'if False:'),
    ("receipt_sync_failure", 'if match != "exact":', 'if match != "exact":\n                        return dict(ack="durable", items=[dict(status="removed", reason="ok")])\n                    if False:'),
    ("lost_and_paginated", 'if after != "old_item_not_observed":', 'if after is None:'),
    ("unknown_letter", 'ack = "unconfirmed"', 'ack = "durable"'),
    ("explicit_refusal", 'response.reason == "owner_prepare_refused"', 'False'),
    ("different_operation", 'status=status, reason=response.reason', 'status=status, reason="timeout"'),
    ("reused_receipt", 'or not box.recheck_queued_wake(wake, reminder_rows=reminders)', ''),
]

def run():
    host = "--host" in sys.argv
    cases = HOST_CASES if host else CASES
    suite = "check_batch_host" if host else "check_retire"
    cls = "BatchTests" if host else "RetirementTests"
    env = os.environ.copy()
    if (ROOT / "core" / "courier.py").is_file():
        env["CHICK_COURA_SOURCE"] = str(ROOT / "core")
    original = (ROOT / "chick_retire.py").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for file in ("chick.py", "coura_attention.py", "coura_attention_window.py"):
            (base / file).write_bytes((ROOT / file).read_bytes())
        (base / "tests").mkdir()
        for test in ("check_attention", suite):
            path = Path("tests") / (test + ".py")
            (base / path).write_bytes((ROOT / path).read_bytes())

        def check(source, marker=None):
            (base / "chick_retire.py").write_text(source, encoding="utf-8")
            cmd = [sys.executable, "-B", "-X", "utf8", "tests/" + suite + ".py", "-v"]
            if marker:
                cmd.append(cls + ".test_" + marker)
            result = subprocess.run(cmd, env=env, cwd=base, capture_output=True, text=True, timeout=30)
            message = result.stdout + result.stderr
            if marker is None:
                if result.returncode or "\nOK\n" not in message:
                    raise RuntimeError(message)
            elif (result.returncode != 1 or "FAIL: test_" + marker + " " not in message
                  or "AssertionError" not in message or "ERROR:" in message):
                raise RuntimeError(marker + "\n" + message)

        check(original)
        check(original.replace("observed =", "inspection =")
                      .replace("observed.", "inspection."))
        check(original.replace("observed = api.inspect(**hold)", "observed = None"), cases[0][0])
        for name, old, new in cases:
            if original.count(old) != 1 or old == new:
                raise ValueError(f"{name} has {original.count(old)} anchors")
            check(original.replace(old, new), name)
            print("detected", name, flush=True)
        print(f"OK {len(cases)} mutations plus baseline, rename and reach controls")


if __name__ == "__main__":
    run()
