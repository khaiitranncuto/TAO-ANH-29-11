"""Khởi động server TOOL V1 RING từ Terminal."""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--skip-cleanup", action="store_true")
    args = parser.parse_args()
    if not args.skip_cleanup:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "run.ps1"), "-CleanupOnly"],
            cwd=ROOT,
        )
        if result.returncode:
            return result.returncode
    import app as tool

    tool.serve_tool()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
