"""scripts/bench_latency.py works (dry run with fake_claude only; never the real CLI)."""

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_latency.py"


def test_bench_latency_dry_run():
    env = {k: v for k, v in os.environ.items() if not k.startswith("FAKE_CLAUDE_")}
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run([sys.executable, str(SCRIPT), "--dry-run"], capture_output=True, text=True,
                          encoding="utf-8", timeout=120, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for row in ("cold first answer (no warm-up)", "warm answer", "warm-up turn (hidden)",
                "first answer after warm-up", "first answer submitted during warm-up"):
        assert row in proc.stdout
