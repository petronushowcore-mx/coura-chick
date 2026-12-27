"""Break one owner integration fact per run in an isolated source copy."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
breaks = [
    ("interleaved_replies_and_server_requests", 'or "method" in message', ''),
    ("timeout_and_close_do_not_reassign_replies", 'self._pending.pop(key, None)', 'pass'),
    ("pause_sleep_and_delivery_decision", 'if self._due(b.thread, notice) is not True:', 'if not self._due(b.thread, notice):'),
    ("midturn_unknown_and_active", 'if active is not False:', 'if active is True:'),
    ("wrong_profile_generation_and_writer", 'and grant == self.binding', 'and grant.thread == self.binding.thread'),
    ("turn_reopens_before_submission", 'and self._turn_open(b.thread) is not False', 'and False'),
    ("owner_history_must_be_continuous", 'if not wake._verified_owner_intent_history(', 'if False and not wake._verified_owner_intent_history('),
    ("cross_thread_or_generic_mutation_forbidden", 'or request["params"]["threadId"] != b.thread', ''),
]

def main():
    report = []
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "tests").mkdir()
        for name in ("chick_owner.py", "chick.py", "chick_retire.py", "coura_attention.py",
                     "coura_attention_window.py", "tests/check_attention.py", "tests/check_batch_host.py",
                     "tests/check_owner_bridge.py"):
            shutil.copyfile(root / name, base / name)
        module = base / "chick_owner.py"
        source = module.read_text(encoding="utf-8")
        for marker, old, new in [("", "", ""), *breaks, ("", "", "")]:
            if old and source.count(old)!=1:
                raise RuntimeError(old)
            module.write_text(source.replace(old, new) if old else source, encoding="utf-8")
            check = subprocess.run([sys.executable,"-B","-X","utf8","tests/check_owner_bridge.py","-f"],
                                    cwd=base, capture_output=True, timeout=15)
            log = check.stderr.decode("utf-8", "replace")
            expected = "FAIL: test_" + marker + " " if old else "OK"
            if (check.returncode != int(bool(old)) or expected not in log or
                    (not old and "Ran 8 tests" not in log) or "ERROR:" in log):
                raise RuntimeError((marker, log[-1200:]))
            report.append(dict(test=marker or "control", code=check.returncode, first=expected.strip()))
    print(json.dumps(report))

if __name__=="__main__":
    main()
