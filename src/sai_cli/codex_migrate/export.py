"""Read-only export of Codex sessions, SQLite snapshots, memories, skills, and project trees."""

from __future__ import annotations

import collections
import hashlib
import json
import os
import platform
import sqlite3
import stat
import tempfile
import zipfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import (
    BUNDLE_SCHEMA,
    EXCL_TOP_CONFIG,
    EXCL_TOP_OFFICIAL,
    EXCL_TOP_RUNTIME,
    SKIP_WALK_DIRS,
    STORED_EXTS,
    TOOL_VERSION,
    MigrationError,
    ZstdCodec,
    classify_sqlite_db,
    default_agents_skills_dir,
    default_codex_home,
    default_device_label,
    is_credential_name,
    is_link_or_reparse,
    open_sqlite_readonly,
    sha256_file,
    snapshot_sqlite,
    table_names,
    utc_now_iso,
)


def walk_safe_files(
    root: Path,
    *,
    exclusions: dict[str, int],
    skip_top: set[str],
    allowed_suffixes: tuple[str, ...] | None = None,
) -> list[Path]:
    """Walk root strictly skipping symlinks, NTFS junctions, caches, and credentials."""
    if not root.exists():
        return []
    if is_link_or_reparse(root):
        exclusions["symlink_or_junction"] += 1
        return []
    if not root.is_dir():
        return []
    results: list[Path] = []
    stack: list[tuple[Path, bool]] = [(root, True)]
    while stack:
        current, is_top = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            exclusions["unreadable"] += 1
            continue
        for entry in entries:
            name = entry.name
            if is_link_or_reparse(entry):
                exclusions["symlink_or_junction"] += 1
                continue
            if is_top and name in skip_top:
                exclusions["official_component"] += 1
                continue
            if is_credential_name(name):
                exclusions["credentials"] += 1
                continue
            try:
                st = entry.lstat()
            except OSError:
                exclusions["unreadable"] += 1
                continue
            if stat.S_ISDIR(st.st_mode):
                if name in SKIP_WALK_DIRS:
                    exclusions["runtime_cache"] += 1
                else:
                    stack.append((entry, False))
            elif stat.S_ISREG(st.st_mode):
                low = name.lower()
                if low.endswith((".lock", ".wal", ".shm")):
                    exclusions["runtime_cache"] += 1
                elif allowed_suffixes is not None and not low.endswith(allowed_suffixes):
                    exclusions["unsupported_file"] += 1
                else:
                    results.append(entry)
    return sorted(results)


def _read_source_summary(state_db: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    projects: list[dict[str, Any]] = []
    counts = {"threads": 0, "archived_threads": 0, "spawn_edges": 0, "projects": 0}
    conn = open_sqlite_readonly(state_db)
    conn.row_factory = sqlite3.Row
    try:
        tables = set(table_names(conn))
        if "threads" in tables:
            counts["threads"] = conn.execute("SELECT count(*) FROM threads").fetchone()[0]
            counts["archived_threads"] = conn.execute("SELECT count(*) FROM threads WHERE archived = 1").fetchone()[0]
        if "thread_spawn_edges" in tables:
            counts["spawn_edges"] = conn.execute("SELECT count(*) FROM thread_spawn_edges").fetchone()[0]
        if "projects" in tables:
            roots: dict[str, list[str]] = collections.defaultdict(list)
            if "project_roots" in tables:
                for r in conn.execute("SELECT project_id, path FROM project_roots ORDER BY project_id, position"):
                    roots[r["project_id"]].append(r["path"])
            for r in conn.execute("SELECT id, name, position FROM projects ORDER BY position, name"):
                projects.append({"id": r["id"], "name": r["name"], "position": r["position"], "roots": roots.get(r["id"], [])})
            counts["projects"] = len(projects)
    finally:
        conn.close()
    return projects, counts


def _write_bundle_zip(
    output_path: Path,
    staged_entries: Sequence[tuple[Path, str, str, str]],
    manifest_base: dict[str, Any],
) -> tuple[list[dict[str, Any]], int]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    partial = output_path.with_name(output_path.name + ".partial")
    manifest_files: list[dict[str, Any]] = []
    total_bytes = 0
    try:
        with zipfile.ZipFile(partial, "w", allowZip64=True) as zf:
            for src_path, archive_path, scope, rel_path in staged_entries:
                zinfo = zipfile.ZipInfo(archive_path)
                zinfo.compress_type = zipfile.ZIP_STORED if src_path.suffix.lower() in STORED_EXTS else zipfile.ZIP_DEFLATED
                try:
                    dt = datetime.fromtimestamp(src_path.stat().st_mtime)
                    zinfo.date_time = (max(1980, dt.year), dt.month, dt.day, dt.hour, dt.minute, dt.second)
                except OSError:
                    pass
                h, size = hashlib.sha256(), 0
                with src_path.open("rb") as r, zf.open(zinfo, "w") as w:
                    for chunk in iter(lambda: r.read(1024 * 1024), b""):
                        h.update(chunk)
                        w.write(chunk)
                        size += len(chunk)
                total_bytes += size
                manifest_files.append({
                    "archive_path": archive_path, "scope": scope, "rel_path": rel_path,
                    "size_bytes": size, "sha256": h.hexdigest(),
                })
            manifest = {**manifest_base, "total_source_bytes": total_bytes, "files": manifest_files}
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        os.replace(partial, output_path)
    except Exception:
        if partial.exists():
            partial.unlink(missing_ok=True)
        raise
    return manifest_files, total_bytes


def export_codex(
    *,
    output_path: Path,
    codex_home: Path | None = None,
    agents_skills_dir: Path | None = None,
    device_label: str | None = None,
) -> dict[str, Any]:
    """Read-only export of local Codex sessions, 4 SQLite DB classes, memories, skills & projects."""
    src_codex = (codex_home or default_codex_home()).expanduser()
    src_agents = (agents_skills_dir or default_agents_skills_dir()).expanduser()
    if not src_codex.exists() or not src_codex.is_dir():
        raise MigrationError(f"Codex home directory not found: {src_codex}", code="source_not_found")
    if is_link_or_reparse(src_codex):
        raise MigrationError(f"Refusing to export symlink/junction Codex home: {src_codex}", code="unsafe_source")

    codec = ZstdCodec()
    exclusions: dict[str, int] = collections.Counter()
    staged: list[tuple[Path, str, str, str]] = []
    databases: dict[str, str] = {}
    stats: dict[str, int] = collections.Counter()

    with tempfile.TemporaryDirectory(prefix="sai-codex-export-") as tmpdir:
        db_stage = Path(tmpdir) / "dbs"
        db_stage.mkdir()

        for entry in sorted(src_codex.iterdir(), key=lambda p: p.name):
            name, low = entry.name, entry.name.lower()
            if is_link_or_reparse(entry):
                exclusions["symlink_or_junction"] += 1
            elif is_credential_name(name):
                exclusions["credentials"] += 1
            elif low in EXCL_TOP_CONFIG or low.startswith(("config.toml.", "hooks.json.")):
                exclusions["local_config"] += 1
            elif low in EXCL_TOP_OFFICIAL:
                exclusions["official_component"] += 1
            elif low in EXCL_TOP_RUNTIME or low.startswith(("logs_", "queue_")) or low.endswith((".lock", ".wal", ".shm")):
                exclusions["runtime_cache"] += 1
            elif (db_kind := classify_sqlite_db(name)) and entry.is_file():
                snap = db_stage / name
                snapshot_sqlite(entry, snap)
                databases[db_kind] = name
                staged.append((snap, f"codex/{name}", "codex", name))
                stats["databases"] += 1
            elif name in {"sessions", "archived_sessions"} and entry.is_dir():
                for fp in walk_safe_files(entry, exclusions=exclusions, skip_top=set(), allowed_suffixes=(".jsonl", ".jsonl.zst")):
                    rel = fp.relative_to(src_codex).as_posix()
                    staged.append((fp, f"codex/{rel}", "codex", rel))
                    stats["sessions_segments" if name == "sessions" else "archived_segments"] += 1
                    if fp.name.lower().endswith(".zst"):
                        stats["zstd_segments"] += 1
            elif name in {"memories", "skills", "attachments", "visualizations", "plans"} and entry.is_dir():
                skip_top = {".system"} if name == "skills" else set()
                stat_key = {
                    "memories": "memory_files", "skills": "custom_skill_files",
                    "attachments": "attachment_files", "visualizations": "visualization_files", "plans": "plan_files",
                }[name]
                for fp in walk_safe_files(entry, exclusions=exclusions, skip_top=skip_top):
                    rel = fp.relative_to(src_codex).as_posix()
                    staged.append((fp, f"codex/{rel}", "codex", rel))
                    stats[stat_key] += 1
            elif name in {"AGENTS.md", "session_index.jsonl", "history.jsonl"} and entry.is_file():
                staged.append((entry, f"codex/{name}", "codex", name))
                stats["memory_files" if name == "AGENTS.md" else "auxiliary_files"] += 1
            else:
                exclusions["unrecognized"] += 1

        if src_agents.exists():
            for fp in walk_safe_files(src_agents, exclusions=exclusions, skip_top={".system"}):
                rel = fp.relative_to(src_agents).as_posix()
                staged.append((fp, f"agents_skills/{rel}", "agents_skills", rel))
                stats["custom_skill_files"] += 1

        projects_summary, db_counts = (
            _read_source_summary(db_stage / databases["state"])
            if "state" in databases
            else ([], {"threads": 0, "archived_threads": 0, "spawn_edges": 0, "projects": 0})
        )
        full_stats = {
            "sessions_segments": 0, "archived_segments": 0, "zstd_segments": 0,
            "memory_files": 0, "custom_skill_files": 0, "attachment_files": 0,
            "visualization_files": 0, "plan_files": 0, "auxiliary_files": 0, "databases": 0,
            **stats, **db_counts,
        }
        out = output_path.expanduser()
        manifest_files, _ = _write_bundle_zip(
            out,
            staged,
            {
                "schema": BUNDLE_SCHEMA, "tool_version": TOOL_VERSION, "created_at": utc_now_iso(),
                "source_os": platform.system().lower(), "source_device": device_label or default_device_label(),
                "source_home": str(Path.home()), "source_codex_home": str(src_codex),
                "zstd_backend": codec.backend, "databases": databases,
                "projects": projects_summary, "stats": full_stats, "exclusions": dict(sorted(exclusions.items())),
            },
        )

    return {
        "ok": True, "action": "export", "bundle": str(out),
        "bundle_bytes": out.stat().st_size, "bundle_sha256": sha256_file(out),
        "zstd_backend": codec.backend, "databases": databases, "projects": projects_summary,
        "stats": full_stats, "exclusions": dict(sorted(exclusions.items())), "files_exported": len(manifest_files),
    }
