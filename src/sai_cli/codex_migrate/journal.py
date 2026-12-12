"""Write-ahead atomic journal, interrupted-run recovery, and surgical drift-safe rollback."""

from __future__ import annotations

import collections
import copy
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .common import (
    BUNDLE_SCHEMA,
    EXCL_SYS_TABLES,
    JOURNAL_SCHEMA,
    MigrationError,
    acquire_migration_lock,
    assert_path_within_roots,
    assert_safe_rel_path,
    classify_sqlite_db,
    copy_file_private_readonly,
    ensure_private_dir,
    is_link_or_reparse,
    is_migrated_copy_name,
    matching_migrated_copy,
    normalize_match_path,
    private_file_mode,
    sha256_file,
    sha256_stream,
    table_columns,
    table_names,
    utc_now_iso,
    write_bytes_atomic,
    write_json_atomic,
)

_OFFLINE_BOUNDARY_NOTICE = (
    "Native Codex does not provide a single whole-CODEX_HOME cross-process exclusive lock covering "
    "SQLite DBs, rollout transcripts, and JSONL indexes. Default in-place rollback is an offline "
    "recovery operation (stop all Codex processes first); active-writer detection is a best-effort "
    "safety guard rather than a shared mutual-exclusion lock. Use --restore-to <isolated_dir> "
    "whenever target CODEX_HOME cannot be guaranteed offline."
)

_ISOLATED_SNAPSHOT_BOUNDARY_NOTICE = (
    "Isolated-copy recovery captures a point-in-time read-only OS snapshot with zero writes to live "
    "CODEX_HOME. Any conversations created or updated on live CODEX_HOME after the snapshot will not "
    "appear in the isolated copy; before cutting over, stop all Codex processes and either inspect/export "
    "post-snapshot sessions from live CODEX_HOME or re-run offline in-place rollback while stopped."
)


class _SourceChangedDuringSnapshot(Exception):
    """Raised when live source files keep changing across read-only snapshot retries."""

    def __init__(self, path: Path, detail: str) -> None:
        super().__init__(detail)
        self.path = path
        self.detail = detail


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


def _is_committed_import(journal: dict[str, Any]) -> bool:
    return journal.get("status") == "completed" or (
        journal.get("status") == "deferred_target_active" and journal.get("deferred_from_status") in {None, "completed"}
    )


def _completed_imports(codex_dst: Path) -> list[dict[str, Any]]:
    """Read committed imports for this target in migration order."""
    backups_root = codex_dst / "migration-backups"
    if not backups_root.is_dir() or is_link_or_reparse(backups_root):
        return []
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
        if journal.get("schema") != JOURNAL_SCHEMA:
            continue
        if not _is_committed_import(journal):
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

    return [item[3] for item in sorted(entries, key=lambda item: item[:3])]


def load_migrated_thread_baselines(codex_dst: Path) -> dict[str, dict[str, Any]]:
    """Return latest committed migration baseline fingerprint per thread from completed journals."""
    baselines: dict[str, dict[str, Any]] = {}
    for journal in _completed_imports(codex_dst):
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


def _legacy_agent_manifests(journals: list[dict[str, Any]], bundle_paths: Sequence[Path]) -> dict[str, dict[str, str]]:
    """Only a matching original archive establishes the full set omitted by older v2 writers."""
    needed = {j["bundle_sha256"] for j in journals}
    manifests: dict[str, dict[str, str]] = {}
    candidates = [*bundle_paths, *(Path(j["bundle_path"]) for j in journals if j.get("bundle_path"))]
    for bundle in dict.fromkeys(candidates):
        if not needed:
            break
        if not bundle.is_file() or is_link_or_reparse(bundle):
            continue
        try:
            with bundle.open("rb") as stream:
                digest = sha256_stream(stream)
                if digest not in needed:
                    continue
                with zipfile.ZipFile(stream) as archive:
                    manifest = json.loads(archive.read("manifest.json"))
                if manifest["schema"] != BUNDLE_SCHEMA:
                    continue
                manifests[digest] = {assert_safe_rel_path(item["rel_path"]).as_posix(): item["sha256"]
                                     for item in manifest["files"] if item["scope"] == "agents_skills"}
                needed.remove(digest)
        except (OSError, zipfile.BadZipFile, KeyError, TypeError, ValueError):
            continue
    if needed:
        raise MigrationError("Incomplete legacy Agent file inventory. Supply the original ZIP(s) with "
                             f"--bundle for SHA-256: {', '.join(sorted(needed))}", code="incomplete_agent_file_evidence")
    return manifests


def codex_renames(codex_home: Path, *, only_digest: str | None = None) -> dict[str, dict[str, list[str]]]:
    """Keep the selected conflict names even when an import reused an earlier copy."""
    by_bundle: dict[str, dict[str, list[str]]] = {}
    for entry in _completed_imports(codex_home):
        digest = entry.get("bundle_sha256")
        if not digest or (only_digest and digest != only_digest):
            continue
        renamed = entry.get("codex_renames")
        if renamed is None:
            # Earlier journals recorded writes but omitted reused files.
            renamed = {}
            root = Path(entry["target_codex_home"])
            for record in entry.get("written_files", []):
                path = Path(record["path"])
                if not path.is_relative_to(root) or ".migrated-" not in path.name:
                    continue
                actual = path.relative_to(root)
                stem, _, tail = actual.name.rpartition(".migrated-")
                tag, _, suffix = tail.partition(".")
                if stem and tag.split("-")[0] == record["sha256_after"][:16]:
                    renamed[actual.with_name(stem + ("." + suffix if suffix else "")).as_posix()] = actual.as_posix()
        for name, actual in renamed.items():
            if not is_migrated_copy_name(Path(name), Path(actual)):
                raise MigrationError("Invalid Codex conflict destination", code="invalid_journal")
            paths = by_bundle.setdefault(digest, {}).setdefault(name, [])
            if actual not in paths:
                paths.append(actual)
    return by_bundle


def agent_file_evidence(
    codex_home: Path, skills_root: Path, *, bundle_paths: Sequence[Path] = (), only_digest: str | None = None,
    selected_journal: dict[str, Any] | None = None,
) -> dict[str, dict[str, list[str]]]:
    """Map original bundle members to the actual targets selected by imports in this scope."""
    journals = _completed_imports(codex_home)
    if (selected_journal and _is_committed_import(selected_journal)
            and not any(j.get("backup_id") == selected_journal.get("backup_id") for j in journals)):
        journals.append(selected_journal)
    scoped = [j for j in journals if j.get("target_agents_skills_dir") and
              Path(j["target_agents_skills_dir"]) == skills_root]
    if only_digest is None and any(not j.get("bundle_sha256") for j in scoped):
        raise MigrationError("A legacy Agent import has no source bundle digest to verify",
                             code="incomplete_agent_file_evidence")
    selected = [j for j in scoped if only_digest is None or j["bundle_sha256"] == only_digest]
    known_empty = {j["bundle_sha256"] for j in selected if j.get("agent_files") == {}}
    legacy = [j for j in selected if "agent_files" not in j and j["bundle_sha256"] not in known_empty]
    manifests = _legacy_agent_manifests(legacy, bundle_paths)
    written: dict[str, list[tuple[dict[str, Any], Path]]] = collections.defaultdict(list)
    if legacy:
        for j in scoped:
            for record in j.get("written_files", []):
                actual = Path(record["path"])
                if actual.is_relative_to(skills_root) and not (record.get("owner_project_id") or record.get("owner_thread_id")):
                    written[record["sha256_after"]].append((j, actual.relative_to(skills_root)))

    evidence: dict[str, dict[str, list[str]]] = {}
    for j in selected:
        digest = j["bundle_sha256"]
        members = evidence.setdefault(digest, {})
        if "agent_files" in j:
            if not isinstance(j["agent_files"], dict):
                raise MigrationError("Invalid managed Agent file inventory", code="invalid_journal")
            for name, actual in j["agent_files"].items():
                if not isinstance(name, str) or not isinstance(actual, str):
                    raise MigrationError("Invalid managed Agent file path", code="invalid_journal")
                source = assert_safe_rel_path(name)
                target = assert_safe_rel_path(actual)
                if source != target and not is_migrated_copy_name(Path(source), Path(target)):
                    raise MigrationError("Invalid target in the managed Agent file inventory", code="invalid_journal")
                locations = members.setdefault(source.as_posix(), [])
                if target.as_posix() not in locations:
                    locations.append(target.as_posix())
            continue

        if digest in known_empty:
            continue
        for name, expected in manifests[digest].items():
            source = Path(name)
            if source.parts[0] == ".system":
                continue
            locations = members.setdefault(name, [])
            records = [(owner, p) for owner, p in written[expected] if p == source or
                       (is_migrated_copy_name(source, p) and p.as_posix() not in manifests[digest])]
            matches = [p for owner, p in records if owner is j]
            if not matches:
                original = assert_path_within_roots(skills_root / source, [skills_root])
                if original.is_file() and sha256_file(original) == expected:
                    matches = [source]
                elif saved := matching_migrated_copy(original, expected):
                    matches = [saved.relative_to(skills_root)]
                else:
                    matches = [p for _, p in records]
            for path in matches:
                if path.as_posix() not in locations:
                    locations.append(path.as_posix())
    if only_digest is None:
        for digest, members in evidence.items():
            for name, locations in members.items():
                if not locations:
                    raise MigrationError(f"Cannot establish the imported location of {name!r} for {digest}",
                                         code="incomplete_agent_file_evidence")
    return evidence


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


def _detect_preserved_threads_locked(
    *,
    state_conn: sqlite3.Connection | None,
    hist_conn: sqlite3.Connection | None,
    state_meta: dict[str, Any],
    hist_meta: dict[str, Any],
    allowed_roots: list[Path],
) -> tuple[set[str], set[str], set[str], list[str]]:
    """Evaluate post-migration thread drift INSIDE active SQLite BEGIN IMMEDIATE write locks.

    Returns (preserved_thread_ids, preserved_segment_ids, threads_to_remove, post_migration_threads).
    """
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

    live_rows: dict[str, dict[str, Any]] = {}
    live_child_edges: dict[str, set[str]] = {}
    if state_conn is not None:
        tables = set(table_names(state_conn))
        if "threads" in tables:
            for row in state_conn.execute("SELECT * FROM threads"):
                rec = dict(row)
                tid = rec["id"].lower()
                live_rows[tid] = rec
                if tid not in inserted_threads and tid not in updated_threads:
                    post_migration_threads.append(tid)
        if "thread_spawn_edges" in tables:
            for parent_id, child_id in state_conn.execute(
                "SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"
            ):
                live_child_edges.setdefault(parent_id.lower(), set()).add(child_id.lower())

    live_turns_by_seg: dict[str, set[str]] = {}
    if hist_conn is not None and "thread_turns" in set(table_names(hist_conn)):
        for seg_id, turn_id in hist_conn.execute("SELECT thread_id, turn_id FROM thread_turns"):
            live_turns_by_seg.setdefault(str(seg_id).lower(), set()).add(str(turn_id))

    # Evaluate each inserted thread for post-migration drift
    for tid, rec in inserted_threads.items():
        seg_ids = [s.lower() for s in rec.get("segment_ids", [tid])]
        live = live_rows.get(tid)
        modified = False
        if live is not None:
            if thread_fingerprint(live) != rec.get("fingerprint"):
                modified = True
            for child_id in live_child_edges.get(tid, set()):
                if (tid, child_id) not in inserted_edges:
                    modified = True
                    break
        if not modified:
            for r_info in rec.get("rollout_files", []):
                rp = Path(r_info["path"])
                if rp.is_file():
                    assert_path_within_roots(rp, allowed_roots)
                    if sha256_file(rp) != r_info["sha256_after"]:
                        modified = True
                        break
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


def _stage_rollback_state_db_locked(
    *,
    conn: sqlite3.Connection,
    state_meta: dict[str, Any],
    preserved_tids: set[str],
    threads_to_remove: set[str],
) -> tuple[int, set[str]]:
    """Stage surgical state DB reverts inside an active BEGIN IMMEDIATE transaction (does not commit)."""
    removed_threads = 0
    preserved_projects: set[str] = set()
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
            conn.execute(
                "DELETE FROM thread_spawn_edges WHERE parent_thread_id = ? AND child_thread_id = ?",
                (parent_id, child_id),
            )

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
        raise MigrationError(f"State DB integrity check failed during rollback: {chk}", code="rollback_integrity_failed")
    if (fk := conn.execute("PRAGMA foreign_key_check").fetchall()):
        raise MigrationError(f"State DB foreign key check failed during rollback ({len(fk)} violations)", code="rollback_fk_failed")
    return removed_threads, preserved_projects


def _stage_rollback_aux_sqlite_locked(
    *,
    conn: sqlite3.Connection,
    db_kind: str,
    meta: dict[str, Any],
    preserved_tids: set[str],
    preserved_sids: set[str],
) -> None:
    """Stage surgical deletes on thread_history / memories / goals inside an active BEGIN IMMEDIATE transaction."""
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
        raise MigrationError(f"{db_kind} DB integrity check failed during rollback: {chk}", code="rollback_integrity_failed")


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


def _current_self_fd_map() -> dict[int, str]:
    """Map currently open self FD numbers to their targets, excluding transient opendir on /proc/self/fd."""
    my_pid = os.getpid()
    self_fd_dirs = {f"/proc/{my_pid}/fd", "/proc/self/fd", "/dev/fd"}
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        if not Path(fd_dir).is_dir():
            continue
        try:
            names = os.listdir(fd_dir)
        except OSError:
            continue
        result: dict[int, str] = {}
        for name in names:
            if not name.isdigit():
                continue
            try:
                target = os.readlink(f"{fd_dir}/{name}")
            except OSError:
                continue
            if target in self_fd_dirs:
                continue
            result[int(name)] = target
        return result
    return {}


def _new_self_fds_since(before: dict[int, str]) -> set[int]:
    return {fd for fd, tgt in _current_self_fd_map().items() if before.get(fd) != tgt}


def _collect_rollback_tracked_paths(data: dict[str, Any], allowed_roots: list[Path]) -> list[Path]:
    """Collect all validated paths touched by this journal (DBs + WAL/SHM, rollouts, JSONL, files, catalog)."""
    paths: list[Path] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        if not raw:
            return
        p = assert_path_within_roots(Path(raw), allowed_roots)
        s = str(p)
        if s not in seen:
            seen.add(s)
            paths.append(p)

    for kind in ("state", "thread_history", "memories", "goals"):
        meta = data["sqlite"].get(kind)
        if meta and meta.get("db_path"):
            _add(meta["db_path"])
            dbp = Path(meta["db_path"])
            for suf in ("-wal", "-shm", "-journal"):
                sc = dbp.with_name(dbp.name + suf)
                if sc.exists():
                    _add(str(sc))
    for jentry in data["jsonl_appends"]:
        _add(jentry.get("path"))
    for fentry in data["files"]:
        _add(fentry.get("path"))
    cat_meta = data["catalog"]
    if cat_meta and cat_meta.get("path"):
        _add(cat_meta["path"])
    return paths


def _check_target_quiescence(
    codex_home: Path,
    tracked_paths: list[Path],
    *,
    ignore_self_fds: set[int] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Unified quiescence check across CODEX_HOME (DB/WAL/SHM, rollouts, JSONL indexes, assets).

    Excludes only .sai-migrate.lock and migration-backups/. Returns (active_writers, verified).
    """
    codex_root = codex_home.expanduser().resolve()
    lock_path = codex_root / ".sai-migrate.lock"
    backups_root = codex_root / "migration-backups"
    skip_fds = ignore_self_fds or set()
    my_pid = os.getpid()

    lock_inode: tuple[int, int] | None = None
    try:
        lst = lock_path.stat()
        lock_inode = (lst.st_dev, lst.st_ino)
    except OSError:
        pass

    tracked_inodes: dict[tuple[int, int], str] = {}
    for tp in tracked_paths:
        try:
            st = tp.stat()
        except OSError:
            continue
        key = (st.st_dev, st.st_ino)
        if key != lock_inode:
            tracked_inodes[key] = str(tp)

    def _under_codex_target(raw_link: str) -> str | None:
        cleaned = raw_link[:-10] if raw_link.endswith(" (deleted)") else raw_link
        if not cleaned.startswith("/"):
            return None
        p = Path(cleaned)
        if p == lock_path:
            return None
        try:
            if p == backups_root or p.is_relative_to(backups_root):
                return None
            if p == codex_root or p.is_relative_to(codex_root):
                return cleaned
        except ValueError:
            return None
        return None

    if Path("/proc/self/fd").is_dir():
        active: list[dict[str, Any]] = []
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
                fd_path = f"{fd_dir}/{fd_str}"
                try:
                    link_target = os.readlink(fd_path)
                except OSError:
                    continue
                if not link_target.startswith("/"):
                    continue
                matched_path = _under_codex_target(link_target)
                if matched_path is None and tracked_inodes:
                    try:
                        fst = os.stat(fd_path)
                    except OSError:
                        continue
                    matched_path = tracked_inodes.get((fst.st_dev, fst.st_ino))
                if matched_path is None:
                    continue
                if lock_inode is not None:
                    try:
                        fst2 = os.stat(fd_path)
                        if (fst2.st_dev, fst2.st_ino) == lock_inode:
                            continue
                    except OSError:
                        pass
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
                active.append({"path": matched_path, "pid": pid, "fd": fd_num})
        return active, True

    if os.name != "nt" and shutil.which("lsof"):
        cmd = ["lsof", "-F", "pfan"]
        if codex_root.is_dir():
            cmd.extend(["+D", str(codex_root)])
        ext_paths = [str(p) for p in tracked_paths if p.exists() and not p.is_relative_to(codex_root)]
        if ext_paths:
            cmd.extend(["--", *ext_paths])
        if len(cmd) == 3:
            return [], True
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10)
        except Exception:
            return [], False
        active_lsof: list[dict[str, Any]] = []
        cur_pid: int | None = None
        cur_fd: int | None = None
        cur_access: str | None = None
        for line in proc.stdout.splitlines():
            if not line:
                continue
            tag, val = line[0], line[1:]
            if tag == "p" and val.isdigit():
                cur_pid, cur_fd, cur_access = int(val), None, None
            elif tag == "f":
                cur_fd = int(val) if val.isdigit() else None
                cur_access = None
            elif tag == "a":
                cur_access = val
            elif tag == "n" and cur_pid is not None and cur_fd is not None:
                if cur_pid == my_pid and cur_fd in skip_fds:
                    continue
                if cur_access not in {"w", "u"}:
                    continue
                if Path(val) == lock_path or Path(val).is_relative_to(backups_root):
                    continue
                active_lsof.append({"path": val, "pid": cur_pid, "fd": cur_fd})
        return active_lsof, True

    return [], False


def _rollback_jsonl_file_same_inode(
    jp: Path,
    removable_counts: collections.Counter[str],
    *,
    existed_before: bool,
    codex_home: Path | None = None,
    verify_quiescence: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """Rewrite a quiescent JSONL index in-place on the SAME inode (never os.replace)."""
    fh = jp.open("r+b")
    my_fd = fh.fileno()
    try:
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
            return "unchanged", []

        if verify_quiescence and codex_home is not None:
            late_writers, late_verified = _check_target_quiescence(codex_home, [jp], ignore_self_fds={my_fd})
            if late_writers or not late_verified or os.fstat(my_fd).st_size != orig_size:
                return "deferred", late_writers

        kept_bytes = b"".join(reversed(kept_rev))
        if not kept_bytes and not existed_before:
            fh.close()
            jp.unlink(missing_ok=True)
            return "removed", []

        fh.seek(0)
        fh.write(kept_bytes)
        fh.truncate(len(kept_bytes))
        fh.flush()
        try:
            os.fsync(my_fd)
        except OSError:
            pass
        return "restored", []
    finally:
        if not fh.closed:
            fh.close()


def _build_deferred_rollback_result(
    *,
    bdir: Path,
    journal_path: Path,
    journal: dict[str, Any],
    data: dict[str, Any],
    active_writers: list[dict[str, Any]],
    reason: str,
    preserve_status: bool = False,
    rolled_back_threads: int = 0,
    restored_files: int = 0,
    removed_files: int = 0,
    preserved_tids: set[str] | None = None,
    post_migration_threads: list[str] | None = None,
    preserved_files: list[str] | None = None,
    preserved_projects: set[str] | None = None,
    partial_db_rollback_committed: bool = False,
    extra_deferred_jsonl: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record unified rollback deferral and halt all remaining destructive operations."""
    jsonl_paths = {str(Path(j["path"]).resolve()) for j in data["jsonl_appends"] if j.get("path")}
    deferred_jsonl: list[dict[str, Any]] = list(extra_deferred_jsonl or [])
    seen_jsonl = {item["path"] for item in deferred_jsonl}
    by_jsonl: dict[str, list[int]] = collections.defaultdict(list)
    for w in active_writers:
        try:
            w_res = str(Path(w["path"]).resolve())
        except OSError:
            w_res = w["path"]
        if w_res in jsonl_paths:
            by_jsonl[w_res].append(w["pid"])
    for jp_str, pids in sorted(by_jsonl.items()):
        if jp_str not in seen_jsonl:
            deferred_jsonl.append({"path": jp_str, "reason": reason, "writer_pids": sorted(set(pids))})

    if not preserve_status:
        if journal.get("status") != "deferred_target_active":
            journal["deferred_from_status"] = journal.get("status")
        journal["status"] = "deferred_target_active"
        journal["deferred_reason"] = reason
        journal["active_writers"] = active_writers
        journal["deferred_jsonl_rollbacks"] = deferred_jsonl
        journal["partial_db_rollback_committed"] = partial_db_rollback_committed
        journal["updated_at"] = utc_now_iso()
        write_json_atomic(journal_path, journal)

    return {
        "ok": False,
        "complete": False,
        "status": "deferred_target_active",
        "recovery_mode": "offline_in_place",
        "live_target_modified": partial_db_rollback_committed or restored_files > 0 or removed_files > 0,
        "partial_db_rollback_committed": partial_db_rollback_committed,
        "offline_boundary": _OFFLINE_BOUNDARY_NOTICE,
        "recommended_safe_alternative": f"sai migrate codex rollback {bdir} --restore-to <isolated_dir>",
        "action": "rollback",
        "backup_dir": str(bdir),
        "rolled_back_threads": rolled_back_threads,
        "restored_files": restored_files,
        "removed_files": removed_files,
        "removed_dirs": 0,
        "preserved_modified_threads": sorted(preserved_tids or set()),
        "preserved_post_migration_threads": sorted(post_migration_threads or []),
        "preserved_modified_files": sorted(preserved_files or []),
        "preserved_projects": sorted(preserved_projects or set()),
        "deferred_reason": reason,
        "active_writers": active_writers,
        "deferred_jsonl_rollbacks": deferred_jsonl,
    }


def _execute_rollback_locked(
    bdir: Path,
    journal_path: Path,
    journal: dict[str, Any],
    allowed_roots: list[Path],
    *,
    final_status: str = "rolled_back",
    preserve_status_on_defer: bool = False,
) -> dict[str, Any]:
    codex_home = Path(journal["target_codex_home"]).expanduser().resolve()
    data = _merge_journal_phase_lists(journal)
    tracked_paths = _collect_rollback_tracked_paths(data, allowed_roots)

    # 1. Unified pre-flight quiescence boundary across CODEX_HOME (DB/WAL/SHM, rollouts, JSONL, assets)
    active_writers, verified = _check_target_quiescence(codex_home, tracked_paths)
    if active_writers or not verified:
        return _build_deferred_rollback_result(
            bdir=bdir,
            journal_path=journal_path,
            journal=journal,
            data=data,
            active_writers=active_writers,
            reason="active_writer_open" if active_writers else "quiescence_unverifiable",
            preserve_status=preserve_status_on_defer,
        )

    state_meta = data["sqlite"].get("state", {})
    hist_meta = data["sqlite"].get("thread_history", {})

    # 2. Acquire SQLite BEGIN IMMEDIATE write locks in canonical order BEFORE deciding preservation or deleting!
    db_conns: dict[str, tuple[sqlite3.Connection, Path, dict[str, Any]]] = {}
    pre_db_fds = _current_self_fd_map()
    try:
        for kind in ("state", "thread_history", "memories", "goals"):
            meta = data["sqlite"].get(kind)
            db_raw = meta.get("db_path") if meta else None
            if not db_raw or not Path(db_raw).is_file():
                continue
            db_path = assert_path_within_roots(Path(db_raw), allowed_roots)
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            if kind == "state":
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = OFF")
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                conn.close()
                for c, _, _ in db_conns.values():
                    try:
                        c.rollback()
                    except sqlite3.Error:
                        pass
                    c.close()
                return _build_deferred_rollback_result(
                    bdir=bdir,
                    journal_path=journal_path,
                    journal=journal,
                    data=data,
                    active_writers=[{"path": str(db_path), "pid": 0, "fd": -1}],
                    reason="active_writer_open",
                    preserve_status=preserve_status_on_defer,
                )
            db_conns[kind] = (conn, db_path, meta)

        self_db_fds = _new_self_fds_since(pre_db_fds)

        # 3. Re-verify target quiescence WHILE holding both .sai-migrate.lock and all SQLite write locks!
        active_locked, verified_locked = _check_target_quiescence(
            codex_home, tracked_paths, ignore_self_fds=self_db_fds
        )
        if active_locked or not verified_locked:
            for c, _, _ in db_conns.values():
                try:
                    c.rollback()
                except sqlite3.Error:
                    pass
                c.close()
            db_conns.clear()
            return _build_deferred_rollback_result(
                bdir=bdir,
                journal_path=journal_path,
                journal=journal,
                data=data,
                active_writers=active_locked,
                reason="active_writer_open" if active_locked else "quiescence_unverifiable",
                preserve_status=preserve_status_on_defer,
            )

        # 4. Evaluate preservation INSIDE SQLite BEGIN IMMEDIATE write locks (zero check-vs-delete race!)
        state_conn = db_conns["state"][0] if "state" in db_conns else None
        hist_conn = db_conns["thread_history"][0] if "thread_history" in db_conns else None
        preserved_tids, preserved_sids, threads_to_remove, post_migration_threads = (
            _detect_preserved_threads_locked(
                state_conn=state_conn,
                hist_conn=hist_conn,
                state_meta=state_meta,
                hist_meta=hist_meta,
                allowed_roots=allowed_roots,
            )
        )

        # 5. Stage all SQLite reverts & run integrity/FK checks while still uncommitted
        removed_threads = 0
        preserved_projects: set[str] = set()
        if state_conn is not None:
            removed_threads, preserved_projects = _stage_rollback_state_db_locked(
                conn=state_conn,
                state_meta=state_meta,
                preserved_tids=preserved_tids,
                threads_to_remove=threads_to_remove,
            )
        for kind in ("thread_history", "memories", "goals"):
            if kind in db_conns:
                _stage_rollback_aux_sqlite_locked(
                    conn=db_conns[kind][0],
                    db_kind=kind,
                    meta=db_conns[kind][2],
                    preserved_tids=preserved_tids,
                    preserved_sids=preserved_sids,
                )

        # 6. Final pre-commit quiescence verification: if any active writer appeared, roll back ALL DBs cleanly!
        # Recompute self_db_fds so rollback-journal/wal FDs opened by our own SQLite writes in step 5 are excluded.
        self_db_fds = _new_self_fds_since(pre_db_fds)
        active_pre_commit, verified_pre_commit = _check_target_quiescence(
            codex_home, tracked_paths, ignore_self_fds=self_db_fds
        )
        if active_pre_commit or not verified_pre_commit:
            for c, _, _ in db_conns.values():
                try:
                    c.rollback()
                except sqlite3.Error:
                    pass
                c.close()
            db_conns.clear()
            return _build_deferred_rollback_result(
                bdir=bdir,
                journal_path=journal_path,
                journal=journal,
                data=data,
                active_writers=active_pre_commit,
                reason="active_writer_open" if active_pre_commit else "quiescence_unverifiable",
                preserve_status=preserve_status_on_defer,
            )

        # 7. Commit all SQLite DBs and identify newly-created empty DBs to unlink
        empty_dbs_to_unlink: list[Path] = []
        for _, (conn, db_path, meta) in db_conns.items():
            conn.commit()
            if (not meta.get("existed_before", True)) and _all_user_tables_empty(conn):
                empty_dbs_to_unlink.append(db_path)
    except Exception:
        for c, _, _ in db_conns.values():
            try:
                c.rollback()
            except sqlite3.Error:
                pass
        raise
    finally:
        for c, _, _ in db_conns.values():
            try:
                c.close()
            except sqlite3.Error:
                pass

    removed_files = 0
    for db_path in empty_dbs_to_unlink:
        if _unlink_empty_sqlite(db_path, allowed_roots):
            removed_files += 1
    restored_files = 0
    preserved_files: list[str] = []

    # 8. Surgically clean quiescent JSONL indexes in-place on the SAME inode (never os.replace!).
    # CRITICAL: If any late writer is detected during JSONL cleanup, IMMEDIATELY HALT before Step 9
    # so zero rollout files or assets are ever unlinked after deferral is triggered!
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
        outcome, writers_found = _rollback_jsonl_file_same_inode(
            jp,
            removable_counts,
            existed_before=bool(jentry.get("existed_before", True)),
            codex_home=codex_home,
            verify_quiescence=True,
        )
        if outcome == "removed":
            removed_files += 1
        elif outcome == "restored":
            restored_files += 1
        elif outcome == "deferred":
            reason = "active_writer_open" if writers_found else "concurrent_writes_in_progress"
            return _build_deferred_rollback_result(
                bdir=bdir,
                journal_path=journal_path,
                journal=journal,
                data=data,
                active_writers=writers_found,
                reason=reason,
                preserve_status=preserve_status_on_defer,
                rolled_back_threads=removed_threads,
                restored_files=restored_files,
                removed_files=removed_files,
                preserved_tids=preserved_tids,
                post_migration_threads=post_migration_threads,
                preserved_files=preserved_files,
                preserved_projects=preserved_projects,
                partial_db_rollback_committed=True,
                extra_deferred_jsonl=[
                    {
                        "path": str(jp),
                        "reason": reason,
                        "writer_pids": sorted({w["pid"] for w in writers_found}),
                    }
                ],
            )

    # 9. Re-verify quiescence immediately before any destructive file deletion; abort cleanly if active!
    active_pre_files, verified_pre_files = _check_target_quiescence(codex_home, tracked_paths)
    if active_pre_files or not verified_pre_files:
        return _build_deferred_rollback_result(
            bdir=bdir,
            journal_path=journal_path,
            journal=journal,
            data=data,
            active_writers=active_pre_files,
            reason="active_writer_open" if active_pre_files else "quiescence_unverifiable",
            preserve_status=preserve_status_on_defer,
            rolled_back_threads=removed_threads,
            restored_files=restored_files,
            removed_files=removed_files,
            preserved_tids=preserved_tids,
            post_migration_threads=post_migration_threads,
            preserved_files=preserved_files,
            preserved_projects=preserved_projects,
            partial_db_rollback_committed=True,
        )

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

    # 10. Surgically clean catalog.json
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

    # 11. Remove newly created directories only if empty and within allowed_roots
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

    journal["status"] = final_status
    journal.pop("deferred_from_status", None)
    journal["deferred_reason"] = None
    journal["active_writers"] = []
    journal["deferred_jsonl_rollbacks"] = []
    journal["partial_db_rollback_committed"] = False
    journal["updated_at"] = utc_now_iso()
    write_json_atomic(journal_path, journal)

    return {
        "ok": True,
        "complete": True,
        "status": final_status,
        "recovery_mode": "offline_in_place",
        "live_target_modified": True,
        "partial_db_rollback_committed": False,
        "offline_boundary": _OFFLINE_BOUNDARY_NOTICE,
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
        "deferred_reason": None,
        "active_writers": [],
        "deferred_jsonl_rollbacks": [],
    }


def _validate_isolated_restore_root(restore_to: Path, live_roots: list[Path]) -> Path:
    expanded = restore_to.expanduser()
    if os.path.lexists(expanded) and is_link_or_reparse(expanded):
        raise MigrationError(f"Refusing symlink/junction --restore-to path: {restore_to}", code="unsafe_restore_target")
    resolved = expanded.resolve()
    for lr in live_roots:
        lr_res = lr.expanduser().resolve()
        if resolved == lr_res or resolved.is_relative_to(lr_res) or lr_res.is_relative_to(resolved):
            raise MigrationError(
                f"--restore-to target ({resolved}) must be isolated from live migration root ({lr_res})",
                code="unsafe_restore_target",
            )
    if resolved.exists():
        if not resolved.is_dir():
            raise MigrationError(f"--restore-to path is not a directory: {resolved}", code="restore_target_not_empty")
        if any(resolved.iterdir()):
            raise MigrationError(f"--restore-to directory must be empty: {resolved}", code="restore_target_not_empty")
    return resolved


def _stat_file_signature(path: Path) -> tuple[int, int, int] | None:
    if not path.is_file() or is_link_or_reparse(path):
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _sqlite_family_meta(src_db: Path) -> tuple[dict[str, tuple[int, int, int, str]], tuple[int, int, int] | None]:
    """Read-only OS stat+hash signature for src_db + existing -wal/-journal (and stat of -shm). Never opens SQLite."""
    files_meta: dict[str, tuple[int, int, int, str]] = {}
    for suf in ("", "-wal", "-journal"):
        p = src_db if not suf else src_db.with_name(src_db.name + suf)
        sig = _stat_file_signature(p)
        if sig is not None:
            files_meta[suf] = (*sig, sha256_file(p))
    shm_sig = _stat_file_signature(src_db.with_name(src_db.name + "-shm"))
    return files_meta, shm_sig


def _snapshot_sqlite_pure_os_readonly(
    src_db: Path,
    dst_db: Path,
    *,
    staging_root: Path,
    is_state_db: bool,
    max_attempts: int = 3,
) -> int:
    """Copy a SQLite DB (including any active -wal/-journal) using ONLY OS read-only open('rb') on source.

    NEVER calls sqlite3.connect() on the source directory, so cleanly closed WAL-mode databases will
    never have -wal/-shm sidecars created in source. Recovers and checkpoints WAL inside private 0700
    staging, validates integrity_check (+ foreign_key_check), and writes dst_db with strict 0600 mode.
    """
    last_err = "source database changed during snapshot"
    for attempt in range(max_attempts):
        attempt_dir = staging_root / f"db-{src_db.name}-{attempt}"
        try:
            before_files, before_shm = _sqlite_family_meta(src_db)
            if "" not in before_files:
                raise FileNotFoundError(f"Source SQLite disappeared during snapshot: {src_db}")

            if attempt_dir.exists():
                shutil.rmtree(attempt_dir, ignore_errors=True)
            ensure_private_dir(attempt_dir)

            copied_hashes: dict[str, str] = {}
            for suf in ("", "-wal", "-journal"):
                if suf not in before_files:
                    continue
                sp = src_db if not suf else src_db.with_name(src_db.name + suf)
                dp = attempt_dir / sp.name
                _, digest = copy_file_private_readonly(sp, dp, mode=0o600)
                copied_hashes[suf] = digest

            after_files, after_shm = _sqlite_family_meta(src_db)
            stable = (
                before_files == after_files
                and before_shm == after_shm
                and all(copied_hashes.get(suf) == before_files[suf][3] for suf in before_files)
            )
            if not stable:
                last_err = f"Source SQLite family mutated during read-only copy: {src_db.name}"
                shutil.rmtree(attempt_dir, ignore_errors=True)
                if attempt + 1 < max_attempts:
                    time.sleep(0.05)
                continue

            # Recover & checkpoint strictly inside our private 0700 staging dir (never touching source!)
            staged_db = attempt_dir / src_db.name
            conn = sqlite3.connect(str(staged_db), timeout=30.0)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("PRAGMA journal_mode=DELETE")
                chk = conn.execute("PRAGMA integrity_check").fetchone()[0]
                if chk != "ok":
                    raise sqlite3.DatabaseError(f"integrity_check failed: {chk}")
                if is_state_db:
                    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
                    if fk:
                        raise sqlite3.DatabaseError(f"foreign_key_check failed ({len(fk)} violations)")
            finally:
                conn.close()

            for suf in ("-wal", "-shm", "-journal"):
                staged_db.with_name(staged_db.name + suf).unlink(missing_ok=True)
            if os.name != "nt":
                os.chmod(staged_db, 0o600)
            ensure_private_dir(dst_db.parent)
            os.replace(staged_db, dst_db)
            if os.name != "nt":
                os.chmod(dst_db, 0o600)
            shutil.rmtree(attempt_dir, ignore_errors=True)
            return dst_db.stat().st_size
        except (OSError, sqlite3.DatabaseError) as exc:
            last_err = str(exc)
            shutil.rmtree(attempt_dir, ignore_errors=True)
            if attempt + 1 < max_attempts:
                time.sleep(0.05)

    raise _SourceChangedDuringSnapshot(src_db, last_err)


def _copy_file_stable_private(src_f: Path, dst_f: Path, *, max_attempts: int = 3) -> int:
    """Pure OS read-only copy preserving owner exec bit as (mode & 0700) | 0600, verifying source stability."""
    last_err = f"Source file kept changing during snapshot: {src_f}"
    for attempt in range(max_attempts):
        try:
            before = _stat_file_signature(src_f)
            if before is None:
                raise FileNotFoundError(f"Source file disappeared during snapshot: {src_f}")
            copied, _ = copy_file_private_readonly(src_f, dst_f)
            after = _stat_file_signature(src_f)
            if before == after:
                return copied
            last_err = f"Source file mutated during snapshot: {src_f}"
        except OSError as exc:
            last_err = str(exc)
        dst_f.unlink(missing_ok=True)
        if attempt + 1 < max_attempts:
            time.sleep(0.05)
    raise _SourceChangedDuringSnapshot(src_f, last_err)


def _copy_dir_readonly(
    src_root: Path,
    dst_root: Path,
    *,
    staging_root: Path,
    skip_top_names: set[str] | None = None,
    skip_roots: set[Path] | None = None,
    snapshot_dbs: bool = False,
) -> int:
    """Strictly read-only OS-level copy of src_root into dst_root with explicit 0700/0600(0700) modes."""
    skip_names = skip_top_names or set()
    copied_bytes = 0
    ensure_private_dir(dst_root)
    if not src_root.is_dir():
        return 0
    for dirpath, dirnames, filenames in os.walk(src_root, topdown=True, followlinks=False):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(src_root)
        ensure_private_dir(dst_root / rel_dir)
        kept_dirs: list[str] = []
        for dname in dirnames:
            if rel_dir == Path(".") and dname in skip_names:
                continue
            cand = cur / dname
            if (skip_roots and cand in skip_roots) or is_link_or_reparse(cand):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            if rel_dir == Path(".") and fname in skip_names:
                continue
            if snapshot_dbs and fname.endswith(("-wal", "-shm", "-journal")):
                continue
            src_f = cur / fname
            if (skip_roots and src_f in skip_roots) or is_link_or_reparse(src_f) or not src_f.is_file():
                continue
            dst_f = dst_root / rel_dir / fname
            db_kind = classify_sqlite_db(fname) if snapshot_dbs else None
            if snapshot_dbs and (db_kind is not None or fname.lower().endswith(".sqlite")):
                copied_bytes += _snapshot_sqlite_pure_os_readonly(
                    src_f,
                    dst_f,
                    staging_root=staging_root,
                    is_state_db=(db_kind == "state"),
                )
            else:
                copied_bytes += _copy_file_stable_private(src_f, dst_f)
    return copied_bytes


def _verify_isolated_copy_internal(
    *,
    restore_root: Path,
    iso_codex: Path,
    live_codex: Path,
) -> dict[str, Any]:
    """Self-verify isolated copy strictly inside restore_root without ever reading live_codex."""
    issues: list[str] = []
    verified_dbs = 0
    verified_rollouts = 0
    verified_attachments = 0

    def _map_managed_codex_path(raw: str) -> Path | None:
        p = Path(raw).expanduser()
        for prefix in (live_codex, iso_codex):
            try:
                rel = p.relative_to(prefix)
                return iso_codex / rel
            except ValueError:
                continue
        return None

    for db_p in sorted(iso_codex.iterdir()):
        if not db_p.is_file():
            continue
        kind = classify_sqlite_db(db_p.name)
        if not kind:
            continue
        conn = sqlite3.connect(db_p.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            chk = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if chk != "ok":
                issues.append(f"{db_p.name}: integrity_check returned {chk}")
            if kind == "state":
                fk = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk:
                    issues.append(f"{db_p.name}: {len(fk)} foreign key violations")
                stables = set(table_names(conn))
                if "threads" in stables:
                    for row in conn.execute("SELECT id, rollout_path FROM threads"):
                        rp_raw = str(row["rollout_path"] or "")
                        mapped = _map_managed_codex_path(rp_raw)
                        if mapped is None or (not mapped.is_file() and not Path(str(mapped) + ".zst").is_file()):
                            issues.append(f"Isolated copy missing rollout for thread {row['id']}: {rp_raw}")
                        else:
                            verified_rollouts += 1
                if "thread_attachments" in stables and "payload" in set(table_columns(conn, "thread_attachments")):
                    for (payload_raw,) in conn.execute("SELECT payload FROM thread_attachments"):
                        if not isinstance(payload_raw, str):
                            continue
                        try:
                            obj = json.loads(payload_raw)
                        except Exception:
                            continue
                        if isinstance(obj, dict) and isinstance(obj.get("path"), str):
                            mapped_att = _map_managed_codex_path(obj["path"])
                            if mapped_att is not None:
                                if not mapped_att.is_file():
                                    issues.append(f"Isolated copy missing attachment: {obj['path']}")
                                else:
                                    verified_attachments += 1
            verified_dbs += 1
        finally:
            conn.close()

    if os.name != "nt":
        for p in [restore_root, *restore_root.rglob("*")]:
            if is_link_or_reparse(p):
                continue
            mode = stat.S_IMODE(p.stat().st_mode)
            if mode & 0o077:
                issues.append(f"Non-private permissions {oct(mode)} on {p}")

    return {
        "ok": len(issues) == 0,
        "verified_dbs": verified_dbs,
        "verified_rollouts": verified_rollouts,
        "verified_attachments": verified_attachments,
        "issues": issues,
    }


def _cleanup_failed_restore_root(restore_root: Path, *, existed_before: bool) -> None:
    if not restore_root.exists():
        return
    if not existed_before:
        shutil.rmtree(restore_root, ignore_errors=True)
        return
    for child in list(restore_root.iterdir()):
        if child.is_dir() and not is_link_or_reparse(child):
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _rollback_to_isolated_copy(
    *,
    bdir: Path,
    journal: dict[str, Any],
    allowed_roots: list[Path],
    restore_to: Path,
    bundle_paths: Sequence[Path],
) -> dict[str, Any]:
    """Build a verified rolled-back copy inside restore_to with strictly ZERO mutations to live CODEX_HOME."""
    live_codex = Path(journal["target_codex_home"]).expanduser().resolve()
    live_home = live_codex.parent
    live_agents = (
        assert_path_within_roots(Path(journal["target_agents_skills_dir"]), allowed_roots)
        if isinstance(journal.get("target_agents_skills_dir"), str) and journal.get("target_agents_skills_dir")
        else None
    )
    live_proj = (
        assert_path_within_roots(Path(journal["project_root"]), allowed_roots)
        if isinstance(journal.get("project_root"), str) and journal.get("project_root")
        else None
    )

    all_live_roots = [live_codex, *allowed_roots]
    if live_agents is not None:
        all_live_roots.append(live_agents)
    if live_proj is not None:
        all_live_roots.append(live_proj)
    restore_root = _validate_isolated_restore_root(restore_to, all_live_roots)
    existed_before_restore = restore_root.exists()
    try:
        agent_files = (agent_file_evidence(live_codex, live_agents, bundle_paths=bundle_paths, selected_journal=journal)
                       if live_agents is not None else {})
        return _build_isolated_copy_rollback(
            bdir=bdir,
            journal=journal,
            allowed_roots=allowed_roots,
            agent_files=agent_files,
            restore_root=restore_root,
            live_codex=live_codex,
            live_home=live_home,
            live_agents=live_agents,
            live_proj=live_proj,
        )
    except _SourceChangedDuringSnapshot as exc:
        _cleanup_failed_restore_root(restore_root, existed_before=existed_before_restore)
        return {
            "ok": False,
            "complete": False,
            "status": "deferred_source_changed",
            "recovery_mode": "isolated_copy",
            "live_target_modified": False,
            "partial_db_rollback_committed": False,
            "offline_boundary": _OFFLINE_BOUNDARY_NOTICE,
            "snapshot_consistency_boundary": _ISOLATED_SNAPSHOT_BOUNDARY_NOTICE,
            "action": "rollback",
            "backup_dir": str(bdir),
            "restore_to": str(restore_root),
            "restored_codex_home": None,
            "rolled_back_threads": 0,
            "restored_files": 0,
            "removed_files": 0,
            "removed_dirs": 0,
            "preserved_modified_threads": [],
            "preserved_post_migration_threads": [],
            "preserved_modified_files": [],
            "preserved_projects": [],
            "deferred_reason": "source_changed_during_snapshot",
            "deferred_detail": exc.detail,
            "active_writers": [{"path": str(exc.path), "pid": 0, "fd": -1}],
            "deferred_jsonl_rollbacks": [],
        }
    except Exception:
        _cleanup_failed_restore_root(restore_root, existed_before=existed_before_restore)
        raise


def _build_isolated_copy_rollback(
    *,
    bdir: Path,
    journal: dict[str, Any],
    allowed_roots: list[Path],
    agent_files: dict[str, dict[str, list[str]]],
    restore_root: Path,
    live_codex: Path,
    live_home: Path,
    live_agents: Path | None,
    live_proj: Path | None,
) -> dict[str, Any]:
    data = _merge_journal_phase_lists(journal)
    iso_codex = restore_root / "codex"
    iso_agents = restore_root / "agents_skills"
    iso_proj = restore_root / "projects"
    staging_root = restore_root / ".staging-snapshot"

    root_pairs: list[tuple[Path, Path]] = [(live_codex, iso_codex)]
    if live_agents is not None and live_agents != live_codex:
        root_pairs.append((live_agents, iso_agents))
    if live_proj is not None and live_proj not in {live_codex, live_agents}:
        root_pairs.append((live_proj, iso_proj))
    extra_idx = 0
    for ar in allowed_roots:
        ar_res = ar.expanduser().resolve()
        if any(ar_res == lr or ar_res.is_relative_to(lr) for lr, _ in root_pairs):
            continue
        root_pairs.append((ar_res, restore_root / f"extra_{extra_idx}"))
        extra_idx += 1
    root_pairs.sort(key=lambda pair: len(pair[0].parts), reverse=True)

    iso_allowed = [restore_root]
    destinations = dict(root_pairs)
    iso_agents = destinations.get(live_agents, iso_agents)
    iso_proj = destinations.get(live_proj, iso_proj)

    def _map_to_iso(raw_path: str | None, *, allow_unmapped: bool = False) -> str | None:
        if not raw_path:
            return None
        p = Path(raw_path).expanduser().resolve()
        for lr, ir in root_pairs:
            if p == lr or p.is_relative_to(lr):
                mapped = ir / p.relative_to(lr)
                assert_path_within_roots(mapped, iso_allowed)
                return str(mapped)
        if allow_unmapped:
            return None
        raise MigrationError(f"Cannot map path outside authorized live roots: {raw_path}", code="unsafe_path")

    # 1. Strictly read-only OS-level snapshot of live CODEX_HOME (zero sqlite3.connect on source, strict 0700/0600!)
    ensure_private_dir(restore_root)
    ensure_private_dir(staging_root)
    try:
        copied_bytes = 0
        snapshot_roots = set(allowed_roots)
        project_dirs = {live_proj} if live_proj is not None else set()
        non_codex_files = {Path(f["path"]) for f in data["files"] if f.get("path")}
        if data["catalog"].get("path"):
            non_codex_files.add(Path(data["catalog"]["path"]))

        # Snapshot the catalog before selecting its indexes. An incremental
        # journal only contains files it changed and omits earlier imports.
        if live_proj is not None and (live_proj / "catalog.json").is_file():
            src_catalog = assert_path_within_roots(live_proj / "catalog.json", allowed_roots)
            dst_catalog = iso_proj / "catalog.json"
            copied_bytes += _copy_file_stable_private(src_catalog, dst_catalog)
            non_codex_files.discard(src_catalog)
            projects = json.loads(dst_catalog.read_text(encoding="utf-8")).get("projects", [])
            for project in projects:
                workspace = Path(project["cloud_workspace"])
                project_dirs.add(workspace)
                project_dirs.update(Path(p) for p in project.get("target_roots", []))
                project_dirs.update(Path(dataset["path"]) for dataset in project.get("datasets", [])
                                    if dataset.get("path"))
                if any(workspace.is_relative_to(root) for root in allowed_roots):
                    non_codex_files.add(workspace / "DATA-LOCATIONS.md")
        snapshot_roots.update(project_dirs)

        copied_bytes += _copy_dir_readonly(
            live_codex,
            iso_codex,
            staging_root=staging_root,
            skip_top_names={"migration-backups", ".sai-migrate.lock"},
            skip_roots=snapshot_roots,
            snapshot_dbs=True,
        )

        if live_agents is not None:
            non_codex_files.update(live_agents / actual for members in agent_files.values()
                                   for locations in members.values() for actual in locations)
        for src_f in non_codex_files:
            src_f = assert_path_within_roots(src_f, allowed_roots)
            dst_f = Path(_map_to_iso(str(src_f)))
            if src_f.is_file() and not dst_f.exists():
                copied_bytes += _copy_file_stable_private(src_f, dst_f)
        agents_copied = iso_agents.is_dir()
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

    # 2. Build remapped in-memory journal view targeting ONLY paths inside restore_root
    iso_data = copy.deepcopy(data)
    for kind, meta in iso_data["sqlite"].items():
        if meta.get("db_path"):
            meta["db_path"] = _map_to_iso(meta["db_path"])
        if kind == "state":
            for rec in meta.get("inserted_threads", {}).values():
                for rf in rec.get("rollout_files", []):
                    if rf.get("path"):
                        rf["path"] = _map_to_iso(rf["path"])
            for urec in meta.get("updated_threads", {}).values():
                for rf in urec.get("updated_rollouts", []):
                    if rf.get("path"):
                        rf["path"] = _map_to_iso(rf["path"])
    for jentry in iso_data["jsonl_appends"]:
        if jentry.get("path"):
            jentry["path"] = _map_to_iso(jentry["path"])
    for fentry in iso_data["files"]:
        if fentry.get("path"):
            fentry["path"] = _map_to_iso(fentry["path"])
    if iso_data["catalog"] and iso_data["catalog"].get("path"):
        iso_data["catalog"]["path"] = _map_to_iso(iso_data["catalog"]["path"])
    iso_dirs: list[str] = []
    for d in iso_data["dirs"]:
        mapped_d = _map_to_iso(d, allow_unmapped=True)
        if mapped_d and Path(mapped_d) not in {restore_root, iso_codex, iso_agents, iso_proj}:
            iso_dirs.append(mapped_d)
    iso_data["dirs"] = iso_dirs

    # 3. Execute surgical drift-safe rollback strictly inside restore_root (allowed_roots = [restore_root])
    state_meta = iso_data["sqlite"].get("state", {})
    hist_meta = iso_data["sqlite"].get("thread_history", {})
    db_conns: dict[str, tuple[sqlite3.Connection, Path, dict[str, Any]]] = {}
    preserved_managed_dirs: list[Path] = []
    try:
        for kind in ("state", "thread_history", "memories", "goals"):
            meta = iso_data["sqlite"].get(kind)
            db_raw = meta.get("db_path") if meta else None
            if not db_raw or not Path(db_raw).is_file():
                continue
            db_path = assert_path_within_roots(Path(db_raw), iso_allowed)
            conn = sqlite3.connect(str(db_path), timeout=30.0)
            if kind == "state":
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            db_conns[kind] = (conn, db_path, meta)

        state_conn = db_conns["state"][0] if "state" in db_conns else None
        hist_conn = db_conns["thread_history"][0] if "thread_history" in db_conns else None
        preserved_tids, preserved_sids, threads_to_remove, post_migration_threads = (
            _detect_preserved_threads_locked(
                state_conn=state_conn,
                hist_conn=hist_conn,
                state_meta=state_meta,
                hist_meta=hist_meta,
                allowed_roots=iso_allowed,
            )
        )

        removed_threads = 0
        preserved_projects: set[str] = set()
        if state_conn is not None:
            removed_threads, preserved_projects = _stage_rollback_state_db_locked(
                conn=state_conn,
                state_meta=state_meta,
                preserved_tids=preserved_tids,
                threads_to_remove=threads_to_remove,
            )
            stables_post = set(table_names(state_conn))
            def _record_preserved_managed_dir(raw_dir: str | None) -> None:
                if not raw_dir:
                    return
                rp_p = Path(raw_dir).expanduser()
                for lr, ir in root_pairs:
                    try:
                        rel = rp_p.relative_to(lr)
                    except ValueError:
                        continue
                    preserved_managed_dirs.append(ir / rel)
                    break

            if "project_roots" in stables_post:
                for (rpath,) in state_conn.execute("SELECT path FROM project_roots"):
                    _record_preserved_managed_dir(rpath)
            if "threads" in stables_post:
                for (cwd_raw,) in state_conn.execute("SELECT cwd FROM threads"):
                    _record_preserved_managed_dir(cwd_raw)
        for kind in ("thread_history", "memories", "goals"):
            if kind in db_conns:
                _stage_rollback_aux_sqlite_locked(
                    conn=db_conns[kind][0],
                    db_kind=kind,
                    meta=db_conns[kind][2],
                    preserved_tids=preserved_tids,
                    preserved_sids=preserved_sids,
                )

        empty_dbs_to_unlink: list[Path] = []
        for _, (conn, db_path, meta) in db_conns.items():
            conn.commit()
            if (not meta.get("existed_before", True)) and _all_user_tables_empty(conn):
                empty_dbs_to_unlink.append(db_path)
    except Exception:
        for c, _, _ in db_conns.values():
            try:
                c.rollback()
            except sqlite3.Error:
                pass
        raise
    finally:
        for c, _, _ in db_conns.values():
            try:
                c.close()
            except sqlite3.Error:
                pass

    removed_files = 0
    for db_path in empty_dbs_to_unlink:
        if _unlink_empty_sqlite(db_path, iso_allowed):
            removed_files += 1
    for _, db_path, _ in db_conns.values():
        if db_path.is_file():
            for suf in ("-wal", "-shm", "-journal"):
                db_path.with_name(db_path.name + suf).unlink(missing_ok=True)
            if os.name != "nt":
                os.chmod(db_path, 0o600)

    restored_files = 0
    preserved_files: list[str] = []

    for jentry in iso_data["jsonl_appends"]:
        jp = assert_path_within_roots(Path(jentry["path"]), iso_allowed)
        if not jp.is_file():
            continue
        removable_counts = collections.Counter(
            ln["sha256"]
            for ln in jentry.get("lines", [])
            if not (ln.get("thread_id") and ln["thread_id"].lower() in preserved_tids)
        )
        if not removable_counts:
            continue
        outcome, _ = _rollback_jsonl_file_same_inode(
            jp,
            removable_counts,
            existed_before=bool(jentry.get("existed_before", True)),
            verify_quiescence=False,
        )
        if outcome == "removed":
            removed_files += 1
        elif outcome == "restored":
            restored_files += 1
            if os.name != "nt" and jp.is_file():
                os.chmod(jp, 0o600)

    for fentry in iso_data["files"]:
        fp = assert_path_within_roots(Path(fentry["path"]), iso_allowed)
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
            write_bytes_atomic(fp, bk.read_bytes(), mode=private_file_mode(bk))
            restored_files += 1
        else:
            fp.unlink()
            removed_files += 1

    cat_meta = iso_data["catalog"]
    if cat_meta and cat_meta.get("path"):
        cat_path = assert_path_within_roots(Path(cat_meta["path"]), iso_allowed)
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
                        write_json_atomic(cat_path, cat_obj, mode=0o600)
                        restored_files += 1

    keep_dir_set: set[Path] = set()
    for pdir in preserved_managed_dirs:
        pdir_res = assert_path_within_roots(pdir, iso_allowed)
        cur_k = pdir_res
        while cur_k != restore_root and cur_k.is_relative_to(restore_root):
            keep_dir_set.add(cur_k)
            cur_k = cur_k.parent

    removed_dirs = 0
    for d in sorted((Path(x) for x in iso_data["dirs"]), key=lambda p: len(p.parts), reverse=True):
        try:
            dp = assert_path_within_roots(d, iso_allowed)
        except MigrationError:
            continue
        if dp in keep_dir_set:
            continue
        if dp.is_dir() and not is_link_or_reparse(dp):
            try:
                dp.rmdir()
                removed_dirs += 1
            except OSError:
                pass

    for pdir in preserved_managed_dirs:
        pdir_res = assert_path_within_roots(pdir, iso_allowed)
        ensure_private_dir(pdir_res)

    iso_ver = _verify_isolated_copy_internal(
        restore_root=restore_root,
        iso_codex=iso_codex,
        live_codex=live_codex,
    )
    if not iso_ver["ok"]:
        raise MigrationError(
            f"Isolated copy self-verification failed: {'; '.join(iso_ver['issues'])}",
            code="isolated_verify_failed",
        )

    cold_cutover_mapping = {
        "agent_files_by_bundle": agent_files,
        "codex_renames_by_bundle": codex_renames(live_codex),
        "source_home": str(live_home),
        "source_codex_home": str(live_codex),
        "restored_codex_home": str(iso_codex),
        "source_agents_skills_dir": str(live_agents) if live_agents is not None else None,
        "restored_agents_skills_dir": str(iso_agents) if agents_copied else None,
        "source_project_root": str(live_proj) if live_proj is not None else None,
        "restored_project_root": str(iso_proj) if iso_proj.is_dir() else None,
        "catalog_existed_before": bool(cat_meta.get("existed_before", False)) if cat_meta else False,
        "extra_mappings": [
            {"source": str(lr), "restored": str(ir)}
            for lr, ir in root_pairs
            if ir not in {iso_codex, iso_agents, iso_proj} and ir.is_dir()
        ],
    }

    result: dict[str, Any] = {
        "ok": True,
        "complete": True,
        "status": "restored_to_isolated_copy",
        "recovery_mode": "isolated_copy",
        "live_target_modified": False,
        "partial_db_rollback_committed": False,
        "offline_boundary": _OFFLINE_BOUNDARY_NOTICE,
        "snapshot_consistency_boundary": _ISOLATED_SNAPSHOT_BOUNDARY_NOTICE,
        "action": "rollback",
        "backup_dir": str(bdir),
        "restore_to": str(restore_root),
        "restored_codex_home": str(iso_codex),
        "restored_agents_skills_dir": str(iso_agents) if agents_copied else None,
        "restored_project_root": cold_cutover_mapping["restored_project_root"],
        "cold_cutover_mapping": cold_cutover_mapping,
        "isolated_verification": iso_ver,
        "rolled_back_threads": removed_threads,
        "restored_files": restored_files,
        "removed_files": removed_files,
        "removed_dirs": removed_dirs,
        "preserved_modified_threads": sorted(preserved_tids),
        "preserved_post_migration_threads": sorted(post_migration_threads),
        "preserved_modified_files": sorted(preserved_files),
        "preserved_projects": sorted(preserved_projects),
        "isolated_copy_cost": {
            "copied_bytes": copied_bytes,
            "cutover_required": True,
            "cutover_hint": (
                f"Stop all Codex processes, verify {iso_codex} (check for any post-snapshot sessions created on "
                f"{live_codex} after this copy was taken), then swap {iso_codex} into {live_codex} "
                "(live CODEX_HOME was not modified)."
            ),
        },
        "deferred_reason": None,
        "active_writers": [],
        "deferred_jsonl_rollbacks": [],
    }
    write_json_atomic(restore_root / "restore-report.json", result, mode=0o600)
    return result


def rollback_migration(backup_dir: Path, *, restore_to: Path | None = None,
                       bundle_paths: Sequence[Path] = ()) -> dict[str, Any]:
    """Offline in-place rollback (stop Codex first) or zero-mutation isolated-copy recovery (--restore-to)."""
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
    if restore_to is not None:
        return _rollback_to_isolated_copy(
            bdir=bdir, journal=journal, allowed_roots=allowed_roots, restore_to=restore_to, bundle_paths=bundle_paths,
        )
    if bundle_paths:
        raise MigrationError("--bundle is only supported with --restore-to", code="invalid_arguments")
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
            entry.resolve(),
            jpath,
            journal,
            allowed_roots,
            final_status="rolled_back_by_retry",
            preserve_status_on_defer=True,
        )
        if not res.get("ok"):
            raise MigrationError(
                f"Cannot recover interrupted migration {entry.name} while target CODEX_HOME has active writers ({res.get('deferred_reason')}); close Codex and retry",
                code="target_active",
                backup_dir=str(entry.resolve()),
            )
        recovered.append({"backup_dir": str(entry.resolve()), "result": res})
    return recovered
