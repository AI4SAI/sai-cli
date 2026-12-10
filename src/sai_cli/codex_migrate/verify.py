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
import zipfile
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import (
    DEFAULT_CHUNK_MB,
    DEFAULT_JOBS,
    TOOL_VERSION,
    MigrationError,
    classify_sqlite_db,
    default_agents_skills_dir,
    default_codex_home,
    is_link_or_reparse,
    is_windows_path,
    open_sqlite_readonly,
    parse_rollout_ids,
    table_columns,
    table_names,
)
from .export import export_codex, walk_safe_files
from .importer import import_codex, rollback_migration
from .rollout import decode_segment_header
from .transfer import (
    SshRunner,
    default_ssh_runner,
    remote_python_cmd,
    ssh_base_cmd,
    upload_bundle,
)

_STANDALONE_MODULES = ("common", "export", "transfer", "catalog", "rollout", "importer", "verify")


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
                    if p and p.suffix == ".jsonl":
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
                    if not (p and p.suffix == ".jsonl"):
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
            parent_p = seg_files.get(hb["thread_id"].lower())
            if parent_p and parent_p.suffix == ".jsonl":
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


def verify_codex(
    *,
    target_codex_home: Path | None = None,
    target_agents_skills_dir: Path | None = None,
    project_root: Path | None = None,
    bundle_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only verification of target SQLite DBs, rollouts, project tree, offsets & catalog."""
    codex_dst = (target_codex_home or default_codex_home()).expanduser()
    agents_dst = (target_agents_skills_dir or default_agents_skills_dir()).expanduser()
    target_home = codex_dst.parent if target_codex_home else Path.home()
    proj_root = (project_root or (target_home / "research" / "projects")).expanduser()
    if not codex_dst.is_dir():
        raise MigrationError(f"Target Codex home does not exist: {codex_dst}", code="target_not_found")

    issues: list[str] = []
    db_checks: dict[str, Any] = {}
    counts: dict[str, int] = {
        "total_threads": 0, "root_threads": 0, "child_threads": 0, "archived_threads": 0,
        "projects": 0, "project_roots": 0, "threads_assigned_to_project": 0,
        "missing_rollouts": 0, "windows_project_roots": 0,
        "projection_offset_mismatches": 0, "history_base_offset_mismatches": 0,
        "db_memories": 0, "memory_files": 0, "custom_skill_files": 0,
    }
    dbs = {k: p for p in sorted(codex_dst.iterdir()) if p.is_file() and (k := classify_sqlite_db(p.name))}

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
    if "state" in dbs:
        conn = open_sqlite_readonly(dbs["state"])
        conn.row_factory = sqlite3.Row
        try:
            st = set(table_names(conn))
            if "threads" in st:
                children = {r[0].lower() for r in conn.execute("SELECT child_thread_id FROM thread_spawn_edges")} if "thread_spawn_edges" in st else set()
                for row in conn.execute("SELECT id, rollout_path, archived, project_id FROM threads"):
                    tid = row["id"].lower()
                    target_tids.add(tid)
                    counts["total_threads"] += 1
                    counts["child_threads" if tid in children else "root_threads"] += 1
                    counts["archived_threads"] += int(bool(row["archived"]))
                    counts["threads_assigned_to_project"] += int(row["project_id"] is not None)
                    rp = Path(row["rollout_path"])
                    if not rp.is_file() and not Path(str(rp) + ".zst").is_file():
                        counts["missing_rollouts"] += 1
                        issues.append(f"Missing rollout file for thread {tid}: {rp}")
            if "projects" in st:
                counts["projects"] = conn.execute("SELECT count(*) FROM projects").fetchone()[0]
            if "project_roots" in st:
                for row in conn.execute("SELECT project_id, path FROM project_roots"):
                    counts["project_roots"] += 1
                    if is_windows_path(row["path"]):
                        counts["windows_project_roots"] += 1
                        issues.append(f"Project {row['project_id']} still has Windows root: {row['path']}")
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
    if counts["projects"] > 0:
        if catalog_path.is_file():
            cat = json.loads(catalog_path.read_text(encoding="utf-8"))
            catalog_projects = len(cat.get("projects", []))
            for entry in cat.get("projects", []):
                ws = Path(entry["cloud_workspace"])
                if not ws.is_dir() or not (ws / "DATA-LOCATIONS.md").is_file():
                    catalog_ok = False
                    issues.append(f"Missing cloud workspace or DATA-LOCATIONS.md for {entry.get('name')}")
        else:
            catalog_ok = False
            issues.append(f"Expected distributed data catalog missing: {catalog_path}")

    bundle_check: dict[str, int] | None = None
    if bundle_path is not None:
        bpath = bundle_path.expanduser()
        if not bpath.is_file():
            raise MigrationError(f"Bundle not found for verification: {bpath}", code="bundle_not_found")
        missing_threads = missing_assets = 0
        with zipfile.ZipFile(bpath, "r") as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            if "state" in manifest.get("databases", {}):
                with tempfile.TemporaryDirectory(prefix="sai-codex-verify-") as tmpdir:
                    sdb = Path(tmpdir) / manifest["databases"]["state"]
                    sdb.write_bytes(zf.read(f"codex/{manifest['databases']['state']}"))
                    sconn = open_sqlite_readonly(sdb)
                    try:
                        for (tid,) in sconn.execute("SELECT id FROM threads"):
                            if tid.lower() not in target_tids:
                                missing_threads += 1
                                issues.append(f"Source thread missing in target: {tid}")
                    finally:
                        sconn.close()
            for fmeta in manifest.get("files", []):
                scope, rel = fmeta["scope"], fmeta["rel_path"]
                if scope == "codex" and (rel.startswith(("sessions/", "archived_sessions/")) or rel in {"session_index.jsonl", "history.jsonl"} or classify_sqlite_db(Path(rel).name)):
                    continue
                if not ((codex_dst / rel) if scope == "codex" else (agents_dst / rel)).is_file():
                    missing_assets += 1
                    issues.append(f"Migrated asset missing on target: {rel}")
        bundle_check = {"missing_threads": missing_threads, "missing_assets": missing_assets}

    return {
        "ok": len(issues) == 0, "action": "verify", "target_codex_home": str(codex_dst),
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
            f"  Files:     {result['files_planned']} planned, {result['files_skipped_identical']} already present",
        ])
        if result.get("catalog_path"):
            lines.append(f"  Catalog:   {result['catalog_path']}")
        if result.get("backup_dir"):
            lines.extend([f"  Backup:    {result['backup_dir']}", f"  Rollback:  {result['rollback_command']}"])
        elif result.get("mode") == "preview":
            lines.append("  Next step: re-run with --apply to write changes (an automatic backup is taken first).")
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
    elif action == "rollback":
        lines.extend([
            f"Rollback completed from {result['backup_dir']}",
            f"  Restored:  {result['restored_files']} files/databases",
            f"  Removed:   {result['removed_files']} created files, {result['removed_dirs']} empty directories",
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
    mg.add_argument("--apply", action="store_true", help="take automatic backup and apply migration")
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

    p_ver = _add("verify", "read-only post-import verification of SQLite integrity, project tree, offsets & catalog")
    p_ver.add_argument("--codex-home", help="target Codex directory (default: ~/.codex)")
    p_ver.add_argument("--agents-skills", help="target ~/.agents/skills directory")
    p_ver.add_argument("--project-root", help="cloud project root containing catalog.json")
    p_ver.add_argument("--bundle", help="optional source bundle .zip for cross-checking threads and assets")

    p_rb = _add("rollback", "restore pre-import backup and remove newly created files")
    p_rb.add_argument("backup_dir", help="backup directory printed by import --apply")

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
        return import_codex(bundle_path=Path(args.bundle), apply=bool(args.apply), target_codex_home=_opt(args.codex_home), target_agents_skills_dir=_opt(args.agents_skills), project_root=_opt(args.project_root), fallback_cwd=_opt(args.fallback_cwd), provider=args.provider or None, map_specs=args.maps, dataset_specs=args.datasets, cloud_drive=args.cloud_drive, source_device=args.source_device, expected_sha256=args.expected_sha256)
    if action == "verify":
        return verify_codex(target_codex_home=_opt(args.codex_home), target_agents_skills_dir=_opt(args.agents_skills), project_root=_opt(args.project_root), bundle_path=_opt(args.bundle))
    if action == "rollback":
        return rollback_migration(Path(args.backup_dir))
    if action == "run":
        return run_end_to_end(target=args.target, apply=bool(args.apply), codex_home=_opt(args.codex_home), agents_skills_dir=_opt(args.agents_skills), output_bundle=_opt(args.output), remote_dir=args.remote_dir, remote_codex_home=args.remote_codex_home, project_root=args.project_root, provider=args.provider or None, map_specs=args.maps, dataset_specs=args.datasets, cloud_drive=args.cloud_drive, device_label=args.device_label, jobs=args.jobs, chunk_bytes=args.chunk_mb * 1048576, ssh_opts=args.ssh_opt, progress_stream=progress_stream)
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
        if getattr(args, "json", False):
            sys.stderr.write(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message}}, ensure_ascii=False) + "\n")
        else:
            sys.stderr.write(f"ERROR [{exc.code}]: {exc.message}\n")
        return 1
    sys.stdout.write((json.dumps(result, ensure_ascii=False, indent=2) + "\n") if args.json else format_human_summary(result))
    return 0 if result.get("ok", True) else 1
