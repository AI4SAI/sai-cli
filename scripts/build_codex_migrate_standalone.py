#!/usr/bin/env python3
"""Build a standalone zero-dependency Python 3.9+ codex_migrate.py from src/sai_cli/codex_migrate."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sai_cli.codex_migrate import build_standalone_script  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", "-o", type=Path, default=ROOT / "dist" / "codex_migrate.py")
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    content = build_standalone_script().encode("utf-8")
    args.output.write_bytes(content)
    args.output.chmod(0o755)
    print(f"Built standalone tool: {args.output} ({len(content)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
