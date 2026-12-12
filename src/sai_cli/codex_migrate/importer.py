"""Server-side live incremental merge, conflict detection, write-ahead journal, and multi-root recovery."""

from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import os
import shlex
import sqlite3
import tempfile
import uuid
import zipfile
import zlib
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .catalog import (
    ProjectPlan,
    build_distributed_catalog,
    build_project_plans,
    parse_dataset_specs,
    parse_map_specs,
    render_project_data_locations_md,
    resolve_path,
)
from .common import (
    BUNDLE_SCHEMA,
    EXCL_MEM_TABLES,
    EXCL_STATE_TABLES,
    EXCL_SYS_TABLES,
    JOURNAL_SCHEMA,
    MigrationError,
    ZstdCodec,
    acquire_migration_lock,
    append_jsonl_lines,
    assert_path_within_roots,
    assert_safe_rel_path,
    classify_sqlite_db,
    default_agents_skills_dir,
    default_codex_home,
    ensure_private_dir,
    ensure_safe_zip_member,
    is_link_or_reparse,
    matching_migrated_copy,
    is_windows_path,
    open_sqlite_readonly,
    parse_rollout_ids,
    private_file_mode,
    sha256_file,
    snapshot_sqlite,
    table_columns,
    table_names,
    table_pk_columns,
    utc_now_iso,
    write_bytes_atomic,
    write_json_atomic,
)
from .journal import (
    load_migrated_thread_baselines,
    next_journal_seq,
    recover_incomplete_journals_locked,
    rollback_migration,
    thread_fingerprint,
)
from .rollout import (
    ConvertedSegment,
    SegmentInfo,
    convert_segment,
    decode_segment_header,
    topo_sort_segments,
)

__all__ = ["import_codex", "rollback_migration"]


# ---------------------------------------------------------------------------
# Strict archive validation & offset discovery
# ---------------------------------------------------------------------------


def _extract_verified_bundle(bundle: Path, extract_dir: Path, *, databases_only: bool = False) -> dict[str, Any]:
    """Check every member, staging only SQLite files for read-only verification."""
    try:
        return _read_bundle(bundle, extract_dir, databases_only=databases_only)
    except (zipfile.BadZipFile, EOFError, zlib.error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrationError("Cannot read the migration bundle. Check the ZIP or export it again.",
                             code="corrupt_bundle") from exc


def _read_bundle(bundle: Path, extract_dir: Path, *, databases_only: bool) -> dict[str, Any]:
    """Extract bundle enforcing full manifest <-> ZIP bijection and strict path boundaries."""
    extract_root = extract_dir.resolve()
    with zipfile.ZipFile(bundle, "r") as zf:
        if "manifest.json" not in zf.namelist():
            raise MigrationError("Bundle is missing manifest.json", code="invalid_bundle")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        if not isinstance(manifest, dict) or manifest.get("schema") != BUNDLE_SCHEMA:
            raise MigrationError("Unsupported bundle schema", code="invalid_bundle")
        if not isinstance(manifest.get("files"), list) or not isinstance(manifest.get("databases", {}), dict):
            raise MigrationError("Invalid bundle manifest", code="invalid_bundle")
        databases = {f"codex/{name}" for name in manifest.get("databases", {}).values()}

        index: dict[str, dict[str, Any]] = {}
        for item in manifest.get("files", []):
            if not isinstance(item, dict) or not all(isinstance(item.get(k), str)
                                                     for k in ("scope", "rel_path", "archive_path")):
                raise MigrationError("Invalid bundle file entry", code="invalid_bundle")
            scope = item.get("scope")
            rel = item.get("rel_path")
            arch = item.get("archive_path")
            if scope not in {"codex", "agents_skills"}:
                raise MigrationError(f"Invalid manifest scope: {scope!r}", code="unsafe_bundle")
            rel_posix = assert_safe_rel_path(str(rel), code="unsafe_bundle")
            arch_posix = assert_safe_rel_path(str(arch), code="unsafe_bundle")
            if arch_posix.as_posix() != f"{scope}/{rel_posix.as_posix()}":
                raise MigrationError(f"Manifest archive_path mismatch: {arch!r}", code="unsafe_bundle")
            if arch_posix.as_posix() in index:
                raise MigrationError("Duplicate bundle file entry", code="corrupt_bundle")
            index[arch_posix.as_posix()] = item

        seen_members: set[str] = set()
        for info in zf.infolist():
            if info.filename == "manifest.json":
                ensure_safe_zip_member(info.filename, info)
                continue
            posix = ensure_safe_zip_member(info.filename, info)
            if info.is_dir():
                continue
            key = posix.as_posix()
            if key not in index:
                raise MigrationError(f"Unlisted archive member not in manifest: {key!r}", code="unsafe_bundle")
            if key in seen_members:
                raise MigrationError(f"Duplicate archive member: {key!r}", code="corrupt_bundle")
            seen_members.add(key)

            dest = extract_root.joinpath(*posix.parts)
            if not dest.resolve().is_relative_to(extract_root):
                raise MigrationError(f"Archive member escapes staging root: {key!r}", code="unsafe_bundle")
            stage = not databases_only or key in databases
            if stage:
                dest.parent.mkdir(parents=True, exist_ok=True)
            h, written = hashlib.sha256(), 0
            with zf.open(info) as r, (dest.open("wb") if stage else contextlib.nullcontext()) as w:
                for buf in iter(lambda: r.read(1024 * 1024), b""):
                    h.update(buf)
                    if w is not None:
                        w.write(buf)
                    written += len(buf)
            meta = index[key]
            if written != meta.get("size_bytes") or h.hexdigest() != meta.get("sha256"):
                raise MigrationError(f"Corrupt bundle member: {key}", code="corrupt_bundle")

        missing = (set(index) | databases) - seen_members
        if missing:
            raise MigrationError(f"Bundle missing manifest members: {sorted(missing)[0]}", code="corrupt_bundle")
    return manifest


def _collect_tracked_offsets(
    hist_db: Path | None, segments: dict[str, SegmentInfo]
) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    ords: dict[str, set[int]] = collections.defaultdict(set)
    offs: dict[str, set[int]] = collections.defaultdict(set)
    for seg in segments.values():
        if seg.history_base and isinstance(seg.history_base.get("thread_id"), str):
            p = seg.history_base["thread_id"].lower()
            if isinstance(seg.history_base.get("end_ordinal_exclusive"), int):
                ords[p].add(seg.history_base["end_ordinal_exclusive"])
            if isinstance(seg.history_base.get("end_byte_offset"), int):
                offs[p].add(seg.history_base["end_byte_offset"])
    if hist_db and hist_db.is_file():
        conn = open_sqlite_readonly(hist_db)
        try:
            tables = set(table_names(conn))
            if "thread_turns" in tables:
                cols = set(table_columns(conn, "thread_turns"))
                if {"thread_id", "rollout_ordinal", "rollout_byte_offset"}.issubset(cols):
                    has_end = {"rollout_end_ordinal", "rollout_end_byte_offset"}.issubset(cols)
                    sel = "thread_id, rollout_ordinal, rollout_byte_offset" + (", rollout_end_ordinal, rollout_end_byte_offset" if has_end else "")
                    for row in conn.execute(f"SELECT {sel} FROM thread_turns"):
                        sid = str(row[0]).lower()
                        pairs = [(row[1], ords), (row[2], offs)]
                        if has_end:
                            pairs.extend([(row[3], ords), (row[4], offs)])
                        for val, bucket in pairs:
                            if isinstance(val, int):
                                bucket[sid].add(val)
            if "thread_history_projection_state" in tables:
                for sid, bo, o in conn.execute("SELECT thread_id, next_rollout_byte_offset, next_rollout_ordinal FROM thread_history_projection_state"):
                    s = str(sid).lower()
                    if isinstance(bo, int):
                        offs[s].add(bo)
                    if isinstance(o, int):
                        ords[s].add(o)
        finally:
            conn.close()
    return ords, offs


def _pick_target_db(codex_dst: Path, kind: str, source_name: str) -> Path:
    if codex_dst.is_dir():
        cands = sorted(p for p in codex_dst.iterdir() if p.is_file() and classify_sqlite_db(p.name) == kind)
        if cands:
            return next((c for c in cands if c.name == source_name), cands[-1])
    return codex_dst / source_name


def _init_empty_target_db(src_db: Path, target_db: Path) -> None:
    """Create a fresh target SQLite file with schema copied from source (0 user rows)."""
    target_db.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_db.with_name(f".{target_db.name}.init-{os.getpid()}")
    try:
        snapshot_sqlite(src_db, tmp)
        conn = sqlite3.connect(str(tmp))
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
            for tbl in table_names(conn):
                if tbl not in EXCL_SYS_TABLES:
                    conn.execute(f'DELETE FROM "{tbl}"')
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp, target_db)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Live target divergence / conflict analysis
# ---------------------------------------------------------------------------


def _read_turns_by_seg(db_path: Path | None) -> dict[str, set[str]]:
    res: dict[str, set[str]] = collections.defaultdict(set)
    if not db_path or not db_path.is_file():
        return res
    conn = open_sqlite_readonly(db_path)
    try:
        if "thread_turns" in set(table_names(conn)):
            for sid, turn_id in conn.execute("SELECT thread_id, turn_id FROM thread_turns"):
                res[str(sid).lower()].add(str(turn_id))
    finally:
        conn.close()
    return res


def _analyze_live_target(
    *,
    codex_dst: Path,
    src_state: Path | None,
    src_hist: Path | None,
    source_threads: dict[str, dict[str, Any]],
    resolutions: dict[str, dict[str, Any]],
    converted: dict[str, ConvertedSegment],
    provider: str | None,
    update_existing: bool,
) -> dict[str, Any]:
    """Compare source threads & converted rollouts against LIVE target state."""
    target_state = _pick_target_db(codex_dst, "state", src_state.name) if src_state else None
    target_hist = _pick_target_db(codex_dst, "thread_history", src_hist.name) if src_hist else None

    live_threads: dict[str, dict[str, Any]] = {}
    if target_state and target_state.is_file():
        tconn = open_sqlite_readonly(target_state)
        tconn.row_factory = sqlite3.Row
        try:
            if "threads" in set(table_names(tconn)):
                live_threads = {r["id"].lower(): dict(r) for r in tconn.execute("SELECT * FROM threads")}
        finally:
            tconn.close()

    src_turns = _read_turns_by_seg(src_hist)
    dst_turns = _read_turns_by_seg(target_hist)
    baselines = load_migrated_thread_baselines(codex_dst)

    segs_by_owner: dict[str, list[ConvertedSegment]] = collections.defaultdict(list)
    for conv in converted.values():
        segs_by_owner[conv.info.owner_id].append(conv)

    identical_tids: set[str] = set()
    fast_forward_tids: set[str] = set()
    ff_expected: dict[str, dict[str, Any]] = {}
    conflicted_tids: set[str] = set()
    conflicted_sids: set[str] = set()
    thread_conflicts: list[dict[str, Any]] = []

    for tid, srow in source_threads.items():
        if tid not in live_threads:
            continue
        lrow = live_threads[tid]
        res = resolutions.get(tid, {})
        owner_segs = segs_by_owner.get(tid, [])

        all_identical = True
        can_ff = True
        reasons: list[str] = []
        src_total_bytes = dst_total_bytes = 0
        src_turn_count = dst_turn_count = 0
        seg_snapshots: dict[str, dict[str, Any]] = {}

        for conv in owner_segs:
            sid = conv.info.segment_id
            dst_p = codex_dst / conv.info.target_rel_path
            src_bytes = conv.converted_path.read_bytes()
            src_total_bytes += len(src_bytes)
            src_turn_count += len(src_turns.get(sid, set()))
            dst_turn_count += len(dst_turns.get(sid, set()))

            if not dst_p.is_file():
                seg_snapshots[str(dst_p)] = {"existed": False, "size": 0, "sha256": None}
                all_identical = False
                reasons.append("new_continuation_segment")
                continue

            dst_bytes = dst_p.read_bytes()
            dst_total_bytes += len(dst_bytes)
            seg_snapshots[str(dst_p)] = {
                "existed": True,
                "size": len(dst_bytes),
                "sha256": hashlib.sha256(dst_bytes).hexdigest(),
            }
            if src_bytes == dst_bytes:
                continue

            all_identical = False
            if len(src_bytes) > len(dst_bytes) and src_bytes.startswith(dst_bytes):
                reasons.append("source_has_new_turns")
            else:
                can_ff = False
                reasons.append("rollout_content_changed")

        # Check turn-set differences & key metadata changes
        new_turns = any(bool(src_turns.get(c.info.segment_id, set()) - dst_turns.get(c.info.segment_id, set())) for c in owner_segs)
        target_extra_turns = any(bool(dst_turns.get(c.info.segment_id, set()) - src_turns.get(c.info.segment_id, set())) for c in owner_segs)
        if target_extra_turns:
            all_identical = False
            can_ff = False
            reasons.append("target_has_newer_turns")
        elif new_turns and "source_has_new_turns" not in reasons:
            all_identical = False
            reasons.append("source_has_new_turns")

        expected_meta = {
            "rollout_path": res.get("target_rollout_path") or srow.get("rollout_path"),
            "cwd": res.get("target_cwd") or srow.get("cwd"),
            "project_id": res.get("project_id") if res.get("project_id") is not None else srow.get("project_id"),
            "model_provider": provider or srow.get("model_provider"),
            "title": srow.get("title"),
            "name": srow.get("name"),
            "archived": srow.get("archived"),
            "archived_at": srow.get("archived_at"),
            "updated_at": srow.get("updated_at"),
            "tokens_used": srow.get("tokens_used"),
        }

        # Three-way ancestor baseline check: never let --update-existing silently clobber
        # target-modified titles or metadata that source is not based on.
        base_fp = baselines.get(tid)
        if base_fp is not None:
            for field in (
                "title",
                "name",
                "archived",
                "archived_at",
                "cwd",
                "project_id",
                "model_provider",
                "updated_at",
                "tokens_used",
                "rollout_path",
            ):
                if field not in base_fp:
                    continue
                live_val = lrow.get(field)
                base_val = base_fp.get(field)
                src_val = expected_meta.get(field)
                if live_val != base_val and src_val != live_val:
                    all_identical = False
                    can_ff = False
                    reasons.append(f"target_{field}_modified")
        else:
            for field in ("title", "name", "archived", "cwd", "project_id"):
                if lrow.get(field) != expected_meta.get(field):
                    all_identical = False
                    can_ff = False
                    reasons.append(f"target_{field}_differs")
            if (lrow.get("tokens_used") or 0) > (srow.get("tokens_used") or 0):
                all_identical = False
                can_ff = False
                reasons.append("target_metadata_newer")

        meta_diff = (
            lrow.get("rollout_path") != expected_meta["rollout_path"]
            or lrow.get("updated_at") != expected_meta["updated_at"]
            or lrow.get("tokens_used") != expected_meta["tokens_used"]
            or lrow.get("title") != expected_meta["title"]
            or lrow.get("name") != expected_meta["name"]
            or lrow.get("archived") != expected_meta["archived"]
            or lrow.get("archived_at") != expected_meta["archived_at"]
            or lrow.get("cwd") != expected_meta["cwd"]
            or lrow.get("project_id") != expected_meta["project_id"]
            or (expected_meta["model_provider"] and lrow.get("model_provider") != expected_meta["model_provider"])
        )
        if meta_diff:
            all_identical = False
            if (lrow.get("updated_at") or 0) > (srow.get("updated_at") or 0):
                can_ff = False
                reasons.append("target_metadata_newer")
            elif not reasons:
                reasons.append("metadata_changed")

        if all_identical:
            identical_tids.add(tid)
        elif update_existing and can_ff:
            fast_forward_tids.add(tid)
            ff_expected[tid] = {
                "state_fingerprint": thread_fingerprint(lrow),
                "turns_by_seg": {
                    c.info.segment_id: set(dst_turns.get(c.info.segment_id, set()))
                    for c in owner_segs
                },
                "rollouts": seg_snapshots,
            }
        else:
            conflicted_tids.add(tid)
            conflicted_sids.update(c.info.segment_id for c in owner_segs)
            thread_conflicts.append({
                "thread_id": tid,
                "reasons": sorted(set(reasons)),
                "source_bytes": src_total_bytes,
                "target_bytes": dst_total_bytes,
                "source_turns": src_turn_count,
                "target_turns": dst_turn_count,
                "can_fast_forward": can_ff,
            })

    # Also detect orphan rollout files on target whose owner thread wasn't in live_threads
    for conv in converted.values():
        if conv.info.owner_id in live_threads:
            continue
        dst_p = codex_dst / conv.info.target_rel_path
        if dst_p.is_file() and sha256_file(dst_p) != sha256_file(conv.converted_path):
            conflicted_tids.add(conv.info.owner_id)
            conflicted_sids.add(conv.info.segment_id)
            thread_conflicts.append({
                "thread_id": conv.info.owner_id,
                "segment_id": conv.info.segment_id,
                "reasons": ["existing_rollout_content_differs"],
                "source_bytes": conv.converted_path.stat().st_size,
                "target_bytes": dst_p.stat().st_size,
                "can_fast_forward": False,
            })

    return {
        "live_threads": live_threads,
        "identical_tids": identical_tids,
        "fast_forward_tids": fast_forward_tids,
        "ff_expected": ff_expected,
        "conflicted_tids": conflicted_tids,
        "conflicted_sids": conflicted_sids,
        "thread_conflicts": thread_conflicts,
    }


# ---------------------------------------------------------------------------
# Live transactional SQLite merge helpers (never clobber concurrent writes!)
# ---------------------------------------------------------------------------


def _read_all_fd(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        buf = os.read(fd, 1024 * 1024)
        if not buf:
            break
        chunks.append(buf)
    return b"".join(chunks)


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if not n:
            raise OSError("Short write on rollout file descriptor")
        written += n


def _undo_ff_rollout_writes(applied: Sequence[tuple[Path, int | None, bytes]]) -> None:
    o_bin = getattr(os, "O_BINARY", 0)
    for dst_p, orig_size, delta in reversed(applied):
        if orig_size is None:
            dst_p.unlink(missing_ok=True)
            continue
        if not dst_p.is_file() or not delta:
            continue
        fd = os.open(str(dst_p), os.O_RDWR | o_bin)
        try:
            cur = _read_all_fd(fd)
            if len(cur) >= orig_size + len(delta) and cur.endswith(delta):
                os.ftruncate(fd, len(cur) - len(delta))
                try:
                    os.fsync(fd)
                except OSError:
                    pass
        finally:
            os.close(fd)


def _apply_fast_forward_rollouts_checked(
    items: Sequence[dict[str, Any]],
    expected_rollouts: dict[str, dict[str, Any]],
) -> tuple[bool, list[str], list[tuple[Path, int | None, bytes]]]:
    """Re-verify every target rollout at write point and append only the verified fast-forward delta."""
    # Pre-flight: verify EVERY known segment of this thread still matches pre-analysis snapshot
    for raw_path, exp in expected_rollouts.items():
        dst_p = Path(raw_path)
        if exp["existed"]:
            if not dst_p.is_file():
                return False, ["concurrent_target_rollout_changed"], []
            cur_bytes = dst_p.read_bytes()
            if len(cur_bytes) != exp["size"] or hashlib.sha256(cur_bytes).hexdigest() != exp["sha256"]:
                return False, ["concurrent_target_rollout_changed"], []
        elif dst_p.exists():
            return False, ["concurrent_target_rollout_changed"], []

    o_bin = getattr(os, "O_BINARY", 0)
    applied: list[tuple[Path, int | None, bytes]] = []
    for item in items:
        dst_p: Path = item["dst"]
        src_bytes = item["src"].read_bytes()
        exp = expected_rollouts.get(
            str(dst_p),
            {"existed": bool(item.get("existed_before", True)), "size": 0, "sha256": None},
        )
        if exp["existed"]:
            orig_size = int(exp["size"])
            if len(src_bytes) < orig_size or hashlib.sha256(src_bytes[:orig_size]).hexdigest() != exp["sha256"]:
                _undo_ff_rollout_writes(applied)
                return False, ["concurrent_target_rollout_changed"], []
            delta = src_bytes[orig_size:]
            if not delta:
                continue
            try:
                fd = os.open(str(dst_p), os.O_RDWR | os.O_APPEND | o_bin)
            except OSError:
                _undo_ff_rollout_writes(applied)
                return False, ["concurrent_target_rollout_changed"], []
            try:
                cur_bytes = _read_all_fd(fd)
                if len(cur_bytes) != orig_size or hashlib.sha256(cur_bytes).hexdigest() != exp["sha256"]:
                    _undo_ff_rollout_writes(applied)
                    return False, ["concurrent_target_rollout_changed"], []
                _write_all_fd(fd, delta)
                try:
                    os.fsync(fd)
                except OSError:
                    pass
                post_size = os.fstat(fd).st_size
                if post_size != orig_size + len(delta):
                    # A concurrent O_APPEND writer raced right before our write: strip only our trailing delta.
                    full_after = _read_all_fd(fd)
                    if full_after.endswith(delta):
                        os.ftruncate(fd, len(full_after) - len(delta))
                        try:
                            os.fsync(fd)
                        except OSError:
                            pass
                    _undo_ff_rollout_writes(applied)
                    return False, ["concurrent_target_rollout_changed"], []
            finally:
                os.close(fd)
            applied.append((dst_p, orig_size, delta))
        else:
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(dst_p), os.O_CREAT | os.O_EXCL | os.O_WRONLY | o_bin, 0o600)
            except FileExistsError:
                _undo_ff_rollout_writes(applied)
                return False, ["concurrent_target_rollout_changed"], []
            try:
                _write_all_fd(fd, src_bytes)
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            applied.append((dst_p, None, src_bytes))

    return True, [], applied


def _live_merge_state_db(
    *,
    src_db: Path,
    target_db: Path,
    existed_before: bool,
    plans: Sequence[ProjectPlan],
    resolutions: dict[str, dict[str, Any]],
    converted: dict[str, ConvertedSegment],
    provider: str | None,
    target_codex: Path,
    fast_forward_tids: set[str],
    conflicted_tids: set[str],
    updated_rollouts_by_tid: dict[str, list[dict[str, Any]]],
    backup_rel_path: str | None,
    target_hist_db: Path | None = None,
    ff_expected: dict[str, dict[str, Any]] | None = None,
    planned_ff_by_tid: dict[str, list[dict[str, Any]]] | None = None,
    ff_file_records_by_tid: dict[str, list[dict[str, Any]]] | None = None,
    cancelled_ff_out: dict[str, list[str]] | None = None,
    written_ff_records_out: list[dict[str, Any]] | None = None,
    pre_commit_cb: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Incrementally merge into LIVE target state DB inside BEGIN IMMEDIATE."""
    if not target_db.is_file():
        _init_empty_target_db(src_db, target_db)

    segs_by_owner: dict[str, list[ConvertedSegment]] = collections.defaultdict(list)
    for conv in converted.values():
        segs_by_owner[conv.info.owner_id].append(conv)

    sconn = open_sqlite_readonly(src_db)
    sconn.row_factory = sqlite3.Row
    dconn = sqlite3.connect(str(target_db), timeout=30.0)
    dconn.row_factory = sqlite3.Row

    stats: dict[str, Any] = {}
    journal_rec: dict[str, Any] = {
        "db_path": str(target_db),
        "existed_before": existed_before,
        "backup_rel_path": backup_rel_path,
        "inserted_threads": {},
        "updated_threads": {},
        "inserted_projects": {},
        "updated_project_roots": {},
        "inserted_sections": [],
        "inserted_spawn_edges": [],
        "inserted_misc_rows": {},
    }

    ff_undo_log: list[tuple[Path, int | None, bytes]] = []
    effective_conflicted = set(conflicted_tids)

    try:
        dconn.execute("PRAGMA foreign_keys = OFF")
        dconn.execute("BEGIN IMMEDIATE")
        common = set(table_names(sconn)) & set(table_names(dconn))

        # 1. Projects & project_roots
        if "projects" in common:
            existing_pids = {r[0] for r in dconn.execute("SELECT id FROM projects")}
            base_pos = (dconn.execute("SELECT COALESCE(MAX(position), -1) FROM projects").fetchone()[0] + 1) if existing_pids else 0
            ins = sk = roots_written = 0
            for idx, plan in enumerate(plans):
                if plan.project_id in existing_pids:
                    sk += 1
                else:
                    pos = plan.position if not existing_pids else base_pos + idx
                    cur = dconn.execute(
                        "INSERT OR IGNORE INTO projects (id, name, metadata, position, created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
                        (plan.project_id, plan.name, plan.metadata, pos, plan.created_at_ms, plan.updated_at_ms),
                    )
                    if cur.rowcount > 0:
                        ins += 1
                        journal_rec["inserted_projects"][plan.project_id] = {
                            "name": plan.name, "metadata": plan.metadata,
                            "position": pos, "target_roots": list(plan.target_roots),
                        }
                if "project_roots" in common:
                    cur_roots = [r[0] for r in dconn.execute("SELECT path FROM project_roots WHERE project_id = ? ORDER BY position", (plan.project_id,))]
                    if not cur_roots or any(is_windows_path(p) for p in cur_roots):
                        if plan.project_id in existing_pids and cur_roots:
                            journal_rec["updated_project_roots"][plan.project_id] = {
                                "before_roots": cur_roots, "after_roots": list(plan.target_roots),
                            }
                        dconn.execute("DELETE FROM project_roots WHERE project_id = ?", (plan.project_id,))
                        for rpos, rpath in enumerate(plan.target_roots):
                            dconn.execute("INSERT OR REPLACE INTO project_roots (project_id, position, path) VALUES (?, ?, ?)", (plan.project_id, rpos, rpath))
                            roots_written += 1
            stats["projects"] = {"inserted": ins, "skipped_existing": sk}
            stats["project_roots_written"] = roots_written

        # 2. thread_sections
        if "thread_sections" in common:
            cols = [c for c in table_columns(sconn, "thread_sections") if c in set(table_columns(dconn, "thread_sections"))]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            sql = f'INSERT OR IGNORE INTO thread_sections ({col_sql}) VALUES ({", ".join("?" for _ in cols)})'
            ins = sk = 0
            for row in sconn.execute(f"SELECT {col_sql} FROM thread_sections"):
                cur = dconn.execute(sql, [row[c] for c in cols])
                if cur.rowcount > 0:
                    ins += 1
                    journal_rec["inserted_sections"].append(row["id"])
                else:
                    sk += 1
            stats["thread_sections"] = {"inserted": ins, "skipped_existing": sk}

        # 3. threads (live check inside BEGIN IMMEDIATE preserves any concurrent new server threads!)
        if "threads" in common:
            live_rows = {r["id"].lower(): dict(r) for r in dconn.execute("SELECT * FROM threads")}
            dst_cols_set = set(table_columns(dconn, "threads"))
            cols = [c for c in table_columns(sconn, "threads") if c in dst_cols_set]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            ins_sql = f'INSERT OR IGNORE INTO threads ({col_sql}) VALUES ({", ".join("?" for _ in cols)})'
            ins = sk = updated = 0

            for row in sconn.execute(f"SELECT {col_sql} FROM threads"):
                rec = dict(row)
                tid = rec["id"].lower()
                res = resolutions.get(tid, {})
                if res.get("target_rollout_path"):
                    rec["rollout_path"] = res["target_rollout_path"]
                if res.get("target_cwd"):
                    rec["cwd"] = res["target_cwd"]
                if "project_id" in rec and res.get("project_id") is not None:
                    rec["project_id"] = res["project_id"]
                if provider and "model_provider" in rec:
                    rec["model_provider"] = provider

                if tid in live_rows:
                    if tid in fast_forward_tids:
                        before_row = live_rows[tid]
                        exp = (ff_expected or {}).get(tid)
                        cancel_reasons: list[str] = []
                        if exp is not None:
                            live_fp = thread_fingerprint(before_row)
                            exp_fp = exp["state_fingerprint"]
                            if live_fp != exp_fp:
                                cancel_reasons.append("concurrent_target_metadata_changed")
                                for field in (
                                    "title",
                                    "name",
                                    "archived",
                                    "archived_at",
                                    "cwd",
                                    "project_id",
                                    "model_provider",
                                    "updated_at",
                                    "tokens_used",
                                    "rollout_path",
                                ):
                                    if live_fp.get(field) != exp_fp.get(field):
                                        cancel_reasons.append(f"target_{field}_modified")
                            if not cancel_reasons and target_hist_db and target_hist_db.is_file():
                                live_turns = _read_turns_by_seg(target_hist_db)
                                for sid, exp_turns in exp["turns_by_seg"].items():
                                    if live_turns.get(sid, set()) != exp_turns:
                                        cancel_reasons.append("concurrent_target_turns_added")
                                        break
                        if cancel_reasons:
                            effective_conflicted.add(tid)
                            if cancelled_ff_out is not None:
                                cancelled_ff_out[tid] = sorted(set(cancel_reasons))
                            sk += 1
                            continue

                        ff_items = (planned_ff_by_tid or {}).get(tid, [])
                        exp_rollouts = exp["rollouts"] if exp is not None else {}
                        ff_ok, rollout_reasons, tid_undo = _apply_fast_forward_rollouts_checked(
                            ff_items, exp_rollouts
                        )
                        if not ff_ok:
                            effective_conflicted.add(tid)
                            if cancelled_ff_out is not None:
                                cancelled_ff_out[tid] = sorted(set(rollout_reasons))
                            sk += 1
                            continue
                        ff_undo_log.extend(tid_undo)
                        if written_ff_records_out is not None:
                            written_ff_records_out.extend((ff_file_records_by_tid or {}).get(tid, []))

                        upd_cols = [c for c in ("rollout_path", "updated_at", "tokens_used", "title", "name", "archived", "archived_at", "cwd", "project_id", "model_provider") if c in dst_cols_set and c in rec]
                        assigns = ", ".join(f'"{c}" = ?' for c in upd_cols)
                        dconn.execute(f"UPDATE threads SET {assigns} WHERE id = ?", [rec[c] for c in upd_cols] + [before_row["id"]])
                        after_row = dict(dconn.execute("SELECT * FROM threads WHERE id = ?", (before_row["id"],)).fetchone())
                        updated += 1
                        journal_rec["updated_threads"][tid] = {
                            "before_row": before_row,
                            "before_fingerprint": thread_fingerprint(before_row),
                            "after_fingerprint": thread_fingerprint(after_row),
                            "segment_ids": [c.info.segment_id for c in segs_by_owner.get(tid, [])],
                            "updated_rollouts": updated_rollouts_by_tid.get(tid, []),
                        }
                    else:
                        sk += 1
                    continue

                if tid in effective_conflicted:
                    sk += 1
                    continue

                cur = dconn.execute(ins_sql, [rec[c] for c in cols])
                if cur.rowcount > 0:
                    ins += 1
                    rollout_meta = []
                    for c in segs_by_owner.get(tid, []):
                        dst_rp = target_codex / c.info.target_rel_path
                        if dst_rp.is_file():
                            rollout_meta.append({"path": str(dst_rp), "sha256_after": sha256_file(dst_rp)})
                    journal_rec["inserted_threads"][tid] = {
                        "fingerprint": thread_fingerprint(rec),
                        "segment_ids": [c.info.segment_id for c in segs_by_owner.get(tid, [])],
                        "rollout_files": rollout_meta,
                    }
                else:
                    sk += 1

            stats["threads"] = {
                "inserted": ins, "updated": updated, "skipped_existing": sk,
                "target_total": dconn.execute("SELECT count(*) FROM threads").fetchone()[0],
            }

        # 4. thread_spawn_edges
        if "thread_spawn_edges" in common:
            ins = sk = 0
            for r in sconn.execute("SELECT parent_thread_id, child_thread_id, status FROM thread_spawn_edges"):
                p_tid, c_tid = r["parent_thread_id"], r["child_thread_id"]
                if p_tid.lower() in effective_conflicted or c_tid.lower() in effective_conflicted:
                    sk += 1
                    continue
                cur = dconn.execute("INSERT OR IGNORE INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) VALUES (?, ?, ?)", (p_tid, c_tid, r["status"]))
                if cur.rowcount > 0:
                    ins += 1
                    journal_rec["inserted_spawn_edges"].append([p_tid, c_tid])
                else:
                    sk += 1
            stats["thread_spawn_edges"] = {"inserted": ins, "skipped_existing": sk}

        # 5. Remaining relational tables
        att_root = str(target_codex / "attachments")
        for tbl in sorted(common - EXCL_STATE_TABLES - {"projects", "project_roots", "thread_sections", "threads", "thread_spawn_edges"}):
            dst_cols = set(table_columns(dconn, tbl))
            cols = [c for c in table_columns(sconn, tbl) if c in dst_cols]
            if not cols:
                continue
            pk_cols = [c for c in table_pk_columns(dconn, tbl) if c in cols]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            sql = f'INSERT OR IGNORE INTO "{tbl}" ({col_sql}) VALUES ({", ".join("?" for _ in cols)})'
            ins = sk = 0
            rec_rows: list[dict[str, Any]] = []
            for row in sconn.execute(f'SELECT {col_sql} FROM "{tbl}"'):
                rec = dict(row)
                owner = str(rec.get("thread_id") or rec.get("session_id") or "").lower()
                if owner and owner in effective_conflicted:
                    sk += 1
                    continue
                if tbl == "thread_attachments" and isinstance(rec.get("payload"), str) and "attachments" in rec["payload"]:
                    try:
                        obj = json.loads(rec["payload"])
                        if isinstance(obj, dict) and isinstance(obj.get("path"), str):
                            norm_p = obj["path"].replace("\\", "/")
                            idx = norm_p.lower().find("/.codex/attachments/")
                            if idx != -1:
                                obj["path"] = str(Path(att_root) / norm_p[idx + 20 :])
                                rec["payload"] = json.dumps(obj, ensure_ascii=False)
                    except Exception:
                        pass
                cur = dconn.execute(sql, [rec[c] for c in cols])
                if cur.rowcount > 0:
                    ins += 1
                    if pk_cols:
                        rec_rows.append({"pk_cols": pk_cols, "pk_vals": [rec[c] for c in pk_cols], "thread_id": owner})
                else:
                    sk += 1
            if rec_rows:
                journal_rec["inserted_misc_rows"][tbl] = rec_rows
            stats[tbl] = {"inserted": ins, "skipped_existing": sk}

        dconn.execute("PRAGMA foreign_keys = ON")
        if (chk := dconn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            dconn.rollback()
            raise MigrationError(f"Merged state DB integrity check failed: {chk}", code="sqlite_integrity_failed")
        if (fk := dconn.execute("PRAGMA foreign_key_check").fetchall()):
            dconn.rollback()
            raise MigrationError(f"Merged state DB foreign key check failed ({len(fk)} violations)", code="sqlite_fk_failed")
        if pre_commit_cb is not None:
            pre_commit_cb(journal_rec)
        dconn.commit()
    except Exception:
        try:
            dconn.rollback()
        except sqlite3.Error:
            pass
        _undo_ff_rollout_writes(ff_undo_log)
        raise
    finally:
        dconn.close()
        sconn.close()

    return stats, journal_rec


def _live_merge_thread_history_db(
    *,
    src_db: Path,
    target_db: Path,
    existed_before: bool,
    converted: dict[str, ConvertedSegment],
    conflicted_sids: set[str],
    fast_forward_tids: set[str],
    backup_rel_path: str | None,
    pre_commit_cb: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not target_db.is_file():
        _init_empty_target_db(src_db, target_db)

    sconn = open_sqlite_readonly(src_db)
    sconn.row_factory = sqlite3.Row
    dconn = sqlite3.connect(str(target_db), timeout=30.0)
    stats: dict[str, Any] = {}
    jrec: dict[str, Any] = {
        "db_path": str(target_db), "existed_before": existed_before, "backup_rel_path": backup_rel_path,
        "inserted_turns": [], "inserted_items": [], "inserted_realtime_items": [],
        "inserted_projections": [], "updated_projections": [],
    }
    try:
        dconn.execute("BEGIN IMMEDIATE")
        common = set(table_names(sconn)) & set(table_names(dconn))

        if "thread_turns" in common:
            cols = [c for c in table_columns(sconn, "thread_turns") if c in set(table_columns(dconn, "thread_turns"))]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            sql = f'INSERT OR IGNORE INTO thread_turns ({col_sql}) VALUES ({", ".join("?" for _ in cols)})'
            ins = sk = 0
            for row in sconn.execute(f"SELECT {col_sql} FROM thread_turns"):
                rec = dict(row)
                sid = str(rec["thread_id"]).lower()
                if sid in conflicted_sids:
                    sk += 1
                    continue
                seg = converted.get(sid)
                owner_id = seg.info.owner_id if seg else sid
                if seg is not None:
                    if rec.get("rollout_byte_offset") is not None:
                        rec["rollout_byte_offset"] = seg.map_start_byte(rec.get("rollout_ordinal"), rec.get("rollout_byte_offset"))
                    if rec.get("rollout_end_byte_offset") is not None:
                        rec["rollout_end_byte_offset"] = seg.map_end_byte(rec.get("rollout_end_ordinal"), rec.get("rollout_end_byte_offset"))
                cur = dconn.execute(sql, [rec[c] for c in cols])
                if cur.rowcount > 0:
                    ins += 1
                    jrec["inserted_turns"].append({"thread_id": rec["thread_id"], "owner_id": owner_id, "turn_id": rec["turn_id"]})
                else:
                    sk += 1
            stats["thread_turns"] = {"inserted": ins, "skipped_existing": sk}

        if "thread_history_projection_state" in common:
            cols = [c for c in table_columns(sconn, "thread_history_projection_state") if c in set(table_columns(dconn, "thread_history_projection_state"))]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            ins_sql = f'INSERT OR IGNORE INTO thread_history_projection_state ({col_sql}) VALUES ({", ".join("?" for _ in cols)})'
            ins = sk = upd = 0
            for row in sconn.execute(f"SELECT {col_sql} FROM thread_history_projection_state"):
                rec = dict(row)
                sid = str(rec["thread_id"]).lower()
                if sid in conflicted_sids:
                    sk += 1
                    continue
                seg = converted.get(sid)
                owner_id = seg.info.owner_id if seg else sid
                if seg is not None:
                    orig_bo, next_ord = rec.get("next_rollout_byte_offset"), rec.get("next_rollout_ordinal")
                    rec["next_rollout_byte_offset"] = (
                        seg.new_total_bytes
                        if orig_bo == seg.orig_total_bytes or (next_ord is not None and next_ord >= seg.next_ordinal)
                        else seg.map_base_end_offset(next_ord, orig_bo)
                    )
                cur = dconn.execute(ins_sql, [rec[c] for c in cols])
                if cur.rowcount > 0:
                    ins += 1
                    jrec["inserted_projections"].append({
                        "thread_id": rec["thread_id"], "owner_id": owner_id,
                        "next_rollout_byte_offset": rec["next_rollout_byte_offset"],
                        "next_rollout_ordinal": rec["next_rollout_ordinal"],
                    })
                elif owner_id in fast_forward_tids:
                    prev = dconn.execute(
                        "SELECT next_rollout_byte_offset, next_rollout_ordinal FROM thread_history_projection_state WHERE thread_id = ?",
                        (rec["thread_id"],),
                    ).fetchone()
                    if prev is not None and list(prev) != [rec["next_rollout_byte_offset"], rec["next_rollout_ordinal"]]:
                        dconn.execute(
                            "UPDATE thread_history_projection_state SET next_rollout_byte_offset = ?, next_rollout_ordinal = ? WHERE thread_id = ?",
                            (rec["next_rollout_byte_offset"], rec["next_rollout_ordinal"], rec["thread_id"]),
                        )
                        upd += 1
                        jrec["updated_projections"].append({
                            "thread_id": rec["thread_id"], "owner_id": owner_id,
                            "before": list(prev), "after": [rec["next_rollout_byte_offset"], rec["next_rollout_ordinal"]],
                        })
                    else:
                        sk += 1
                else:
                    sk += 1
            stats["thread_history_projection_state"] = {"inserted": ins, "updated": upd, "skipped_existing": sk}

        for tbl, jkey, id_fields in (
            ("thread_items", "inserted_items", ("thread_id", "turn_id", "item_id")),
            ("thread_realtime_items", "inserted_realtime_items", ("thread_id", "item_id")),
        ):
            if tbl not in common:
                continue
            cols = [c for c in table_columns(sconn, tbl) if c in set(table_columns(dconn, tbl))]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            sql = f'INSERT OR IGNORE INTO "{tbl}" ({col_sql}) VALUES ({", ".join("?" for _ in cols)})'
            ins = sk = 0
            for row in sconn.execute(f'SELECT {col_sql} FROM "{tbl}"'):
                sid = str(row["thread_id"]).lower()
                if sid in conflicted_sids:
                    sk += 1
                    continue
                seg = converted.get(sid)
                owner_id = seg.info.owner_id if seg else sid
                cur = dconn.execute(sql, [row[c] for c in cols])
                if cur.rowcount > 0:
                    ins += 1
                    jrec[jkey].append({"owner_id": owner_id, **{f: row[f] for f in id_fields}})
                else:
                    sk += 1
            stats[tbl] = {"inserted": ins, "skipped_existing": sk}

        if (chk := dconn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            dconn.rollback()
            raise MigrationError(f"Merged thread_history DB integrity check failed: {chk}", code="sqlite_integrity_failed")
        if pre_commit_cb is not None:
            pre_commit_cb(jrec)
        dconn.commit()
    except Exception:
        try:
            dconn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        dconn.close()
        sconn.close()
    return stats, jrec


def _live_merge_simple_db(
    *,
    db_kind: str,
    src_db: Path,
    target_db: Path,
    existed_before: bool,
    excluded: set[str],
    conflicted_tids: set[str],
    backup_rel_path: str | None,
    pre_commit_cb: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not target_db.is_file():
        _init_empty_target_db(src_db, target_db)
    sconn = open_sqlite_readonly(src_db)
    sconn.row_factory = sqlite3.Row
    dconn = sqlite3.connect(str(target_db), timeout=30.0)
    stats: dict[str, Any] = {}
    jrec: dict[str, Any] = {
        "db_path": str(target_db),
        "existed_before": existed_before,
        "backup_rel_path": backup_rel_path,
        "inserted_misc_rows": {},
    }
    if db_kind == "memories":
        jrec["inserted_stage1"] = []
    elif db_kind == "goals":
        jrec["inserted_goals"] = []
        jrec["inserted_deferrals"] = []

    try:
        dconn.execute("BEGIN IMMEDIATE")
        for tbl in sorted((set(table_names(sconn)) & set(table_names(dconn))) - excluded):
            cols = [c for c in table_columns(sconn, tbl) if c in set(table_columns(dconn, tbl))]
            if not cols:
                continue
            pk_cols = [c for c in table_pk_columns(dconn, tbl) if c in cols]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            sql = f'INSERT OR IGNORE INTO "{tbl}" ({col_sql}) VALUES ({", ".join("?" for _ in cols)})'
            ins = sk = 0
            misc_rows: list[dict[str, Any]] = []
            for row in sconn.execute(f'SELECT {col_sql} FROM "{tbl}"'):
                tid = str(row["thread_id"]).lower() if "thread_id" in cols and row["thread_id"] is not None else ""
                if tid and tid in conflicted_tids:
                    sk += 1
                    continue
                cur = dconn.execute(sql, [row[c] for c in cols])
                if cur.rowcount > 0:
                    ins += 1
                    if tbl == "stage1_outputs" and tid:
                        jrec["inserted_stage1"].append(row["thread_id"])
                    elif tbl == "thread_goals" and tid:
                        jrec["inserted_goals"].append(row["thread_id"])
                    elif tbl == "thread_goal_continuation_deferrals" and tid:
                        jrec["inserted_deferrals"].append(row["thread_id"])
                    elif pk_cols:
                        misc_rows.append({"pk_cols": pk_cols, "pk_vals": [row[c] for c in pk_cols], "thread_id": tid})
                else:
                    sk += 1
            if misc_rows:
                jrec["inserted_misc_rows"][tbl] = misc_rows
            stats[tbl] = {"inserted": ins, "skipped_existing": sk}
        if (chk := dconn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            dconn.rollback()
            raise MigrationError(f"Merged DB {src_db.name} integrity check failed: {chk}", code="sqlite_integrity_failed")
        if pre_commit_cb is not None:
            pre_commit_cb(jrec)
        dconn.commit()
    except Exception:
        try:
            dconn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        dconn.close()
        sconn.close()
    return stats, jrec


# ---------------------------------------------------------------------------
# Live JSONL incremental merge
# ---------------------------------------------------------------------------


def _compute_jsonl_delta(
    existing: Path,
    imported: Path,
    *,
    is_session_index: bool,
    conflicted_tids: set[str],
) -> tuple[list[bytes], list[dict[str, Any]]]:
    """Read LIVE JSONL file and return (new_lines_to_append, list_of_added_line_records)."""
    seen_keys: set[Any] = set()

    def _extract(raw: bytes) -> tuple[Any, str]:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            return raw, ""
        if not isinstance(obj, dict):
            return raw, ""
        if is_session_index:
            tid = str(obj.get("id") or "")
            return tid.lower() if tid else raw, tid.lower()
        tid = str(obj.get("session_id") or "")
        return (tid.lower(), obj.get("ts"), obj.get("text")), tid.lower()

    if existing.is_file():
        with existing.open("rb") as fh:
            for raw in fh:
                s = raw.strip()
                if not s:
                    continue
                key, _ = _extract(s)
                seen_keys.add(key)

    added_lines: list[bytes] = []
    added_meta: list[dict[str, Any]] = []
    if imported.is_file():
        with imported.open("rb") as fh:
            for raw in fh:
                s = raw.strip()
                if not s:
                    continue
                key, tid = _extract(s)
                if tid and tid in conflicted_tids:
                    continue
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                added_lines.append(s + b"\n")
                added_meta.append({"sha256": hashlib.sha256(s).hexdigest(), "thread_id": tid})

    return added_lines, added_meta


def _append_jsonl_index_file(dst_file: Path, append_lines: Sequence[bytes]) -> None:
    append_jsonl_lines(dst_file, append_lines)


# ---------------------------------------------------------------------------
# Preview & live write-ahead-journaled Apply
# ---------------------------------------------------------------------------


def _asset_destination(original: Path, src: Path, digest: str, reserved: set[Path]) -> tuple[Path, str | None]:
    if not original.is_file():
        return original, "asset"
    if original.stat().st_size == 0 and src.stat().st_size > 0:
        return original, "overwrite_empty"
    if sha256_file(original) == digest:
        return original, None
    sibling = matching_migrated_copy(original, digest)
    if sibling is not None and sibling not in reserved:
        return sibling, None

    # The same bundle must choose the same name in preview, apply and replay.
    stem = f"{original.stem}.migrated-{digest[:16]}"
    candidate = original.with_name(f"{stem}{original.suffix}")
    index = 1
    while candidate in reserved or os.path.lexists(candidate):
        if (candidate not in reserved and not is_link_or_reparse(candidate)
                and candidate.is_file() and sha256_file(candidate) == digest):
            return candidate, None
        index += 1
        candidate = original.with_name(f"{stem}-{index}{original.suffix}")
    return candidate, "conflict_preserved"


def _plan_non_db_writes(
    *,
    manifest: dict[str, Any],
    extract_dir: Path,
    codex_dst: Path,
    agents_dst: Path,
    converted: dict[str, ConvertedSegment],
    analysis: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[Path, Path, bool]], list[dict[str, str]], int, dict[str, dict[str, str]]]:
    """Plan file mutations and retain Agent destinations and renamed Codex assets."""
    planned_new: list[dict[str, Any]] = []
    planned_ff: list[dict[str, Any]] = []
    aux_pairs: list[tuple[Path, Path, bool]] = []
    conflict_renames: list[dict[str, str]] = []
    skipped_identical = 0
    destinations: dict[str, dict[str, str]] = {"agents_skills": {}, "codex": {}}

    ff_tids: set[str] = analysis["fast_forward_tids"]
    conflicted_tids: set[str] = analysis["conflicted_tids"]
    conflicted_sids: set[str] = analysis["conflicted_sids"]

    for conv in converted.values():
        dst_p = codex_dst / conv.info.target_rel_path
        sid, tid = conv.info.segment_id, conv.info.owner_id
        if tid in conflicted_tids or sid in conflicted_sids:
            continue
        if dst_p.is_file():
            src_sha = sha256_file(conv.converted_path)
            if sha256_file(dst_p) == src_sha:
                skipped_identical += 1
            elif tid in ff_tids:
                planned_ff.append({
                    "src": conv.converted_path, "dst": dst_p,
                    "owner_thread_id": tid, "segment_id": sid,
                    "existed_before": True, "sha256_after": src_sha,
                })
        elif tid in ff_tids:
            planned_ff.append({
                "src": conv.converted_path, "dst": dst_p,
                "owner_thread_id": tid, "segment_id": sid,
                "existed_before": False, "sha256_after": sha256_file(conv.converted_path),
            })
        else:
            planned_new.append({
                "src": conv.converted_path, "dst": dst_p, "kind": "rollout",
                "owner_thread_id": tid, "owner_project_id": None,
                "existed_before": False, "sha256_after": sha256_file(conv.converted_path),
            })

    roots = {"codex": codex_dst, "agents_skills": agents_dst}
    files = manifest.get("files", [])
    reserved = {roots[item["scope"]] / item["rel_path"] for item in files}
    reserved.update(parent for path in list(reserved) for parent in path.parents)
    for fmeta in files:
        scope, rel = fmeta["scope"], fmeta["rel_path"]
        if scope == "codex" and (rel.startswith(("sessions/", "archived_sessions/")) or classify_sqlite_db(Path(rel).name)):
            continue
        src_f = extract_dir / fmeta["archive_path"]
        dst_f = roots[scope] / rel
        if scope == "codex" and rel in {"session_index.jsonl", "history.jsonl"}:
            aux_pairs.append((src_f, dst_f, rel == "session_index.jsonl"))
            continue
        if scope == "agents_skills":
            assert_path_within_roots(dst_f, [agents_dst])
        selected, kind = _asset_destination(dst_f, src_f, fmeta["sha256"], reserved)
        if scope == "agents_skills" or selected != dst_f:
            destinations[scope][rel] = selected.relative_to(roots[scope]).as_posix()
        if kind is None:
            skipped_identical += 1
            continue
        if kind == "conflict_preserved":
            conflict_renames.append({"original": str(dst_f), "saved_as": str(selected)})
            reserved.add(selected)
        planned_new.append({
            "src": src_f, "dst": selected, "kind": kind,
            "owner_thread_id": None, "owner_project_id": None,
            "existed_before": kind == "overwrite_empty", "sha256_after": fmeta["sha256"],
        })

    return planned_new, planned_ff, aux_pairs, conflict_renames, skipped_identical, destinations


def _apply_live_locked(
    *,
    bundle: Path,
    bundle_sha256: str,
    codex_dst: Path,
    agents_dst: Path,
    proj_root: Path,
    allowed_roots: list[Path],
    plans: Sequence[ProjectPlan],
    resolutions: dict[str, dict[str, Any]],
    converted: dict[str, ConvertedSegment],
    manifest: dict[str, Any],
    extract_dir: Path,
    databases: dict[str, str],
    src_state: Path | None,
    src_hist: Path | None,
    source_threads: dict[str, dict[str, Any]],
    provider: str | None,
    source_device: str,
    cloud_drive: str | None,
    update_existing: bool,
) -> dict[str, Any]:
    """Run recovery, live target re-analysis, write-ahead journal, and live transactional apply."""
    recovered = recover_incomplete_journals_locked(codex_dst)

    analysis = _analyze_live_target(
        codex_dst=codex_dst, src_state=src_state, src_hist=src_hist,
        source_threads=source_threads, resolutions=resolutions,
        converted=converted, provider=provider, update_existing=update_existing,
    )
    planned_new, planned_ff, aux_pairs, conflict_renames, skipped_identical, destinations = _plan_non_db_writes(
        manifest=manifest, extract_dir=extract_dir, codex_dst=codex_dst,
        agents_dst=agents_dst, converted=converted, analysis=analysis,
    )

    # Collect all directories we will need (including ALL roots of multi-root projects and mapped thread cwds!)
    needed_dirs: list[Path] = [codex_dst]
    if plans:
        needed_dirs.append(proj_root)
        for p in plans:
            for tr in p.target_roots:
                needed_dirs.append(Path(tr))
    for tid, res in resolutions.items():
        if tid in analysis["conflicted_tids"]:
            continue
        t_cwd = res.get("target_cwd")
        if t_cwd:
            p_cwd = Path(t_cwd)
            if any(p_cwd.expanduser().is_relative_to(r.expanduser()) for r in allowed_roots):
                needed_dirs.append(p_cwd)
    for item in planned_new:
        needed_dirs.append(item["dst"].parent)
    for item in planned_ff:
        needed_dirs.append(item["dst"].parent)
    for _, dst_aux, _ in aux_pairs:
        needed_dirs.append(dst_aux.parent)

    # Validate EVERY destination path against allowed_roots (no symlinks/junctions/escapes!) BEFORE writing anything
    for d in needed_dirs:
        assert_path_within_roots(d, allowed_roots)
    for item in planned_new:
        assert_path_within_roots(item["dst"], allowed_roots)
    for item in planned_ff:
        assert_path_within_roots(item["dst"], allowed_roots)
    for _, dst_aux, _ in aux_pairs:
        assert_path_within_roots(dst_aux, allowed_roots)

    # Pre-compute directories that do NOT yet exist so rollback knows which empty dirs are safe to remove
    planned_dirs: list[str] = []
    seen_new_dirs: set[Path] = set()
    for d in needed_dirs:
        missing: list[Path] = []
        cur = d
        while not cur.exists() and cur != cur.parent:
            missing.append(cur)
            cur = cur.parent
        for m in reversed(missing):
            if m not in seen_new_dirs:
                seen_new_dirs.add(m)
                planned_dirs.append(str(m))

    # Build catalog & DATA-LOCATIONS.md payloads up front
    catalog_path = proj_root / "catalog.json"
    catalog = build_distributed_catalog(
        plans=plans, project_root=proj_root, source_device=source_device,
        cloud_drive=cloud_drive, existing_catalog_path=catalog_path if catalog_path.is_file() else None,
    )
    existing_cat_pids: set[str] = set()
    if catalog_path.is_file():
        try:
            existing_cat_pids = {p["project_id"] for p in json.loads(catalog_path.read_text(encoding="utf-8")).get("projects", []) if isinstance(p, dict) and p.get("project_id")}
        except Exception:
            pass
    added_cat_pids = [p.project_id for p in plans if p.project_id not in existing_cat_pids]

    data_loc_writes: list[dict[str, Any]] = []
    if plans:
        for entry in catalog["projects"]:
            if entry["project_id"] not in {p.project_id for p in plans}:
                continue
            dl_path = Path(entry["cloud_workspace"]) / "DATA-LOCATIONS.md"
            assert_path_within_roots(dl_path, allowed_roots)
            dl_bytes = render_project_data_locations_md(entry).encode("utf-8")
            dl_sha = hashlib.sha256(dl_bytes).hexdigest()
            if dl_path.is_file() and sha256_file(dl_path) == dl_sha:
                continue
            data_loc_writes.append({
                "path": dl_path, "bytes": dl_bytes,
                "sha256_after": dl_sha,
                "owner_project_id": entry["project_id"],
                "existed_before": dl_path.is_file(),
            })

    # Prepare backup directory & disaster-recovery snapshots BEFORE writing a single target byte
    journal_seq = next_journal_seq(codex_dst)
    backup_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')}-{uuid.uuid4().hex[:6]}"
    backup_dir = codex_dst / "migration-backups" / backup_id
    (backup_dir / "files").mkdir(parents=True, exist_ok=True)
    journal_path = backup_dir / "journal.json"

    def _snapshot_backup(target: Path, tag: str) -> str | None:
        if not target.is_file():
            return None
        rel = f"files/{tag}"
        dest = backup_dir / rel
        ensure_private_dir(dest.parent)
        if target.suffix.lower() == ".sqlite":
            snapshot_sqlite(target, dest)
            if os.name != "nt" and dest.is_file():
                os.chmod(dest, 0o600)
        else:
            write_bytes_atomic(dest, target.read_bytes(), mode=private_file_mode(target))
        return rel

    planned_new_records: list[dict[str, Any]] = []
    for idx, item in enumerate(planned_new):
        bk_rel = _snapshot_backup(item["dst"], f"replaced/{idx}-{item['dst'].name}") if item["existed_before"] else None
        sha_before = sha256_file(item["dst"]) if item["existed_before"] and item["dst"].is_file() else None
        planned_new_records.append({
            "path": str(item["dst"]), "sha256_after": item["sha256_after"], "sha256_before": sha_before,
            "owner_thread_id": item["owner_thread_id"], "owner_project_id": item["owner_project_id"],
            "existed_before": item["existed_before"], "backup_rel_path": bk_rel,
        })

    # Back up pre-update rollouts for --update-existing fast-forward threads
    ff_backups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    planned_ff_by_tid: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    ff_file_records_by_tid: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    planned_ff_records: list[dict[str, Any]] = []
    for idx, item in enumerate(planned_ff):
        existed_ff = bool(item.get("existed_before", True))
        sha_before = sha256_file(item["dst"]) if existed_ff and item["dst"].is_file() else None
        bk_rel = _snapshot_backup(item["dst"], f"ff-rollout/{idx}-{item['dst'].name}") if existed_ff else None
        if existed_ff:
            ff_backups[item["owner_thread_id"]].append({
                "path": str(item["dst"]), "backup_rel_path": bk_rel,
                "sha256_before": sha_before, "sha256_after": item["sha256_after"],
            })
        rec_ff = {
            "path": str(item["dst"]), "sha256_after": item["sha256_after"], "sha256_before": sha_before,
            "owner_thread_id": item["owner_thread_id"], "owner_project_id": None,
            "existed_before": existed_ff, "backup_rel_path": bk_rel,
        }
        planned_ff_by_tid[item["owner_thread_id"]].append(item)
        ff_file_records_by_tid[item["owner_thread_id"]].append(rec_ff)
        planned_ff_records.append(rec_ff)

    planned_dl_records: list[dict[str, Any]] = []
    for idx, dl in enumerate(data_loc_writes):
        bk_rel = _snapshot_backup(dl["path"], f"data-loc/{idx}-{dl['owner_project_id']}.md") if dl["existed_before"] else None
        sha_before = sha256_file(dl["path"]) if dl["existed_before"] and dl["path"].is_file() else None
        planned_dl_records.append({
            "path": str(dl["path"]), "sha256_after": dl["sha256_after"], "sha256_before": sha_before,
            "owner_thread_id": None, "owner_project_id": dl["owner_project_id"],
            "existed_before": dl["existed_before"], "backup_rel_path": bk_rel,
        })

    planned_file_records = [*planned_new_records, *planned_ff_records, *planned_dl_records]

    # Pre-snapshot target DBs (disaster recovery) & build planned DB specs
    db_targets: dict[str, tuple[Path, Path, bool, str | None]] = {}
    for kind, src_path in (
        ("state", src_state),
        ("thread_history", src_hist),
        ("memories", (extract_dir / "codex" / databases["memories"]) if "memories" in databases else None),
        ("goals", (extract_dir / "codex" / databases["goals"]) if "goals" in databases else None),
    ):
        if src_path and src_path.is_file():
            dst_db = _pick_target_db(codex_dst, kind, src_path.name)
            assert_path_within_roots(dst_db, allowed_roots)
            existed = dst_db.is_file()
            bk_rel = _snapshot_backup(dst_db, f"dbs/{dst_db.name}") if existed else None
            db_targets[kind] = (src_path, dst_db, existed, bk_rel)

    # Pre-compute live JSONL deltas
    planned_jsonl_ops: list[tuple[Path, Path, bool, bool, list[dict[str, Any]]]] = []
    planned_jsonl_records: list[dict[str, Any]] = []
    for src_aux, dst_aux, is_sess in aux_pairs:
        existed = dst_aux.is_file()
        _, added_meta = _compute_jsonl_delta(
            dst_aux, src_aux, is_session_index=is_sess, conflicted_tids=analysis["conflicted_tids"]
        )
        if added_meta:
            planned_jsonl_ops.append((src_aux, dst_aux, is_sess, existed, added_meta))
            planned_jsonl_records.append({"path": str(dst_aux), "existed_before": existed, "lines": added_meta})

    # Record initial DB existence metadata; exact committed PK manifests for every DB are persisted
    # to journal.json via pre_commit_cb strictly BEFORE each SQLite COMMIT.
    planned_sqlite_map: dict[str, Any] = {
        kind: {"db_path": str(dst_db), "existed_before": existed, "backup_rel_path": bk_rel}
        for kind, (_, dst_db, existed, bk_rel) in db_targets.items()
    }

    # WRITE-AHEAD ATOMIC JOURNAL BEFORE ANY TARGET MUTATION!
    journal: dict[str, Any] = {
        "schema": JOURNAL_SCHEMA,
        "status": "in_progress",
        "journal_seq": journal_seq,
        "backup_id": backup_id,
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "bundle_path": str(bundle.absolute()),
        "bundle_sha256": bundle_sha256,
        "agent_files": destinations["agents_skills"],
        "codex_renames": destinations["codex"],
        "target_codex_home": str(codex_dst.resolve()),
        "target_agents_skills_dir": str(agents_dst.resolve()),
        "project_root": str(proj_root.resolve()),
        "allowed_roots": [str(r.expanduser()) for r in allowed_roots],
        "planned_dirs": planned_dirs,
        "planned_files": planned_file_records,
        "planned_jsonl_appends": planned_jsonl_records,
        "planned_catalog": {"path": str(catalog_path), "existed_before": catalog_path.is_file(), "added_project_ids": added_cat_pids} if plans else {},
        "planned_sqlite": planned_sqlite_map,
        "written_dirs": [],
        "written_files": [],
        "written_jsonl_appends": [],
        "written_catalog": {},
        "written_sqlite": {},
    }
    write_json_atomic(journal_path, journal)

    def _persist_sqlite_pre_commit(kind: str, jrec: dict[str, Any]) -> None:
        journal["written_sqlite"][kind] = jrec
        journal["updated_at"] = utc_now_iso()
        write_json_atomic(journal_path, journal)

    db_results: dict[str, Any] = {}
    try:
        # Phase 1: Create directories (including ALL multi-root target dirs & mapped cwds)
        for d in needed_dirs:
            d.mkdir(parents=True, exist_ok=True)
        journal["written_dirs"] = list(planned_dirs)
        journal["updated_at"] = utc_now_iso()
        write_json_atomic(journal_path, journal)

        # Phase 2: Write brand-new rollout & asset files (fast-forward rollouts wait for Phase 3 write-point verification!)
        for idx, item in enumerate(planned_new):
            write_bytes_atomic(item["dst"], item["src"].read_bytes())
            journal["written_files"].append(planned_new_records[idx])
        journal["updated_at"] = utc_now_iso()
        write_json_atomic(journal_path, journal)

        # Phase 3: Live incremental SQLite merges inside BEGIN IMMEDIATE with pre-commit journal fsync
        cancelled_ff: dict[str, list[str]] = {}
        written_ff_records: list[dict[str, Any]] = []
        if "state" in db_targets:
            s_p, d_p, existed, bk = db_targets["state"]
            target_hist_path = db_targets["thread_history"][1] if "thread_history" in db_targets else None

            def _persist_state_pre_commit(rec: dict[str, Any]) -> None:
                if cancelled_ff:
                    journal["planned_files"] = [
                        fe for fe in journal["planned_files"]
                        if str(fe.get("owner_thread_id") or "").lower() not in cancelled_ff
                    ]
                if written_ff_records:
                    journal["written_files"].extend(written_ff_records)
                _persist_sqlite_pre_commit("state", rec)

            st_stats, _ = _live_merge_state_db(
                src_db=s_p, target_db=d_p, existed_before=existed, plans=plans,
                resolutions=resolutions, converted=converted, provider=provider,
                target_codex=codex_dst, fast_forward_tids=analysis["fast_forward_tids"],
                conflicted_tids=analysis["conflicted_tids"],
                updated_rollouts_by_tid=ff_backups, backup_rel_path=bk,
                target_hist_db=target_hist_path,
                ff_expected=analysis.get("ff_expected"),
                planned_ff_by_tid=planned_ff_by_tid,
                ff_file_records_by_tid=ff_file_records_by_tid,
                cancelled_ff_out=cancelled_ff,
                written_ff_records_out=written_ff_records,
                pre_commit_cb=_persist_state_pre_commit,
            )
            db_results["state"] = st_stats

            if cancelled_ff:
                segs_by_owner_cancel: dict[str, list[str]] = collections.defaultdict(list)
                for conv in converted.values():
                    segs_by_owner_cancel[conv.info.owner_id].append(conv.info.segment_id)
                for c_tid, c_reasons in sorted(cancelled_ff.items()):
                    analysis["fast_forward_tids"].discard(c_tid)
                    analysis["conflicted_tids"].add(c_tid)
                    analysis["conflicted_sids"].update(segs_by_owner_cancel.get(c_tid, ()))
                    analysis["thread_conflicts"].append({
                        "thread_id": c_tid,
                        "reasons": c_reasons,
                        "can_fast_forward": False,
                        "detected_at": "write_verification",
                    })

        if "thread_history" in db_targets:
            s_p, d_p, existed, bk = db_targets["thread_history"]
            h_stats, _ = _live_merge_thread_history_db(
                src_db=s_p, target_db=d_p, existed_before=existed,
                converted=converted, conflicted_sids=analysis["conflicted_sids"],
                fast_forward_tids=analysis["fast_forward_tids"], backup_rel_path=bk,
                pre_commit_cb=lambda rec: _persist_sqlite_pre_commit("thread_history", rec),
            )
            db_results["thread_history"] = h_stats

        for kind, excl in (("memories", EXCL_MEM_TABLES), ("goals", EXCL_SYS_TABLES)):
            if kind in db_targets:
                s_p, d_p, existed, bk = db_targets[kind]
                k_stats, _ = _live_merge_simple_db(
                    db_kind=kind, src_db=s_p, target_db=d_p, existed_before=existed,
                    excluded=excl, conflicted_tids=analysis["conflicted_tids"], backup_rel_path=bk,
                    pre_commit_cb=lambda rec, k=kind: _persist_sqlite_pre_commit(k, rec),
                )
                db_results[kind] = k_stats

        # Phase 4: Native O_APPEND for JSONL indexes (never os.replace; preserves concurrent appends)
        for src_aux, dst_aux, is_sess, existed, _ in planned_jsonl_ops:
            append_lines, live_added = _compute_jsonl_delta(
                dst_aux, src_aux, is_session_index=is_sess, conflicted_tids=analysis["conflicted_tids"]
            )
            if not live_added:
                continue
            existed_before_append = existed or dst_aux.is_file()
            journal["written_jsonl_appends"].append(
                {"path": str(dst_aux), "existed_before": existed_before_append, "lines": live_added}
            )
            journal["updated_at"] = utc_now_iso()
            write_json_atomic(journal_path, journal)
            _append_jsonl_index_file(dst_aux, append_lines)

        # Phase 5: Re-read LIVE catalog.json before merging & write per-project DATA-LOCATIONS.md
        if plans:
            live_catalog = build_distributed_catalog(
                plans=plans, project_root=proj_root, source_device=source_device,
                cloud_drive=cloud_drive, existing_catalog_path=catalog_path if catalog_path.is_file() else None,
            )
            write_json_atomic(catalog_path, live_catalog)
            journal["written_catalog"] = journal["planned_catalog"]
            for idx, dl in enumerate(data_loc_writes):
                write_bytes_atomic(dl["path"], dl["bytes"])
                journal["written_files"].append(planned_dl_records[idx])

        journal["status"] = "completed"
        journal["updated_at"] = utc_now_iso()
        write_json_atomic(journal_path, journal)
    except Exception as exc:
        journal["status"] = "failed"
        journal["error"] = str(exc)
        journal["updated_at"] = utc_now_iso()
        try:
            write_json_atomic(journal_path, journal)
        except OSError:
            pass
        if isinstance(exc, MigrationError):
            exc.backup_dir = str(backup_dir)
            raise
        raise MigrationError(
            f"Import failed mid-apply (safe journal saved at {backup_dir}): {exc}",
            code="apply_interrupted",
            backup_dir=str(backup_dir),
        ) from exc

    return {
        "backup_dir": str(backup_dir),
        "db_results": db_results,
        "analysis": analysis,
        "files_planned": len(planned_new) + len(written_ff_records),
        "files_skipped_identical": skipped_identical,
        "conflict_renames": conflict_renames,
        "recovered_incomplete_runs": len(recovered),
    }


def _preview_db_counts(
    *,
    codex_dst: Path,
    src_state: Path | None,
    src_hist: Path | None,
    databases: dict[str, str],
    extract_dir: Path,
    plans: Sequence[ProjectPlan],
    source_threads: dict[str, dict[str, Any]],
    analysis: dict[str, Any],
) -> dict[str, Any]:
    """Read-only preview counts without writing any target file."""
    live_threads = analysis["live_threads"]
    new_threads = sum(1 for tid in source_threads if tid not in live_threads and tid not in analysis["conflicted_tids"])
    results: dict[str, Any] = {}
    if src_state and src_state.is_file():
        results["state"] = {
            "projects": {"planned": len(plans)},
            "threads": {
                "inserted": new_threads,
                "updated": len(analysis["fast_forward_tids"]),
                "conflicted": len(analysis["conflicted_tids"]),
                "skipped_existing": len(analysis["identical_tids"]),
                "target_total": len(live_threads) + new_threads,
            },
        }
    if src_hist and src_hist.is_file():
        results["thread_history"] = {"planned": True}
    for kind in ("memories", "goals"):
        if kind in databases and (extract_dir / "codex" / databases[kind]).is_file():
            results[kind] = {"planned": True}
    return results


def import_codex(
    *,
    bundle_path: Path,
    apply: bool = False,
    target_codex_home: Path | None = None,
    target_agents_skills_dir: Path | None = None,
    project_root: Path | None = None,
    fallback_cwd: Path | None = None,
    provider: str | None = None,
    map_specs: Sequence[str] = (),
    dataset_specs: Sequence[str] = (),
    cloud_drive: str | None = None,
    source_device: str | None = None,
    expected_sha256: str | None = None,
    update_existing: bool = False,
) -> dict[str, Any]:
    """Preview or apply Codex migration with live incremental merge, conflict detection & write-ahead rollback."""
    bundle = bundle_path.expanduser()
    if not bundle.is_file() or is_link_or_reparse(bundle):
        raise MigrationError(f"Bundle not found: {bundle}", code="bundle_not_found")
    actual_bundle_sha = sha256_file(bundle)
    if expected_sha256 and actual_bundle_sha.lower() != expected_sha256.lower():
        raise MigrationError("Bundle SHA-256 mismatch", code="bundle_checksum_mismatch")

    codex_dst = (target_codex_home or default_codex_home()).expanduser()
    agents_dst = (target_agents_skills_dir or default_agents_skills_dir()).expanduser()
    target_home = codex_dst.parent if target_codex_home else Path.home()
    proj_root = (project_root or (target_home / "research" / "projects")).expanduser()
    fb_cwd = str((fallback_cwd or target_home).expanduser())
    explicit_maps, parsed_datasets, codec = parse_map_specs(map_specs), parse_dataset_specs(dataset_specs), ZstdCodec()

    with tempfile.TemporaryDirectory(prefix="sai-codex-import-") as tmpdir:
        stage = Path(tmpdir)
        extract_dir, decoded_dir, converted_dir = (stage / n for n in ("extract", "decoded", "converted"))
        for d in (extract_dir, decoded_dir, converted_dir):
            d.mkdir()

        manifest = _extract_verified_bundle(bundle, extract_dir)
        databases: dict[str, str] = manifest.get("databases", {})
        src_state = (extract_dir / "codex" / databases["state"]) if "state" in databases else None
        src_hist = (extract_dir / "codex" / databases["thread_history"]) if "thread_history" in databases else None

        source_projects: list[dict[str, Any]] = []
        source_roots: dict[str, list[str]] = collections.defaultdict(list)
        source_threads: dict[str, dict[str, Any]] = {}
        spawn_parents: dict[str, str] = {}
        if src_state and src_state.is_file():
            sconn = open_sqlite_readonly(src_state)
            sconn.row_factory = sqlite3.Row
            try:
                st = set(table_names(sconn))
                if "projects" in st:
                    source_projects = [dict(r) for r in sconn.execute("SELECT * FROM projects ORDER BY position, name")]
                if "project_roots" in st:
                    for r in sconn.execute("SELECT project_id, path FROM project_roots ORDER BY project_id, position"):
                        source_roots[r["project_id"]].append(r["path"])
                if "threads" in st:
                    source_threads = {r["id"].lower(): dict(r) for r in sconn.execute("SELECT * FROM threads")}
                if "thread_spawn_edges" in st:
                    spawn_parents = {r["child_thread_id"].lower(): r["parent_thread_id"].lower() for r in sconn.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges")}
            finally:
                sconn.close()

        plans, path_rules = build_project_plans(
            source_projects=source_projects, source_roots_by_project=source_roots,
            project_root=proj_root, target_home=target_home,
            explicit_maps=explicit_maps, dataset_specs=parsed_datasets, cloud_drive=cloud_drive,
        )
        workspaces = {p.project_id: p.cloud_workspace for p in plans}
        plan_by_id = {p.project_id: p for p in plans}

        # Deduplicated list of authorized roots for path-boundary enforcement
        allowed_roots: list[Path] = []
        for cand in [codex_dst, agents_dst, proj_root, *(Path(n) for _, n in explicit_maps), *(Path(t) for p in plans for t in p.target_roots)]:
            exp_c = cand.expanduser()
            if exp_c not in allowed_roots:
                allowed_roots.append(exp_c)

        segments: dict[str, SegmentInfo] = {}
        plain_paths: dict[str, Path] = {}
        for fmeta in manifest.get("files", []):
            rel = fmeta["rel_path"]
            if fmeta["scope"] != "codex" or not rel.startswith(("sessions/", "archived_sessions/")) or not rel.endswith((".jsonl", ".jsonl.zst")):
                continue
            staged_file = extract_dir / fmeta["archive_path"]
            is_zst = rel.endswith(".jsonl.zst")
            target_rel = rel[:-4] if is_zst else rel
            plain_file = (decoded_dir / target_rel) if is_zst else staged_file
            if is_zst:
                codec.decompress_file(staged_file, plain_file)
            f_owner, f_seg = parse_rollout_ids(Path(rel).name)
            h_id, sess_id, hb = decode_segment_header(plain_file)
            owner_id = (h_id or f_owner or uuid.uuid4().hex).lower()
            seg_id = (f_seg or owner_id).lower()
            if seg_id in segments and is_zst and not segments[seg_id].is_zst:
                continue
            segments[seg_id] = SegmentInfo(fmeta["archive_path"], rel, staged_file, is_zst, owner_id, seg_id, sess_id, hb, target_rel)
            plain_paths[seg_id] = plain_file

        subagent_verified = sum(
            1 for s in segments.values()
            if s.owner_id in spawn_parents and ((s.session_id and s.session_id != s.owner_id) or s.owner_id == s.segment_id)
        )

        resolutions: dict[str, dict[str, Any]] = {}
        fallbacks: dict[str, int] = collections.Counter()
        restored_roots = restored_total = unassigned_roots = 0
        segs_by_owner: dict[str, list[SegmentInfo]] = collections.defaultdict(list)
        for seg in segments.values():
            segs_by_owner[seg.owner_id].append(seg)

        for tid, trow in source_threads.items():
            orig_cwd = str(trow.get("cwd") or "")
            existing_pid = trow.get("project_id") if trow.get("project_id") in plan_by_id else None
            t_cwd, pid, used_fb = resolve_path(orig_cwd, rules=path_rules, fallback_cwd=fb_cwd, existing_project_id=existing_pid, project_workspaces=workspaces)
            if used_fb and orig_cwd:
                fallbacks[orig_cwd] += 1
            if pid and pid in plan_by_id:
                restored_total += 1
                plan_by_id[pid].restored_total_threads += 1
                if tid not in spawn_parents:
                    restored_roots += 1
                    plan_by_id[pid].restored_root_threads += 1
            elif tid not in spawn_parents:
                unassigned_roots += 1

            orig_rp = str(trow.get("rollout_path") or "")
            _, active_sid = parse_rollout_ids(Path(orig_rp.replace("\\", "/")).name)
            active_seg = segments.get(active_sid) if active_sid else None
            if active_seg is None and segs_by_owner.get(tid):
                active_seg = sorted(segs_by_owner[tid], key=lambda s: s.target_rel_path)[-1]
            resolutions[tid] = {
                "target_cwd": t_cwd, "project_id": pid,
                "target_rollout_path": str(codex_dst / active_seg.target_rel_path) if active_seg else orig_rp,
            }

        tracked_ords, tracked_bytes = _collect_tracked_offsets(src_hist, segments)
        converted: dict[str, ConvertedSegment] = {}
        msg_checked = meta_adjusted = hb_links = 0
        for seg in topo_sort_segments(segments):
            hb_links += int(bool(seg.history_base))
            t_res = resolutions.get(seg.owner_id, {})
            conv = convert_segment(
                seg=seg, plain_src=plain_paths[seg.segment_id], converted_dst=converted_dir / seg.target_rel_path,
                thread_cwd=t_res.get("target_cwd") or fb_cwd, thread_pid=t_res.get("project_id"),
                provider=provider, rules=path_rules, workspaces=workspaces, converted_parents=converted,
                tracked_ords=tracked_ords.get(seg.segment_id, set()), tracked_bytes=tracked_bytes.get(seg.segment_id, set()),
            )
            converted[seg.segment_id] = conv
            msg_checked += conv.message_records_checked
            meta_adjusted += conv.metadata_records_adjusted

        effective_device = source_device or manifest.get("source_device") or "source-pc"
        catalog_path = proj_root / "catalog.json"

        if apply:
            with acquire_migration_lock(codex_dst / ".sai-migrate.lock"):
                applied = _apply_live_locked(
                    bundle=bundle, bundle_sha256=actual_bundle_sha, codex_dst=codex_dst,
                    agents_dst=agents_dst, proj_root=proj_root, allowed_roots=allowed_roots,
                    plans=plans, resolutions=resolutions, converted=converted, manifest=manifest,
                    extract_dir=extract_dir, databases=databases, src_state=src_state, src_hist=src_hist,
                    source_threads=source_threads, provider=provider, source_device=effective_device,
                    cloud_drive=cloud_drive, update_existing=update_existing,
                )
            backup_dir = applied["backup_dir"]
            db_results = applied["db_results"]
            analysis = applied["analysis"]
            files_planned = applied["files_planned"]
            skipped_identical = applied["files_skipped_identical"]
            conflict_renames = applied["conflict_renames"]
            recovered_runs = applied["recovered_incomplete_runs"]
        else:
            analysis = _analyze_live_target(
                codex_dst=codex_dst, src_state=src_state, src_hist=src_hist,
                source_threads=source_threads, resolutions=resolutions,
                converted=converted, provider=provider, update_existing=update_existing,
            )
            planned_new, planned_ff, _, conflict_renames, skipped_identical, _ = _plan_non_db_writes(
                manifest=manifest, extract_dir=extract_dir, codex_dst=codex_dst,
                agents_dst=agents_dst, converted=converted, analysis=analysis,
            )
            backup_dir = None
            db_results = _preview_db_counts(
                codex_dst=codex_dst, src_state=src_state, src_hist=src_hist,
                databases=databases, extract_dir=extract_dir, plans=plans,
                source_threads=source_threads, analysis=analysis,
            )
            files_planned = len(planned_new) + len(planned_ff)
            recovered_runs = 0

    return {
        "ok": True,
        "action": "import",
        "mode": "apply" if apply else "preview",
        "bundle": str(bundle),
        "target_codex_home": str(codex_dst),
        "project_root": str(proj_root),
        "provider": provider,
        "zstd_backend": codec.backend,
        "segments_converted": len(converted),
        "history_base_links": hb_links,
        "subagent_edges_verified": subagent_verified,
        "message_records_checked": msg_checked,
        "message_records_changed": 0,
        "metadata_records_adjusted": meta_adjusted,
        "projects_planned": len(plans),
        "restored_project_root_threads": restored_roots,
        "restored_project_total_threads": restored_total,
        "unassigned_root_threads": unassigned_roots,
        "workspace_fallbacks": dict(sorted(fallbacks.items())),
        "database_results": db_results,
        "files_planned": files_planned,
        "files_skipped_identical": skipped_identical,
        "threads_updated": sorted(analysis["fast_forward_tids"]),
        "thread_conflicts": analysis["thread_conflicts"],
        "has_conflicts": bool(analysis["thread_conflicts"] or conflict_renames),
        "conflict_renames": conflict_renames,
        "recovered_incomplete_runs": recovered_runs,
        "catalog_path": str(catalog_path) if plans else None,
        "projects": [
            {
                "project_id": p.project_id, "name": p.name, "cloud_workspace": p.cloud_workspace,
                "target_roots": list(p.target_roots), "cloud_drive_view": p.cloud_drive_view,
                "source_roots": p.source_roots, "restored_root_threads": p.restored_root_threads,
                "restored_total_threads": p.restored_total_threads,
            }
            for p in plans
        ],
        "backup_dir": backup_dir,
        "rollback_command": f"sai migrate codex rollback {shlex.quote(backup_dir)}" if backup_dir else None,
    }
