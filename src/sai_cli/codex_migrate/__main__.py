"""Allow running `python -m sai_cli.codex_migrate` directly."""

from __future__ import annotations

from .verify import main

if __name__ == "__main__":
    raise SystemExit(main())
