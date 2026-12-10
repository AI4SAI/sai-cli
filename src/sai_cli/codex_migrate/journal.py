"""Write-ahead atomic journal, interrupted-run recovery, and surgical drift-safe rollback."""

from __future__ import annotations

import collections
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from .common import (
    EXCL_SYS_TABLES,
    JOURNAL_SCHEMA,
    MigrationError,
    acquire_migration_lock,
    assert_path_within_roots,
    assert_safe_rel_path,
    is_link_or_reparse,
    normalize_match_path,
    sha256_file,
    table_columns,
    table_names,
    utc_now_iso,
    write_bytes_atomic,
    write_json_atomic,
)


def thread_fingerprint(row: dict[str, Any]) -> dict[str, Any]:
    """Capture fields whose post-migration change indicates user activity (rename/resume/archive)."""
    return {
        "title": row.get("title"),
        "name": row.get("name"),
        "updated_at": row.get("updated_at"),
        "tokens_used": row.get("tokens_used"),
        "archived": row.get("archived"),
        "archived_at": row.get("archived_at"),
        "cwd": row.get("cwd"),
        "project_id": row.get("project_id"),
        "model_provider": row.get("model_provider"),
        "rollout_path": row.get("rollout_path"),
    }


def next_journal_seq(codex_dst: Path) -> int:
    """Return a strictly monotonic sequence number for new journals under .sai-migrate.lock."""
    backups_root = codex_dst / "migration-backups"
    if not backups_root.is_dir() or is_link_or_reparse(backups_root):
        return 1
    max_seq = 0
    for entry in backups_root.iterdir():
        if not entry.is_dir() or is_link_or_reparse(entry):
            continue
        jpath = entry / "journal.json"
        if not jpath.is_file() or is_link_or_reparse(jpath):
            continue
        try:
            journal = json.loads(jpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        if journal.get("schema") != JOURNAL_SCHEMA:
            continue
        seq = journal.get("journal_seq")
        if isinstance(seq, int) and seq > max_seq:
            max_seq = seq
    return max_seq + 1


def load_migrated_thread_baselines(codex_dst: Path) -> dict[str, dict[str, Any]]:
    """Return latest committed migration baseline fingerprint per thread from completed journals."""
    backups_root = codex_dst / "migration-backups"
    if not backups_root.is_dir() or is_link_or_reparse(backups_root):
        return {}
    expected_codex = codex_dst.expanduser().resolve()
    entries: list[tuple[int, str, str, dict[str, Any]]] = []
    for entry in backups_root.iterdir():
        if not entry.is_dir() or is_link_or_reparse(entry):
            continue
        jpath = entry / "journal.json"
        if not jpath.is_file() or is_link_or_reparse(jpath):
            continue
        try:
            journal = json.loads(jpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        if journal.get("schema") != JOURNAL_SCHEMA or journal.get("status") != "completed":
            continue
        raw_home = journal.get("target_codex_home")
        if not isinstance(raw_home, str) or not raw_home:
            continue
        try:
            if Path(raw_home).expanduser().resolve() != expected_codex:
                continue
        except OSError:
            continue
        seq = journal.get("journal_seq")
        entries.append((seq if isinstance(seq, int) else 0, str(journal.get("created_at") or ""), entry.name, journal))

    baselines: dict[str, dict[str, Any]] = {}
    for _, _, _, journal in sorted(entries, key=lambda item: (item[0], item[1], item[2])):
        state_meta = journal.get("written_sqlite", {}).get("state", {})
        if not isinstance(state_meta, dict):
            continue
        for tid, rec in state_meta.get("inserted_threads", {}).items():
            if isinstance(rec, dict) and isinstance(rec.get("fingerprint"), dict):
                baselines[str(tid).lower()] = rec["fingerprint"]
        for tid, urec in state_meta.get("updated_threads", {}).items():
            if isinstance(urec, dict) and isinstance(urec.get("after_fingerprint"), dict):
                baselines[str(tid).lower()] = urec["after_fingerprint"]
    return baselines


def _validated_backup_file(bdir: Path, rel_path: str) -> Path:
    posix = assert_safe_rel_path(rel_path, code="unsafe_backup_path")
    if posix.parts[0] != "files":
        raise MigrationError(f"Backup path must reside under files/: {rel_path!r}", code="unsafe_backup_path")
    candidate = bdir.joinpath(*posix.parts)
    assert_path_within_roots(candidate, [bdir / "files"], code="unsafe_backup_path")
    if not candidate.is_file():
        raise MigrationError(f"Missing backup file: {candidate}", code="backup_incomplete")
    return candidate


def _validated_allowed_roots(bdir: Path, journal: dict[str, Any]) -> list[Path]:
    raw_roots = journal.get("allowed_roots")
    if not isinstance(raw_roots, list) or not raw_roots:
        raise MigrationError("Journal missing authorized allowed_roots", code="invalid_journal")
    codex_home_raw = journal.get("target_codex_home")
    if not isinstance(codex_home_raw, str) or not codex_home_raw:
        raise MigrationError("Journal missing target_codex_home", code="invalid_journal")
    codex_home = Path(codex_home_raw).expanduser().resolve()
    # Prevent a forged journal inside <codex>/migration-backups/<id> from targeting another codex_home
    if bdir.parent.name == "migration-backups":
        expected_codex = bdir.parent.parent.resolve()
        if codex_home != expected_codex:
            raise MigrationError(
                f"Journal target_codex_home ({codex_home}) does not match backup location ({expected_codex})",
                code="unsafe_journal",
            )
    roots: list[Path] = []
    for raw in raw_roots:
        if not isinstance(raw, str) or not raw:
            raise MigrationError("Invalid entry in journal allowed_roots", code="invalid_journal")
        p = Path(raw).expanduser()
        if not p.is_absolute() or ".." in p.parts:
            raise MigrationError(f"Unsafe root in journal: {raw!r}", code="unsafe_journal")
        if p.exists() and is_link_or_reparse(p):
            raise MigrationError(f"Authorized root is a symlink/junction: {p}", code="unsafe_journal")
        roots.append(p)
    return roots


def _all_user_tables_empty(conn: sqlite3.Connection) -> bool:
    for tbl in table_names(conn):
        if tbl in EXCL_SYS_TABLES:
            continue
        if conn.execute(f'SELECT 1 FROM "{tbl}" LIMIT 1').fetchone() is not None:
            return False
    return True


def _unlink_empty_sqlite(db_path: Path, allowed_roots: list[Path]) -> bool:
    assert_path_within_roots(db_path, allowed_roots)
    if db_path.is_file() and not is_link_or_reparse(db_path):
        db_path.unlink()
        for suf in ("-wal", "-shm"):
            sc = db_path.with_name(db_path.name + suf)
            if os.path.lexists(sc) and not is_link_or_reparse(sc):
                sc.unlink(missing_ok=True)
        return True
    return False


def _detect_preserved_threads(
    *,
    state_meta: dict[str, Any],
    hist_meta: dict[str, Any],
    allowed_roots: list[Path],
) -> tuple[set[str], set[str], set[str], list[str]]:
    """Return (preserved_thread_ids, preserved_segment_ids, threads_to_remove, post_migration_threads)."""
    preserved_tids: set[str] = set()
    preserved_sids: set[str] = set()
    threads_to_remove: set[str] = set()
    post_migration_threads: list[str] = []

    inserted_threads: dict[str, dict[str, Any]] = state_meta.get("inserted_threads", {})
    updated_threads: dict[str, dict[str, Any]] = state_meta.get("updated_threads", {})
    inserted_edges = {tuple(e) for e in state_meta.get("inserted_spawn_edges", [])}
    inserted_turns_by_seg: dict[str, set[str]] = {}
    for t in hist_meta.get("inserted_turns", []):
        inserted_turns_by_seg.setdefault(t["thread_id"].lower(), set()).add(t["turn_id"])

    db_path_raw = state_meta.get("db_path")
    live_rows: dict[str, dict[str, Any]] = {}
    live_child_edges: dict[str, set[str]] = {}
    if db_path_raw and Path(db_path_raw).is_file():
        db_path = assert_path_within_roots(Path(db_path_raw), allowed_roots)
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = set(table_names(conn))
            if "threads" in tables:
                for row in conn.execute("SELECT * FROM threads"):
                    rec = dict(row)
                    tid = rec["id"].lower()
                    live_rows[tid] = rec
                    if tid not in inserted_threads and tid not in updated_threads:
                        post_migration_threads.append(tid)
            if "thread_spawn_edges" in tables:
                for parent_id, child_id in conn.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"):
                    live_child_edges.setdefault(parent_id.lower(), set()).add(child_id.lower())
        finally:
            conn.close()

    # Check if live thread_history gained any post-migration turns on our migrated segments
    live_turns_by_seg: dict[str, set[str]] = {}
    hist_db_raw = hist_meta.get("db_path")
    if hist_db_raw and Path(hist_db_raw).is_file():
        hist_path = assert_path_within_roots(Path(hist_db_raw), allowed_roots)
        hconn = sqlite3.connect(str(hist_path), timeout=30.0)
        try:
            if "thread_turns" in set(table_names(hconn)):
                for seg_id, turn_id in hconn.execute("SELECT thread_id, turn_id FROM thread_turns"):
                    live_turns_by_seg.setdefault(str(seg_id).lower(), set()).add(str(turn_id))
        finally:
            hconn.close()

    # Evaluate each inserted thread for post-migration drift
    for tid, rec in inserted_threads.items():
        seg_ids = [s.lower() for s in rec.get("segment_ids", [tid])]
        live = live_rows.get(tid)
        modified = False
        if live is not None:
            if thread_fingerprint(live) != rec.get("fingerprint"):
                modified = True
            # Any new child thread attached after migration
            for child_id in live_child_edges.get(tid, set()):
                if (tid, child_id) not in inserted_edges:
                    modified = True
                    break
        # Check rollout file checksums for post-migration continuation
        if not modified:
            for r_info in rec.get("rollout_files", []):
                rp = Path(r_info["path"])
                if rp.is_file():
                    assert_path_within_roots(rp, allowed_roots)
                    if sha256_file(rp) != r_info["sha256_after"]:
                        modified = True
                        break
        # Check if new turns appeared in thread_history for any segment of this thread
        if not modified:
            for sid in seg_ids:
                extra_turns = live_turns_by_seg.get(sid, set()) - inserted_turns_by_seg.get(sid, set())
                if extra_turns:
                    modified = True
                    break

        if modified:
            preserved_tids.add(tid)
            preserved_sids.update(seg_ids)
        else:
            threads_to_remove.add(tid)

    # Evaluate fast-forward updated threads (from --update-existing)
    for tid, urec in updated_threads.items():
        seg_ids = [s.lower() for s in urec.get("segment_ids", [tid])]
        live = live_rows.get(tid)
        modified = False
        if live is not None:
            live_fp = thread_fingerprint(live)
            after_fp = urec.get("after_fingerprint")
            before_fp = urec.get("before_fingerprint") or (
                thread_fingerprint(urec["before_row"]) if isinstance(urec.get("before_row"), dict) else None
            )
            if live_fp != after_fp and (before_fp is None or live_fp != before_fp):
                modified = True
        if not modified:
            for r_info in urec.get("updated_rollouts", []):
                rp = Path(r_info["path"])
                if rp.is_file():
                    assert_path_within_roots(rp, allowed_roots)
                    cur_sha = sha256_file(rp)
                    if cur_sha != r_info["sha256_after"] and cur_sha != r_info.get("sha256_before"):
                        modified = True
                        break
        if modified:
            preserved_tids.add(tid)
            preserved_sids.update(seg_ids)

    return preserved_tids, preserved_sids, threads_to_remove, post_migration_threads


def _rollback_state_db(
    *,
    bdir: Path,
    state_meta: dict[str, Any],
    allowed_roots: list[Path],
    preserved_tids: set[str],
    threads_to_remove: set[str],
) -> tuple[int, set[str], bool]:
    """Surgically revert state DB inserts/updates inside BEGIN IMMEDIATE. Returns (threads_removed, preserved_projects, unlinked_db)."""
    db_path_raw = state_meta.get("db_path")
    if not db_path_raw or not Path(db_path_raw).is_file():
        return 0, set(), False
    db_path = assert_path_within_roots(Path(db_path_raw), allowed_roots)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    removed_threads = 0
    preserved_projects: set[str] = set()
    should_unlink = False

    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        tables = set(table_names(conn))

        # 1. Revert fast-forward updated threads that were NOT modified post-update
        for tid, urec in state_meta.get("updated_threads", {}).items():
            if tid in preserved_tids or "threads" not in tables:
                continue
            before_row = urec.get("before_row", {})
            cols = [c for c in before_row if c in set(table_columns(conn, "threads")) and c != "id"]
            if cols:
                assigns = ", ".join(f'"{c}" = ?' for c in cols)
                conn.execute(f'UPDATE threads SET {assigns} WHERE id = ?', [before_row[c] for c in cols] + [before_row["id"]])

        # 2. Delete inserted misc relational rows belonging to removed threads
        for tbl, rows in state_meta.get("inserted_misc_rows", {}).items():
            if tbl not in tables:
                continue
            for item in rows:
                owner = str(item.get("thread_id", "")).lower()
                if owner and owner in preserved_tids:
                    continue
                pk_cols, pk_vals = item["pk_cols"], item["pk_vals"]
                where = " AND ".join(f'"{c}" = ?' for c in pk_cols)
                conn.execute(f'DELETE FROM "{tbl}" WHERE {where}', pk_vals)

        # 3. Delete inserted spawn edges for removed threads
        if "thread_spawn_edges" in tables:
            for parent_id, child_id in state_meta.get("inserted_spawn_edges", []):
                if parent_id.lower() in preserved_tids or child_id.lower() in preserved_tids:
                    continue
                conn.execute("DELETE FROM thread_spawn_edges WHERE parent_thread_id = ? AND child_thread_id = ?", (parent_id, child_id))

        # 4. Delete unmodified inserted threads
        if "threads" in tables:
            for tid in threads_to_remove:
                cur = conn.execute("DELETE FROM threads WHERE lower(id) = ?", (tid,))
                removed_threads += int(cur.rowcount > 0)

        # 5. Delete inserted thread sections only if unused by remaining threads
        if "thread_sections" in tables:
            used_secs = (
                {r[0] for r in conn.execute("SELECT DISTINCT thread_section_id FROM threads WHERE thread_section_id IS NOT NULL")}
                if "threads" in tables
                else set()
            )
            for sec_id in state_meta.get("inserted_sections", []):
                if sec_id not in used_secs:
                    conn.execute("DELETE FROM thread_sections WHERE id = ?", (sec_id,))

        # 6. Check inserted projects: preserve any project referenced by remaining threads or user-modified!
        if "projects" in tables:
            remaining_proj_ids = (
                {r[0] for r in conn.execute("SELECT DISTINCT project_id FROM threads WHERE project_id IS NOT NULL")}
                if "threads" in tables
                else set()
            )
            remaining_cwds = (
                [normalize_match_path(r[0]) for r in conn.execute("SELECT cwd FROM threads") if r[0]]
                if "threads" in tables
                else []
            )
            for pid, pmeta in state_meta.get("inserted_projects", {}).items():
                prow = conn.execute("SELECT name, metadata FROM projects WHERE id = ?", (pid,)).fetchone()
                if prow is None:
                    continue
                in_use = pid in remaining_proj_ids
                if not in_use:
                    for root_path in pmeta.get("target_roots", []):
                        nr = normalize_match_path(root_path)
                        if any(c == nr or c.startswith(nr + "/") for c in remaining_cwds):
                            in_use = True
                            break
                modified = prow["name"] != pmeta.get("name") or prow["metadata"] != pmeta.get("metadata")
                if in_use or modified:
                    preserved_projects.add(pid)
                else:
                    if "project_roots" in tables:
                        conn.execute("DELETE FROM project_roots WHERE project_id = ?", (pid,))
                    conn.execute("DELETE FROM projects WHERE id = ?", (pid,))

            # Revert project_roots updated on pre-existing projects if unmodified and unused
            if "project_roots" in tables:
                for pid, rmeta in state_meta.get("updated_project_roots", {}).items():
                    if pid in remaining_proj_ids:
                        preserved_projects.add(pid)
                        continue
                    cur_roots = [r[0] for r in conn.execute("SELECT path FROM project_roots WHERE project_id = ? ORDER BY position", (pid,))]
                    if cur_roots == rmeta.get("after_roots"):
                        conn.execute("DELETE FROM project_roots WHERE project_id = ?", (pid,))
                        for pos, old_p in enumerate(rmeta.get("before_roots", [])):
                            conn.execute("INSERT INTO project_roots (project_id, position, path) VALUES (?, ?, ?)", (pid, pos, old_p))

        conn.execute("PRAGMA foreign_keys = ON")
        if (chk := conn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            conn.rollback()
            raise MigrationError(f"State DB integrity check failed during rollback: {chk}", code="rollback_integrity_failed")
        if (fk := conn.execute("PRAGMA foreign_key_check").fetchall()):
            conn.rollback()
            raise MigrationError(f"State DB foreign key check failed during rollback ({len(fk)} violations)", code="rollback_fk_failed")
        conn.commit()
        should_unlink = (not state_meta.get("existed_before", True)) and _all_user_tables_empty(conn)
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()

    unlinked = _unlink_empty_sqlite(db_path, allowed_roots) if should_unlink else False
    return removed_threads, preserved_projects, unlinked


def _rollback_aux_sqlite(
    *,
    db_kind: str,
    meta: dict[str, Any],
    allowed_roots: list[Path],
    preserved_tids: set[str],
    preserved_sids: set[str],
) -> bool:
    """Surgically delete inserted rows from thread_history / memories / goals DBs."""
    db_path_raw = meta.get("db_path")
    if not db_path_raw or not Path(db_path_raw).is_file():
        return False
    db_path = assert_path_within_roots(Path(db_path_raw), allowed_roots)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    should_unlink = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        tables = set(table_names(conn))
        if db_kind == "thread_history":
            if "thread_turns" in tables:
                for item in meta.get("inserted_turns", []):
                    if item["owner_id"].lower() in preserved_tids or item["thread_id"].lower() in preserved_sids:
                        continue
                    conn.execute("DELETE FROM thread_turns WHERE thread_id = ? AND turn_id = ?", (item["thread_id"], item["turn_id"]))
            if "thread_items" in tables:
                for item in meta.get("inserted_items", []):
                    if item["owner_id"].lower() in preserved_tids or item["thread_id"].lower() in preserved_sids:
                        continue
                    conn.execute("DELETE FROM thread_items WHERE thread_id = ? AND turn_id = ? AND item_id = ?", (item["thread_id"], item["turn_id"], item["item_id"]))
            if "thread_realtime_items" in tables:
                for item in meta.get("inserted_realtime_items", []):
                    if item["owner_id"].lower() in preserved_tids or item["thread_id"].lower() in preserved_sids:
                        continue
                    conn.execute("DELETE FROM thread_realtime_items WHERE thread_id = ? AND item_id = ?", (item["thread_id"], item["item_id"]))
            if "thread_history_projection_state" in tables:
                for item in meta.get("inserted_projections", []):
                    if item["owner_id"].lower() in preserved_tids or item["thread_id"].lower() in preserved_sids:
                        continue
                    conn.execute("DELETE FROM thread_history_projection_state WHERE thread_id = ?", (item["thread_id"],))
                for item in meta.get("updated_projections", []):
                    if item["owner_id"].lower() in preserved_tids or item["thread_id"].lower() in preserved_sids:
                        continue
                    row = conn.execute(
                        "SELECT next_rollout_byte_offset, next_rollout_ordinal FROM thread_history_projection_state WHERE thread_id = ?",
                        (item["thread_id"],),
                    ).fetchone()
                    if row is not None and list(row) == item["after"]:
                        conn.execute(
                            "UPDATE thread_history_projection_state SET next_rollout_byte_offset = ?, next_rollout_ordinal = ? WHERE thread_id = ?",
                            (item["before"][0], item["before"][1], item["thread_id"]),
                        )
        elif db_kind == "memories":
            if "stage1_outputs" in tables:
                for tid in meta.get("inserted_stage1", []):
                    if tid.lower() not in preserved_tids:
                        conn.execute("DELETE FROM stage1_outputs WHERE lower(thread_id) = ?", (tid.lower(),))
        elif db_kind == "goals":
            if "thread_goal_continuation_deferrals" in tables:
                for tid in meta.get("inserted_deferrals", []):
                    if tid.lower() not in preserved_tids:
                        conn.execute("DELETE FROM thread_goal_continuation_deferrals WHERE lower(thread_id) = ?", (tid.lower(),))
            if "thread_goals" in tables:
                for tid in meta.get("inserted_goals", []):
                    if tid.lower() not in preserved_tids:
                        conn.execute("DELETE FROM thread_goals WHERE lower(thread_id) = ?", (tid.lower(),))

        for tbl, rows in meta.get("inserted_misc_rows", {}).items():
            if tbl not in tables:
                continue
            for item in rows:
                owner = str(item.get("thread_id", "")).lower()
                if owner and (owner in preserved_tids or owner in preserved_sids):
                    continue
                pk_cols, pk_vals = item["pk_cols"], item["pk_vals"]
                where = " AND ".join(f'"{c}" = ?' for c in pk_cols)
                conn.execute(f'DELETE FROM "{tbl}" WHERE {where}', pk_vals)

        if (chk := conn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            conn.rollback()
            raise MigrationError(f"{db_kind} DB integrity check failed during rollback: {chk}", code="rollback_integrity_failed")
        conn.commit()
        should_unlink = (not meta.get("existed_before", True)) and _all_user_tables_empty(conn)
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()

    return _unlink_empty_sqlite(db_path, allowed_roots) if should_unlink else False


def _merge_journal_phase_lists(journal: dict[str, Any]) -> dict[str, Any]:
    """Merge written_* and planned_* so rollback works even after a hard mid-apply crash."""
    files_by_path: dict[str, dict[str, Any]] = {}
    for entry in (*journal.get("planned_files", []), *journal.get("written_files", [])):
        files_by_path[entry["path"]] = entry

    dirs_set = list(dict.fromkeys([*journal.get("planned_dirs", []), *journal.get("written_dirs", [])]))

    jsonl_by_path: dict[str, dict[str, Any]] = {}
    for entry in (*journal.get("planned_jsonl_appends", []), *journal.get("written_jsonl_appends", [])):
        jsonl_by_path[entry["path"]] = entry

    catalog_meta = journal.get("written_catalog") or journal.get("planned_catalog") or {}

    sql_combined: dict[str, dict[str, Any]] = {}
    for kind in ("state", "thread_history", "memories", "goals"):
        w = journal.get("written_sqlite", {}).get(kind)
        p = journal.get("planned_sqlite", {}).get(kind)
        if w:
            sql_combined[kind] = w
        elif p:
            sql_combined[kind] = p

    # Backwards-compatibility: ensure fast-forward rollouts from state updated_threads are restored via file loop
    for tid, urec in sql_combined.get("state", {}).get("updated_threads", {}).items():
        for r_info in urec.get("updated_rollouts", []):
            rpath = r_info.get("path")
            if rpath and rpath not in files_by_path:
                files_by_path[rpath] = {
                    "path": rpath,
                    "sha256_after": r_info.get("sha256_after"),
                    "sha256_before": r_info.get("sha256_before"),
                    "owner_thread_id": tid,
                    "owner_project_id": None,
                    "existed_before": True,
                    "backup_rel_path": r_info.get("backup_rel_path"),
                }

    return {
        "files": list(files_by_path.values()),
        "dirs": dirs_set,
        "jsonl_appends": list(jsonl_by_path.values()),
        "catalog": catalog_meta,
        "sqlite": sql_combined,
    }


def _find_open_file_handles(
    jp: Path,
    *,
    ignore_self_fds: set[int] | None = None,
    writable_only: bool = True,
) -> tuple[list[tuple[int, int]], bool]:
    """Detect open file descriptors referencing jp's exact (st_dev, st_ino). Returns (handles, verified)."""
    skip_fds = ignore_self_fds or set()
    try:
        target_st = jp.stat()
    except OSError:
        return [], False
    target_key = (target_st.st_dev, target_st.st_ino)
    my_pid = os.getpid()

    if Path("/proc/self/fd").is_dir():
        found: list[tuple[int, int]] = []
        try:
            proc_entries = os.listdir("/proc")
        except OSError:
            return [], False
        for pid_str in proc_entries:
            if not pid_str.isdigit():
                continue
            pid = int(pid_str)
            fd_dir = f"/proc/{pid}/fd"
            try:
                fd_names = os.listdir(fd_dir)
            except OSError:
                continue
            for fd_str in fd_names:
                if not fd_str.isdigit():
                    continue
                fd_num = int(fd_str)
                if pid == my_pid and fd_num in skip_fds:
                    continue
                try:
                    fst = os.stat(f"{fd_dir}/{fd_str}")
                except OSError:
                    continue
                if (fst.st_dev, fst.st_ino) != target_key:
                    continue
                if writable_only:
                    is_writable = True
                    try:
                        with open(f"/proc/{pid}/fdinfo/{fd_str}", encoding="utf-8") as info_fh:
                            for line in info_fh:
                                if line.startswith("flags:"):
                                    flags = int(line.split(":", 1)[1].strip(), 8)
                                    is_writable = (flags & 0o3) in (1, 2)
                                    break
                    except (OSError, ValueError):
                        is_writable = True
                    if not is_writable:
                        continue
                found.append((pid, fd_num))
        return found, True

    if os.name != "nt" and shutil.which("lsof"):
        try:
            proc = subprocess.run(
                ["lsof", "-F", "pfa", "--", str(jp)],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except Exception:
            return [], False
        found_lsof: list[tuple[int, int]] = []
        cur_pid: int | None = None
        cur_fd: int | None = None
        for line in proc.stdout.splitlines():
            if not line:
                continue
            tag, val = line[0], line[1:]
            if tag == "p" and val.isdigit():
                cur_pid = int(val)
                cur_fd = None
            elif tag == "f":
                cur_fd = int(val) if val.isdigit() else None
            elif tag == "a" and cur_pid is not None and cur_fd is not None:
                if cur_pid == my_pid and cur_fd in skip_fds:
                    continue
                if writable_only and val not in {"w", "u"}:
                    continue
                found_lsof.append((cur_pid, cur_fd))
        return found_lsof, True

    return [], False


def _rollback_jsonl_file_same_inode(
    jp: Path,
    removable_counts: collections.Counter[str],
    *,
    existed_before: bool,
) -> tuple[str, dict[str, Any] | None]:
    """Remove only our appended JSONL lines without ever replacing the inode or harming live writers.

    If any live process holds a writable descriptor open on jp, defer cleanly without touching jp so
    every subsequent append on that surviving descriptor stays 100% visible at path jp.
    """
    pending_count = sum(removable_counts.values())
    writers, _ = _find_open_file_handles(jp, writable_only=True)
    if writers:
        return (
            "deferred",
            {
                "path": str(jp),
                "reason": "active_writer_open",
                "writer_pids": sorted({p for p, _ in writers}),
                "pending_line_count": pending_count,
            },
        )

    fh = jp.open("r+b")
    my_fd = fh.fileno()
    try:
        writers2, _ = _find_open_file_handles(jp, ignore_self_fds={my_fd}, writable_only=True)
        if writers2:
            return (
                "deferred",
                {
                    "path": str(jp),
                    "reason": "active_writer_open",
                    "writer_pids": sorted({p for p, _ in writers2}),
                    "pending_line_count": pending_count,
                },
            )

        for attempt in range(2):
            fh.seek(0)
            raw_bytes = fh.read()
            orig_size = len(raw_bytes)
            raw_lines = raw_bytes.splitlines(keepends=True)

            kept_rev: list[bytes] = []
            changed = False
            remaining = collections.Counter(removable_counts)
            for raw in reversed(raw_lines):
                s = raw.strip()
                if s:
                    digest = hashlib.sha256(s).hexdigest()
                    if remaining[digest] > 0:
                        remaining[digest] -= 1
                        changed = True
                        continue
                kept_rev.append(raw)
            if not changed:
                return "unchanged", None

            kept_bytes = b"".join(reversed(kept_rev))
            writers3, _ = _find_open_file_handles(jp, ignore_self_fds={my_fd}, writable_only=True)
            if writers3:
                return (
                    "deferred",
                    {
                        "path": str(jp),
                        "reason": "active_writer_open",
                        "writer_pids": sorted({p for p, _ in writers3}),
                        "pending_line_count": pending_count,
                    },
                )
            cur_size = os.fstat(my_fd).st_size
            if cur_size != orig_size:
                if attempt == 0:
                    continue
                return (
                    "deferred",
                    {
                        "path": str(jp),
                        "reason": "concurrent_writes_in_progress",
                        "writer_pids": [],
                        "pending_line_count": pending_count,
                    },
                )

            if not kept_bytes and not existed_before:
                any_handles, verified_any = _find_open_file_handles(
                    jp, ignore_self_fds={my_fd}, writable_only=False
                )
                if any_handles:
                    return (
                        "deferred",
                        {
                            "path": str(jp),
                            "reason": "active_handle_open",
                            "writer_pids": sorted({p for p, _ in any_handles}),
                            "pending_line_count": pending_count,
                        },
                    )
                if verified_any:
                    fh.close()
                    jp.unlink(missing_ok=True)
                    return "removed", None

            # Rewrite strictly IN-PLACE on the SAME inode (never os.replace!) so no open handle is ever orphaned.
            fh.seek(0)
            fh.write(kept_bytes)
            fh.truncate(len(kept_bytes))
            fh.flush()
            try:
                os.fsync(my_fd)
            except OSError:
                pass
            return "restored", None

        return (
            "deferred",
            {
                "path": str(jp),
                "reason": "concurrent_writes_in_progress",
                "writer_pids": [],
                "pending_line_count": pending_count,
            },
        )
    finally:
        if not fh.closed:
            fh.close()


def _execute_rollback_locked(
    bdir: Path,
    journal_path: Path,
    journal: dict[str, Any],
    allowed_roots: list[Path],
    *,
    final_status: str = "rolled_back",
) -> dict[str, Any]:
    data = _merge_journal_phase_lists(journal)
    state_meta = data["sqlite"].get("state", {})
    hist_meta = data["sqlite"].get("thread_history", {})

    preserved_tids, preserved_sids, threads_to_remove, post_migration_threads = _detect_preserved_threads(
        state_meta=state_meta, hist_meta=hist_meta, allowed_roots=allowed_roots
    )

    removed_threads, preserved_projects, unlinked_state = _rollback_state_db(
        bdir=bdir, state_meta=state_meta, allowed_roots=allowed_roots,
        preserved_tids=preserved_tids, threads_to_remove=threads_to_remove,
    )
    removed_files = int(unlinked_state)
    restored_files = 0
    preserved_files: list[str] = []

    for db_kind in ("thread_history", "memories", "goals"):
        meta = data["sqlite"].get(db_kind)
        if meta:
            if _rollback_aux_sqlite(
                db_kind=db_kind, meta=meta, allowed_roots=allowed_roots,
                preserved_tids=preserved_tids, preserved_sids=preserved_sids,
            ):
                removed_files += 1

    # Surgically remove only our unmodified added lines from session_index.jsonl / history.jsonl
    # without ever replacing their inode or dropping writes from a surviving open writer handle.
    deferred_jsonl: list[dict[str, Any]] = []
    for jentry in data["jsonl_appends"]:
        jp = assert_path_within_roots(Path(jentry["path"]), allowed_roots)
        if not jp.is_file():
            continue
        removable_counts = collections.Counter(
            ln["sha256"]
            for ln in jentry.get("lines", [])
            if not (ln.get("thread_id") and ln["thread_id"].lower() in preserved_tids)
        )
        if not removable_counts:
            continue
        outcome, defer_info = _rollback_jsonl_file_same_inode(
            jp, removable_counts, existed_before=bool(jentry.get("existed_before", True))
        )
        if outcome == "removed":
            removed_files += 1
        elif outcome == "restored":
            restored_files += 1
        elif outcome == "deferred" and defer_info is not None:
            deferred_jsonl.append(defer_info)

    # Surgically remove unmodified created files & restore unmodified replaced files
    for fentry in data["files"]:
        fp = assert_path_within_roots(Path(fentry["path"]), allowed_roots)
        owner_tid = str(fentry.get("owner_thread_id") or "").lower()
        owner_pid = fentry.get("owner_project_id")
        if owner_tid and owner_tid in preserved_tids:
            preserved_files.append(str(fp))
            continue
        if owner_pid and owner_pid in preserved_projects:
            preserved_files.append(str(fp))
            continue
        if not fp.is_file():
            continue
        cur_sha = sha256_file(fp)
        if fentry.get("sha256_before") and cur_sha == fentry.get("sha256_before"):
            continue
        if cur_sha != fentry.get("sha256_after"):
            preserved_files.append(str(fp))
            continue
        if fentry.get("existed_before") and fentry.get("backup_rel_path"):
            bk = _validated_backup_file(bdir, fentry["backup_rel_path"])
            write_bytes_atomic(fp, bk.read_bytes())
            restored_files += 1
        else:
            fp.unlink()
            removed_files += 1

    # Surgically clean catalog.json
    cat_meta = data["catalog"]
    if cat_meta and cat_meta.get("path"):
        cat_path = assert_path_within_roots(Path(cat_meta["path"]), allowed_roots)
        if cat_path.is_file():
            remove_pids = set(cat_meta.get("added_project_ids", [])) - preserved_projects
            if remove_pids:
                try:
                    cat_obj = json.loads(cat_path.read_text(encoding="utf-8"))
                except Exception:
                    cat_obj = None
                if isinstance(cat_obj, dict) and isinstance(cat_obj.get("projects"), list):
                    remaining = [p for p in cat_obj["projects"] if p.get("project_id") not in remove_pids]
                    if not remaining and not cat_meta.get("existed_before", False):
                        cat_path.unlink()
                        removed_files += 1
                    elif len(remaining) != len(cat_obj["projects"]):
                        cat_obj["projects"] = remaining
                        cat_obj["updated_at"] = utc_now_iso()
                        write_json_atomic(cat_path, cat_obj)
                        restored_files += 1

    # Remove newly created directories only if empty and within allowed_roots
    removed_dirs = 0
    for d in sorted((Path(x) for x in data["dirs"]), key=lambda p: len(p.parts), reverse=True):
        try:
            dp = assert_path_within_roots(d, allowed_roots)
        except MigrationError:
            continue
        if dp.is_dir() and not is_link_or_reparse(dp):
            try:
                dp.rmdir()
                removed_dirs += 1
            except OSError:
                pass

    effective_status = "partially_rolled_back" if deferred_jsonl else final_status
    journal["status"] = effective_status
    journal["deferred_jsonl_rollbacks"] = deferred_jsonl
    journal["updated_at"] = utc_now_iso()
    write_json_atomic(journal_path, journal)

    return {
        "ok": len(deferred_jsonl) == 0,
        "complete": len(deferred_jsonl) == 0,
        "status": effective_status,
        "action": "rollback",
        "backup_dir": str(bdir),
        "rolled_back_threads": removed_threads,
        "restored_files": restored_files,
        "removed_files": removed_files,
        "removed_dirs": removed_dirs,
        "preserved_modified_threads": sorted(preserved_tids),
        "preserved_post_migration_threads": sorted(post_migration_threads),
        "preserved_modified_files": sorted(preserved_files),
        "preserved_projects": sorted(preserved_projects),
        "deferred_jsonl_rollbacks": deferred_jsonl,
    }


def rollback_migration(backup_dir: Path) -> dict[str, Any]:
    """Safely roll back one migration without destroying post-migration user work."""
    bdir = backup_dir.expanduser().resolve()
    if is_link_or_reparse(bdir):
        raise MigrationError(f"Refusing to read symlink backup directory: {bdir}", code="unsafe_backup_path")
    journal_path = bdir / "journal.json"
    if not journal_path.is_file() or is_link_or_reparse(journal_path):
        raise MigrationError(f"Rollback journal not found: {journal_path}", code="journal_not_found")
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    if journal.get("schema") != JOURNAL_SCHEMA:
        raise MigrationError("Unsupported rollback journal schema", code="invalid_journal")

    allowed_roots = _validated_allowed_roots(bdir, journal)
    codex_home = Path(journal["target_codex_home"]).expanduser().resolve()
    with acquire_migration_lock(codex_home / ".sai-migrate.lock"):
        return _execute_rollback_locked(bdir, journal_path, journal, allowed_roots)


def recover_incomplete_journals_locked(codex_dst: Path) -> list[dict[str, Any]]:
    """Cleanly roll back any prior interrupted (`in_progress`/`failed`) apply journals under lock."""
    backups_root = codex_dst / "migration-backups"
    if not backups_root.is_dir() or is_link_or_reparse(backups_root):
        return []
    pending: list[tuple[int, str, str, Path, Path, dict[str, Any]]] = []
    for entry in backups_root.iterdir():
        if not entry.is_dir() or is_link_or_reparse(entry):
            continue
        jpath = entry / "journal.json"
        if not jpath.is_file() or is_link_or_reparse(jpath):
            continue
        try:
            journal = json.loads(jpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        if journal.get("schema") != JOURNAL_SCHEMA:
            continue
        if journal.get("status") not in {"in_progress", "failed"}:
            continue
        seq = journal.get("journal_seq")
        pending.append((seq if isinstance(seq, int) else 0, str(journal.get("created_at") or ""), entry.name, entry, jpath, journal))

    recovered: list[dict[str, Any]] = []
    for _, _, _, entry, jpath, journal in sorted(pending, key=lambda item: (item[0], item[1], item[2]), reverse=True):
        allowed_roots = _validated_allowed_roots(entry.resolve(), journal)
        res = _execute_rollback_locked(
            entry.resolve(), jpath, journal, allowed_roots, final_status="rolled_back_by_retry"
        )
        recovered.append({"backup_dir": str(entry.resolve()), "result": res})
    return recovered
