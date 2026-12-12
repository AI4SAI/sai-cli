"""Read-only post-import verification, one-command orchestrator, summary & standalone CLI."""

from __future__ import annotations

import argparse
import collections
import json
import shlex
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import (
    DEFAULT_CHUNK_MB,
    DEFAULT_JOBS,
    TOOL_VERSION,
    MigrationError,
    assert_path_within_roots,
    assert_safe_rel_path,
    classify_sqlite_db,
    default_agents_skills_dir,
    default_codex_home,
    is_link_or_reparse,
    is_windows_path,
    matching_migrated_copy,
    open_sqlite_readonly,
    parse_rollout_ids,
    sha256_file,
    table_columns,
    table_names,
)
from .export import export_codex, walk_safe_files
from .importer import _extract_verified_bundle, import_codex, rollback_migration
from . import journal
from .rollout import decode_segment_header
from .transfer import (
    SshRunner,
    default_ssh_runner,
    remote_python_cmd,
    ssh_base_cmd,
    upload_bundle,
)

_STANDALONE_MODULES = ("common", "catalog", "rollout", "export", "transfer", "journal", "importer", "verify")


def build_standalone_script() -> str:
    """Assemble the zero-dependency Python 3.9+ modules into one readable standalone .py script."""
    pkg_dir = Path(__file__).resolve().parent if "__file__" in globals() else None
    if pkg_dir is None or not (pkg_dir / "common.py").is_file():
        return Path(sys.argv[0]).resolve().read_text(encoding="utf-8")
    sources = {mod: (pkg_dir / f"{mod}.py").read_text(encoding="utf-8") for mod in _STANDALONE_MODULES}

    payload_json = json.dumps(sources, ensure_ascii=False)
    return "\n".join([
        "#!/usr/bin/env python3",
        '"""SAI Codex one-click migration & distributed research catalog (portable single-file build).',
        "",
        "Zero third-party dependencies; Python 3.9+ standard library only. Apache-2.0 License.",
        '"""',
        "from __future__ import annotations",
        "import importlib.abc, importlib.machinery, json, sys",
        f"_SOURCES = json.loads({payload_json!r})",
        "",
        "class _MemLoader(importlib.abc.Loader):",
        "    def __init__(self, name, code, is_pkg): self.name, self.code, self.is_pkg = name, code, is_pkg",
        "    def create_module(self, spec): return None",
        "    def exec_module(self, module):",
        "        module.__file__ = f'<codex_migrate/{self.name}>'",
        "        if self.is_pkg: module.__path__ = []",
        "        exec(compile(self.code, module.__file__, 'exec'), module.__dict__)",
        "",
        "class _MemFinder(importlib.abc.MetaPathFinder):",
        "    def find_spec(self, fullname, path=None, target=None):",
        "        if fullname == '_codex_migrate_pkg':",
        "            return importlib.machinery.ModuleSpec(fullname, _MemLoader(fullname, '', True), is_package=True)",
        "        prefix = '_codex_migrate_pkg.'",
        "        if fullname.startswith(prefix):",
        "            short = fullname[len(prefix):]",
        "            if short in _SOURCES:",
        "                return importlib.machinery.ModuleSpec(fullname, _MemLoader(short, _SOURCES[short], False))",
        "        return None",
        "",
        "sys.meta_path.insert(0, _MemFinder())",
        "from _codex_migrate_pkg.verify import main",
        "",
        "if __name__ == '__main__':",
        "    raise SystemExit(main())",
        "",
    ])


def _verify_offsets(hist_db: Path | None, seg_files: dict[str, Path], counts: dict[str, int], issues: list[str]) -> None:
    if hist_db is not None:
        conn = open_sqlite_readonly(hist_db)
        try:
            tables = set(table_names(conn))
            if "thread_history_projection_state" in tables:
                for sid, next_bo, _ in conn.execute("SELECT thread_id, next_rollout_byte_offset, next_rollout_ordinal FROM thread_history_projection_state"):
                    p = seg_files.get(str(sid).lower())
                    if p is None:
                        counts["missing_rollouts"] += 1
                        issues.append(f"Projection references missing segment file: {sid}")
                    elif p.suffix == ".jsonl":
                        sz = p.stat().st_size
                        bad = next_bo < 0 or next_bo > sz
                        if not bad and next_bo < sz:
                            with p.open("rb") as fh:
                                fh.seek(next_bo)
                                bad = fh.read(1) != b"{"
                        if bad:
                            counts["projection_offset_mismatches"] += 1
                            issues.append(f"Invalid projection byte offset {next_bo} for {sid}")
            if "thread_turns" in tables and {"thread_id", "rollout_byte_offset", "rollout_end_byte_offset"}.issubset(table_columns(conn, "thread_turns")):
                for sid, s_bo, e_bo in conn.execute("SELECT thread_id, rollout_byte_offset, rollout_end_byte_offset FROM thread_turns"):
                    p = seg_files.get(str(sid).lower())
                    if p is None:
                        counts["missing_rollouts"] += 1
                        issues.append(f"Turn references missing segment file: {sid}")
                        continue
                    if p.suffix != ".jsonl":
                        continue
                    sz = p.stat().st_size
                    if s_bo is not None:
                        ok = 0 <= s_bo < sz
                        if ok:
                            with p.open("rb") as fh:
                                fh.seek(s_bo)
                                ok = fh.read(1) == b"{"
                        if not ok:
                            counts["projection_offset_mismatches"] += 1
                            issues.append(f"Turn start byte offset {s_bo} invalid for {sid}")
                    if e_bo is not None:
                        ok = 0 < e_bo <= sz
                        if ok:
                            with p.open("rb") as fh:
                                fh.seek(e_bo - 1)
                                ok = fh.read(1) == b"\n"
                        if not ok:
                            counts["projection_offset_mismatches"] += 1
                            issues.append(f"Turn end byte offset {e_bo} invalid for {sid}")
        finally:
            conn.close()

    for sid, p in seg_files.items():
        if p.suffix != ".jsonl":
            continue
        _, _, hb = decode_segment_header(p)
        if hb and isinstance(hb.get("thread_id"), str) and isinstance(hb.get("end_byte_offset"), int):
            parent_sid = hb["thread_id"].lower()
            parent_p = seg_files.get(parent_sid)
            if parent_p is None:
                counts["missing_rollouts"] += 1
                issues.append(f"Segment {sid} history_base references missing parent segment: {parent_sid}")
            elif parent_p.suffix == ".jsonl":
                psz, ebo = parent_p.stat().st_size, hb["end_byte_offset"]
                if ebo < 0 or ebo > psz:
                    counts["history_base_offset_mismatches"] += 1
                    issues.append(f"Segment {sid} history_base.end_byte_offset exceeds parent size")
                elif ebo < psz:
                    with parent_p.open("rb") as fh:
                        fh.seek(ebo)
                        try:
                            obj = json.loads(fh.readline().decode("utf-8"))
                            if hb.get("end_ordinal_exclusive") is not None and obj.get("ordinal") != hb["end_ordinal_exclusive"]:
                                counts["history_base_offset_mismatches"] += 1
                                issues.append(f"Segment {sid} history_base ordinal mismatch")
                        except Exception:
                            counts["history_base_offset_mismatches"] += 1
                            issues.append(f"Segment {sid} history_base offset is not valid JSON")


def _asset_status(root: Path, rel: str, expected_hash: str, actual_files: dict[str, list[str]] | None) -> str:
    if actual_files is None:
        # Old detached reports have no per-bundle paths. Only matching bytes prove the copy.
        original = assert_path_within_roots(root / assert_safe_rel_path(rel), [root])
        if original.is_file() and sha256_file(original) == expected_hash:
            return "matched"
        return "matched" if matching_migrated_copy(original, expected_hash) else "missing"

    candidates = actual_files.get(rel, [])
    if not isinstance(candidates, list) or not all(isinstance(item, str) for item in candidates):
        raise MigrationError("Invalid asset paths in the restore report", code="invalid_journal")
    status = "missing"
    for actual in candidates:
        path = assert_path_within_roots(root / assert_safe_rel_path(actual), [root])
        if path.is_file():
            if sha256_file(path) == expected_hash:
                return "matched"
            status = "modified"
    return status


def _verify_against_bundle(
    *,
    bundle_path: Path,
    codex_dst: Path,
    agents_dst: Path,
    dbs: dict[str, Path],
    target_tids: set[str],
    target_pids: set[str],
    target_edges: set[tuple[str, str]],
    seg_files: dict[str, Path],
    cold_cutover: dict[str, Any] | None,
    issues: list[str],
) -> dict[str, int]:
    bpath = bundle_path.expanduser()
    if not bpath.is_file() or is_link_or_reparse(bpath):
        raise MigrationError(f"Bundle not found for verification: {bpath}", code="bundle_not_found")
    missing = {
        "missing_databases": 0, "missing_threads": 0, "missing_projects": 0,
        "missing_spawn_edges": 0, "missing_segments": 0, "missing_turns": 0,
        "missing_projections": 0, "missing_db_memories": 0, "missing_goals": 0,
        "missing_assets": 0, "modified_agent_assets": 0,
    }
    with tempfile.TemporaryDirectory(prefix="sai-codex-verify-") as tmpdir:
        manifest = _extract_verified_bundle(bpath, Path(tmpdir), databases_only=True)
        bundle_dbs: dict[str, str] = manifest.get("databases", {})
        digest = sha256_file(bpath)
        renames = (journal.codex_renames(codex_dst, only_digest=digest) if cold_cutover is None
                   else cold_cutover["codex_renames_by_bundle"]).get(digest, {})
        actual_files = None
        if any(item["scope"] == "agents_skills" for item in manifest.get("files", [])):
            if cold_cutover is None:
                by_bundle = journal.agent_file_evidence(codex_dst, agents_dst, bundle_paths=(bpath,), only_digest=digest)
                actual_files = by_bundle.get(digest)
            elif "agent_files_by_bundle" in cold_cutover:
                by_bundle = cold_cutover["agent_files_by_bundle"]
                if not isinstance(by_bundle, dict) or not isinstance(by_bundle.get(digest, {}), dict):
                    raise MigrationError("Invalid Agent file map in the restore report", code="invalid_journal")
                actual_files = by_bundle.get(digest, {})

        if bundle_dbs:
            for kind, db_name in bundle_dbs.items():
                assert_safe_rel_path(db_name, code="unsafe_bundle")
                if kind not in dbs:
                    missing["missing_databases"] += 1
                    issues.append(f"Target is missing migrated SQLite database class '{kind}' ({db_name})")
                    continue
                sdb = Path(tmpdir) / "codex" / db_name
                sconn = open_sqlite_readonly(sdb)
                dconn = open_sqlite_readonly(dbs[kind])
                try:
                    stables = set(table_names(sconn))
                    dtables = set(table_names(dconn))
                    if kind == "state":
                        if "threads" in stables:
                            for (tid,) in sconn.execute("SELECT id FROM threads"):
                                if tid.lower() not in target_tids:
                                    missing["missing_threads"] += 1
                                    issues.append(f"Source thread missing in target: {tid}")
                        if "projects" in stables:
                            for (pid,) in sconn.execute("SELECT id FROM projects"):
                                if pid not in target_pids:
                                    missing["missing_projects"] += 1
                                    issues.append(f"Source project missing in target: {pid}")
                        if "thread_spawn_edges" in stables:
                            for p_id, c_id in sconn.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"):
                                if (p_id.lower(), c_id.lower()) not in target_edges:
                                    missing["missing_spawn_edges"] += 1
                                    issues.append(f"Source spawn edge missing in target: {p_id} -> {c_id}")
                    elif kind == "thread_history":
                        if "thread_turns" in stables:
                            dst_turns = {(str(r[0]).lower(), str(r[1])) for r in dconn.execute("SELECT thread_id, turn_id FROM thread_turns")} if "thread_turns" in dtables else set()
                            for sid, turn_id in sconn.execute("SELECT thread_id, turn_id FROM thread_turns"):
                                if (str(sid).lower(), str(turn_id)) not in dst_turns:
                                    missing["missing_turns"] += 1
                                    issues.append(f"Source turn missing in target thread_history: {sid}/{turn_id}")
                        if "thread_history_projection_state" in stables:
                            dst_proj = {str(r[0]).lower() for r in dconn.execute("SELECT thread_id FROM thread_history_projection_state")} if "thread_history_projection_state" in dtables else set()
                            for (sid,) in sconn.execute("SELECT thread_id FROM thread_history_projection_state"):
                                if str(sid).lower() not in dst_proj:
                                    missing["missing_projections"] += 1
                                    issues.append(f"Source projection missing in target thread_history: {sid}")
                    elif kind == "memories" and "stage1_outputs" in stables:
                        dst_mem = {str(r[0]).lower() for r in dconn.execute("SELECT thread_id FROM stage1_outputs")} if "stage1_outputs" in dtables else set()
                        for (tid,) in sconn.execute("SELECT thread_id FROM stage1_outputs"):
                            if str(tid).lower() not in dst_mem:
                                missing["missing_db_memories"] += 1
                                issues.append(f"Source DB memory missing in target: {tid}")
                    elif kind == "goals" and "thread_goals" in stables:
                        dst_goals = {str(r[0]).lower() for r in dconn.execute("SELECT thread_id FROM thread_goals")} if "thread_goals" in dtables else set()
                        for (tid,) in sconn.execute("SELECT thread_id FROM thread_goals"):
                            if str(tid).lower() not in dst_goals:
                                missing["missing_goals"] += 1
                                issues.append(f"Source goal missing in target: {tid}")
                finally:
                    dconn.close()
                    sconn.close()

        for fmeta in manifest.get("files", []):
            scope, rel = fmeta["scope"], fmeta["rel_path"]
            assert_safe_rel_path(rel, code="unsafe_bundle")
            if scope == "codex" and rel.startswith(("sessions/", "archived_sessions/")) and rel.endswith((".jsonl", ".jsonl.zst")):
                _, sid = parse_rollout_ids(Path(rel).name)
                if sid and sid not in seg_files:
                    missing["missing_segments"] += 1
                    issues.append(f"Source rollout segment missing on target: {rel}")
                continue
            if scope == "codex" and (rel in {"session_index.jsonl", "history.jsonl"} or classify_sqlite_db(Path(rel).name)):
                continue
            if scope == "agents_skills":
                status = _asset_status(agents_dst.absolute(), rel, fmeta["sha256"], actual_files)
                if status == "modified":
                    missing["modified_agent_assets"] += 1
                if status != "missing":
                    continue
            elif rel in renames:
                if _asset_status(codex_dst.resolve(), rel, fmeta["sha256"], renames) != "missing":
                    continue
            elif (codex_dst / rel).is_file():
                continue
            missing["missing_assets"] += 1
            issues.append(f"Migrated asset missing on target: {rel}")
    return missing


def _load_cold_cutover_mapping(codex_dst: Path) -> dict[str, Any] | None:
    """Detect restore-report.json next to an isolated --restore-to copy for detached cold-cutover verification."""
    resolved_dst = codex_dst.expanduser().resolve()
    report_path = resolved_dst.parent / "restore-report.json"
    if not report_path.is_file() or is_link_or_reparse(report_path):
        return None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if report.get("recovery_mode") != "isolated_copy" or not report.get("ok"):
        return None
    mapping = report.get("cold_cutover_mapping")
    if not isinstance(mapping, dict):
        return None
    restored_raw = mapping.get("restored_codex_home") or report.get("restored_codex_home")
    source_raw = mapping.get("source_codex_home")
    if not isinstance(restored_raw, str) or not isinstance(source_raw, str):
        return None
    try:
        if Path(restored_raw).expanduser().resolve() != resolved_dst:
            return None
    except OSError:
        return None

    def _opt_path(key: str) -> Path | None:
        val = mapping.get(key)
        return Path(val).expanduser() if isinstance(val, str) and val else None

    extras: list[tuple[Path, Path]] = []
    for item in mapping.get("extra_mappings", []):
        if isinstance(item, dict) and isinstance(item.get("source"), str) and isinstance(item.get("restored"), str):
            extras.append((Path(item["source"]).expanduser(), Path(item["restored"]).expanduser()))

    return {
        "source_home": _opt_path("source_home"),
        "source_codex_home": Path(source_raw).expanduser(),
        "restored_codex_home": resolved_dst,
        "source_agents_skills_dir": _opt_path("source_agents_skills_dir"),
        "restored_agents_skills_dir": _opt_path("restored_agents_skills_dir"),
        "source_project_root": _opt_path("source_project_root"),
        "restored_project_root": _opt_path("restored_project_root"),
        "catalog_existed_before": bool(mapping.get("catalog_existed_before", False)),
        "preserved_projects": [str(x) for x in report.get("preserved_projects", []) if isinstance(x, str)],
        "extra_mappings": extras,
        "codex_renames_by_bundle": mapping.get("codex_renames_by_bundle", {}),
        **({"agent_files_by_bundle": mapping["agent_files_by_bundle"]} if "agent_files_by_bundle" in mapping else {}),
    }


def verify_codex(
    *,
    target_codex_home: Path | None = None,
    target_agents_skills_dir: Path | None = None,
    project_root: Path | None = None,
    bundle_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only verification of target SQLite DBs, rollouts, project tree, directories, offsets & catalog."""
    codex_dst = (target_codex_home or default_codex_home()).expanduser()
    if not codex_dst.is_dir():
        raise MigrationError(f"Target Codex home does not exist: {codex_dst}", code="target_not_found")

    cold_cutover = _load_cold_cutover_mapping(codex_dst)
    if cold_cutover is not None:
        agents_dst = cold_cutover["restored_agents_skills_dir"] or codex_dst.parent / "agents_skills"
        if target_agents_skills_dir is not None and target_agents_skills_dir.expanduser().absolute() not in (
            cold_cutover["source_agents_skills_dir"], agents_dst.absolute(),
        ):
            raise MigrationError("The skills directory does not match the isolated restore report", code="invalid_argument")
    else:
        agents_dst = (target_agents_skills_dir or default_agents_skills_dir()).expanduser()

    target_home = codex_dst.parent if target_codex_home else Path.home()
    if project_root is not None:
        proj_root = project_root.expanduser()
        if (
            cold_cutover is not None
            and cold_cutover.get("source_project_root") is not None
            and cold_cutover.get("restored_project_root") is not None
            and proj_root == cold_cutover["source_project_root"]
        ):
            proj_root = cold_cutover["restored_project_root"]
    elif cold_cutover is not None and cold_cutover.get("restored_project_root") is not None:
        proj_root = cold_cutover["restored_project_root"]
    else:
        proj_root = (target_home / "research" / "projects").expanduser()

    def _resolve_managed_codex_path(raw_path: str) -> Path | None:
        p = Path(raw_path).expanduser()
        if cold_cutover is None:
            return p
        for prefix in (cold_cutover["source_codex_home"], cold_cutover["restored_codex_home"]):
            if prefix is None:
                continue
            try:
                return cold_cutover["restored_codex_home"] / p.relative_to(prefix)
            except ValueError:
                continue
        return None

    project_mappings: list[tuple[Path, Path]] = []
    if cold_cutover is not None:
        project_mappings.extend(cold_cutover["extra_mappings"])
        for scope in ("codex_home", "project_root", "agents_skills_dir"):
            source, restored = cold_cutover[f"source_{scope}"], cold_cutover[f"restored_{scope}"]
            if source is not None and restored is not None:
                project_mappings.append((source, restored))
        project_mappings.sort(key=lambda pair: len(pair[0].parts), reverse=True)

    def _resolve_managed_project_path(raw_path: str) -> tuple[Path, bool]:
        """Return (path_to_check, is_external_cutover_path) without ever falling back to moved source dirs."""
        p = Path(raw_path).expanduser()
        if cold_cutover is None:
            return p, False
        for source, restored in project_mappings:
            if p.is_relative_to(source):
                return restored / p.relative_to(source), False
        return p, True

    issues: list[str] = []
    db_checks: dict[str, Any] = {}
    counts: dict[str, int] = {
        "total_threads": 0, "root_threads": 0, "child_threads": 0, "archived_threads": 0,
        "projects": 0, "project_roots": 0, "threads_assigned_to_project": 0,
        "missing_rollouts": 0, "missing_attachments": 0, "windows_project_roots": 0,
        "missing_project_root_dirs": 0, "missing_cwd_dirs": 0,
        "projection_offset_mismatches": 0, "history_base_offset_mismatches": 0,
        "db_memories": 0, "memory_files": 0, "custom_skill_files": 0,
    }
    dbs = {k: p for p in sorted(codex_dst.iterdir()) if p.is_file() and (k := classify_sqlite_db(p.name))}
    if "state" not in dbs:
        issues.append(f"No state_*.sqlite database found in {codex_dst}")

    for kind, db_path in sorted(dbs.items()):
        conn = open_sqlite_readonly(db_path)
        try:
            integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
            fk_err = len(conn.execute("PRAGMA foreign_key_check").fetchall()) if kind == "state" else 0
            db_checks[kind] = {"file": db_path.name, "integrity": integ, "foreign_key_errors": fk_err}
            if integ != "ok":
                issues.append(f"{db_path.name} integrity_check returned {integ}")
            if fk_err:
                issues.append(f"{db_path.name} has {fk_err} foreign key violations")
        finally:
            conn.close()

    seg_files: dict[str, Path] = {}
    for branch in ("sessions", "archived_sessions"):
        if (bdir := codex_dst / branch).is_dir():
            for p in bdir.rglob("*.jsonl*"):
                if p.is_file() and not is_link_or_reparse(p) and (sid := parse_rollout_ids(p.name)[1]):
                    seg_files[sid] = p

    target_tids: set[str] = set()
    target_pids: set[str] = set()
    target_edges: set[tuple[str, str]] = set()
    if "state" in dbs:
        conn = open_sqlite_readonly(dbs["state"])
        conn.row_factory = sqlite3.Row
        try:
            st = set(table_names(conn))
            if "thread_spawn_edges" in st:
                target_edges = {(r[0].lower(), r[1].lower()) for r in conn.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges")}
            children = {c for _, c in target_edges}
            if "threads" in st:
                for row in conn.execute("SELECT id, rollout_path, cwd, archived, project_id FROM threads"):
                    tid = row["id"].lower()
                    target_tids.add(tid)
                    counts["total_threads"] += 1
                    counts["child_threads" if tid in children else "root_threads"] += 1
                    counts["archived_threads"] += int(bool(row["archived"]))
                    counts["threads_assigned_to_project"] += int(row["project_id"] is not None)
                    raw_rp = str(row["rollout_path"] or "")
                    rp = _resolve_managed_codex_path(raw_rp)
                    if rp is None or (not rp.is_file() and not Path(str(rp) + ".zst").is_file()):
                        counts["missing_rollouts"] += 1
                        issues.append(f"Missing rollout file for thread {tid}: {raw_rp}")
                    cwd_val = row["cwd"] or ""
                    if is_windows_path(cwd_val) or not Path(cwd_val).is_absolute():
                        counts["missing_cwd_dirs"] += 1
                        issues.append(f"Thread {tid} cwd directory missing or unmapped: {cwd_val}")
                    else:
                        cwd_check, is_ext_cwd = _resolve_managed_project_path(cwd_val)
                        if not is_ext_cwd and not cwd_check.is_dir():
                            counts["missing_cwd_dirs"] += 1
                            issues.append(f"Thread {tid} cwd directory missing or unmapped: {cwd_val}")
            if "thread_attachments" in st and "payload" in set(table_columns(conn, "thread_attachments")):
                for (payload_raw,) in conn.execute("SELECT payload FROM thread_attachments"):
                    if not isinstance(payload_raw, str):
                        continue
                    try:
                        att_obj = json.loads(payload_raw)
                    except Exception:
                        continue
                    if isinstance(att_obj, dict) and isinstance(att_obj.get("path"), str):
                        att_p = _resolve_managed_codex_path(att_obj["path"])
                        if att_p is not None and not att_p.is_file():
                            counts["missing_attachments"] += 1
                            issues.append(f"Missing managed attachment file: {att_obj['path']}")
            if "projects" in st:
                target_pids = {r[0] for r in conn.execute("SELECT id FROM projects")}
                counts["projects"] = len(target_pids)
            if "project_roots" in st:
                for row in conn.execute("SELECT project_id, path FROM project_roots"):
                    counts["project_roots"] += 1
                    if is_windows_path(row["path"]) or not Path(row["path"]).is_absolute():
                        counts["windows_project_roots"] += 1
                        issues.append(f"Project {row['project_id']} still has Windows root: {row['path']}")
                    else:
                        pr_check, is_ext_pr = _resolve_managed_project_path(row["path"])
                        if not is_ext_pr and not pr_check.is_dir():
                            counts["missing_project_root_dirs"] += 1
                            issues.append(f"Project {row['project_id']} root directory missing on disk: {row['path']}")
        finally:
            conn.close()

    _verify_offsets(dbs.get("thread_history"), seg_files, counts, issues)

    if "memories" in dbs:
        conn = open_sqlite_readonly(dbs["memories"])
        try:
            if "stage1_outputs" in set(table_names(conn)):
                counts["db_memories"] = conn.execute("SELECT count(*) FROM stage1_outputs").fetchone()[0]
        finally:
            conn.close()

    dummy: dict[str, int] = collections.Counter()
    counts["memory_files"] = len(walk_safe_files(codex_dst / "memories", exclusions=dummy, skip_top=set())) + int((codex_dst / "AGENTS.md").is_file())
    counts["custom_skill_files"] = len(walk_safe_files(codex_dst / "skills", exclusions=dummy, skip_top={".system"})) + len(walk_safe_files(agents_dst, exclusions=dummy, skip_top={".system"}))

    catalog_path = proj_root / "catalog.json"
    catalog_ok, catalog_projects = True, 0
    if cold_cutover is not None:
        expected_cat_pids = set(cold_cutover["preserved_projects"])
        expect_catalog = bool(expected_cat_pids) or bool(cold_cutover.get("catalog_existed_before"))
    else:
        expected_cat_pids = target_pids
        expect_catalog = counts["projects"] > 0

    if catalog_path.is_file() or expect_catalog:
        if catalog_path.is_file():
            cat = json.loads(catalog_path.read_text(encoding="utf-8"))
            cat_entries = cat.get("projects", [])
            catalog_projects = len(cat_entries)
            cat_pids = {e.get("project_id") for e in cat_entries if isinstance(e, dict)}
            for missing_pid in sorted(expected_cat_pids - cat_pids):
                catalog_ok = False
                issues.append(f"Project missing from distributed catalog: {missing_pid}")
            for entry in cat_entries:
                ws_check, is_ext_ws = _resolve_managed_project_path(entry["cloud_workspace"])
                if not is_ext_ws and (not ws_check.is_dir() or not (ws_check / "DATA-LOCATIONS.md").is_file()):
                    catalog_ok = False
                    issues.append(f"Missing cloud workspace or DATA-LOCATIONS.md for {entry.get('name')}")
                for troot in entry.get("target_roots", []):
                    tr_check, is_ext_tr = _resolve_managed_project_path(troot)
                    if not is_ext_tr and not tr_check.is_dir():
                        catalog_ok = False
                        issues.append(f"Missing mapped project root directory for {entry.get('name')}: {troot}")
        elif expect_catalog:
            catalog_ok = False
            issues.append(f"Expected distributed data catalog missing: {catalog_path}")

    bundle_check = (
        _verify_against_bundle(
            bundle_path=bundle_path, codex_dst=codex_dst, agents_dst=agents_dst, dbs=dbs,
            target_tids=target_tids, target_pids=target_pids, target_edges=target_edges,
            seg_files=seg_files, cold_cutover=cold_cutover, issues=issues,
        )
        if bundle_path is not None
        else None
    )

    return {
        "ok": len(issues) == 0, "action": "verify", "target_codex_home": str(codex_dst),
        "cold_cutover_copy": cold_cutover is not None,
        "cold_cutover_source_codex_home": str(cold_cutover["source_codex_home"]) if cold_cutover is not None else None,
        "databases": db_checks, "counts": counts,
        "catalog": {"path": str(catalog_path), "ok": catalog_ok, "projects": catalog_projects},
        "bundle_check": bundle_check, "issues": issues,
    }


def run_end_to_end(
    *,
    target: str,
    apply: bool = False,
    codex_home: Path | None = None,
    agents_skills_dir: Path | None = None,
    output_bundle: Path | None = None,
    remote_dir: str = "~/agent-move/incoming",
    remote_codex_home: str | None = None,
    project_root: str | None = None,
    provider: str | None = "sai",
    map_specs: Sequence[str] = (),
    dataset_specs: Sequence[str] = (),
    cloud_drive: str | None = None,
    device_label: str | None = None,
    jobs: int = DEFAULT_JOBS,
    chunk_bytes: int = DEFAULT_CHUNK_MB * 1024 * 1024,
    ssh_opts: Sequence[str] = (),
    update_existing: bool = False,
    ssh_runner: SshRunner | None = None,
    progress_stream: Any = None,
) -> dict[str, Any]:
    """One-command pipeline: export -> parallel upload -> remote self-deploy -> import -> verify."""
    runner = ssh_runner or default_ssh_runner
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    tmp_dir = Path(tempfile.mkdtemp(prefix="sai-codex-run-")) if output_bundle is None else None
    bundle_path = (tmp_dir / f"codex-migration-{stamp}.zip") if tmp_dir is not None else output_bundle.expanduser()

    try:
        export_res = export_codex(output_path=bundle_path, codex_home=codex_home, agents_skills_dir=agents_skills_dir, device_label=device_label)
        upload_res = upload_bundle(
            bundle_path=bundle_path, target=target, remote_dir=remote_dir, jobs=jobs, chunk_bytes=chunk_bytes,
            ssh_opts=ssh_opts, expected_sha256=export_res["bundle_sha256"], ssh_runner=runner, progress_stream=progress_stream,
        )

        standalone_bytes = build_standalone_script().encode("utf-8")
        ship_py = (
            "import os,sys; from pathlib import Path; d=Path(os.path.expanduser(sys.argv[1])); "
            "d.mkdir(parents=True,exist_ok=True); p=d/'codex_migrate.py'; p.write_bytes(sys.stdin.buffer.read()); print(p)"
        )
        s_rc, s_out, s_err = runner(remote_python_cmd(target, ssh_opts, ship_py, [remote_dir]), standalone_bytes)
        if s_rc != 0:
            raise MigrationError(f"Failed to deploy helper on {target}: {s_err.decode('utf-8', errors='replace').strip()}", code="remote_deploy_failed")
        remote_tool = s_out.decode("utf-8").strip().splitlines()[-1]

        imp_argv = ["python3", remote_tool, "import", upload_res["remote_path"], "--json", "--expected-sha256", export_res["bundle_sha256"], "--apply" if apply else "--preview"]
        if update_existing:
            imp_argv.append("--update-existing")
        for flag, val in (("--codex-home", remote_codex_home), ("--project-root", project_root), ("--provider", provider), ("--cloud-drive", cloud_drive), ("--source-device", device_label)):
            if val:
                imp_argv.extend([flag, val])
        for m in map_specs:
            imp_argv.extend(["--map", m])
        for ds in dataset_specs:
            imp_argv.extend(["--dataset", ds])

        i_rc, i_out, i_err = runner([*ssh_base_cmd(target, ssh_opts), " ".join(shlex.quote(a) for a in imp_argv)], None)
        if i_rc != 0:
            raise MigrationError(f"Remote import failed on {target}: {i_err.decode('utf-8', errors='replace').strip() or i_out.decode('utf-8', errors='replace').strip()}", code="remote_import_failed")
        import_res = json.loads(i_out.decode("utf-8"))

        verify_res: dict[str, Any] | None = None
        if apply:
            v_argv = ["python3", remote_tool, "verify", "--json", "--bundle", upload_res["remote_path"]]
            if remote_codex_home:
                v_argv.extend(["--codex-home", remote_codex_home])
            if project_root:
                v_argv.extend(["--project-root", project_root])
            v_rc, v_out, v_err = runner([*ssh_base_cmd(target, ssh_opts), " ".join(shlex.quote(a) for a in v_argv)], None)
            if v_rc != 0:
                raise MigrationError(f"Remote verify failed on {target}: {v_err.decode('utf-8', errors='replace').strip()}", code="remote_verify_failed")
            verify_res = json.loads(v_out.decode("utf-8"))

        return {
            "ok": bool(import_res.get("ok") and (verify_res is None or verify_res.get("ok"))),
            "action": "run", "mode": "apply" if apply else "preview", "target": target,
            "export": export_res, "upload": upload_res, "import": import_res, "verify": verify_res,
        }
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def format_human_summary(result: dict[str, Any]) -> str:
    action = result.get("action")
    lines: list[str] = []
    if action == "export":
        st = result.get("stats", {})
        lines.extend([
            f"Exported Codex bundle: {result['bundle']} ({result.get('bundle_bytes', 0) / 1048576:.2f} MB)",
            f"  SHA-256:   {result['bundle_sha256']}",
            f"  Threads:   {st.get('threads', 0)} (archived: {st.get('archived_threads', 0)}, subagent edges: {st.get('spawn_edges', 0)})",
            f"  Segments:  {st.get('sessions_segments', 0)} active + {st.get('archived_segments', 0)} archived ({st.get('zstd_segments', 0)} zstd)",
            f"  Assets:    {st.get('memory_files', 0)} memories, {st.get('custom_skill_files', 0)} custom skills, {st.get('attachment_files', 0)} attachments",
            f"  Projects:  {st.get('projects', 0)}  |  Zstd: {result.get('zstd_backend')}",
        ])
        if result.get("exclusions"):
            lines.append("  Excluded:  " + ", ".join(f"{k}={v}" for k, v in result["exclusions"].items()))
    elif action == "upload":
        lines.extend([
            f"Uploaded bundle to {result['target']}:{result['remote_path']} ({result.get('bundle_bytes', 0) / 1048576:.2f} MB)",
            f"  Chunks:    {result['chunks_uploaded']} uploaded, {result['chunks_reused']} reused / {result['chunks_total']} total ({result['elapsed_seconds']}s)",
            f"  SHA-256:   {result['bundle_sha256']} (verified)",
        ])
    elif action == "import":
        tag = "APPLIED" if result.get("mode") == "apply" else "PREVIEW (no changes written)"
        lines.extend([
            f"Codex import [{tag}] -> {result['target_codex_home']}",
            f"  Segments:  {result['segments_converted']} converted ({result['history_base_links']} history_base links)",
            f"  Messages:  {result['message_records_checked']} checked, {result['message_records_changed']} modified",
            f"  Projects:  {result['projects_planned']} planned, {result['restored_project_root_threads']} root / {result['restored_project_total_threads']} total threads restored ({result['unassigned_root_threads']} ungrouped)",
            f"  Files:     {result['files_planned']} planned, {result['files_skipped_identical']} identical",
        ])
        if result.get("threads_updated"):
            lines.append(f"  Updated:   {len(result['threads_updated'])} fast-forwarded threads")
        if result.get("thread_conflicts"):
            lines.append(f"  Conflicts: {len(result['thread_conflicts'])} existing threads differ on source (pass --update-existing for safe fast-forwards)")
        if result.get("catalog_path"):
            lines.append(f"  Catalog:   {result['catalog_path']}")
        if result.get("backup_dir"):
            lines.extend([f"  Backup:    {result['backup_dir']}", f"  Rollback:  {result['rollback_command']}"])
        elif result.get("mode") == "preview":
            lines.append("  Next step: re-run with --apply to write changes (an automatic write-ahead backup is taken first).")
    elif action == "verify":
        c = result.get("counts", {})
        lines.extend([
            f"Codex verification [{'PASSED' if result.get('ok') else 'FAILED'}] ({result['target_codex_home']})",
            f"  Threads:   {c.get('total_threads', 0)} total ({c.get('root_threads', 0)} root, {c.get('child_threads', 0)} child, {c.get('archived_threads', 0)} archived)",
            f"  Projects:  {c.get('projects', 0)} projects, {c.get('project_roots', 0)} roots, {c.get('threads_assigned_to_project', 0)} assigned threads",
            f"  Memories:  {c.get('memory_files', 0)} files, {c.get('db_memories', 0)} DB rows; custom skill files: {c.get('custom_skill_files', 0)}",
            f"  Catalog:   {'OK' if result.get('catalog', {}).get('ok') else 'ISSUES'} ({result.get('catalog', {}).get('projects', 0)} projects)",
            *(f"  ISSUE:     {issue}" for issue in result.get("issues", [])),
        ])
        modified = (result.get("bundle_check") or {}).get("modified_agent_assets", 0)
        if modified:
            lines.append(f"  Agent files modified since import: {modified}")
    elif action == "rollback":
        if result.get("status") == "deferred_source_changed":
            lines.extend([
                f"Isolated-copy rollback DEFERRED (source files kept changing during snapshot): live CODEX_HOME untouched ({result['backup_dir']})",
                f"  Detail:    {result.get('deferred_detail', 'source_changed_during_snapshot')}",
                "  Next step: retry --restore-to once writes settle, or stop Codex and run offline in-place rollback.",
            ])
        elif result.get("recovery_mode") == "isolated_copy":
            cost = result.get("isolated_copy_cost", {})
            lines.extend([
                f"Isolated-copy rollback completed into {result['restore_to']} (live CODEX_HOME untouched)",
                f"  Restored:  {result['restored_codex_home']}",
                f"  Threads:   {result.get('rolled_back_threads', 0)} rolled back, {len(result.get('preserved_modified_threads', []))} modified preserved, {len(result.get('preserved_post_migration_threads', []))} post-migration preserved",
                f"  Files:     {result['restored_files']} restored, {result['removed_files']} removed, {len(result.get('preserved_modified_files', []))} modified preserved",
                f"  Copied:    {cost.get('copied_bytes', 0) / 1048576:.2f} MB (cutover required after stopping Codex)",
                f"  Next step: {cost.get('cutover_hint', 'Stop Codex and swap restored_codex_home into CODEX_HOME.')}",
            ])
        elif result.get("status") == "deferred_target_active" or result.get("active_writers"):
            lines.append(
                f"Offline in-place rollback DEFERRED ({result.get('deferred_reason') or 'active_writer_open'}): target CODEX_HOME is active ({result['backup_dir']})"
            )
            for item in result.get("active_writers", []):
                lines.append(f"  Active:    {item['path']} (pid={item.get('pid')})")
            lines.append("  Boundary:  Native Codex has no whole-CODEX_HOME exclusive lock; in-place rollback requires Codex to be stopped first.")
            lines.append(f"  Safe copy: {result.get('recommended_safe_alternative', 're-run with --restore-to <isolated_dir>')} (zero writes to live CODEX_HOME)")
            lines.append("  Or retry:  stop all Codex processes, then re-run rollback on the same backup directory.")
        else:
            lines.extend([
                f"Offline in-place rollback completed from {result['backup_dir']}",
                f"  Threads:   {result.get('rolled_back_threads', 0)} rolled back, {len(result.get('preserved_modified_threads', []))} modified preserved, {len(result.get('preserved_post_migration_threads', []))} post-migration preserved",
                f"  Files:     {result['restored_files']} restored, {result['removed_files']} removed, {len(result.get('preserved_modified_files', []))} modified preserved",
                f"  Dirs:      {result['removed_dirs']} empty directories removed",
            ])
    elif action == "run":
        for key in ("export", "upload", "import", "verify"):
            if result.get(key):
                lines.append(format_human_summary(result[key]).rstrip())
    elif action == "export-standalone":
        lines.append(f"Wrote standalone Python 3.9+ tool: {result['output']} ({result['bytes']} bytes)")
    else:
        lines.append(json.dumps(result, ensure_ascii=False, indent=2))
    return "\n".join(lines) + "\n"


def add_codex_subparsers(subparsers: Any, *, include_json_flag: bool = True) -> dict[str, argparse.ArgumentParser]:
    parsers: dict[str, argparse.ArgumentParser] = {}

    def _add(name: str, help_text: str) -> argparse.ArgumentParser:
        p = subparsers.add_parser(name, help=help_text)
        if include_json_flag:
            p.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
        parsers[name] = p
        return p

    p_exp = _add("export", "read-only export of local Codex history, DBs, memories, skills, and projects")
    p_exp.add_argument("--output", "-o", required=True, help="output bundle .zip path")
    p_exp.add_argument("--codex-home", help="source Codex directory (default: ~/.codex or CODEX_HOME)")
    p_exp.add_argument("--agents-skills", help="source ~/.agents/skills directory")
    p_exp.add_argument("--device-label", help="origin device label recorded in manifest")

    p_up = _add("upload", "multi-stream parallel chunked SSH upload with resume and SHA-256 verification")
    p_up.add_argument("bundle", help="local bundle .zip path")
    p_up.add_argument("--target", required=True, help="SSH target (e.g. sai or user@host)")
    p_up.add_argument("--remote-dir", default="~/agent-move/incoming", help="remote destination directory")
    p_up.add_argument("--jobs", "-j", type=int, default=DEFAULT_JOBS, help=f"parallel SSH streams (default: {DEFAULT_JOBS})")
    p_up.add_argument("--chunk-mb", type=int, default=DEFAULT_CHUNK_MB, help=f"chunk size in MB (default: {DEFAULT_CHUNK_MB})")
    p_up.add_argument("--ssh-opt", action="append", default=[], help="extra ssh -o Option=Value (repeatable)")
    p_up.add_argument("--expected-sha256", help="optional precomputed bundle SHA-256")

    p_imp = _add("import", "merge bundle on server, restore project tree & offsets, and build data catalog")
    p_imp.add_argument("bundle", help="bundle .zip path")
    mg = p_imp.add_mutually_exclusive_group()
    mg.add_argument("--preview", action="store_true", help="dry-run validation and plan only (default)")
    mg.add_argument("--apply", action="store_true", help="take write-ahead backup and apply migration")
    p_imp.add_argument("--codex-home", help="target Codex directory (default: ~/.codex)")
    p_imp.add_argument("--agents-skills", help="target ~/.agents/skills directory")
    p_imp.add_argument("--project-root", help="cloud workspace root for restored projects (default: ~/research/projects)")
    p_imp.add_argument("--fallback-cwd", help="fallback cwd for unmapped threads (default: user home)")
    p_imp.add_argument("--provider", help="rebind model_provider on migrated threads/headers (e.g. sai)")
    p_imp.add_argument("--map", dest="maps", action="append", default=[], metavar="OLD=NEW", help="explicit directory mapping (repeatable)")
    p_imp.add_argument("--dataset", dest="datasets", action="append", default=[], metavar="PROJECT=PATH[:ROLE]", help="extra origin data path for project catalog")
    p_imp.add_argument("--cloud-drive", help="optional Windows cloud drive letter mapped to target home (e.g. Z:)")
    p_imp.add_argument("--source-device", help="override source device ID in distributed data catalog")
    p_imp.add_argument("--expected-sha256", help="verify bundle SHA-256 before import")
    p_imp.add_argument("--update-existing", action="store_true", help="safely fast-forward unmodified target threads when source strictly adds newer turns")

    p_ver = _add("verify", "read-only post-import verification of SQLite integrity, project tree, offsets & catalog")
    p_ver.add_argument("--codex-home", help="target Codex directory (default: ~/.codex)")
    p_ver.add_argument("--agents-skills", help="target ~/.agents/skills directory")
    p_ver.add_argument("--project-root", help="cloud project root containing catalog.json")
    p_ver.add_argument("--bundle", help="optional source bundle .zip for cross-checking threads, DBs, and assets")

    p_rb = _add(
        "rollback",
        "offline in-place rollback (stop Codex first) or zero-mutation --restore-to isolated-copy recovery",
    )
    p_rb.add_argument("backup_dir", help="backup directory printed by import --apply")
    p_rb.add_argument(
        "--restore-to",
        help="build a verified rolled-back copy inside a fresh empty isolated directory without modifying live CODEX_HOME (safe when target may still be active; requires extra disk space and offline cutover)",
    )
    p_rb.add_argument("--bundle", dest="bundle_paths", action="append", default=[], metavar="PATH",
                      help="locate a previous import bundle for --restore-to (repeatable)")

    p_run = _add("run", "one-command end-to-end export, parallel upload, remote import, and verify")
    p_run.add_argument("--target", required=True, help="SSH target (e.g. sai or user@host)")
    rg = p_run.add_mutually_exclusive_group()
    rg.add_argument("--preview", action="store_true", help="export, upload, and run remote preview only (default)")
    rg.add_argument("--apply", action="store_true", help="export, upload, apply remote migration with backup, and verify")
    p_run.add_argument("--output", "-o", help="optional local bundle path to retain (default: temporary file)")
    p_run.add_argument("--codex-home", help="source Codex directory (default: ~/.codex)")
    p_run.add_argument("--agents-skills", help="source ~/.agents/skills directory")
    p_run.add_argument("--remote-dir", default="~/agent-move/incoming", help="remote staging directory")
    p_run.add_argument("--remote-codex-home", help="remote target Codex directory (default: ~/.codex)")
    p_run.add_argument("--project-root", help="remote cloud project root (default: ~/research/projects)")
    p_run.add_argument("--provider", default="sai", help="target model provider (default: sai; pass '' to keep original)")
    p_run.add_argument("--map", dest="maps", action="append", default=[], metavar="OLD=NEW", help="explicit directory mapping")
    p_run.add_argument("--dataset", dest="datasets", action="append", default=[], metavar="PROJECT=PATH[:ROLE]", help="extra origin data path for project catalog")
    p_run.add_argument("--cloud-drive", help="optional Windows drive letter for cloud home (e.g. Z:)")
    p_run.add_argument("--device-label", help="origin device identifier")
    p_run.add_argument("--jobs", "-j", type=int, default=DEFAULT_JOBS, help=f"parallel upload streams (default: {DEFAULT_JOBS})")
    p_run.add_argument("--chunk-mb", type=int, default=DEFAULT_CHUNK_MB, help=f"upload chunk size in MB (default: {DEFAULT_CHUNK_MB})")
    p_run.add_argument("--ssh-opt", action="append", default=[], help="extra ssh -o Option=Value (repeatable)")
    p_run.add_argument("--update-existing", action="store_true", help="safely fast-forward unmodified target threads when source strictly adds newer turns")

    p_st = _add("export-standalone", "export a single zero-dependency Python 3.9+ codex_migrate.py file")
    p_st.add_argument("--output", "-o", default="codex_migrate.py", help="output standalone .py path")
    return parsers


def execute_action(action: str, args: argparse.Namespace, *, progress_stream: Any = None) -> dict[str, Any]:
    def _opt(val: str | None) -> Path | None:
        return Path(val) if val else None

    if action == "export":
        return export_codex(output_path=Path(args.output), codex_home=_opt(args.codex_home), agents_skills_dir=_opt(args.agents_skills), device_label=args.device_label)
    if action == "upload":
        return upload_bundle(bundle_path=Path(args.bundle), target=args.target, remote_dir=args.remote_dir, jobs=args.jobs, chunk_bytes=args.chunk_mb * 1048576, ssh_opts=args.ssh_opt, expected_sha256=args.expected_sha256, progress_stream=progress_stream)
    if action == "import":
        return import_codex(bundle_path=Path(args.bundle), apply=bool(args.apply), target_codex_home=_opt(args.codex_home), target_agents_skills_dir=_opt(args.agents_skills), project_root=_opt(args.project_root), fallback_cwd=_opt(args.fallback_cwd), provider=args.provider or None, map_specs=args.maps, dataset_specs=args.datasets, cloud_drive=args.cloud_drive, source_device=args.source_device, expected_sha256=args.expected_sha256, update_existing=bool(getattr(args, "update_existing", False)))
    if action == "verify":
        return verify_codex(target_codex_home=_opt(args.codex_home), target_agents_skills_dir=_opt(args.agents_skills), project_root=_opt(args.project_root), bundle_path=_opt(args.bundle))
    if action == "rollback":
        restore_to = _opt(getattr(args, "restore_to", None))
        paths = tuple(Path(p) for p in getattr(args, "bundle_paths", ()))
        if paths and restore_to is None:
            raise MigrationError("rollback --bundle requires --restore-to", code="invalid_argument")
        return rollback_migration(Path(args.backup_dir), restore_to=restore_to, bundle_paths=paths)
    if action == "run":
        return run_end_to_end(target=args.target, apply=bool(args.apply), codex_home=_opt(args.codex_home), agents_skills_dir=_opt(args.agents_skills), output_bundle=_opt(args.output), remote_dir=args.remote_dir, remote_codex_home=args.remote_codex_home, project_root=args.project_root, provider=args.provider or None, map_specs=args.maps, dataset_specs=args.datasets, cloud_drive=args.cloud_drive, device_label=args.device_label, jobs=args.jobs, chunk_bytes=args.chunk_mb * 1048576, ssh_opts=args.ssh_opt, update_existing=bool(getattr(args, "update_existing", False)), progress_stream=progress_stream)
    if action == "export-standalone":
        out = Path(args.output).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        content = build_standalone_script().encode("utf-8")
        out.write_bytes(content)
        out.chmod(0o755)
        return {"ok": True, "action": "export-standalone", "output": str(out), "bytes": len(content)}
    raise MigrationError(f"Unknown migration action: {action}", code="unknown_action")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codex_migrate.py", description="SAI Codex one-click migration & distributed research data catalog tool")
    parser.add_argument("--version", action="version", version=f"%(prog)s {TOOL_VERSION}")
    add_codex_subparsers(parser.add_subparsers(dest="migrate_action", required=True), include_json_flag=True)
    args = parser.parse_args(argv)
    try:
        result = execute_action(args.migrate_action, args, progress_stream=None if args.json else sys.stderr)
    except MigrationError as exc:
        err_payload: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.backup_dir:
            err_payload["backup_dir"] = exc.backup_dir
        if getattr(args, "json", False):
            sys.stderr.write(json.dumps({"ok": False, "error": err_payload}, ensure_ascii=False) + "\n")
        else:
            sys.stderr.write(f"ERROR [{exc.code}]: {exc.message}\n")
        return 1
    sys.stdout.write((json.dumps(result, ensure_ascii=False, indent=2) + "\n") if args.json else format_human_summary(result))
    return 0 if result.get("ok", True) else 1
