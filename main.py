"""Sandbox entrypoint for predicted-crypto-race-01 (program/v1, Python 3.13).

The grading sandbox is network-isolated with env_secrets disabled; this
program only copies PREDICTED.json from the repository root (/bot) to
/output/PREDICTED.json, byte for byte, so two runs produce identical output.
Live trading happens outside the sandbox in bot.py.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        shutil.copyfile(src, dst)
    except OSError as exc:
        print("PREDICTED.json could not be copied: " + str(exc),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
