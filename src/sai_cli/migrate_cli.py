"""SAI CLI adapter for `sai migrate codex ...` backed by standalone codex_migrate."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import TextIO

from .codex_migrate import (
    MigrationError,
    add_codex_subparsers,
    execute_action,
    format_human_summary,
)
from .errors import ConfigError, SaiCliError
from .render import render_json


def register_migrate_command(
    commands: argparse._SubParsersAction,
    operation_fn: Callable[..., None],
    add_format_fn: Callable[[argparse.ArgumentParser], None],
) -> None:
    """Register `sai migrate codex <action>` into the SAI CLI parser tree."""
    migrate = commands.add_parser(
        "migrate",
        help="migrate local agent history, memory, skills, and project trees to SAI",
    )
    migrate_targets = migrate.add_subparsers(dest="migrate_target", required=True)
    codex = migrate_targets.add_parser(
        "codex",
        help="migrate Codex sessions, SQLite state, memories, skills, and project trees",
    )
    codex_actions = codex.add_subparsers(dest="migrate_action", required=True)
    parsers = add_codex_subparsers(codex_actions, include_json_flag=False)

    metadata = {
        "export": {
            "effect": "local_file_write",
            "executables": (),
            "requirements": (),
            "notes": (
                "Read-only scan of ~/.codex and ~/.agents/skills; excludes credentials, local configs, official .system/plugin caches, symlinks, and NTFS junctions.",
                "Writes one self-contained ZIP bundle atomically; raw .jsonl.zst segments are preserved even when local Zstd is unavailable.",
            ),
        },
        "upload": {
            "effect": "session_write",
            "executables": ("ssh",),
            "requirements": (),
            "notes": (
                "Splits the bundle into SHA-256-verified chunks and transfers them over parallel SSH streams with automatic resume and remote reassembly.",
            ),
        },
        "import": {
            "effect": "read",
            "executables": (),
            "requirements": ({"when": "--apply is supplied", "effect": "local_file_write"},),
            "notes": (
                "Defaults to preview mode without modifying target files; pass --apply to take a pre-import backup, merge SQLite databases and rollouts, restore sidebar project trees and byte offsets, and write catalog.json plus per-project DATA-LOCATIONS.md.",
                "Preserves existing server threads untouched and never modifies original message record bodies.",
            ),
        },
        "verify": {
            "effect": "read",
            "executables": (),
            "requirements": (),
            "notes": (
                "Read-only check of SQLite integrity, foreign keys, rollout existence, project tree roots, turn/projection/history_base byte offsets, and distributed catalog files.",
            ),
        },
        "rollback": {
            "effect": "local_file_write",
            "executables": (),
            "requirements": (),
            "notes": (
                "Default in-place rollback is an offline recovery operation (native Codex has no single whole-CODEX_HOME exclusive lock across SQLite, rollouts, and JSONL indexes); stop Codex first so the target is quiescent.",
                "Pass --restore-to <isolated_dir> whenever target CODEX_HOME may still be active to snapshot read-only and build a verified rolled-back copy in <isolated_dir> with zero mutations to live CODEX_HOME (requires extra disk space and an offline cutover step).",
            ),
        },
        "run": {
            "effect": "session_write",
            "executables": ("ssh",),
            "requirements": ({"when": "--apply is supplied", "effect": "local_file_write"},),
            "notes": (
                "One-command end-to-end migration: exports locally, uploads over parallel resumable SSH streams, deploys the standalone helper to the target host, runs remote preview or apply, and verifies on --apply.",
            ),
        },
        "export-standalone": {
            "effect": "local_file_write",
            "executables": (),
            "requirements": (),
            "notes": (
                "Writes a single readable zero-dependency Python 3.9+ codex_migrate.py script for users who do not have sai-cli installed.",
            ),
        },
    }

    for action_name, subparser in parsers.items():
        add_format_fn(subparser)
        subparser.set_defaults(_connection_options=())
        meta = metadata[action_name]
        operation_fn(
            subparser,
            source="native",
            effect=meta["effect"],
            site=False,
            executables=meta["executables"],
            requirements=meta["requirements"],
            notes=meta["notes"],
        )


def handle_migrate_command(
    args: argparse.Namespace,
    *,
    output: TextIO,
    errors: TextIO,
) -> int:
    """Execute `sai migrate codex <action>` and render JSON or human table output."""
    output_format = getattr(args, "format", "json")
    progress = errors if output_format == "table" else None
    try:
        result = execute_action(args.migrate_action, args, progress_stream=progress)
    except MigrationError as exc:
        if exc.code in {
            "invalid_argument",
            "source_not_found",
            "bundle_not_found",
            "target_not_found",
            "journal_not_found",
            "unsafe_restore_target",
            "restore_target_not_empty",
        }:
            raise ConfigError(exc.message, code=exc.code) from None
        raise SaiCliError(code=exc.code, message=exc.message, exit_code=1) from None

    if output_format == "json":
        output.write(render_json(result))
    else:
        output.write(format_human_summary(result))
    return 0 if result.get("ok", True) else 1
