"""Run offline tests against the installed package or a sibling source tree."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    env = os.environ.copy()
    if (ROOT / "core" / "courier.py").is_file():
        env["CHICK_COURA_SOURCE"] = str(ROOT / "core")
    for test, *selection in (
        ("check_attention.py",),
        ("check_retire.py",),
        ("check_owner_bridge.py", "RoutingTests"),
        ("check_delivery.py",),
        ("check_startup.py",),
        ("check_wake.py",),
    ):
        print(test, *selection, flush=True)
        subprocess.run([sys.executable, "-B", "-X", "utf8", "tests/" + test, "-f", *selection],
                       cwd=ROOT, env=env, check=True, timeout=100)
    print("Chick checks passed")
