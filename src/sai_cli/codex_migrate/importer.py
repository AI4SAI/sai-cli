"""Server-side merge, SQLite synchronization, pre-import backup, and one-command rollback."""

from __future__ import annotations

import collections
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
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
    classify_sqlite_db,
    default_agents_skills_dir,
    default_codex_home,
    ensure_safe_zip_member,
    is_link_or_reparse,
    is_windows_path,
    open_sqlite_readonly,
    parse_rollout_ids,
    sha256_file,
    snapshot_sqlite,
    table_columns,
    table_names,
    utc_now_iso,
)
from .rollout import (
    ConvertedSegment,
    SegmentInfo,
    convert_segment,
    decode_segment_header,
    topo_sort_segments,
)


def _prepare_staged_db(src_db: Path, target_db: Path, staged_db: Path) -> None:
    if target_db.is_file():
        snapshot_sqlite(target_db, staged_db)
        return
    snapshot_sqlite(src_db, staged_db)
    conn = sqlite3.connect(str(staged_db))
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        for tbl in table_names(conn):
            if tbl not in EXCL_SYS_TABLES:
                conn.execute(f'DELETE FROM "{tbl}"')
        conn.commit()
    finally:
        conn.close()


def _merge_table(
    sconn: sqlite3.Connection,
    dconn: sqlite3.Connection,
    table: str,
    transform: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> dict[str, int]:
    dst_cols = set(table_columns(dconn, table))
    cols = [c for c in table_columns(sconn, table) if c in dst_cols]
    if not cols:
        return {"inserted": 0, "skipped_existing": 0}
    col_sql = ", ".join(f'"{c}"' for c in cols)
    sql = f'INSERT OR IGNORE INTO "{table}" ({col_sql}) VALUES ({", ".join("?" for _ in cols)})'
    sconn.row_factory = sqlite3.Row
    inserted = skipped = 0
    for row in sconn.execute(f'SELECT {col_sql} FROM "{table}"'):
        rec: dict[str, Any] | None = dict(row)
        if transform is not None:
            rec = transform(rec)
        if rec is None:
            skipped += 1
            continue
        cur = dconn.execute(sql, [rec[c] for c in cols])
        inserted += int(cur.rowcount > 0)
        skipped += int(cur.rowcount == 0)
    return {"inserted": inserted, "skipped_existing": skipped}


def _merge_state_db(
    *,
    src_db: Path,
    target_db: Path,
    staged_db: Path,
    plans: Sequence[ProjectPlan],
    resolutions: dict[str, dict[str, Any]],
    provider: str | None,
    target_codex: Path,
) -> dict[str, Any]:
    _prepare_staged_db(src_db, target_db, staged_db)
    sconn, dconn = open_sqlite_readonly(src_db), sqlite3.connect(str(staged_db))
    stats: dict[str, Any] = {}
    try:
        dconn.execute("PRAGMA foreign_keys = OFF")
        common = set(table_names(sconn)) & set(table_names(dconn))

        if "projects" in common:
            existing_pids = {r[0] for r in dconn.execute("SELECT id FROM projects").fetchall()}
            base_pos = (dconn.execute("SELECT COALESCE(MAX(position), -1) FROM projects").fetchone()[0] + 1) if existing_pids else 0
            ins = sk = roots_written = 0
            for idx, plan in enumerate(plans):
                if plan.project_id in existing_pids:
                    sk += 1
                else:
                    pos = plan.position if not existing_pids else base_pos + idx
                    dconn.execute(
                        "INSERT OR IGNORE INTO projects (id, name, metadata, position, created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
                        (plan.project_id, plan.name, plan.metadata, pos, plan.created_at_ms, plan.updated_at_ms),
                    )
                    ins += 1
                if "project_roots" in common:
                    cur_roots = [r[0] for r in dconn.execute("SELECT path FROM project_roots WHERE project_id = ? ORDER BY position", (plan.project_id,))]
                    if not cur_roots or any(is_windows_path(p) for p in cur_roots):
                        dconn.execute("DELETE FROM project_roots WHERE project_id = ?", (plan.project_id,))
                        for rpos, rpath in enumerate(plan.target_roots):
                            dconn.execute("INSERT OR REPLACE INTO project_roots (project_id, position, path) VALUES (?, ?, ?)", (plan.project_id, rpos, rpath))
                            roots_written += 1
            stats["projects"] = {"inserted": ins, "skipped_existing": sk}
            stats["project_roots_written"] = roots_written

        if "thread_sections" in common:
            stats["thread_sections"] = _merge_table(sconn, dconn, "thread_sections")

        if "threads" in common:
            existing_tids = {r[0] for r in dconn.execute("SELECT id FROM threads").fetchall()}

            def _tx_thread(rec: dict[str, Any]) -> dict[str, Any] | None:
                if rec["id"] in existing_tids:
                    return None
                res = resolutions.get(rec["id"].lower(), {})
                if res.get("target_rollout_path"):
                    rec["rollout_path"] = res["target_rollout_path"]
                if res.get("target_cwd"):
                    rec["cwd"] = res["target_cwd"]
                if "project_id" in rec and res.get("project_id") is not None:
                    rec["project_id"] = res["project_id"]
                if provider and "model_provider" in rec:
                    rec["model_provider"] = provider
                return rec

            t_stats = _merge_table(sconn, dconn, "threads", _tx_thread)
            t_stats["target_total"] = dconn.execute("SELECT count(*) FROM threads").fetchone()[0]
            stats["threads"] = t_stats

        att_root = str(target_codex / "attachments")
        for tbl in sorted(common - EXCL_STATE_TABLES - {"projects", "project_roots", "thread_sections", "threads"}):
            tx = None
            if tbl == "thread_attachments":
                def _tx_att(rec: dict[str, Any], root: str = att_root) -> dict[str, Any]:
                    if isinstance(rec.get("payload"), str) and "attachments" in rec["payload"]:
                        try:
                            obj = json.loads(rec["payload"])
                            if isinstance(obj, dict) and isinstance(obj.get("path"), str):
                                norm_p = obj["path"].replace("\\", "/")
                                idx = norm_p.lower().find("/.codex/attachments/")
                                if idx != -1:
                                    obj["path"] = str(Path(root) / norm_p[idx + 20 :])
                                    rec["payload"] = json.dumps(obj, ensure_ascii=False)
                        except Exception:
                            pass
                    return rec
                tx = _tx_att
            stats[tbl] = _merge_table(sconn, dconn, tbl, tx)

        dconn.execute("PRAGMA foreign_keys = ON")
        if (chk := dconn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            raise MigrationError(f"Merged state DB integrity check failed: {chk}", code="sqlite_integrity_failed")
        if (fk := dconn.execute("PRAGMA foreign_key_check").fetchall()):
            raise MigrationError(f"Merged state DB foreign key check failed ({len(fk)} violations)", code="sqlite_fk_failed")
        dconn.commit()
    finally:
        dconn.close()
        sconn.close()
    return stats


def _merge_thread_history_db(
    *, src_db: Path, target_db: Path, staged_db: Path, converted: dict[str, ConvertedSegment]
) -> dict[str, Any]:
    _prepare_staged_db(src_db, target_db, staged_db)
    sconn, dconn = open_sqlite_readonly(src_db), sqlite3.connect(str(staged_db))
    stats: dict[str, Any] = {}
    try:
        common = set(table_names(sconn)) & set(table_names(dconn))
        if "thread_turns" in common:
            def _tx_turn(rec: dict[str, Any]) -> dict[str, Any]:
                seg = converted.get(str(rec.get("thread_id", "")).lower())
                if seg is not None:
                    if rec.get("rollout_byte_offset") is not None:
                        rec["rollout_byte_offset"] = seg.map_start_byte(rec.get("rollout_ordinal"), rec.get("rollout_byte_offset"))
                    if rec.get("rollout_end_byte_offset") is not None:
                        rec["rollout_end_byte_offset"] = seg.map_end_byte(rec.get("rollout_end_ordinal"), rec.get("rollout_end_byte_offset"))
                return rec
            stats["thread_turns"] = _merge_table(sconn, dconn, "thread_turns", _tx_turn)

        if "thread_history_projection_state" in common:
            def _tx_proj(rec: dict[str, Any]) -> dict[str, Any]:
                seg = converted.get(str(rec.get("thread_id", "")).lower())
                if seg is not None:
                    orig_bo, next_ord = rec.get("next_rollout_byte_offset"), rec.get("next_rollout_ordinal")
                    rec["next_rollout_byte_offset"] = (
                        seg.new_total_bytes
                        if orig_bo == seg.orig_total_bytes or (next_ord is not None and next_ord >= seg.next_ordinal)
                        else seg.map_base_end_offset(next_ord, orig_bo)
                    )
                return rec
            stats["thread_history_projection_state"] = _merge_table(sconn, dconn, "thread_history_projection_state", _tx_proj)

        for tbl in sorted(common - EXCL_SYS_TABLES - {"thread_turns", "thread_history_projection_state"}):
            stats[tbl] = _merge_table(sconn, dconn, tbl)
        if (chk := dconn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            raise MigrationError(f"Merged thread_history DB integrity check failed: {chk}", code="sqlite_integrity_failed")
        dconn.commit()
    finally:
        dconn.close()
        sconn.close()
    return stats


def _merge_simple_db(*, src_db: Path, target_db: Path, staged_db: Path, excluded: set[str]) -> dict[str, Any]:
    _prepare_staged_db(src_db, target_db, staged_db)
    sconn, dconn = open_sqlite_readonly(src_db), sqlite3.connect(str(staged_db))
    stats: dict[str, Any] = {}
    try:
        for tbl in sorted((set(table_names(sconn)) & set(table_names(dconn))) - excluded):
            stats[tbl] = _merge_table(sconn, dconn, tbl)
        if (chk := dconn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            raise MigrationError(f"Merged DB {src_db.name} integrity check failed: {chk}", code="sqlite_integrity_failed")
        dconn.commit()
    finally:
        dconn.close()
        sconn.close()
    return stats


def _replace_sqlite_atomically(staged_db: Path, target_db: Path) -> None:
    target_db.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_db.with_name(target_db.name + ".migrating")
    shutil.copy2(staged_db, tmp)
    for suf in ("-wal", "-shm"):
        target_db.with_name(target_db.name + suf).unlink(missing_ok=True)
    os.replace(tmp, target_db)


def _merge_jsonl_lines(existing: Path, imported: Path, key_fn: Callable[[dict[str, Any]], Any]) -> bytes:
    out: list[bytes] = []
    seen: set[Any] = set()
    for src in (existing, imported):
        if not src.is_file():
            continue
        with src.open("rb") as fh:
            for raw in fh:
                s = raw.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s.decode("utf-8"))
                    key = key_fn(obj) if isinstance(obj, dict) else s
                except Exception:
                    key = s
                if key not in seen:
                    seen.add(key)
                    out.append(s + b"\n")
    return b"".join(out)


def rollback_migration(backup_dir: Path) -> dict[str, Any]:
    """Restore backed-up DBs/files and remove newly created files & empty dirs."""
    bdir = backup_dir.expanduser().resolve()
    jpath = bdir / "journal.json"
    if not jpath.is_file():
        raise MigrationError(f"Rollback journal not found: {jpath}", code="journal_not_found")
    journal = json.loads(jpath.read_text(encoding="utf-8"))
    if journal.get("schema") != JOURNAL_SCHEMA:
        raise MigrationError("Unsupported rollback journal schema", code="invalid_journal")

    restored = removed_files = removed_dirs = 0
    for item in journal.get("backed_up_files", []):
        orig = Path(item["original_path"])
        if item.get("existed_before"):
            src = bdir / item["backup_rel_path"]
            if not src.is_file():
                raise MigrationError(f"Missing backup file: {src}", code="backup_incomplete")
            if orig.suffix.lower() == ".sqlite":
                _replace_sqlite_atomically(src, orig)
            else:
                orig.parent.mkdir(parents=True, exist_ok=True)
                tmp = orig.with_name(orig.name + ".restoring")
                shutil.copy2(src, tmp)
                os.replace(tmp, orig)
            restored += 1
        elif orig.exists() and not is_link_or_reparse(orig):
            orig.unlink()
            removed_files += 1
            if orig.suffix.lower() == ".sqlite":
                for suf in ("-wal", "-shm"):
                    orig.with_name(orig.name + suf).unlink(missing_ok=True)

    for created in journal.get("created_files", []):
        p = Path(created)
        if p.is_file() and not is_link_or_reparse(p):
            p.unlink()
            removed_files += 1

    for d in sorted((Path(x) for x in journal.get("created_dirs", [])), key=lambda p: len(p.parts), reverse=True):
        if d.is_dir() and not is_link_or_reparse(d):
            try:
                d.rmdir()
                removed_dirs += 1
            except OSError:
                pass

    return {
        "ok": True, "action": "rollback", "backup_dir": str(bdir),
        "restored_files": restored, "removed_files": removed_files, "removed_dirs": removed_dirs,
    }


def _extract_verified_bundle(bundle: Path, extract_dir: Path) -> dict[str, Any]:
    with zipfile.ZipFile(bundle, "r") as zf:
        if "manifest.json" not in zf.namelist():
            raise MigrationError("Bundle is missing manifest.json", code="invalid_bundle")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        if manifest.get("schema") != BUNDLE_SCHEMA:
            raise MigrationError(f"Unsupported bundle schema: {manifest.get('schema')}", code="invalid_bundle")
        index = {f["archive_path"]: f for f in manifest.get("files", [])}
        for info in zf.infolist():
            if info.is_dir() or info.filename == "manifest.json":
                continue
            posix = ensure_safe_zip_member(info.filename, info)
            dest = extract_dir.joinpath(*posix.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            h, written = hashlib.sha256(), 0
            with zf.open(info, "r") as r, dest.open("wb") as w:
                for buf in iter(lambda: r.read(1024 * 1024), b""):
                    h.update(buf)
                    w.write(buf)
                    written += len(buf)
            meta = index.get(info.filename)
            if meta and (written != meta["size_bytes"] or h.hexdigest() != meta["sha256"]):
                raise MigrationError(f"Corrupt bundle member: {info.filename}", code="corrupt_bundle")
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


def _apply_staged_migration(
    *,
    bundle: Path,
    codex_dst: Path,
    agents_skills_dst: Path,
    proj_root: Path,
    project_plans: Sequence[ProjectPlan],
    catalog: dict[str, Any],
    catalog_path: Path,
    planned_copies: Sequence[tuple[Path, Path, str]],
    merged_aux: Sequence[tuple[bytes, Path]],
    staged_dbs: Sequence[tuple[Path, Path]],
    stamp: str,
) -> str:
    backup_id = f"{stamp}-{uuid.uuid4().hex[:6]}"
    backup_dir = codex_dst / "migration-backups" / backup_id
    (backup_dir / "files").mkdir(parents=True, exist_ok=True)
    backed_up: list[dict[str, Any]] = []
    created_files: list[str] = []
    created_dirs: list[str] = []
    recorded_dirs: set[Path] = set()

    def _track_dir(directory: Path) -> None:
        missing, cur = [], directory
        while not cur.exists() and cur != cur.parent:
            missing.append(cur)
            cur = cur.parent
        directory.mkdir(parents=True, exist_ok=True)
        for m in reversed(missing):
            if m not in recorded_dirs:
                recorded_dirs.add(m)
                created_dirs.append(str(m))

    def _backup(target: Path, tag: str) -> None:
        existed = target.is_file()
        rel = f"files/{tag}"
        if existed:
            dest = backup_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if target.suffix.lower() == ".sqlite":
                snapshot_sqlite(target, dest)
            else:
                shutil.copy2(target, dest)
        backed_up.append({"original_path": str(target), "backup_rel_path": rel, "existed_before": existed})

    _track_dir(codex_dst)
    if project_plans:
        _track_dir(proj_root)
        _backup(catalog_path, "catalog.json")
        catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for p_entry in catalog["projects"]:
            ws = Path(p_entry["cloud_workspace"])
            _track_dir(ws)
            dl = ws / "DATA-LOCATIONS.md"
            if dl.is_file():
                _backup(dl, f"data-locations-{p_entry['project_id']}.md")
            else:
                created_files.append(str(dl))
            dl.write_text(render_project_data_locations_md(p_entry), encoding="utf-8")

    for src_file, dst_file, kind in planned_copies:
        _track_dir(dst_file.parent)
        if kind == "overwrite_empty":
            _backup(dst_file, f"replaced/{len(backed_up)}-{dst_file.name}")
        else:
            created_files.append(str(dst_file))
        shutil.copy2(src_file, dst_file)

    for data, dst_file in merged_aux:
        _track_dir(dst_file.parent)
        _backup(dst_file, f"aux/{dst_file.name}")
        dst_file.write_bytes(data)

    for staged_db, target_db in staged_dbs:
        _track_dir(target_db.parent)
        _backup(target_db, f"dbs/{target_db.name}")
        _replace_sqlite_atomically(staged_db, target_db)

    journal = {
        "schema": JOURNAL_SCHEMA, "backup_id": backup_id, "created_at": utc_now_iso(),
        "bundle_path": str(bundle), "target_codex_home": str(codex_dst),
        "target_agents_skills_dir": str(agents_skills_dst), "project_root": str(proj_root),
        "backed_up_files": backed_up, "created_files": created_files, "created_dirs": created_dirs,
    }
    (backup_dir / "journal.json").write_text(json.dumps(journal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(backup_dir)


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
) -> dict[str, Any]:
    """Preview or apply Codex migration with sidebar project tree recovery & data catalog."""
    bundle = bundle_path.expanduser()
    if not bundle.is_file() or is_link_or_reparse(bundle):
        raise MigrationError(f"Bundle not found: {bundle}", code="bundle_not_found")
    if expected_sha256 and sha256_file(bundle).lower() != expected_sha256.lower():
        raise MigrationError("Bundle SHA-256 mismatch", code="bundle_checksum_mismatch")

    codex_dst = (target_codex_home or default_codex_home()).expanduser()
    agents_dst = (target_agents_skills_dir or default_agents_skills_dir()).expanduser()
    target_home = codex_dst.parent if target_codex_home else Path.home()
    proj_root = (project_root or (target_home / "research" / "projects")).expanduser()
    fb_cwd = str((fallback_cwd or target_home).expanduser())
    explicit_maps, parsed_datasets, codec = parse_map_specs(map_specs), parse_dataset_specs(dataset_specs), ZstdCodec()

    with tempfile.TemporaryDirectory(prefix="sai-codex-import-") as tmpdir:
        stage = Path(tmpdir)
        extract_dir, decoded_dir, converted_dir, db_out_dir = (stage / n for n in ("extract", "decoded", "converted", "dbs"))
        for d in (extract_dir, decoded_dir, converted_dir, db_out_dir):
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

        db_results: dict[str, Any] = {}
        staged_dbs: list[tuple[Path, Path]] = []
        if src_state and src_state.is_file():
            dst = _pick_target_db(codex_dst, "state", src_state.name)
            db_results["state"] = _merge_state_db(src_db=src_state, target_db=dst, staged_db=db_out_dir / dst.name, plans=plans, resolutions=resolutions, provider=provider, target_codex=codex_dst)
            staged_dbs.append((db_out_dir / dst.name, dst))
        if src_hist and src_hist.is_file():
            dst = _pick_target_db(codex_dst, "thread_history", src_hist.name)
            db_results["thread_history"] = _merge_thread_history_db(src_db=src_hist, target_db=dst, staged_db=db_out_dir / dst.name, converted=converted)
            staged_dbs.append((db_out_dir / dst.name, dst))
        for kind, excl in (("memories", EXCL_MEM_TABLES), ("goals", EXCL_SYS_TABLES)):
            if kind in databases and (sdb := extract_dir / "codex" / databases[kind]).is_file():
                dst = _pick_target_db(codex_dst, kind, sdb.name)
                db_results[kind] = _merge_simple_db(src_db=sdb, target_db=dst, staged_db=db_out_dir / dst.name, excluded=excl)
                staged_dbs.append((db_out_dir / dst.name, dst))

        planned_copies: list[tuple[Path, Path, str]] = []
        merged_aux: list[tuple[bytes, Path]] = []
        conflict_renames: list[dict[str, str]] = []
        skipped_identical = 0
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

        for conv in converted.values():
            dst_p = codex_dst / conv.info.target_rel_path
            if dst_p.is_file():
                skipped_identical += 1
            else:
                planned_copies.append((conv.converted_path, dst_p, "rollout"))

        for fmeta in manifest.get("files", []):
            scope, rel = fmeta["scope"], fmeta["rel_path"]
            if scope == "codex" and (rel.startswith(("sessions/", "archived_sessions/")) or classify_sqlite_db(Path(rel).name)):
                continue
            src_f = extract_dir / fmeta["archive_path"]
            dst_f = (codex_dst / rel) if scope == "codex" else (agents_dst / rel)
            if scope == "codex" and rel in {"session_index.jsonl", "history.jsonl"}:
                key_fn = (lambda o: o.get("id")) if rel == "session_index.jsonl" else (lambda o: (o.get("session_id"), o.get("ts"), o.get("text")))
                merged_aux.append((_merge_jsonl_lines(dst_f, src_f, key_fn), dst_f))
            elif not dst_f.is_file():
                planned_copies.append((src_f, dst_f, "asset"))
            elif dst_f.stat().st_size == 0 and src_f.stat().st_size > 0:
                planned_copies.append((src_f, dst_f, "overwrite_empty"))
            elif sha256_file(dst_f) == fmeta["sha256"]:
                skipped_identical += 1
            elif any(
                sib.is_file() and sib.name.startswith(f"{dst_f.stem}.migrated-") and sib.suffix == dst_f.suffix and sha256_file(sib) == fmeta["sha256"]
                for sib in (dst_f.parent.iterdir() if dst_f.parent.is_dir() else ())
            ):
                skipped_identical += 1
            else:
                alt = dst_f.with_name(f"{dst_f.stem}.migrated-{stamp}{dst_f.suffix}")
                planned_copies.append((src_f, alt, "conflict_preserved"))
                conflict_renames.append({"original": str(dst_f), "saved_as": str(alt)})

        catalog_path = proj_root / "catalog.json"
        catalog = build_distributed_catalog(
            plans=plans, project_root=proj_root,
            source_device=source_device or manifest.get("source_device") or "source-pc",
            cloud_drive=cloud_drive, existing_catalog_path=catalog_path if catalog_path.is_file() else None,
        )

        backup_dir = (
            _apply_staged_migration(
                bundle=bundle, codex_dst=codex_dst, agents_skills_dst=agents_dst, proj_root=proj_root,
                project_plans=plans, catalog=catalog, catalog_path=catalog_path,
                planned_copies=planned_copies, merged_aux=merged_aux, staged_dbs=staged_dbs, stamp=stamp,
            )
            if apply
            else None
        )

    return {
        "ok": True, "action": "import", "mode": "apply" if apply else "preview",
        "bundle": str(bundle), "target_codex_home": str(codex_dst), "project_root": str(proj_root),
        "provider": provider, "zstd_backend": codec.backend,
        "segments_converted": len(converted), "history_base_links": hb_links,
        "subagent_edges_verified": subagent_verified, "message_records_checked": msg_checked,
        "message_records_changed": 0, "metadata_records_adjusted": meta_adjusted,
        "projects_planned": len(plans), "restored_project_root_threads": restored_roots,
        "restored_project_total_threads": restored_total, "unassigned_root_threads": unassigned_roots,
        "workspace_fallbacks": dict(sorted(fallbacks.items())), "database_results": db_results,
        "files_planned": len(planned_copies), "files_skipped_identical": skipped_identical,
        "conflict_renames": conflict_renames, "catalog_path": str(catalog_path) if plans else None,
        "projects": [
            {
                "project_id": p.project_id, "name": p.name, "cloud_workspace": p.cloud_workspace,
                "cloud_drive_view": p.cloud_drive_view, "source_roots": p.source_roots,
                "restored_root_threads": p.restored_root_threads, "restored_total_threads": p.restored_total_threads,
            }
            for p in plans
        ],
        "backup_dir": backup_dir,
        "rollback_command": f"sai migrate codex rollback {shlex.quote(backup_dir)}" if backup_dir else None,
    }
