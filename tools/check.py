"""Run every package's tests. Stop on the first failure.

Usage: python tools/check.py
Exit code: the first failing step's code, else 0.

The full gate needs:
- hub/node_modules (run `cd hub; npm ci`).
- The packages in requirements-dev.txt (`pip install -r requirements-dev.txt`).
No sibling repo and no environment variable is needed.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NPX = "npx.cmd" if sys.platform == "win32" else "npx"
PACKAGES = ("schema", "cli", "worker", "export", "tools", "tests", "apps/tui")


def step(label, cmd, cwd, ok_codes=(0,)):
    print(f"[check] {label}", flush=True)
    code = subprocess.run(cmd, cwd=cwd).returncode
    if code in ok_codes:
        return 0
    if code != 0:
        print(f"[check] FAIL {label} (exit {code})", flush=True)
    return code


def main():
    gen = ROOT / "schema" / "gen.py"
    if gen.exists():
        code = step("schema/gen.py --check", [sys.executable, "-I", str(gen), "--check"], ROOT)
        if code:
            return code
    else:
        print("[check] skip schema/gen.py --check (file missing)", flush=True)

    code = step("hub: vitest run", [NPX, "vitest", "run"], ROOT / "hub")
    if code:
        return code

    for name in PACKAGES:
        if (ROOT / name).is_dir():
            code = step(f"{name}: pytest", [sys.executable, "-m", "pytest", "-q", name], ROOT, ok_codes=(0, 5))
            if code:
                return code
    print("[check] OK", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
