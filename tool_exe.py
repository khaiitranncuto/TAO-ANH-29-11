"""Windows executable entry point for the tool and its browser watchdog."""

import argparse
import multiprocessing
import os
from pathlib import Path
import sys


def main():
    if sys.argv[1:2] == ["--browser-watchdog"]:
        del sys.argv[1]
        from browser_watchdog import main as watchdog_main

        return watchdog_main()

    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--prepare-all", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    ffmpeg_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "ffmpeg"
    if (ffmpeg_dir / "ffmpeg.exe").is_file():
        os.environ["PATH"] = str(ffmpeg_dir) + os.pathsep + os.environ.get("PATH", "")
    if args.prepare_all:
        import runpy
        runpy.run_path(str(ffmpeg_dir.parent / "prepare_runtime.py"), run_name="__main__")
        return 0

    from app import serve_tool

    serve_tool(port=args.port)
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
