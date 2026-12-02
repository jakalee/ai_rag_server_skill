"""Record TDD evidence.

    python tools/tdd.py red   <slice> [pytest args]   # expects FAILURES; appends to artifacts/tdd_red.txt
    python tools/tdd.py green <slice> [pytest args]   # expects SUCCESS;  appends to artifacts/tdd_green.txt

The exit status is 0 only when the expectation holds (red: pytest failed or errored; green: pytest passed).
"""
import datetime
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main():
    if len(sys.argv) < 3 or sys.argv[1] not in ("red", "green"):
        print(__doc__)
        return 2
    mode, label, extra = sys.argv[1], sys.argv[2], sys.argv[3:]
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run([sys.executable, "-m", "pytest", "--no-header", "-rfE", "--tb=line", *extra],
                          cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = proc.stdout + proc.stderr
    tail = "\n".join(out.splitlines()[-60:])
    art = ROOT / "artifacts"
    art.mkdir(exist_ok=True)
    name = "tdd_red.txt" if mode == "red" else "tdd_green.txt"
    stamp = datetime.datetime.now().isoformat(timespec="seconds")
    with open(art / name, "a", encoding="utf-8") as f:
        f.write("=" * 78 + "\n[%s] %s  slice=%s  pytest_exit=%s\n" % (stamp, mode.upper(), label, proc.returncode))
        f.write("args: %s\n" % " ".join(extra))
        f.write(tail + "\n")
    print(tail)
    ok = (proc.returncode != 0) if mode == "red" else (proc.returncode == 0)
    print("\n[tdd] %s slice=%s pytest_exit=%s -> %s" % (mode.upper(), label, proc.returncode,
                                                         "as expected" if ok else "NOT AS EXPECTED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
