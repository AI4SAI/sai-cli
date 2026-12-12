"""End-to-end regression suite for standalone and CLI-integrated Codex migration."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import uuid
import zipfile
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from sai_cli import codex_migrate as cm
from sai_cli.cli import main as sai_main

# ---------------------------------------------------------------------------
# Realistic Codex synthetic fixture builder (Windows layout + 10 projects +
# multi-segment history_base + .jsonl.zst + subagents + archived + 4 DBs)
# ---------------------------------------------------------------------------


def _mk_uuid(seed: int) -> str:
    return str(uuid.UUID(int=0x01A20000000070008000000000000000 + seed))


def _create_state_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE _sqlx_migrations (
            version BIGINT PRIMARY KEY,
            description TEXT NOT NULL,
            installed_on TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            success BOOLEAN NOT NULL,
            checksum BLOB NOT NULL,
            execution_time BIGINT NOT NULL
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            metadata TEXT NOT NULL DEFAULT '{}',
            position INTEGER NOT NULL,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        );
        CREATE TABLE project_roots (
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            path TEXT NOT NULL,
            PRIMARY KEY (project_id, position)
        );
        CREATE TABLE thread_sections (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            appearance TEXT
        );
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            rollout_path TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            source TEXT NOT NULL,
            model_provider TEXT NOT NULL,
            cwd TEXT NOT NULL,
            title TEXT NOT NULL,
            sandbox_policy TEXT NOT NULL,
            approval_mode TEXT NOT NULL,
            tokens_used INTEGER NOT NULL DEFAULT 0,
            has_user_event INTEGER NOT NULL DEFAULT 1,
            archived INTEGER NOT NULL DEFAULT 0,
            archived_at INTEGER,
            history_mode TEXT NOT NULL DEFAULT 'paginated',
            thread_section_id TEXT REFERENCES thread_sections(id) ON DELETE SET NULL,
            section_position INTEGER,
            project_id TEXT REFERENCES projects(id) ON DELETE SET NULL
        );
        CREATE TABLE thread_spawn_edges (
            parent_thread_id TEXT NOT NULL,
            child_thread_id TEXT NOT NULL PRIMARY KEY,
            status TEXT NOT NULL
        );
        CREATE TABLE remote_control_enrollments (
            websocket_url TEXT NOT NULL,
            account_id TEXT NOT NULL,
            app_server_client_name TEXT NOT NULL,
            server_id TEXT NOT NULL,
            environment_id TEXT NOT NULL,
            server_name TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (websocket_url, account_id, app_server_client_name)
        );
        """
    )


def _create_thread_history_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE _sqlx_migrations (
            version BIGINT PRIMARY KEY,
            description TEXT NOT NULL,
            installed_on TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            success BOOLEAN NOT NULL,
            checksum BLOB NOT NULL,
            execution_time BIGINT NOT NULL
        );
        CREATE TABLE thread_history_projection_state (
            thread_id TEXT PRIMARY KEY,
            next_rollout_byte_offset INTEGER NOT NULL,
            next_rollout_ordinal INTEGER NOT NULL
        );
        CREATE TABLE thread_turns (
            thread_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL,
            status TEXT NOT NULL,
            rollout_byte_offset INTEGER,
            rollout_end_ordinal INTEGER,
            rollout_end_byte_offset INTEGER,
            PRIMARY KEY (thread_id, turn_id)
        );
        CREATE TABLE thread_items (
            thread_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL,
            created_at_ms INTEGER NOT NULL,
            item_json TEXT NOT NULL,
            item_type TEXT NOT NULL DEFAULT 'message',
            PRIMARY KEY (thread_id, turn_id, item_id)
        );
        """
    )


def _create_memories_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE stage1_outputs (
            thread_id TEXT PRIMARY KEY,
            source_updated_at INTEGER NOT NULL,
            raw_memory TEXT NOT NULL,
            rollout_summary TEXT NOT NULL,
            rollout_slug TEXT,
            generated_at INTEGER NOT NULL
        );
        CREATE TABLE jobs (
            kind TEXT NOT NULL,
            job_key TEXT NOT NULL,
            status TEXT NOT NULL,
            retry_remaining INTEGER NOT NULL,
            PRIMARY KEY (kind, job_key)
        );
        """
    )


def _create_goals_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE thread_goals (
            thread_id TEXT PRIMARY KEY NOT NULL,
            goal_id TEXT NOT NULL,
            objective TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        );
        """
    )


def _write_jsonl_records(path: Path, records: list[dict[str, Any]]) -> tuple[dict[int, tuple[int, int]], int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    spans: dict[int, tuple[int, int]] = {}
    pos = 0
    with path.open("wb") as fh:
        for rec in records:
            line = (json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            fh.write(line)
            if isinstance(rec.get("ordinal"), int):
                spans[rec["ordinal"]] = (pos, pos + len(line))
            pos += len(line)
    return spans, pos


def _snapshot_tree_meta(root: Path) -> dict[Path, tuple[int, int, str]]:
    return {
        path.relative_to(root): (path.stat().st_ino, path.stat().st_mtime_ns, cm.sha256_file(path))
        for path in root.rglob("*") if path.is_file()
    }


def build_synthetic_windows_codex(root: Path) -> dict[str, Any]:
    """Create a realistic Windows-sourced Codex tree with 10 projects, zst, chains, subagents & secrets."""
    codex_home = root / "source_codex"
    agents_skills = root / "source_agents_skills"
    codex_home.mkdir(parents=True)
    agents_skills.mkdir(parents=True)

    codec = cm.ZstdCodec()
    has_zstd = codec.can_compress

    # 1. Forbidden / excluded files that must NEVER be exported
    (codex_home / "auth.json").write_text('{"access_token": "example-dummy"}', encoding="utf-8")
    (codex_home / ".env").write_text("SAMPLE=1\n", encoding="utf-8")
    (codex_home / "private.pem").write_text("DUMMY PEM DATA\n", encoding="utf-8")
    (codex_home / "config.toml").write_text('model_provider = "acm"\n', encoding="utf-8")
    (codex_home / "hooks.json").write_text('{"hooks": []}\n', encoding="utf-8")
    (codex_home / ".codex-global-state.json").write_text('{"window": 1}\n', encoding="utf-8")
    (codex_home / "installation_id").write_text("machine-only-id\n", encoding="utf-8")
    (codex_home / "logs_2.sqlite").write_bytes(b"not-exported-logs")
    (codex_home / "queue_1.sqlite").write_bytes(b"not-exported-queue")
    (codex_home / "plugins" / "cache" / "openai-bundled").mkdir(parents=True)
    (codex_home / "plugins" / "cache" / "openai-bundled" / "SKILL.md").write_text("official plugin\n", encoding="utf-8")
    (codex_home / "skills" / ".system" / "openai-docs").mkdir(parents=True)
    (codex_home / "skills" / ".system" / "openai-docs" / "SKILL.md").write_text("official system skill\n", encoding="utf-8")
    (agents_skills / ".system" / "builtin").mkdir(parents=True)
    (agents_skills / ".system" / "builtin" / "SKILL.md").write_text("official agents skill\n", encoding="utf-8")

    # Symlink trap (outside target)
    outside_secret = root / "outside_secret.txt"
    outside_secret.write_text("DO_NOT_FOLLOW_SYMLINK\n", encoding="utf-8")
    os.symlink(outside_secret, codex_home / "memories_symlink.md")
    (codex_home / "skills" / "custom-bio").mkdir(parents=True)
    (codex_home / "skills" / "custom-bio" / "SKILL.md").write_text("# Custom Bio Skill\n", encoding="utf-8")
    os.symlink(outside_secret, codex_home / "skills" / "linked-trap")
    (agents_skills / "lab-pipeline").mkdir(parents=True)
    (agents_skills / "lab-pipeline" / "SKILL.md").write_text("# Lab Pipeline Skill\n", encoding="utf-8")

    # 2. Memories, AGENTS.md, attachments, visualizations
    (codex_home / "AGENTS.md").write_text("# Research Agent Notes\n", encoding="utf-8")
    (codex_home / "memories" / "extensions").mkdir(parents=True)
    (codex_home / "memories" / "MEMORY.md").write_text("Long-term lab memory: POI_ISO protocol.\n", encoding="utf-8")
    (codex_home / "memories" / "memory_summary.md").write_text("Summary of 10 projects.\n", encoding="utf-8")
    (codex_home / "memories" / "extensions" / "note1.md").write_text("Extension note.\n", encoding="utf-8")
    (codex_home / "attachments" / "att-1").mkdir(parents=True)
    (codex_home / "attachments" / "att-1" / "table.csv").write_text("sample,value\nA,1.5\n", encoding="utf-8")
    (codex_home / "visualizations" / "2026").mkdir(parents=True)
    (codex_home / "visualizations" / "2026" / "plot.svg").write_text("<svg></svg>\n", encoding="utf-8")

    # 3. Ten realistic research projects (including CJK, OneDrive, multi-root, UNC)
    project_specs = [
        ("POI_ISO", [r"D:\Documents\POI_ISO"]),
        ("PEmeta", [r"D:\OneDrive\PE.Meta-analysis"]),
        ("培养组学", [r"D:\Documents\ChatGPT\培养组学"]),
        ("CryoEM_Map", [r"E:\LabData\CryoEM_Map", r"E:\LabArchive\CryoEM_Raw"]),
        ("MD_ForceField", [r"\\?\D:\Projects\MD_ForceField"]),
        ("SpatialRNA", [r"D:\Projects\SpatialRNA"]),
        ("ClinicalCohort", [r"D:\Projects\ClinicalCohort"]),
        ("SpectraQC", [r"D:\Projects\SpectraQC"]),
        ("EnzymeDesign", [r"D:\Projects\EnzymeDesign"]),
        ("LabProtocol", [r"\\?\UNC\nas01\lab\LabProtocol"]),
    ]

    state_db = codex_home / "state_5.sqlite"
    hist_db = codex_home / "thread_history_1.sqlite"
    mem_db = codex_home / "memories_1.sqlite"
    goal_db = codex_home / "goals_1.sqlite"

    sconn = sqlite3.connect(str(state_db))
    hconn = sqlite3.connect(str(hist_db))
    mconn = sqlite3.connect(str(mem_db))
    gconn = sqlite3.connect(str(goal_db))
    _create_state_schema(sconn)
    _create_thread_history_schema(hconn)
    _create_memories_schema(mconn)
    _create_goals_schema(gconn)

    # Device-only row that must NOT be copied to target
    sconn.execute(
        "INSERT INTO remote_control_enrollments VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("wss://example.invalid", "acct-1", "desktop", "srv-1", "env-1", "win-box", 1700000000),
    )

    project_ids: dict[str, str] = {}
    for pos, (pname, proots) in enumerate(project_specs):
        pid = _mk_uuid(100 + pos)
        project_ids[pname] = pid
        sconn.execute(
            "INSERT INTO projects (id, name, metadata, position, created_at_ms, updated_at_ms) VALUES (?, ?, '{}', ?, 1000, 2000)",
            (pid, pname, pos),
        )
        for rpos, rpath in enumerate(proots):
            sconn.execute(
                "INSERT INTO project_roots (project_id, position, path) VALUES (?, ?, ?)",
                (pid, rpos, rpath),
            )

    expected_messages: dict[str, list[str]] = {}
    session_index_lines: list[str] = []
    history_lines: list[str] = []

    # 4. Thread 1 (POI_ISO): 3-segment history_base chain with Segment 0 compressed (.jsonl.zst)
    t1_owner = _mk_uuid(1)
    t1_seg1 = _mk_uuid(2)
    t1_seg2 = _mk_uuid(3)
    t1_cwd = r"D:\Documents\POI_ISO\scripts"

    seg0_path = codex_home / "sessions" / "2026" / "11" / "20" / f"rollout-2026-11-20T02-00-00-{t1_owner}.jsonl"
    seg0_records = [
        {
            "timestamp": "2026-11-20T02:00:00Z",
            "ordinal": 0,
            "type": "session_meta",
            "payload": {
                "session_id": t1_owner,
                "id": t1_owner,
                "cwd": t1_cwd,
                "runtime_workspace_roots": [r"D:\Documents\POI_ISO"],
                "model_provider": "acm",
                "history_mode": "paginated",
            },
        },
        {
            "timestamp": "2026-11-20T02:00:01Z",
            "ordinal": 1,
            "type": "turn_context",
            "payload": {
                "turn_id": "turn-0",
                "cwd": t1_cwd,
                "workspace_roots": [r"D:\Documents\POI_ISO"],
                "sandbox_policy": {"type": "workspace-write", "writable_roots": [r"D:\Documents\POI_ISO"]},
            },
        },
        {
            "timestamp": "2026-11-20T02:00:02Z",
            "ordinal": 2,
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Analyze PSR slices seg0"}]},
        },
        {
            "timestamp": "2026-11-20T02:00:03Z",
            "ordinal": 3,
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "turn-0"},
        },
    ]
    seg0_spans, seg0_size = _write_jsonl_records(seg0_path, seg0_records)
    if has_zstd:
        seg0_zst = seg0_path.with_name(seg0_path.name + ".zst")
        codec.compress_file(seg0_path, seg0_zst)
        seg0_path.unlink()

    # Segment 1 references Segment 0 ending exclusively at ordinal 3 (so lines 0..2 included!)
    seg1_path = codex_home / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T12-00-00-{t1_owner}_{t1_seg1}.jsonl"
    seg1_records = [
        {
            "timestamp": "2026-11-23T12:00:00Z",
            "ordinal": 3,
            "type": "session_meta",
            "payload": {
                "session_id": t1_owner,
                "id": t1_owner,
                "cwd": t1_cwd,
                "model_provider": "acm",
                "history_mode": "paginated",
                "history_base": {
                    "thread_id": t1_owner,
                    "end_ordinal_exclusive": 3,
                    "end_byte_offset": seg0_spans[3][0],
                },
            },
        },
        {
            "timestamp": "2026-11-23T12:00:01Z",
            "ordinal": 4,
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Segment 1 exact body with session_meta word inside"}]},
        },
        {
            "timestamp": "2026-11-23T12:00:02Z",
            "ordinal": 5,
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": "turn-1"},
        },
    ]
    seg1_spans, seg1_size = _write_jsonl_records(seg1_path, seg1_records)

    # Segment 2 references Segment 1 ending at ordinal 6 (full end of seg1!)
    seg2_path = codex_home / "sessions" / "2026" / "11" / "29" / f"rollout-2026-11-29T13-00-00-{t1_owner}_{t1_seg2}.jsonl"
    seg2_records = [
        {
            "timestamp": "2026-11-29T13:00:00Z",
            "ordinal": 6,
            "type": "session_meta",
            "payload": {
                "session_id": t1_owner,
                "id": t1_owner,
                "cwd": t1_cwd,
                "model_provider": "stardust",
                "history_mode": "paginated",
                "history_base": {
                    "thread_id": t1_seg1,
                    "end_ordinal_exclusive": 6,
                    "end_byte_offset": seg1_size,
                },
            },
        },
        {
            "timestamp": "2026-11-29T13:00:01Z",
            "ordinal": 7,
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue in segment 2"}]},
        },
    ]
    seg2_spans, seg2_size = _write_jsonl_records(seg2_path, seg2_records)
    expected_messages[t1_owner] = ["Analyze PSR slices seg0", "Segment 1 exact body with session_meta word inside", "Continue in segment 2"]

    win_t1_active_rollout = rf"C:\Users\researcher\.codex\sessions\2026\11\29\{seg2_path.name}"
    sconn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, archived, project_id) "
        "VALUES (?, ?, 100, 300, 'desktop', 'stardust', ?, 'POI_ISO multi-segment analysis', '{}', 'on-request', 0, NULL)",
        (t1_owner, win_t1_active_rollout, t1_cwd),
    )
    # Record exact byte offsets in thread_history_1.sqlite for all 3 segments
    hconn.execute("INSERT INTO thread_history_projection_state VALUES (?, ?, ?)", (t1_owner, seg0_size, 4))
    hconn.execute("INSERT INTO thread_history_projection_state VALUES (?, ?, ?)", (t1_seg1, seg1_size, 6))
    hconn.execute("INSERT INTO thread_history_projection_state VALUES (?, ?, ?)", (t1_seg2, seg2_size, 8))
    hconn.execute(
        "INSERT INTO thread_turns VALUES (?, 'turn-0', 1, 'completed', ?, 3, ?)",
        (t1_owner, seg0_spans[1][0], seg0_spans[3][1]),
    )
    hconn.execute(
        "INSERT INTO thread_turns VALUES (?, 'turn-1', 4, 'completed', ?, 5, ?)",
        (t1_seg1, seg1_spans[4][0], seg1_spans[5][1]),
    )
    hconn.execute(
        "INSERT INTO thread_turns VALUES (?, 'turn-2', 7, 'completed', ?, 7, ?)",
        (t1_seg2, seg2_spans[7][0], seg2_spans[7][1]),
    )
    hconn.execute(
        "INSERT INTO thread_items VALUES (?, 'turn-0', 'item-1', 2, 1000, '{\"text\":\"Analyze PSR slices seg0\"}', 'message')",
        (t1_owner,),
    )
    session_index_lines.append(json.dumps({"id": t1_owner, "thread_name": "POI_ISO multi-segment analysis", "updated_at": "2026-11-29T13:00:01Z"}))
    history_lines.append(json.dumps({"session_id": t1_owner, "ts": 1700000100, "text": "Analyze PSR slices seg0"}))

    # 5. Subagent child thread of t1_owner (header.id == child, session_id == root t1_owner!)
    t1_child = _mk_uuid(10)
    child_path = codex_home / "sessions" / "2026" / "11" / "29" / f"rollout-2026-11-29T13-05-00-{t1_child}.jsonl"
    child_records = [
        {
            "timestamp": "2026-11-29T13:05:00Z",
            "ordinal": 0,
            "type": "session_meta",
            "payload": {
                "session_id": t1_owner,
                "id": t1_child,
                "cwd": r"D:\Documents\POI_ISO",
                "model_provider": "acm",
                "source": {"subagent": {"thread_spawn": {"parent_thread_id": t1_owner, "depth": 1}}},
            },
        },
        {
            "timestamp": "2026-11-29T13:05:01Z",
            "ordinal": 1,
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Subagent slice inventory"}]},
        },
    ]
    child_spans, child_size = _write_jsonl_records(child_path, child_records)
    sconn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, archived, project_id) "
        "VALUES (?, ?, 110, 310, ?, 'acm', ?, 'Explorer child', '{}', 'on-request', 0, NULL)",
        (
            t1_child,
            rf"C:\Users\researcher\.codex\sessions\2026\11\29\{child_path.name}",
            json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": t1_owner, "depth": 1}}}),
            r"D:\Documents\POI_ISO",
        ),
    )
    sconn.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')", (t1_owner, t1_child))
    hconn.execute("INSERT INTO thread_history_projection_state VALUES (?, ?, ?)", (t1_child, child_size, 2))
    hconn.execute("INSERT INTO thread_turns VALUES (?, 'cturn-0', 1, 'completed', ?, 1, ?)", (t1_child, child_spans[1][0], child_spans[1][1]))

    # 6. One thread per remaining 9 projects (including archived thread on project 2, multi-root match on project 4!)
    proj_thread_ids: dict[str, str] = {"POI_ISO": t1_owner}
    for idx, (pname, proots) in enumerate(project_specs[1:], start=2):
        tid = _mk_uuid(20 + idx)
        proj_thread_ids[pname] = tid
        archived = 1 if idx == 2 else 0
        # For project 4 (CryoEM_Map), match its second root!
        chosen_cwd = proots[-1] if pname == "CryoEM_Map" else proots[0]
        if archived:
            rpath = codex_home / "archived_sessions" / f"rollout-2026-10-01T10-00-00-{tid}.jsonl"
            win_rp = rf"C:\Users\researcher\.codex\archived_sessions\{rpath.name}"
        else:
            rpath = codex_home / "sessions" / "2026" / "11" / "25" / f"rollout-2026-11-25T10-00-00-{tid}.jsonl"
            win_rp = rf"C:\Users\researcher\.codex\sessions\2026\11\25\{rpath.name}"
        recs = [
            {
                "timestamp": "2026-11-25T10:00:00Z",
                "ordinal": 0,
                "type": "session_meta",
                "payload": {"session_id": tid, "id": tid, "cwd": chosen_cwd, "model_provider": "acm"},
            },
            {
                "timestamp": "2026-11-25T10:00:01Z",
                "ordinal": 1,
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"Work on {pname}"}]},
            },
        ]
        spans, sz = _write_jsonl_records(rpath, recs)
        if archived and has_zstd:
            zst_p = rpath.with_name(rpath.name + ".zst")
            codec.compress_file(rpath, zst_p)
            rpath.unlink()
        sconn.execute(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, archived, archived_at, project_id) "
            "VALUES (?, ?, 200, 400, 'desktop', 'acm', ?, ?, '{}', 'on-request', ?, ?, NULL)",
            (tid, win_rp, chosen_cwd, f"Chat for {pname}", archived, 500 if archived else None),
        )
        hconn.execute("INSERT INTO thread_history_projection_state VALUES (?, ?, ?)", (tid, sz, 2))
        hconn.execute("INSERT INTO thread_turns VALUES (?, 't0', 1, 'completed', ?, 1, ?)", (tid, spans[1][0], spans[1][1]))
        session_index_lines.append(json.dumps({"id": tid, "thread_name": f"Chat for {pname}", "updated_at": "2026-11-25T10:00:01Z"}))

    # 7. Unassigned root chat (cwd not under any project root -> must stay project_id NULL!)
    unassigned_tid = _mk_uuid(90)
    un_path = codex_home / "sessions" / "2026" / "11" / "28" / f"rollout-2026-11-28T09-00-00-{unassigned_tid}.jsonl"
    un_recs = [
        {
            "timestamp": "2026-11-28T09:00:00Z",
            "ordinal": 0,
            "type": "session_meta",
            "payload": {"session_id": unassigned_tid, "id": unassigned_tid, "cwd": r"C:\Users\researcher\Desktop", "model_provider": "acm"},
        },
        {
            "timestamp": "2026-11-28T09:00:01Z",
            "ordinal": 1,
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "General desktop note"}]},
        },
    ]
    un_spans, un_sz = _write_jsonl_records(un_path, un_recs)
    sconn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, archived, project_id) "
        "VALUES (?, ?, 250, 450, 'desktop', 'acm', ?, 'General chat', '{}', 'on-request', 0, NULL)",
        (unassigned_tid, rf"C:\Users\researcher\.codex\sessions\2026\11\28\{un_path.name}", r"C:\Users\researcher\Desktop"),
    )
    hconn.execute("INSERT INTO thread_history_projection_state VALUES (?, ?, ?)", (unassigned_tid, un_sz, 2))
    hconn.execute("INSERT INTO thread_turns VALUES (?, 'ut0', 1, 'completed', ?, 1, ?)", (unassigned_tid, un_spans[1][0], un_spans[1][1]))

    # 8. Database memories & goals
    mconn.execute(
        "INSERT INTO stage1_outputs VALUES (?, 1000, 'raw memory text', 'summary text', 'poi-iso', 1001)",
        (t1_owner,),
    )
    mconn.execute("INSERT INTO jobs VALUES ('phase1', 'k1', 'running', 3)")
    gconn.execute(
        "INSERT INTO thread_goals VALUES (?, 'goal-1', 'Finish POI_ISO analysis', 'active', 1000, 2000)",
        (t1_owner,),
    )

    for conn in (sconn, hconn, mconn, gconn):
        conn.commit()
        conn.close()

    (codex_home / "session_index.jsonl").write_text("\n".join(session_index_lines) + "\n", encoding="utf-8")
    (codex_home / "history.jsonl").write_text("\n".join(history_lines) + "\n", encoding="utf-8")

    return {
        "codex_home": codex_home,
        "agents_skills": agents_skills,
        "project_ids": project_ids,
        "proj_thread_ids": proj_thread_ids,
        "t1_owner": t1_owner,
        "t1_seg1": t1_seg1,
        "t1_seg2": t1_seg2,
        "t1_child": t1_child,
        "unassigned_tid": unassigned_tid,
        "has_zstd": has_zstd,
    }


def _seed_existing_target_server(target_root: Path) -> dict[str, Any]:
    """Create a pre-existing server Codex state with 1 server chat and server MEMORY.md."""
    target_codex = target_root / ".codex"
    target_codex.mkdir(parents=True)
    server_tid = _mk_uuid(500)
    srv_rollout = target_codex / "sessions" / "2026" / "12" / "01" / f"rollout-2026-12-01T00-00-00-{server_tid}.jsonl"
    _write_jsonl_records(
        srv_rollout,
        [
            {"timestamp": "2026-12-01T00:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": server_tid, "session_id": server_tid, "cwd": str(target_root), "model_provider": "sai"}},
            {"timestamp": "2026-12-01T00:00:01Z", "ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Existing server chat"}]}},
        ],
    )
    sconn = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    _create_state_schema(sconn)
    sconn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, archived, project_id) "
        "VALUES (?, ?, 900, 950, 'cli', 'sai', ?, 'Existing server session', '{}', 'on-request', 0, NULL)",
        (server_tid, str(srv_rollout), str(target_root)),
    )
    sconn.commit()
    sconn.close()

    (target_codex / "memories").mkdir(parents=True)
    (target_codex / "memories" / "MEMORY.md").write_text("Pre-existing server memory.\n", encoding="utf-8")
    return {"target_codex": target_codex, "server_tid": server_tid}


def _import_agent_script_then_increment(tmp_path, monkeypatch, *, existing_script):
    monkeypatch.chdir(tmp_path)
    source = _seed_existing_target_server(tmp_path / "source")["target_codex"]
    script = Path("lab/scripts/process.py")
    source_asset = tmp_path / "source/.agents/skills" / script
    source_asset.parent.mkdir(parents=True)
    source_asset.write_bytes(b"# source script\n")
    target = tmp_path / "target"
    agents = target / ".agents/skills"
    (agents / script).parent.mkdir(parents=True)
    (agents / script).write_bytes(existing_script)
    destination = dict(target_codex_home=target / ".codex", target_agents_skills_dir=agents,
                       project_root=target / "projects")
    first = Path("first.zip")
    cm.export_codex(output_path=first, codex_home=source, agents_skills_dir=tmp_path / "source/.agents/skills")
    initial = cm.import_codex(bundle_path=first, apply=True, **destination)
    source_asset.unlink()
    (source / "memories/addition.md").write_bytes(b"incremental note\n")
    incremental = tmp_path / "incremental.zip"
    cm.export_codex(output_path=incremental, codex_home=source, agents_skills_dir=tmp_path / "source/.agents/skills")
    update = cm.import_codex(bundle_path=incremental, apply=True, **destination)
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    return target, script, initial, Path(update["backup_dir"]), tmp_path / first


def _migrate_result(*args):
    out, err = StringIO(), StringIO()
    rc = sai_main(["migrate", "codex", *map(str, args)], stdout=out, stderr=err)
    return rc, json.loads(out.getvalue() or err.getvalue())


def test_restore_reused_agent_after_relative_import_and_bundle_move(tmp_path, monkeypatch):
    target, script, initial, backup, original = _import_agent_script_then_increment(
        tmp_path, monkeypatch, existing_script=b"# source script\n")
    assert initial["conflict_renames"] == []
    archive = original.rename(tmp_path / "archived.zip")
    current = target / ".agents/skills" / script
    current.write_bytes(b"# edited after both imports\n")
    before = _snapshot_tree_meta(target)
    rc, restored = _migrate_result("rollback", backup, "--restore-to", tmp_path / "restored")
    assert rc == 0, restored
    assert restored["restored_agents_skills_dir"], "the reused script was omitted from the isolated copy"
    assert (Path(restored["restored_agents_skills_dir"]) / script).read_bytes() == current.read_bytes()
    assert _snapshot_tree_meta(target) == before

    # An older v2 journal did not persist a manifest for identical assets.
    for path, expected in ((Path(initial["backup_dir"]) / "journal.json", {script.as_posix(): script.as_posix()}),
                           (backup / "journal.json", {})):
        journal = json.loads(path.read_bytes())
        assert journal["schema"] == "sai-codex-migration-journal/v2"
        assert journal.pop("agent_files") == expected
        path.write_text(json.dumps(journal), encoding="utf-8")
    empty = tmp_path / "legacy"
    empty.mkdir()
    before = _snapshot_tree_meta(target)
    rc, failure = _migrate_result("rollback", backup, "--restore-to", empty)
    assert rc != 0 and failure["error"]["code"] == "incomplete_agent_file_evidence"
    assert not list(empty.iterdir()) and _snapshot_tree_meta(target) == before
    # This old writer recorded neither a write nor the path of the identical
    # file. An edited file at the original name alone cannot prove ownership.
    rc, failure = _migrate_result("rollback", backup, "--restore-to", empty, "--bundle", archive)
    assert rc != 0 and failure["error"]["code"] == "incomplete_agent_file_evidence"
    assert not list(empty.iterdir()) and _snapshot_tree_meta(target) == before
    current.write_bytes(b"# source script\n")
    before = _snapshot_tree_meta(target)
    rc, restored = _migrate_result("rollback", backup, "--restore-to", empty, "--bundle", archive)
    assert rc == 0, restored
    assert (Path(restored["restored_agents_skills_dir"]) / script).read_bytes() == current.read_bytes()
    assert _snapshot_tree_meta(target) == before


def test_verify_edited_conflict_renamed_agent_uses_its_actual_import_path(tmp_path, monkeypatch):
    target, script, initial, backup, bundle = _import_agent_script_then_increment(
        tmp_path, monkeypatch, existing_script=b"# unrelated local script\n")
    rename, = initial["conflict_renames"]
    agents = target / ".agents/skills"
    actual = Path(rename["saved_as"])
    assert Path(rename["original"]) == agents / script and actual != agents / script
    actual.write_bytes(b"# user edited the imported copy\n")
    isolated = tmp_path / "restored"
    rc, restored = _migrate_result("rollback", backup, "--restore-to", isolated)
    assert rc == 0, restored
    isolated_agents = Path(restored["restored_agents_skills_dir"])
    imported = isolated_agents / actual.relative_to(agents)
    assert imported.read_bytes() == actual.read_bytes()
    target.rename(tmp_path / "offline-original")
    verify = ("verify", "--codex-home", isolated / "codex", "--bundle", bundle)
    rc, report = _migrate_result(*verify)
    assert rc == 0 and report["bundle_check"]["missing_assets"] == 0, report
    assert report["bundle_check"]["modified_agent_assets"] == 1
    imported.unlink()
    # Even byte-identical content at the original name cannot replace the assigned copy.
    (isolated_agents / script).write_bytes(b"# source script\n")
    rc, report = _migrate_result(*verify)
    assert rc != 0 and report["bundle_check"]["missing_assets"] == 1, report


@pytest.mark.parametrize("damage", ["truncate", "rewrite"])
def test_import_and_verify_reject_corrupt_bundle(tmp_path, damage):
    source = _seed_existing_target_server(tmp_path / "source")["target_codex"]
    target = tmp_path / "target"
    bundle, broken = tmp_path / "first.zip", tmp_path / "broken.zip"
    cm.export_codex(output_path=bundle, codex_home=source, agents_skills_dir=tmp_path / "skills")
    cm.import_codex(bundle_path=bundle, target_codex_home=target, apply=True)
    if damage == "truncate":
        broken.write_bytes(bundle.read_bytes()[:-32])
    else:
        with zipfile.ZipFile(bundle) as src, zipfile.ZipFile(broken, "w") as dst:
            for name in src.namelist():
                data = src.read(name)
                if name.endswith("/MEMORY.md"):
                    data = data.swapcase()
                dst.writestr(name, data)
    before = _snapshot_tree_meta(target)
    for action in [("verify", "--bundle", broken), ("import", broken, "--apply")]:
        rc, report = _migrate_result(*action, "--codex-home", target)
        assert rc == 1 and report["error"]["code"] == "corrupt_bundle", report
    assert _snapshot_tree_meta(target) == before


@pytest.mark.parametrize("legacy", [False, True])
def test_verify_follows_renamed_memory_across_replay_and_detached_rollback(tmp_path, legacy):
    source = _seed_existing_target_server(tmp_path / "source")["target_codex"]
    target = tmp_path / "target" / ".codex"
    memory = Path("memories/MEMORY.md")
    (target / memory).parent.mkdir(parents=True)
    (target / memory).write_bytes(b"local notes\n")
    bundle = tmp_path / "first.zip"
    cm.export_codex(output_path=bundle, codex_home=source, agents_skills_dir=tmp_path / "skills")
    dest = dict(target_codex_home=target, target_agents_skills_dir=tmp_path / "agents", apply=True)
    initial = cm.import_codex(bundle_path=bundle, **dest)
    actual = Path(initial["conflict_renames"][0]["saved_as"]).relative_to(target)
    replay = cm.import_codex(bundle_path=bundle, **dest)
    if legacy:
        for result in (initial, replay):
            path = Path(result["backup_dir"]) / "journal.json"
            entry = json.loads(path.read_bytes())
            entry.pop("codex_renames")
            path.write_text(json.dumps(entry), encoding="utf-8")
    (target / actual).write_bytes(b"edited notes\n")
    restored = tmp_path / "copy"
    cm.rollback_migration(Path(replay["backup_dir"]), restore_to=restored)
    for root in (target, restored / "codex"):
        args = ("verify", "--bundle", bundle, "--codex-home", root)
        assert _migrate_result(*args)[0] == 0
        (root / actual).unlink()
        assert (root / memory).read_bytes() == b"local notes\n"
        rc, report = _migrate_result(*args)
        assert rc == 1 and report["bundle_check"]["missing_assets"] == 1


def _make_local_ssh_runner(remote_home: Path, fail_chunk_once: str | None = None, abort_after_chunks: int | None = None):
    """Execute the exact remote shell commands emitted by upload_bundle/run_end_to_end locally."""
    state = {"chunks_seen": 0, "failed_once": False}

    def runner(cmd: list[str], stdin_bytes: bytes | None = None) -> tuple[int, bytes, bytes]:
        remote_cmd = cmd[-1]
        if "part-" in remote_cmd and ".tmp" in remote_cmd:
            state["chunks_seen"] += 1
            if fail_chunk_once and fail_chunk_once in remote_cmd and not state["failed_once"]:
                state["failed_once"] = True
                return 255, b"", b"simulated transient network drop"
            if abort_after_chunks is not None and state["chunks_seen"] > abort_after_chunks:
                return 255, b"", b"simulated mid-transfer disconnect"

        env = {**os.environ, "HOME": str(remote_home)}
        argv = shlex.split(remote_cmd)
        if argv and argv[0] == "python3":
            argv[0] = sys.executable
        proc = subprocess.run(
            argv,
            input=stdin_bytes,
            capture_output=True,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    return runner


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_full_end_to_end_export_import_verify_idempotency_and_rollback(tmp_path: Path) -> None:
    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    srv = _seed_existing_target_server(target_home)
    target_codex = srv["target_codex"]
    target_agents_skills = target_home / ".agents" / "skills"
    project_root = target_home / "research" / "projects"
    custom_mapped_ws = target_home / "custom_enzyme_ws"

    # 1. Export
    bundle = tmp_path / "out" / "codex-bundle.zip"
    exp = cm.export_codex(
        output_path=bundle,
        codex_home=fx["codex_home"],
        agents_skills_dir=fx["agents_skills"],
        device_label="windows-pc",
    )
    assert exp["ok"] is True
    assert bundle.is_file()
    assert exp["stats"]["threads"] == 12  # 10 project roots + 1 subagent + 1 unassigned
    assert exp["stats"]["archived_threads"] == 1
    assert exp["stats"]["spawn_edges"] == 1
    assert exp["stats"]["projects"] == 10
    assert exp["exclusions"].get("credentials", 0) >= 3
    assert exp["exclusions"].get("local_config", 0) >= 3
    assert exp["exclusions"].get("official_component", 0) >= 3
    assert exp["exclusions"].get("symlink_or_junction", 0) >= 2

    # Verify excluded secrets / official components are absent from bundle
    with zipfile.ZipFile(bundle, "r") as zf:
        names = set(zf.namelist())
        assert not any("auth.json" in n or ".env" in n or "private.pem" in n for n in names)
        assert not any("config.toml" in n or "hooks.json" in n or "global-state" in n for n in names)
        assert not any(".system/" in n or "plugins/" in n for n in names)
        assert not any("symlink" in n or "linked-trap" in n for n in names)
        assert "codex/skills/custom-bio/SKILL.md" in names
        assert "agents_skills/lab-pipeline/SKILL.md" in names
        assert "codex/memories/MEMORY.md" in names
        assert "codex/goals_1.sqlite" in names
        assert "codex/memories_1.sqlite" in names
        assert "codex/thread_history_1.sqlite" in names
        assert "codex/state_5.sqlite" in names

    # 2. Preview must not modify target
    preview = cm.import_codex(
        bundle_path=bundle,
        apply=False,
        target_codex_home=target_codex,
        target_agents_skills_dir=target_agents_skills,
        project_root=project_root,
        provider="sai",
        map_specs=[f"D:\\Projects\\EnzymeDesign={custom_mapped_ws}"],
        dataset_specs=[r"POI_ISO=D:\BaiduNetdiskDownload\ISO_POI:authoritative_raw_data"],
        cloud_drive="Z:",
        expected_sha256=exp["bundle_sha256"],
    )
    assert preview["ok"] is True
    assert preview["mode"] == "preview"
    assert preview["backup_dir"] is None
    assert preview["projects_planned"] == 10
    assert preview["restored_project_root_threads"] == 10
    assert preview["restored_project_total_threads"] == 11  # 10 roots + 1 subagent
    assert preview["unassigned_root_threads"] == 1
    assert preview["message_records_changed"] == 0
    assert preview["history_base_links"] == 2
    assert not project_root.exists()

    # 3. Apply
    applied = cm.import_codex(
        bundle_path=bundle,
        apply=True,
        target_codex_home=target_codex,
        target_agents_skills_dir=target_agents_skills,
        project_root=project_root,
        provider="sai",
        map_specs=[f"D:\\Projects\\EnzymeDesign={custom_mapped_ws}"],
        dataset_specs=[r"POI_ISO=D:\BaiduNetdiskDownload\ISO_POI:authoritative_raw_data"],
        cloud_drive="Z:",
        expected_sha256=exp["bundle_sha256"],
    )
    assert applied["ok"] is True
    assert applied["mode"] == "apply"
    assert applied["backup_dir"] is not None
    assert applied["message_records_changed"] == 0
    assert applied["database_results"]["state"]["threads"]["target_total"] == 13  # 1 server + 12 imported
    assert len(applied["conflict_renames"]) == 1  # Pre-existing server MEMORY.md preserved!
    assert (target_codex / "memories" / "MEMORY.md").read_text(encoding="utf-8") == "Pre-existing server memory.\n"
    assert Path(applied["conflict_renames"][0]["saved_as"]).read_text(encoding="utf-8").startswith("Long-term lab memory")

    # 4. Verify all 10 projects, roots, thread project_ids, subagent header.id vs session_id, DB memories/goals
    sconn = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    sconn.row_factory = sqlite3.Row
    try:
        projects = sconn.execute("SELECT id, name, position FROM projects ORDER BY position").fetchall()
        assert len(projects) == 10
        roots = sconn.execute("SELECT project_id, path FROM project_roots").fetchall()
        assert len(roots) >= 10
        assert all(not cm.is_windows_path(r["path"]) for r in roots)
        assert all(Path(r["path"]).is_dir() for r in roots)
        # Verify explicit --map override took effect for EnzymeDesign
        enzyme_root = sconn.execute(
            "SELECT path FROM project_roots WHERE project_id = ?", (fx["project_ids"]["EnzymeDesign"],)
        ).fetchone()[0]
        assert enzyme_root == str(custom_mapped_ws)

        # Verify pre-existing server thread untouched
        srv_row = sconn.execute("SELECT id, title, model_provider FROM threads WHERE id = ?", (srv["server_tid"],)).fetchone()
        assert srv_row["title"] == "Existing server session" and srv_row["model_provider"] == "sai"

        # Verify all 10 project root threads + child got exact project_id & cloud cwd & provider=sai
        for pname, tid in fx["proj_thread_ids"].items():
            row = sconn.execute("SELECT project_id, cwd, model_provider, rollout_path FROM threads WHERE id = ?", (tid,)).fetchone()
            assert row["project_id"] == fx["project_ids"][pname]
            assert not cm.is_windows_path(row["cwd"])
            assert row["model_provider"] == "sai"
            assert Path(row["rollout_path"]).is_file()

        # Verify unassigned root chat stays NULL and falls back to target_home
        un_row = sconn.execute("SELECT project_id, cwd FROM threads WHERE id = ?", (fx["unassigned_tid"],)).fetchone()
        assert un_row["project_id"] is None
        assert un_row["cwd"] == str(target_home)

        # Verify machine-local remote_control_enrollments was NOT imported
        assert sconn.execute("SELECT count(*) FROM remote_control_enrollments").fetchone()[0] == 0

        # Verify subagent header.id == child_id and session_id == root t1_owner!
        child_rp = Path(sconn.execute("SELECT rollout_path FROM threads WHERE id = ?", (fx["t1_child"],)).fetchone()[0])
        child_meta = json.loads(child_rp.read_text(encoding="utf-8").splitlines()[0])["payload"]
        assert child_meta["id"] == fx["t1_child"]
        assert child_meta["session_id"] == fx["t1_owner"]
        assert child_meta["model_provider"] == "sai"
    finally:
        sconn.close()

    # 5. Verify exact multi-segment history_base & thread_history byte offsets!
    seg0_dst = next((target_codex / "sessions").rglob(f"*{fx['t1_owner']}.jsonl"))
    seg1_dst = next((target_codex / "sessions").rglob(f"*{fx['t1_seg1']}.jsonl"))
    seg2_dst = next((target_codex / "sessions").rglob(f"*{fx['t1_seg2']}.jsonl"))
    seg1_hb = json.loads(seg1_dst.read_text(encoding="utf-8").splitlines()[0])["payload"]["history_base"]
    seg2_hb = json.loads(seg2_dst.read_text(encoding="utf-8").splitlines()[0])["payload"]["history_base"]

    # Seeking to seg1_hb.end_byte_offset in seg0_dst must land exactly on ordinal 3!
    with seg0_dst.open("rb") as fh:
        fh.seek(seg1_hb["end_byte_offset"])
        assert json.loads(fh.readline().decode("utf-8"))["ordinal"] == 3
    assert seg2_hb["end_byte_offset"] == seg1_dst.stat().st_size

    # Verify message content verbatim including line containing "session_meta" text
    assert "Segment 1 exact body with session_meta word inside" in seg1_dst.read_text(encoding="utf-8")

    # 6. Verify distributed data catalog & per-project DATA-LOCATIONS.md
    catalog = json.loads((project_root / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["schema"] == cm.CATALOG_SCHEMA
    assert len(catalog["projects"]) == 10
    poi = next(p for p in catalog["projects"] if p["name"] == "POI_ISO")
    assert poi["cloud_drive_view"] == r"Z:\research\projects\POI_ISO"
    assert poi["restored_root_threads"] == 1
    assert poi["restored_total_threads"] == 2
    ds_paths = {d["path"] for d in poi["datasets"]}
    assert r"D:\Documents\POI_ISO" in ds_paths
    assert r"D:\BaiduNetdiskDownload\ISO_POI" in ds_paths
    pemeta = next(p for p in catalog["projects"] if p["name"] == "PEmeta")
    assert any("no_second_bidirectional_sync" in d["sync_policy"] for d in pemeta["datasets"])
    for entry in catalog["projects"]:
        dl_md = Path(entry["cloud_workspace"]) / "DATA-LOCATIONS.md"
        assert dl_md.is_file()
        assert entry["project_id"] in dl_md.read_text(encoding="utf-8")

    # 7. Read-only verify command must pass 100%
    ver = cm.verify_codex(
        target_codex_home=target_codex,
        target_agents_skills_dir=target_agents_skills,
        project_root=project_root,
        bundle_path=bundle,
    )
    assert ver["ok"] is True, ver["issues"]
    assert ver["counts"]["total_threads"] == 13
    assert ver["counts"]["archived_threads"] == 1
    assert ver["counts"]["projects"] == 10
    assert ver["counts"]["threads_assigned_to_project"] == 11
    assert ver["counts"]["projection_offset_mismatches"] == 0
    assert ver["counts"]["history_base_offset_mismatches"] == 0
    assert ver["counts"]["db_memories"] == 1
    assert ver["catalog"]["ok"] is True

    # 8. Idempotent repeat import must produce zero duplicates and zero new conflicts!
    applied_again = cm.import_codex(
        bundle_path=bundle,
        apply=True,
        target_codex_home=target_codex,
        target_agents_skills_dir=target_agents_skills,
        project_root=project_root,
        provider="sai",
        map_specs=[f"D:\\Projects\\EnzymeDesign={custom_mapped_ws}"],
        dataset_specs=[r"POI_ISO=D:\BaiduNetdiskDownload\ISO_POI:authoritative_raw_data"],
        cloud_drive="Z:",
    )
    assert applied_again["ok"] is True
    assert applied_again["database_results"]["state"]["threads"]["inserted"] == 0
    assert applied_again["database_results"]["state"]["threads"]["target_total"] == 13
    assert applied_again["conflict_renames"] == []
    assert len(list((target_codex / "memories").glob("MEMORY.migrated-*.md"))) == 1

    # 9. Rollback from first backup restores exact pre-import state cleanly!
    rb = cm.rollback_migration(Path(applied["backup_dir"]))
    assert rb["ok"] is True
    sconn2 = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    try:
        rows = sconn2.execute("SELECT id FROM threads").fetchall()
        assert [r[0] for r in rows] == [srv["server_tid"]]
        assert sconn2.execute("SELECT count(*) FROM projects").fetchone()[0] == 0
    finally:
        sconn2.close()
    assert (target_codex / "memories" / "MEMORY.md").read_text(encoding="utf-8") == "Pre-existing server memory.\n"
    assert not (project_root / "catalog.json").exists()
    assert not (target_codex / "goals_1.sqlite").exists()


def test_ntfs_reparse_point_exclusion_without_opening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = tmp_path / "codex"
    (codex_home / "memories").mkdir(parents=True)
    normal = codex_home / "memories" / "ok.md"
    normal.write_text("safe note\n", encoding="utf-8")
    junction = codex_home / "memories" / "ntfs_junction_dir"
    junction.mkdir()
    (junction / "secret_inside.md").write_text("should never be read\n", encoding="utf-8")

    real_lstat = Path.lstat

    class _FakeReparseStat:
        def __init__(self, inner: os.stat_result) -> None:
            self._inner = inner
            self.st_mode = inner.st_mode
            self.st_file_attributes = cm.FILE_ATTRIBUTE_REPARSE_POINT

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def patched_lstat(self: Path):
        st = real_lstat(self)
        if self == junction:
            return _FakeReparseStat(st)
        return st

    monkeypatch.setattr(Path, "lstat", patched_lstat)
    bundle = tmp_path / "out.zip"
    res = cm.export_codex(output_path=bundle, codex_home=codex_home, agents_skills_dir=tmp_path / "no_agents")
    assert res["ok"] is True
    assert res["exclusions"]["symlink_or_junction"] == 1
    with zipfile.ZipFile(bundle, "r") as zf:
        names = set(zf.namelist())
        assert "codex/memories/ok.md" in names
        assert not any("ntfs_junction_dir" in n for n in names)


def test_parallel_chunked_upload_resume_corruption_recovery_and_reassembly(tmp_path: Path) -> None:
    bundle = tmp_path / "payload.zip"
    payload = os.urandom(350_000)  # ~350 KB split across 9 chunks of 40 KB
    bundle.write_bytes(payload)
    expected_sha = cm.sha256_file(bundle)
    remote_home = tmp_path / "remote_home"
    remote_home.mkdir()

    # 1. Interrupted upload after 3 chunks (mid-transfer disconnect)
    abort_runner = _make_local_ssh_runner(remote_home, abort_after_chunks=3)
    with pytest.raises(cm.MigrationError, match="upload failed"):
        cm.upload_bundle(
            bundle_path=bundle,
            target="example-sai",
            remote_dir="~/incoming",
            jobs=2,
            chunk_bytes=40_000,
            max_retries=1,
            ssh_runner=abort_runner,
        )

    chunks_dir = remote_home / "incoming" / f"chunks-{expected_sha[:12]}"
    completed_before_resume = [p for p in chunks_dir.glob("part-*") if not p.name.endswith((".tmp", ".sha256"))]
    assert len(completed_before_resume) >= 1

    # Corrupt one partial chunk's sidecar to test self-healing re-upload
    victim = completed_before_resume[0]
    (chunks_dir / (victim.name + ".sha256")).write_text("0" * 64 + "\n", encoding="utf-8")

    # 2. Resume upload with transient single-chunk retry + verify exact reassembly
    resume_runner = _make_local_ssh_runner(remote_home, fail_chunk_once="part-00005")
    res = cm.upload_bundle(
        bundle_path=bundle,
        target="example-sai",
        remote_dir="~/incoming",
        jobs=4,
        chunk_bytes=40_000,
        max_retries=3,
        ssh_runner=resume_runner,
    )
    assert res["ok"] is True
    assert res["chunks_total"] == 9
    assert res["chunks_reused"] == len(completed_before_resume) - 1  # victim was re-uploaded!
    assert res["bundle_sha256"] == expected_sha
    assembled = Path(res["remote_path"])
    assert assembled.read_bytes() == payload
    assert not chunks_dir.exists()  # cleaned up after verified reassembly

    # 3. Third run skips immediately because complete bundle already matches SHA-256
    res2 = cm.upload_bundle(
        bundle_path=bundle,
        target="example-sai",
        remote_dir="~/incoming",
        jobs=4,
        chunk_bytes=40_000,
        ssh_runner=_make_local_ssh_runner(remote_home),
    )
    assert res2["already_complete"] is True
    assert res2["chunks_uploaded"] == 0


def test_one_command_run_pipeline_and_standalone_zero_dep_cli(tmp_path: Path) -> None:
    fx = build_synthetic_windows_codex(tmp_path / "src")
    remote_home = tmp_path / "remote_home"
    remote_home.mkdir()

    # End-to-end `run` with loopback SSH (self-deploys standalone codex_migrate.py to remote!)
    runner = _make_local_ssh_runner(remote_home)
    result = cm.run_end_to_end(
        target="example-sai",
        apply=True,
        codex_home=fx["codex_home"],
        agents_skills_dir=fx["agents_skills"],
        remote_dir="~/incoming",
        remote_codex_home=str(remote_home / ".codex"),
        project_root=str(remote_home / "research" / "projects"),
        provider="sai",
        cloud_drive="Z:",
        jobs=4,
        chunk_bytes=32_768,
        ssh_runner=runner,
    )
    assert result["ok"] is True
    assert result["import"]["projects_planned"] == 10
    assert result["verify"]["ok"] is True
    assert result["verify"]["counts"]["total_threads"] == 12

    # Export standalone single-file Python 3.9+ tool and execute it with empty PYTHONPATH (zero deps!)
    standalone_tool = tmp_path / "portable" / "codex_migrate.py"
    out_exp, err_exp = StringIO(), StringIO()
    code_exp = sai_main(
        ["migrate", "codex", "export-standalone", "--output", str(standalone_tool)],
        environ={"PATH": os.environ.get("PATH", "")},
        stdout=out_exp,
        stderr=err_exp,
    )
    assert code_exp == 0, err_exp.getvalue()
    assert standalone_tool.is_file()

    standalone_bundle = tmp_path / "standalone.zip"
    proc = subprocess.run(
        [
            sys.executable,
            str(standalone_tool),
            "export",
            "--output",
            str(standalone_bundle),
            "--codex-home",
            str(fx["codex_home"]),
            "--agents-skills",
            str(fx["agents_skills"]),
            "--json",
        ],
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["ok"] is True

    standalone_dst = tmp_path / "standalone_server" / ".codex"
    standalone_proj = tmp_path / "standalone_server" / "research" / "projects"
    proc_imp = subprocess.run(
        [
            sys.executable,
            str(standalone_tool),
            "import",
            str(standalone_bundle),
            "--apply",
            "--codex-home",
            str(standalone_dst),
            "--project-root",
            str(standalone_proj),
            "--provider",
            "sai",
            "--json",
        ],
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_imp.returncode == 0, proc_imp.stderr
    assert json.loads(proc_imp.stdout)["projects_planned"] == 10

    # `sai migrate codex` CLI subcommand (both JSON and table output)
    out, err = StringIO(), StringIO()
    code = sai_main(
        [
            "migrate",
            "codex",
            "verify",
            "--codex-home",
            str(remote_home / ".codex"),
            "--project-root",
            str(remote_home / "research" / "projects"),
            "--format",
            "table",
        ],
        environ={"PATH": os.environ.get("PATH", "")},
        stdout=out,
        stderr=err,
    )
    assert code == 0, err.getvalue()
    assert "PASSED" in out.getvalue() and "10 projects" in out.getvalue()


def test_zstd_passthrough_export_and_clear_import_error_when_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex"
    zst_seg = codex_home / "sessions" / "2026" / "11" / "01" / f"rollout-2026-11-01T00-00-00-{_mk_uuid(777)}.jsonl.zst"
    zst_seg.parent.mkdir(parents=True)
    zst_seg.write_bytes(b"\x28\xb5\x2f\xfdFAKE_ZST_PAYLOAD")

    monkeypatch.setattr(cm.ZstdCodec, "_detect_backend", staticmethod(lambda: "none"))

    # Export succeeds cleanly without local Zstd by passing raw .zst bytes through
    bundle = tmp_path / "zst.zip"
    exp = cm.export_codex(output_path=bundle, codex_home=codex_home, agents_skills_dir=tmp_path / "none")
    assert exp["ok"] is True
    assert exp["zstd_backend"] == "none"
    assert exp["stats"]["zstd_segments"] == 1

    # Import gives an actionable install error when no Zstd backend exists on server
    with pytest.raises(cm.MigrationError) as exc_info:
        cm.import_codex(bundle_path=bundle, target_codex_home=tmp_path / "dst")
    assert exc_info.value.code == "zstd_unavailable"
    assert "zstd" in exc_info.value.message.lower()


def test_standalone_build_script_and_cli_error_contract(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    out_script = tmp_path / "codex_migrate.py"
    built = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "build_codex_migrate_standalone.py"), "--output", str(out_script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert built.returncode == 0, built.stderr
    assert out_script.is_file()

    # Standalone --version works with empty PYTHONPATH and zero third-party deps
    ver = subprocess.run(
        [sys.executable, str(out_script), "--version"],
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver.returncode == 0 and cm.TOOL_VERSION in ver.stdout

    # CLI argument/config errors follow sai-cli structured JSON contract
    out, err = StringIO(), StringIO()
    code = sai_main(
        ["migrate", "codex", "import", str(tmp_path / "missing.zip")],
        environ={"PATH": os.environ.get("PATH", "")},
        stdout=out,
        stderr=err,
    )
    assert code == 2 and out.getvalue() == ""
    err_obj = json.loads(err.getvalue())
    assert err_obj["ok"] is False and err_obj["error"]["code"] == "bundle_not_found"

    dummy_bundle = tmp_path / "x.zip"
    dummy_bundle.write_bytes(b"PK")
    out2, err2 = StringIO(), StringIO()
    code2 = sai_main(
        ["migrate", "codex", "upload", str(dummy_bundle), "--target", "sai", "--jobs", "0"],
        environ={"PATH": os.environ.get("PATH", "")},
        stdout=out2,
        stderr=err2,
    )
    assert code2 == 2 and json.loads(err2.getvalue())["error"]["code"] == "invalid_argument"


# ---------------------------------------------------------------------------
# Targeted end-to-end regressions for GPT v3 review findings
# ---------------------------------------------------------------------------


def _add_live_server_thread(
    target_home: Path,
    target_codex: Path,
    *,
    tid: str,
    title: str,
    cwd: str,
    project_id: str | None = None,
) -> Path:
    rollout = target_codex / "sessions" / "2026" / "12" / "10" / f"rollout-2026-12-10T12-00-00-{tid}.jsonl"
    spans, size = _write_jsonl_records(
        rollout,
        [
            {"timestamp": "2026-12-10T12:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": tid, "session_id": tid, "cwd": cwd, "model_provider": "sai"}},
            {"timestamp": "2026-12-10T12:00:01Z", "ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": title}]}},
        ],
    )
    sconn = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    sconn.execute(
        "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, archived, project_id) "
        "VALUES (?, ?, 999, 1000, 'cli', 'sai', ?, ?, '{}', 'on-request', 0, ?)",
        (tid, str(rollout), cwd, title, project_id),
    )
    sconn.commit()
    sconn.close()

    hist_path = target_codex / "thread_history_1.sqlite"
    if hist_path.is_file():
        hconn = sqlite3.connect(str(hist_path))
        hconn.execute("INSERT INTO thread_history_projection_state VALUES (?, ?, ?)", (tid, size, 2))
        hconn.execute("INSERT INTO thread_turns VALUES (?, 'srv-t0', 1, 'completed', ?, 1, ?)", (tid, spans[1][0], spans[1][1]))
        hconn.commit()
        hconn.close()

    with (target_codex / "session_index.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": tid, "thread_name": title, "updated_at": "2026-12-10T12:00:01Z"}) + "\n")
    with (target_codex / "history.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"session_id": tid, "ts": 1700009999, "text": title}) + "\n")
    return rollout


def test_apply_preserves_target_sessions_created_after_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repro 1: sessions created after preview OR mid-staging before apply lock must survive apply intact."""
    from sai_cli.codex_migrate import importer as imp_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    srv = _seed_existing_target_server(target_home)
    target_codex = srv["target_codex"]
    project_root = target_home / "research" / "projects"

    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    # Preview runs first
    prev = cm.import_codex(
        bundle_path=bundle, apply=False, target_codex_home=target_codex,
        target_agents_skills_dir=target_home / ".agents" / "skills",
        project_root=project_root, provider="sai",
    )
    assert prev["ok"] is True

    # Target user creates a brand-new session AFTER preview, BEFORE apply!
    late_tid = _mk_uuid(601)
    late_rollout = _add_live_server_thread(
        target_home, target_codex, tid=late_tid, title="Created after preview", cwd=str(target_home)
    )

    # ALSO simulate a concurrent target session created AFTER apply began staging, right before lock acquisition!
    mid_tid = _mk_uuid(609)
    mid_rollout_holder: list[Path] = []
    real_extract = imp_mod._extract_verified_bundle

    def _extract_then_concurrent_write(b: Path, ed: Path):
        m = real_extract(b, ed)
        mid_rollout_holder.append(
            _add_live_server_thread(
                target_home, target_codex, tid=mid_tid, title="Created mid-apply before lock", cwd=str(target_home)
            )
        )
        return m

    monkeypatch.setattr(imp_mod, "_extract_verified_bundle", _extract_then_concurrent_write)

    applied = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_home / ".agents" / "skills",
        project_root=project_root, provider="sai",
    )
    assert applied["ok"] is True
    assert applied["database_results"]["state"]["threads"]["target_total"] == 15  # 1 orig + 1 late + 1 mid + 12 imported

    sconn = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    try:
        ids = {r[0] for r in sconn.execute("SELECT id FROM threads")}
        assert {srv["server_tid"], late_tid, mid_tid, fx["t1_owner"]} <= ids
    finally:
        sconn.close()
    assert late_rollout.is_file() and mid_rollout_holder[0].is_file()
    sess_idx_text = (target_codex / "session_index.jsonl").read_text(encoding="utf-8")
    hist_text = (target_codex / "history.jsonl").read_text(encoding="utf-8")
    assert late_tid in sess_idx_text and mid_tid in sess_idx_text
    assert late_tid in hist_text and mid_tid in hist_text

    ver = cm.verify_codex(
        target_codex_home=target_codex, target_agents_skills_dir=target_home / ".agents" / "skills",
        project_root=project_root, bundle_path=bundle,
    )
    assert ver["ok"] is True, ver["issues"]


def test_rollback_preserves_post_migration_new_continued_and_renamed_work(tmp_path: Path) -> None:
    """Repro 2: rollback must never destroy post-migration new chats, continuations, renames, or file edits."""
    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    srv = _seed_existing_target_server(target_home)
    target_codex = srv["target_codex"]
    target_agents = target_home / ".agents" / "skills"
    project_root = target_home / "research" / "projects"

    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])
    applied = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_agents, project_root=project_root, provider="sai",
    )
    assert applied["ok"] is True

    # Post-migration user work:
    # (a) Brand-new chat inside migrated project POI_ISO
    post_new_tid = _mk_uuid(602)
    poi_ws = project_root / "POI_ISO"
    post_new_rollout = _add_live_server_thread(
        target_home, target_codex, tid=post_new_tid, title="Post-migration new chat",
        cwd=str(poi_ws), project_id=fx["project_ids"]["POI_ISO"],
    )

    # (b) User continues migrated thread t1_owner (appends new turn to rollout + updates DB)
    t1_seg2_dst = next((target_codex / "sessions").rglob(f"*{fx['t1_seg2']}.jsonl"))
    extra_line = json.dumps({"timestamp": "2026-12-10T15:00:00Z", "ordinal": 8, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continued on server"}]}}) + "\n"
    with t1_seg2_dst.open("ab") as fh:
        fh.write(extra_line.encode("utf-8"))
    sconn = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    sconn.execute("UPDATE threads SET updated_at = 9999 WHERE id = ?", (fx["t1_owner"],))
    # (c) User renames migrated PEmeta thread
    pemeta_tid = fx["proj_thread_ids"]["PEmeta"]
    sconn.execute("UPDATE threads SET title = 'Renamed PEmeta by researcher' WHERE id = ?", (pemeta_tid,))
    sconn.commit()
    sconn.close()

    # (d) User edits custom skill file & culturomics DATA-LOCATIONS.md
    edited_skill = target_codex / "skills" / "custom-bio" / "SKILL.md"
    edited_skill.write_text("# Custom Bio Skill (edited on server)\n", encoding="utf-8")
    edited_dl = project_root / "培养组学" / "DATA-LOCATIONS.md"
    edited_dl.write_text(edited_dl.read_text(encoding="utf-8") + "\nUser local note.\n", encoding="utf-8")

    # Execute surgical drift-safe rollback
    rb = cm.rollback_migration(Path(applied["backup_dir"]))
    assert rb["ok"] is True
    assert fx["t1_owner"] in rb["preserved_modified_threads"]
    assert pemeta_tid in rb["preserved_modified_threads"]
    assert post_new_tid in rb["preserved_post_migration_threads"]
    assert str(edited_skill.resolve()) in rb["preserved_modified_files"]
    assert str(edited_dl.resolve()) in rb["preserved_modified_files"]
    assert fx["project_ids"]["POI_ISO"] in rb["preserved_projects"]
    assert fx["project_ids"]["PEmeta"] in rb["preserved_projects"]
    assert rb["rolled_back_threads"] == 10  # 12 migrated - 2 modified preserved

    # Verify DB state: pre-existing + post-migration new + 2 modified migrated threads ALL survived!
    sconn = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    try:
        assert sconn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert sconn.execute("PRAGMA foreign_key_check").fetchall() == []
        remaining_ids = {r[0] for r in sconn.execute("SELECT id FROM threads")}
        assert remaining_ids == {srv["server_tid"], post_new_tid, fx["t1_owner"], pemeta_tid}
        renamed_title = sconn.execute("SELECT title FROM threads WHERE id = ?", (pemeta_tid,)).fetchone()[0]
        assert renamed_title == "Renamed PEmeta by researcher"
        remaining_pids = {r[0] for r in sconn.execute("SELECT id FROM projects")}
        assert fx["project_ids"]["POI_ISO"] in remaining_pids
        assert fx["project_ids"]["PEmeta"] in remaining_pids
        assert fx["project_ids"]["SpatialRNA"] not in remaining_pids  # unused project cleanly removed!
    finally:
        sconn.close()

    assert post_new_rollout.is_file()
    assert "Continued on server" in t1_seg2_dst.read_text(encoding="utf-8")
    assert "edited on server" in edited_skill.read_text(encoding="utf-8")
    assert "User local note." in edited_dl.read_text(encoding="utf-8")
    # Unmodified migrated thread rollout & agent skill cleanly removed
    assert not (target_agents / "lab-pipeline" / "SKILL.md").exists()
    assert post_new_tid in (target_codex / "session_index.jsonl").read_text(encoding="utf-8")
    assert fx["proj_thread_ids"]["SpatialRNA"] not in (target_codex / "session_index.jsonl").read_text(encoding="utf-8")


def test_mid_write_interruption_direct_rollback_and_retry_rollback_zero_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repro 3: crash mid-index leaves atomic journal; direct rollback AND retry->rollback leave zero orphans."""
    from sai_cli.codex_migrate import importer as imp_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    real_append_index = imp_mod._append_jsonl_index_file

    def _boom_on_index(dst: Path, lines: Any) -> None:
        raise OSError("simulated interruption while writing session_index.jsonl")

    # 3A: Crash mid-index -> direct rollback leaves ZERO orphans
    home_a = tmp_path / "srv_a"
    srv_a = _seed_existing_target_server(home_a)
    monkeypatch.setattr(imp_mod, "_append_jsonl_index_file", _boom_on_index)
    with pytest.raises(cm.MigrationError) as exc_a:
        cm.import_codex(
            bundle_path=bundle, apply=True, target_codex_home=srv_a["target_codex"],
            target_agents_skills_dir=home_a / ".agents" / "skills",
            project_root=home_a / "research" / "projects", provider="sai",
        )
    assert exc_a.value.backup_dir is not None
    assert (Path(exc_a.value.backup_dir) / "journal.json").is_file()
    rb_a = cm.rollback_migration(Path(exc_a.value.backup_dir))
    assert rb_a["ok"] is True
    sconn = sqlite3.connect(str(srv_a["target_codex"] / "state_5.sqlite"))
    try:
        assert [r[0] for r in sconn.execute("SELECT id FROM threads")] == [srv_a["server_tid"]]
        assert sconn.execute("SELECT count(*) FROM projects").fetchone()[0] == 0
    finally:
        sconn.close()
    assert not (srv_a["target_codex"] / "goals_1.sqlite").exists()
    assert not (home_a / "research" / "projects" / "catalog.json").exists()
    assert not (home_a / ".agents" / "skills" / "lab-pipeline" / "SKILL.md").exists()

    # 3B: Crash mid-index -> retry apply -> rollback retry -> ZERO orphans!
    home_b = tmp_path / "srv_b"
    srv_b = _seed_existing_target_server(home_b)
    with pytest.raises(cm.MigrationError):
        cm.import_codex(
            bundle_path=bundle, apply=True, target_codex_home=srv_b["target_codex"],
            target_agents_skills_dir=home_b / ".agents" / "skills",
            project_root=home_b / "research" / "projects", provider="sai",
        )

    # Restore writer and retry without manually calling rollback first
    monkeypatch.setattr(imp_mod, "_append_jsonl_index_file", real_append_index)
    retried = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=srv_b["target_codex"],
        target_agents_skills_dir=home_b / ".agents" / "skills",
        project_root=home_b / "research" / "projects", provider="sai",
    )
    assert retried["ok"] is True
    assert retried["recovered_incomplete_runs"] == 1
    assert retried["database_results"]["state"]["threads"]["target_total"] == 13

    # Rollback the retried run -> ZERO orphaned DB rows or files anywhere!
    rb_b = cm.rollback_migration(Path(retried["backup_dir"]))
    assert rb_b["ok"] is True
    sconn = sqlite3.connect(str(srv_b["target_codex"] / "state_5.sqlite"))
    try:
        assert [r[0] for r in sconn.execute("SELECT id FROM threads")] == [srv_b["server_tid"]]
        assert sconn.execute("SELECT count(*) FROM projects").fetchone()[0] == 0
    finally:
        sconn.close()
    assert not (srv_b["target_codex"] / "goals_1.sqlite").exists()
    assert not (srv_b["target_codex"] / "memories_1.sqlite").exists()
    assert not (srv_b["target_codex"] / "thread_history_1.sqlite").exists()
    assert not (home_b / "research" / "projects" / "catalog.json").exists()
    assert len(list((srv_b["target_codex"] / "sessions").rglob("*.jsonl"))) == 1  # only original server thread!


@pytest.mark.parametrize("mapped_skill", [False, True], ids=["separate-roots", "project-in-imported-skill"])
def test_repeat_import_with_new_source_turn_detects_conflict_and_fast_forwards(tmp_path: Path, mapped_skill: bool) -> None:
    """Repro 4: updated source thread must never be misclassified as identical; --update-existing safely fast-forwards."""
    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    target_codex = _seed_existing_target_server(target_home)["target_codex"]
    project_root = target_home / "research" / "projects"
    agents = target_home / ".agents" / "skills"
    package = agents / "lab-pipeline"
    helper = Path("scripts/process.py")
    source_helper = fx["agents_skills"] / "lab-pipeline" / helper
    source_helper.parent.mkdir()
    source_helper.write_bytes(b"# imported research helper\n")
    # Reuse an identical file and preserve an import under a conflict filename.
    package.mkdir(parents=True)
    (package / helper).parent.mkdir()
    (package / helper).write_bytes(source_helper.read_bytes())
    defaults = "defaults.txt"
    (source_helper.parent.parent / defaults).write_bytes(b"imported defaults")
    (package / defaults).write_bytes(b"unrelated local defaults")
    maps = [rf"D:\Projects\EnzymeDesign={package}"] if mapped_skill else []
    destination = dict(target_codex_home=target_codex, target_agents_skills_dir=agents,
                       project_root=project_root, provider="sai", map_specs=maps)

    bundle_v1 = tmp_path / "v1.zip"
    cm.export_codex(output_path=bundle_v1, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])
    initial = cm.import_codex(bundle_path=bundle_v1, apply=True, **destination)
    assert json.loads((Path(initial["backup_dir"]) / "journal.json").read_bytes())["schema"] == "sai-codex-migration-journal/v2"
    renamed, = [Path(item["saved_as"]).relative_to(package) for item in initial["conflict_renames"]
                if item["original"] == str(package / defaults)]

    # Source adds a brand-new turn to t1_owner's active segment (t1_seg2)
    src_seg2 = next((fx["codex_home"] / "sessions").rglob(f"*{fx['t1_seg2']}.jsonl"))
    old_src_size = src_seg2.stat().st_size
    new_rec = (
        json.dumps(
            {
                "timestamp": "2026-12-01T09:00:00Z",
                "ordinal": 8,
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "New turn on Windows PC"}]},
            },
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    with src_seg2.open("ab") as fh:
        fh.write(new_rec)
    new_src_size = src_seg2.stat().st_size

    sconn = sqlite3.connect(str(fx["codex_home"] / "state_5.sqlite"))
    sconn.execute("UPDATE threads SET updated_at = 555, tokens_used = 420 WHERE id = ?", (fx["t1_owner"],))
    sconn.commit()
    sconn.close()
    hconn = sqlite3.connect(str(fx["codex_home"] / "thread_history_1.sqlite"))
    hconn.execute("INSERT INTO thread_turns VALUES (?, 'turn-3', 8, 'completed', ?, 8, ?)", (fx["t1_seg2"], old_src_size, new_src_size))
    hconn.execute("UPDATE thread_history_projection_state SET next_rollout_byte_offset = ?, next_rollout_ordinal = 9 WHERE thread_id = ?", (new_src_size, fx["t1_seg2"]))
    hconn.commit()
    hconn.close()

    bundle_v2 = tmp_path / "v2.zip"
    cm.export_codex(output_path=bundle_v2, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    # Default re-import MUST detect real divergence (not skip as identical) and keep target DB consistent
    re_default = cm.import_codex(bundle_path=bundle_v2, apply=True, **destination)
    assert re_default["has_conflicts"] is True
    assert len(re_default["thread_conflicts"]) == 1
    conflict = re_default["thread_conflicts"][0]
    assert conflict["thread_id"] == fx["t1_owner"]
    assert "source_has_new_turns" in conflict["reasons"]
    assert conflict["can_fast_forward"] is True
    # Target DB remained consistent with v1 rollout (no orphan turn-3 inserted!)
    ver_before_ff = cm.verify_codex(target_codex_home=target_codex, target_agents_skills_dir=target_home / ".agents" / "skills", project_root=project_root)
    assert ver_before_ff["ok"] is True, ver_before_ff["issues"]

    # Re-import WITH --update-existing safely fast-forwards the new turn & offsets!
    re_ff = cm.import_codex(bundle_path=bundle_v2, apply=True, update_existing=True, **destination)
    assert re_ff["thread_conflicts"] == []
    assert re_ff["threads_updated"] == [fx["t1_owner"]]
    dst_seg2 = next((target_codex / "sessions").rglob(f"*{fx['t1_seg2']}.jsonl"))
    assert "New turn on Windows PC" in dst_seg2.read_text(encoding="utf-8")
    ver_after_ff = cm.verify_codex(target_codex_home=target_codex, target_agents_skills_dir=target_home / ".agents" / "skills", project_root=project_root, bundle_path=bundle_v2)
    assert ver_after_ff["ok"] is True, ver_after_ff["issues"]

    # The incremental journal did not create the first import's indexes or Agent skill.
    with (project_root / "POI_ISO" / "DATA-LOCATIONS.md").open("a", encoding="utf-8") as index:
        index.write("\nUser note about the original data location.\n")
    catalog = json.loads((project_root / "catalog.json").read_bytes())
    workspaces = {item["name"]: Path(item["cloud_workspace"]) for item in catalog["projects"]}
    assert workspaces["EnzymeDesign"] == (package if mapped_skill else project_root / "EnzymeDesign")
    indexes = {name: (ws / "DATA-LOCATIONS.md").read_bytes() for name, ws in workspaces.items()}
    assert len(indexes) == 10
    (package / "SKILL.md").write_bytes(b"# Lab Pipeline Skill\nUpdated locally after import.\n")
    assets = {rel: (package / rel).read_bytes() for rel in [Path("SKILL.md"), helper, renamed]}
    unmanaged = (
        agents / ".system" / "host-only" / "SKILL.md",
        package / "personal-notes.md",
        project_root / "unrelated-project" / "working-notes.txt",
        workspaces["EnzymeDesign"] / "raw-measurements.bin",
    )
    for path in unmanaged:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"local only")
    before = _snapshot_tree_meta(target_home)
    isolated = tmp_path / "incremental-recovery"
    out, err = StringIO(), StringIO()
    rc = sai_main(["migrate", "codex", "rollback", re_ff["backup_dir"], "--restore-to", str(isolated)],
                  stdout=out, stderr=err)
    assert rc == 0, out.getvalue() + err.getvalue()
    result = json.loads(out.getvalue())
    assert result["ok"] and not result["live_target_modified"]
    assert _snapshot_tree_meta(target_home) == before

    moved = target_home.rename(tmp_path / "offline-original")
    try:
        out, err = StringIO(), StringIO()
        rc = sai_main(["migrate", "codex", "verify", "--codex-home", str(isolated / "codex"),
                       "--bundle", str(bundle_v1)], stdout=out, stderr=err)
        assert rc == 0, out.getvalue() + err.getvalue()
        verified = json.loads(out.getvalue())
        assert verified["ok"] and verified["cold_cutover_copy"] and not verified["issues"]
        assert verified["counts"]["total_threads"] == 13 and verified["catalog"]["projects"] == 10
        assert not any(count for field, count in verified["bundle_check"].items() if field.startswith("missing_"))
        assert verified["bundle_check"]["modified_agent_assets"] == 1
        iso_package = Path(result["restored_agents_skills_dir"]) / "lab-pipeline"
        for name, contents in indexes.items():
            restored_ws = iso_package if mapped_skill and name == "EnzymeDesign" else isolated / "projects" / name
            assert (restored_ws / "DATA-LOCATIONS.md").read_bytes() == contents
        for rel, contents in assets.items():
            assert (iso_package / rel).read_bytes() == contents
        assert not (iso_package / defaults).exists()
        assert not (iso_package.parent / ".system").exists()
        assert not (isolated / "projects/unrelated-project").exists()
        assert not list(isolated.rglob("personal-notes.md"))
        assert not list(isolated.rglob("raw-measurements.bin"))
        assert "New turn on Windows PC" not in (isolated / "codex" / dst_seg2.relative_to(target_codex)).read_text(encoding="utf-8")
    finally:
        moved.rename(target_home)

    # Rollback of the fast-forward update cleanly restores v1 state!
    rb_ff = cm.rollback_migration(Path(re_ff["backup_dir"]))
    assert rb_ff["ok"] is True
    assert "New turn on Windows PC" not in dst_seg2.read_text(encoding="utf-8")

    # Diverged edit on target must STILL be rejected as conflict even with --update-existing!
    with dst_seg2.open("ab") as fh:
        fh.write(b'{"timestamp":"2026-12-10T00:00:00Z","ordinal":8,"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"Diverged server edit"}]}}\n')
    re_div = cm.import_codex(bundle_path=bundle_v2, apply=True, update_existing=True, **destination)
    assert len(re_div["thread_conflicts"]) == 1
    assert re_div["thread_conflicts"][0]["can_fast_forward"] is False
    assert "Diverged server edit" in dst_seg2.read_text(encoding="utf-8")


def test_archive_and_rollback_enforce_strict_path_and_symlink_boundaries(tmp_path: Path) -> None:
    """Repro 2A: reject unlisted zip members, traversal, symlink members, and forged rollback journals."""
    # 1. Unlisted extra member in ZIP
    z_unlisted = tmp_path / "unlisted.zip"
    with zipfile.ZipFile(z_unlisted, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"schema": cm.BUNDLE_SCHEMA, "files": [], "databases": {}}))
        zf.writestr("codex/hidden.txt", "surprise")
    with pytest.raises(cm.MigrationError, match="Unlisted archive member"):
        cm.import_codex(bundle_path=z_unlisted, target_codex_home=tmp_path / "dst1")

    # 2. Traversal member in ZIP
    z_trav = tmp_path / "trav.zip"
    with zipfile.ZipFile(z_trav, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"schema": cm.BUNDLE_SCHEMA, "files": [], "databases": {}}))
        zf.writestr("../escape.txt", "escape")
    with pytest.raises(cm.MigrationError, match="escapes staging root"):
        cm.import_codex(bundle_path=z_trav, target_codex_home=tmp_path / "dst2")

    # 3. Symlink member in ZIP
    z_link = tmp_path / "link.zip"
    with zipfile.ZipFile(z_link, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"schema": cm.BUNDLE_SCHEMA, "files": [], "databases": {}}))
        info = zipfile.ZipInfo("codex/badlink")
        info.external_attr = (0o120777) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(cm.MigrationError, match="symbolic link"):
        cm.import_codex(bundle_path=z_link, target_codex_home=tmp_path / "dst3")

    # 4. Forged rollback journal targeting file outside authorized roots must be rejected
    outside = tmp_path / "outside_precious.txt"
    outside.write_text("precious\n", encoding="utf-8")
    codex_home = tmp_path / "codex_target"
    bdir = codex_home / "migration-backups" / "forged-1"
    (bdir / "files").mkdir(parents=True)
    forged_journal = {
        "schema": cm.JOURNAL_SCHEMA,
        "status": "completed",
        "target_codex_home": str(codex_home),
        "allowed_roots": [str(codex_home)],
        "written_files": [{"path": str(outside), "sha256_after": cm.sha256_file(outside), "existed_before": False}],
        "written_dirs": [],
        "written_jsonl_appends": [],
        "written_catalog": {},
        "written_sqlite": {},
    }
    (bdir / "journal.json").write_text(json.dumps(forged_journal), encoding="utf-8")
    with pytest.raises(cm.MigrationError, match="outside authorized"):
        cm.rollback_migration(bdir)
    assert outside.read_text(encoding="utf-8") == "precious\n"

    # 5. Pre-existing symlink trap inside target codex_home rejected before apply writes
    fx = build_synthetic_windows_codex(tmp_path / "src_sym")
    bundle = tmp_path / "sym_bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])
    trap_codex = tmp_path / "trap_home" / ".codex"
    trap_codex.mkdir(parents=True)
    escape_dir = tmp_path / "escape_dir"
    escape_dir.mkdir()
    os.symlink(escape_dir, trap_codex / "skills")
    with pytest.raises(cm.MigrationError, match="symlink/junction"):
        cm.import_codex(
            bundle_path=bundle, apply=True, target_codex_home=trap_codex,
            target_agents_skills_dir=tmp_path / "trap_home" / ".agents" / "skills",
            project_root=tmp_path / "trap_home" / "research" / "projects",
        )
    assert not list(escape_dir.iterdir())


def test_multi_root_project_dirs_created_and_verify_catches_missing_items(tmp_path: Path) -> None:
    """Repro 2C & 2D: all mapped roots of multi-root projects exist on disk, and verify catches missing dirs/files/rows."""
    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    target_codex = target_home / ".codex"
    target_agents = target_home / ".agents" / "skills"
    project_root = target_home / "research" / "projects"
    cryo_root_0 = target_home / "mapped_cryo_main"
    cryo_root_1 = target_home / "mapped_cryo_raw"

    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    applied = cm.import_codex(
        bundle_path=bundle,
        apply=True,
        target_codex_home=target_codex,
        target_agents_skills_dir=target_agents,
        project_root=project_root,
        provider="sai",
        map_specs=[
            rf"E:\LabData\CryoEM_Map={cryo_root_0}",
            rf"E:\LabArchive\CryoEM_Raw={cryo_root_1}",
        ],
    )
    assert applied["ok"] is True
    # BOTH mapped roots of multi-root project CryoEM_Map MUST exist as real directories!
    assert cryo_root_0.is_dir() and cryo_root_1.is_dir()

    ver_ok = cm.verify_codex(
        target_codex_home=target_codex, target_agents_skills_dir=target_agents,
        project_root=project_root, bundle_path=bundle,
    )
    assert ver_ok["ok"] is True, ver_ok["issues"]

    # 1. Remove second root directory -> verify MUST fail and report missing project root + cwd dir!
    cryo_root_1.rmdir()
    ver_dir = cm.verify_codex(
        target_codex_home=target_codex, target_agents_skills_dir=target_agents,
        project_root=project_root, bundle_path=bundle,
    )
    assert ver_dir["ok"] is False
    assert ver_dir["counts"]["missing_project_root_dirs"] >= 1
    assert ver_dir["counts"]["missing_cwd_dirs"] >= 1
    cryo_root_1.mkdir()

    # 2. Remove earlier parent segment (seg0) of multi-segment history_base chain -> verify MUST fail!
    seg0 = next((target_codex / "sessions").rglob(f"*{fx['t1_owner']}.jsonl"))
    seg0_backup = seg0.read_bytes()
    seg0.unlink()
    ver_seg = cm.verify_codex(
        target_codex_home=target_codex, target_agents_skills_dir=target_agents,
        project_root=project_root, bundle_path=bundle,
    )
    assert ver_seg["ok"] is False
    assert ver_seg["bundle_check"]["missing_segments"] >= 1
    assert any("missing parent segment" in i for i in ver_seg["issues"])
    seg0.write_bytes(seg0_backup)

    # 3. Delete one turn row from thread_history_1.sqlite -> verify --bundle MUST fail!
    hconn = sqlite3.connect(str(target_codex / "thread_history_1.sqlite"))
    saved_turn = hconn.execute("SELECT * FROM thread_turns WHERE turn_id = 'turn-1'").fetchone()
    hconn.execute("DELETE FROM thread_turns WHERE turn_id = 'turn-1'")
    hconn.commit()
    hconn.close()
    ver_turn = cm.verify_codex(
        target_codex_home=target_codex, target_agents_skills_dir=target_agents,
        project_root=project_root, bundle_path=bundle,
    )
    assert ver_turn["ok"] is False
    assert ver_turn["bundle_check"]["missing_turns"] == 1
    hconn = sqlite3.connect(str(target_codex / "thread_history_1.sqlite"))
    hconn.execute("INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, ?, ?)", saved_turn)
    hconn.commit()
    hconn.close()

    # 4. Delete DATA-LOCATIONS.md -> verify MUST report catalog failure!
    dl = project_root / "POI_ISO" / "DATA-LOCATIONS.md"
    dl_text = dl.read_text(encoding="utf-8")
    dl.unlink()
    ver_cat = cm.verify_codex(
        target_codex_home=target_codex, target_agents_skills_dir=target_agents,
        project_root=project_root, bundle_path=bundle,
    )
    assert ver_cat["ok"] is False and ver_cat["catalog"]["ok"] is False
    dl.write_text(dl_text, encoding="utf-8")


def test_powershell_entrypoint_ps51_and_windowsapps_stub_guards() -> None:
    """Repro 2B: verify PS 5.1 strict-mode compatibility and WindowsApps stub filtering."""
    ps1 = (Path(__file__).resolve().parents[1] / "scripts" / "Migrate-CodexToSai.ps1").read_text(encoding="utf-8")
    assert "WindowsApps" in ps1
    assert "-CommandType Application -All" in ps1
    assert "$ErrorActionPreference = 'Continue'" in ps1
    assert "@('migrate', 'codex') @runArgs" not in ps1
    assert "[switch]$UpdateExisting" in ps1


# ---------------------------------------------------------------------------
# Targeted synthetic timing/concurrency regressions for GPT v3 re-review
# ---------------------------------------------------------------------------


def test_crash_after_sqlite_commit_before_post_commit_zero_residuals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timing 1: crash right after thread_history COMMIT must leave zero residual threads/turns on rollback or retry->rollback."""
    from sai_cli.codex_migrate import importer as imp_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    real_merge_hist = imp_mod._live_merge_thread_history_db

    class _HardKillAfterCommit(BaseException):
        """Simulates SIGKILL/power-loss 1ns after SQLite COMMIT (bypassing except Exception)."""

    def _commit_then_hard_kill(**kwargs: Any):
        real_merge_hist(**kwargs)
        raise _HardKillAfterCommit("hard crash immediately after thread_history COMMIT")

    def _assert_clean_initial_state(target_home: Path, server_tid: str, *, expect_empty_hist_db: bool) -> None:
        codex_dir = target_home / ".codex"
        sconn = sqlite3.connect(str(codex_dir / "state_5.sqlite"))
        try:
            assert sconn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert [r[0] for r in sconn.execute("SELECT id FROM threads")] == [server_tid]
            assert sconn.execute("SELECT count(*) FROM projects").fetchone()[0] == 0
            assert sconn.execute("SELECT count(*) FROM thread_spawn_edges").fetchone()[0] == 0
        finally:
            sconn.close()
        hist_db = codex_dir / "thread_history_1.sqlite"
        if expect_empty_hist_db:
            assert hist_db.is_file()
            hconn = sqlite3.connect(str(hist_db))
            try:
                assert hconn.execute("SELECT count(*) FROM thread_turns").fetchone()[0] == 0
                assert hconn.execute("SELECT count(*) FROM thread_items").fetchone()[0] == 0
                assert hconn.execute("SELECT count(*) FROM thread_history_projection_state").fetchone()[0] == 0
            finally:
                hconn.close()
        else:
            assert not hist_db.exists()
        assert not (codex_dir / "memories_1.sqlite").exists()
        assert not (codex_dir / "goals_1.sqlite").exists()
        assert not (target_home / "research" / "projects" / "catalog.json").exists()
        assert len(list((codex_dir / "sessions").rglob("*.jsonl"))) == 1

    # 1A: Pre-existing empty thread_history_1.sqlite (1 thread, 0 turns), hard kill right after COMMIT -> direct rollback!
    home_a = tmp_path / "srv_a"
    srv_a = _seed_existing_target_server(home_a)
    hconn_init = sqlite3.connect(str(srv_a["target_codex"] / "thread_history_1.sqlite"))
    _create_thread_history_schema(hconn_init)
    hconn_init.commit()
    hconn_init.close()

    monkeypatch.setattr(imp_mod, "_live_merge_thread_history_db", _commit_then_hard_kill)
    with pytest.raises(_HardKillAfterCommit):
        cm.import_codex(
            bundle_path=bundle, apply=True, target_codex_home=srv_a["target_codex"],
            target_agents_skills_dir=home_a / ".agents" / "skills",
            project_root=home_a / "research" / "projects", provider="sai",
        )

    # Confirm COMMIT really happened (13 threads & 14 turns on disk) AND journal stayed in_progress with pre-commit PKs!
    hconn_chk = sqlite3.connect(str(srv_a["target_codex"] / "thread_history_1.sqlite"))
    assert hconn_chk.execute("SELECT count(*) FROM thread_turns").fetchone()[0] == 14
    hconn_chk.close()
    backups_a = list((srv_a["target_codex"] / "migration-backups").iterdir())
    assert len(backups_a) == 1
    j_a = json.loads((backups_a[0] / "journal.json").read_text(encoding="utf-8"))
    assert j_a["status"] == "in_progress"
    assert len(j_a["written_sqlite"]["thread_history"]["inserted_turns"]) == 14

    rb_a = cm.rollback_migration(backups_a[0])
    assert rb_a["ok"] is True
    assert rb_a["rolled_back_threads"] == 12
    assert rb_a["preserved_modified_threads"] == []
    _assert_clean_initial_state(home_a, srv_a["server_tid"], expect_empty_hist_db=True)

    # 1B: Hard kill right after thread_history COMMIT (no pre-existing hist DB) -> retry apply -> rollback retry!
    home_b = tmp_path / "srv_b"
    srv_b = _seed_existing_target_server(home_b)
    with pytest.raises(_HardKillAfterCommit):
        cm.import_codex(
            bundle_path=bundle, apply=True, target_codex_home=srv_b["target_codex"],
            target_agents_skills_dir=home_b / ".agents" / "skills",
            project_root=home_b / "research" / "projects", provider="sai",
        )

    monkeypatch.setattr(imp_mod, "_live_merge_thread_history_db", real_merge_hist)
    retried = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=srv_b["target_codex"],
        target_agents_skills_dir=home_b / ".agents" / "skills",
        project_root=home_b / "research" / "projects", provider="sai",
    )
    assert retried["ok"] is True
    assert retried["recovered_incomplete_runs"] == 1
    assert retried["database_results"]["state"]["threads"]["target_total"] == 13

    rb_b = cm.rollback_migration(Path(retried["backup_dir"]))
    assert rb_b["ok"] is True
    assert rb_b["rolled_back_threads"] == 12
    assert rb_b["preserved_modified_threads"] == []
    _assert_clean_initial_state(home_b, srv_b["server_tid"], expect_empty_hist_db=False)


def test_jsonl_index_concurrent_append_preserved_during_apply_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timing 2: concurrent appends to session_index.jsonl / history.jsonl during apply AND rollback must never be lost."""
    from sai_cli.codex_migrate import importer as imp_mod
    from sai_cli.codex_migrate import journal as jrnl_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    srv = _seed_existing_target_server(target_home)
    target_codex = srv["target_codex"]
    project_root = target_home / "research" / "projects"

    # Seed existing session_index.jsonl & history.jsonl on target
    sess_idx = target_codex / "session_index.jsonl"
    hist_idx = target_codex / "history.jsonl"
    sess_idx.write_text(
        json.dumps({"id": srv["server_tid"], "thread_name": "Existing server session", "updated_at": "2026-12-01T00:00:01Z"}) + "\n",
        encoding="utf-8",
    )
    hist_idx.write_text(
        json.dumps({"session_id": srv["server_tid"], "ts": 1700000001, "text": "Existing server prompt"}) + "\n",
        encoding="utf-8",
    )

    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    # Simulate target Codex concurrently appending a new session AFTER _compute_jsonl_delta reads
    # and BEFORE _append_jsonl_index_file writes!
    concurrent_apply_tid = _mk_uuid(650)
    real_append = imp_mod._append_jsonl_index_file
    injected = {"sess": False, "hist": False}

    def _concurrent_inject_then_append(dst_file: Path, append_lines: Any) -> None:
        if dst_file.name == "session_index.jsonl" and not injected["sess"]:
            injected["sess"] = True
            with dst_file.open("ab") as fh:
                fh.write((json.dumps({"id": concurrent_apply_tid, "thread_name": "Concurrent during apply", "updated_at": "2026-12-10T18:00:00Z"}) + "\n").encode("utf-8"))
        elif dst_file.name == "history.jsonl" and not injected["hist"]:
            injected["hist"] = True
            with dst_file.open("ab") as fh:
                fh.write((json.dumps({"session_id": concurrent_apply_tid, "ts": 1700018000, "text": "Concurrent history during apply"}) + "\n").encode("utf-8"))
        real_append(dst_file, append_lines)

    monkeypatch.setattr(imp_mod, "_append_jsonl_index_file", _concurrent_inject_then_append)

    applied = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_home / ".agents" / "skills",
        project_root=project_root, provider="sai",
    )
    assert applied["ok"] is True
    assert injected == {"sess": True, "hist": True}

    # Both pre-existing, concurrently appended, AND migrated records must be valid JSON lines!
    sess_objs = [json.loads(line) for line in sess_idx.read_text(encoding="utf-8").splitlines() if line.strip()]
    hist_objs = [json.loads(line) for line in hist_idx.read_text(encoding="utf-8").splitlines() if line.strip()]
    sess_ids = {o["id"] for o in sess_objs}
    hist_ids = {o["session_id"] for o in hist_objs}
    assert {srv["server_tid"], concurrent_apply_tid, fx["t1_owner"]} <= sess_ids
    assert {srv["server_tid"], concurrent_apply_tid, fx["t1_owner"]} <= hist_ids

    # Quiescent rollback must keep the EXACT SAME INODE (never os.replace!) and preserve concurrent appends!
    sess_ino_before = sess_idx.stat().st_ino
    hist_ino_before = hist_idx.stat().st_ino
    concurrent_pre_rb_tid = _mk_uuid(651)
    with sess_idx.open("ab") as fh:
        fh.write((json.dumps({"id": concurrent_pre_rb_tid, "thread_name": "Concurrent before rollback", "updated_at": "2026-12-10T19:00:00Z"}) + "\n").encode("utf-8"))

    real_os_replace = jrnl_mod.os.replace

    def _forbid_index_replace(src: Any, dst: Any) -> None:
        if Path(dst).name in {"session_index.jsonl", "history.jsonl"}:
            raise AssertionError(f"rollback must never os.replace {dst}")
        real_os_replace(src, dst)

    monkeypatch.setattr(jrnl_mod.os, "replace", _forbid_index_replace)

    rb = cm.rollback_migration(Path(applied["backup_dir"]))
    assert rb["ok"] is True
    assert rb["complete"] is True
    assert rb["deferred_jsonl_rollbacks"] == []
    assert sess_idx.stat().st_ino == sess_ino_before
    assert hist_idx.stat().st_ino == hist_ino_before

    sess_after_rb = [json.loads(line) for line in sess_idx.read_text(encoding="utf-8").splitlines() if line.strip()]
    hist_after_rb = [json.loads(line) for line in hist_idx.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert {o["id"] for o in sess_after_rb} == {srv["server_tid"], concurrent_apply_tid, concurrent_pre_rb_tid}
    assert {o["session_id"] for o in hist_after_rb} == {srv["server_tid"], concurrent_apply_tid}


def test_update_existing_preserves_target_modified_title_and_reports_conflict(tmp_path: Path) -> None:
    """Timing 3: --update-existing fast-forward must never silently overwrite a target-renamed title."""
    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    target_codex = target_home / ".codex"
    target_agents = target_home / ".agents" / "skills"
    project_root = target_home / "research" / "projects"

    bundle_v1 = tmp_path / "v1.zip"
    cm.export_codex(output_path=bundle_v1, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])
    imp1 = cm.import_codex(
        bundle_path=bundle_v1, apply=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_agents, project_root=project_root, provider="sai",
    )
    assert imp1["ok"] is True

    # On TARGET ONLY: user renames t1_owner's title (leaving updated_at & rollout untouched!).
    t1_tid = fx["t1_owner"]
    spatial_tid = fx["proj_thread_ids"]["SpatialRNA"]
    tconn = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    tconn.execute("UPDATE threads SET title = 'Server Custom POI_ISO Title' WHERE id = ?", (t1_tid,))
    tconn.commit()
    tconn.close()

    # On SOURCE: user adds a new turn to BOTH t1_owner (keeping old title!) AND untouched SpatialRNA (with new source title)
    src_seg2 = next((fx["codex_home"] / "sessions").rglob(f"*{fx['t1_seg2']}.jsonl"))
    old_t1_sz = src_seg2.stat().st_size
    new_t1_line = (
        json.dumps(
            {
                "timestamp": "2026-12-02T09:00:00Z", "ordinal": 8, "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Source turn after target rename"}]},
            },
            separators=(",", ":"),
        ) + "\n"
    ).encode("utf-8")
    with src_seg2.open("ab") as fh:
        fh.write(new_t1_line)
    new_t1_sz = src_seg2.stat().st_size

    src_sp = next((fx["codex_home"] / "sessions").rglob(f"*{spatial_tid}.jsonl"))
    old_sp_sz = src_sp.stat().st_size
    new_sp_line = (
        json.dumps(
            {
                "timestamp": "2026-12-02T09:10:00Z", "ordinal": 2, "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "New SpatialRNA turn from laptop"}]},
            },
            separators=(",", ":"),
        ) + "\n"
    ).encode("utf-8")
    with src_sp.open("ab") as fh:
        fh.write(new_sp_line)
    new_sp_sz = src_sp.stat().st_size

    sconn = sqlite3.connect(str(fx["codex_home"] / "state_5.sqlite"))
    sconn.execute("UPDATE threads SET updated_at = 700, tokens_used = 500 WHERE id = ?", (t1_tid,))
    sconn.execute("UPDATE threads SET updated_at = 710, tokens_used = 250, title = 'Laptop Updated SpatialRNA Title' WHERE id = ?", (spatial_tid,))
    sconn.commit()
    sconn.close()

    hconn = sqlite3.connect(str(fx["codex_home"] / "thread_history_1.sqlite"))
    hconn.execute("INSERT INTO thread_turns VALUES (?, 'turn-3', 8, 'completed', ?, 8, ?)", (fx["t1_seg2"], old_t1_sz, new_t1_sz))
    hconn.execute("UPDATE thread_history_projection_state SET next_rollout_byte_offset = ?, next_rollout_ordinal = 9 WHERE thread_id = ?", (new_t1_sz, fx["t1_seg2"]))
    hconn.execute("INSERT INTO thread_turns VALUES (?, 't1', 2, 'completed', ?, 2, ?)", (spatial_tid, old_sp_sz, new_sp_sz))
    hconn.execute("UPDATE thread_history_projection_state SET next_rollout_byte_offset = ?, next_rollout_ordinal = 3 WHERE thread_id = ?", (new_sp_sz, spatial_tid))
    hconn.commit()
    hconn.close()

    bundle_v2 = tmp_path / "v2.zip"
    cm.export_codex(output_path=bundle_v2, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    # Run --update-existing: MUST report conflict on t1_owner & preserve 'Server Custom POI_ISO Title',
    # while cleanly fast-forwarding untouched SpatialRNA (including its new source title)!
    re_ff = cm.import_codex(
        bundle_path=bundle_v2, apply=True, update_existing=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_agents, project_root=project_root, provider="sai",
    )
    assert re_ff["ok"] is True
    assert re_ff["has_conflicts"] is True
    assert re_ff["threads_updated"] == [spatial_tid]
    assert len(re_ff["thread_conflicts"]) == 1
    c_t1 = re_ff["thread_conflicts"][0]
    assert c_t1["thread_id"] == t1_tid
    assert c_t1["can_fast_forward"] is False
    assert "target_title_modified" in c_t1["reasons"]
    assert "source_has_new_turns" in c_t1["reasons"]

    tconn = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    try:
        assert tconn.execute("SELECT title FROM threads WHERE id = ?", (t1_tid,)).fetchone()[0] == "Server Custom POI_ISO Title"
        assert tconn.execute("SELECT title FROM threads WHERE id = ?", (spatial_tid,)).fetchone()[0] == "Laptop Updated SpatialRNA Title"
    finally:
        tconn.close()
    assert "New SpatialRNA turn from laptop" in next((target_codex / "sessions").rglob(f"*{spatial_tid}.jsonl")).read_text(encoding="utf-8")
    assert "Source turn after target rename" not in next((target_codex / "sessions").rglob(f"*{fx['t1_seg2']}.jsonl")).read_text(encoding="utf-8")

    ver = cm.verify_codex(target_codex_home=target_codex, target_agents_skills_dir=target_agents, project_root=project_root)
    assert ver["ok"] is True, ver["issues"]

    # Even if migration-backups/ were absent (no journal baseline), --update-existing MUST STILL refuse to clobber target title!
    import shutil

    shutil.rmtree(target_codex / "migration-backups")
    re_no_base = cm.import_codex(
        bundle_path=bundle_v2, apply=True, update_existing=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_agents, project_root=project_root, provider="sai",
    )
    assert re_no_base["has_conflicts"] is True
    assert len(re_no_base["thread_conflicts"]) == 1
    assert re_no_base["thread_conflicts"][0]["thread_id"] == t1_tid
    assert re_no_base["thread_conflicts"][0]["can_fast_forward"] is False
    assert "target_title_differs" in re_no_base["thread_conflicts"][0]["reasons"]
    tconn2 = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    try:
        assert tconn2.execute("SELECT title FROM threads WHERE id = ?", (t1_tid,)).fetchone()[0] == "Server Custom POI_ISO Title"
    finally:
        tconn2.close()


# ---------------------------------------------------------------------------
# Targeted synthetic active-writer regressions for GPT v3 Round 4 findings
# ---------------------------------------------------------------------------


def test_update_existing_write_point_reverification_cancels_on_live_rollout_or_title_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Active-writer 1: rollout append or title edit AFTER fast-forward analysis must cancel fast-forward & report conflict."""
    from sai_cli.codex_migrate import importer as imp_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    target_codex = target_home / ".codex"
    target_agents = target_home / ".agents" / "skills"
    project_root = target_home / "research" / "projects"

    bundle_v1 = tmp_path / "v1.zip"
    cm.export_codex(output_path=bundle_v1, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])
    imp1 = cm.import_codex(
        bundle_path=bundle_v1, apply=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_agents, project_root=project_root, provider="sai",
    )
    assert imp1["ok"] is True

    # Source adds a clean new turn to 3 threads: t1_owner, SpatialRNA, and CryoEM_Map
    t1_tid = fx["t1_owner"]
    spatial_tid = fx["proj_thread_ids"]["SpatialRNA"]
    cryo_tid = fx["proj_thread_ids"]["CryoEM_Map"]

    def _append_src_turn(seg_id: str, owner_tid: str, turn_id: str, ordinal: int, text: str, ts_val: int) -> None:
        seg_p = next((fx["codex_home"] / "sessions").rglob(f"*{seg_id}.jsonl"))
        old_sz = seg_p.stat().st_size
        rec = (
            json.dumps(
                {
                    "timestamp": "2026-12-03T10:00:00Z", "ordinal": ordinal, "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
                },
                separators=(",", ":"),
            ) + "\n"
        ).encode("utf-8")
        with seg_p.open("ab") as fh:
            fh.write(rec)
        new_sz = seg_p.stat().st_size
        sc = sqlite3.connect(str(fx["codex_home"] / "state_5.sqlite"))
        sc.execute("UPDATE threads SET updated_at = ?, tokens_used = 600 WHERE id = ?", (ts_val, owner_tid))
        sc.commit()
        sc.close()
        hc = sqlite3.connect(str(fx["codex_home"] / "thread_history_1.sqlite"))
        hc.execute("INSERT INTO thread_turns VALUES (?, ?, ?, 'completed', ?, ?, ?)", (seg_id, turn_id, ordinal, old_sz, ordinal, new_sz))
        hc.execute("UPDATE thread_history_projection_state SET next_rollout_byte_offset = ?, next_rollout_ordinal = ? WHERE thread_id = ?", (new_sz, ordinal + 1, seg_id))
        hc.commit()
        hc.close()

    _append_src_turn(fx["t1_seg2"], t1_tid, "turn-3", 8, "Source turn for t1", 800)
    _append_src_turn(spatial_tid, spatial_tid, "t1", 2, "Source turn for SpatialRNA", 801)
    _append_src_turn(cryo_tid, cryo_tid, "t1", 2, "Source turn for CryoEM_Map", 802)

    bundle_v2 = tmp_path / "v2.zip"
    cm.export_codex(output_path=bundle_v2, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    # Hook AFTER _analyze_live_target has decided all 3 threads can fast-forward, BEFORE writes execute:
    # - Active writer appends a live message to target t1_seg2 rollout!
    # - Active writer renames SpatialRNA's title in target state_5.sqlite!
    # - CryoEM_Map stays untouched and should still cleanly fast-forward!
    real_analyze = imp_mod._analyze_live_target
    target_t1_seg2 = next((target_codex / "sessions").rglob(f"*{fx['t1_seg2']}.jsonl"))
    target_spatial_seg = next((target_codex / "sessions").rglob(f"*{spatial_tid}.jsonl"))
    target_cryo_seg = next((target_codex / "sessions").rglob(f"*{cryo_tid}.jsonl"))
    race_injected = {"done": False}

    def _analyze_then_active_writer_mutates(**kwargs: Any) -> dict[str, Any]:
        res = real_analyze(**kwargs)
        if not race_injected["done"]:
            race_injected["done"] = True
            assert {t1_tid, spatial_tid, cryo_tid} <= res["fast_forward_tids"]
            with target_t1_seg2.open("ab") as fh:
                fh.write((json.dumps({"timestamp": "2026-12-11T00:00:00Z", "ordinal": 8, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Live active writer msg on t1"}]}}) + "\n").encode("utf-8"))
            tc = sqlite3.connect(str(target_codex / "state_5.sqlite"))
            tc.execute("UPDATE threads SET title = 'Live Concurrent SpatialRNA Title' WHERE id = ?", (spatial_tid,))
            tc.commit()
            tc.close()
        return res

    monkeypatch.setattr(imp_mod, "_analyze_live_target", _analyze_then_active_writer_mutates)

    re_ff = cm.import_codex(
        bundle_path=bundle_v2, apply=True, update_existing=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_agents, project_root=project_root, provider="sai",
    )
    assert race_injected["done"] is True
    assert re_ff["ok"] is True
    assert re_ff["has_conflicts"] is True
    assert re_ff["threads_updated"] == [cryo_tid]

    conflicts_by_tid = {c["thread_id"]: c for c in re_ff["thread_conflicts"]}
    assert set(conflicts_by_tid) == {t1_tid, spatial_tid}
    assert conflicts_by_tid[t1_tid]["can_fast_forward"] is False
    assert "concurrent_target_rollout_changed" in conflicts_by_tid[t1_tid]["reasons"]
    assert conflicts_by_tid[spatial_tid]["can_fast_forward"] is False
    assert "concurrent_target_metadata_changed" in conflicts_by_tid[spatial_tid]["reasons"]
    assert "target_title_modified" in conflicts_by_tid[spatial_tid]["reasons"]

    # Verify target's live work was 100% preserved, zero clobbering, zero orphan turns in thread_history!
    assert "Live active writer msg on t1" in target_t1_seg2.read_text(encoding="utf-8")
    assert "Source turn for t1" not in target_t1_seg2.read_text(encoding="utf-8")
    assert "Source turn for SpatialRNA" not in target_spatial_seg.read_text(encoding="utf-8")
    assert "Source turn for CryoEM_Map" in target_cryo_seg.read_text(encoding="utf-8")

    tc = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    try:
        assert tc.execute("SELECT title FROM threads WHERE id = ?", (spatial_tid,)).fetchone()[0] == "Live Concurrent SpatialRNA Title"
        assert tc.execute("SELECT updated_at FROM threads WHERE id = ?", (t1_tid,)).fetchone()[0] < 800
        assert tc.execute("SELECT updated_at FROM threads WHERE id = ?", (cryo_tid,)).fetchone()[0] == 802
    finally:
        tc.close()

    hc = sqlite3.connect(str(target_codex / "thread_history_1.sqlite"))
    try:
        assert hc.execute("SELECT count(*) FROM thread_turns WHERE thread_id = ? AND turn_id = 'turn-3'", (fx["t1_seg2"],)).fetchone()[0] == 0
        assert hc.execute("SELECT count(*) FROM thread_turns WHERE thread_id = ? AND turn_id = 't1'", (spatial_tid,)).fetchone()[0] == 0
        assert hc.execute("SELECT count(*) FROM thread_turns WHERE thread_id = ? AND turn_id = 't1'", (cryo_tid,)).fetchone()[0] == 1
    finally:
        hc.close()

    # Also test microsecond O_APPEND race right BEFORE os.write inside _apply_fast_forward_rollouts_checked!
    monkeypatch.setattr(imp_mod, "_analyze_live_target", real_analyze)
    _append_src_turn(cryo_tid, cryo_tid, "t2", 3, "Source turn 2 for CryoEM_Map", 900)
    bundle_v3 = tmp_path / "v3.zip"
    cm.export_codex(output_path=bundle_v3, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    real_write_all_fd = imp_mod._write_all_fd
    micro_race = {"done": False}

    def _race_right_before_fd_write(fd: int, data: bytes) -> None:
        if not micro_race["done"] and b"Source turn 2 for CryoEM_Map" in data:
            micro_race["done"] = True
            with target_cryo_seg.open("ab") as fh:
                fh.write((json.dumps({"timestamp": "2026-12-11T01:00:00Z", "ordinal": 3, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Micro-race live CryoEM msg"}]}}) + "\n").encode("utf-8"))
        real_write_all_fd(fd, data)

    monkeypatch.setattr(imp_mod, "_write_all_fd", _race_right_before_fd_write)
    re_micro = cm.import_codex(
        bundle_path=bundle_v3, apply=True, update_existing=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_agents, project_root=project_root, provider="sai",
    )
    assert micro_race["done"] is True
    assert cryo_tid not in re_micro["threads_updated"]
    assert any(c["thread_id"] == cryo_tid and "concurrent_target_rollout_changed" in c["reasons"] for c in re_micro["thread_conflicts"])
    cryo_text = target_cryo_seg.read_text(encoding="utf-8")
    assert "Micro-race live CryoEM msg" in cryo_text
    assert "Source turn 2 for CryoEM_Map" not in cryo_text


def test_rollback_with_surviving_open_index_writer_preserves_inode_and_visibility(tmp_path: Path) -> None:
    """Active-writer 2: rollback must never replace session_index/history inode while a surviving writer holds an open FD."""
    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    srv = _seed_existing_target_server(target_home)
    target_codex = srv["target_codex"]
    project_root = target_home / "research" / "projects"

    sess_idx = target_codex / "session_index.jsonl"
    sess_idx.write_text(
        json.dumps({"id": srv["server_tid"], "thread_name": "Initial server chat", "updated_at": "2026-12-01T00:00:01Z"}) + "\n",
        encoding="utf-8",
    )

    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])
    applied = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_home / ".agents" / "skills",
        project_root=project_root, provider="sai",
    )
    assert applied["ok"] is True

    orig_inode = sess_idx.stat().st_ino
    surviving_tid_after_rb = _mk_uuid(660)

    # Launch a real separate writer process holding session_index.jsonl open in 'ab' mode across rollback!
    writer_script = (
        "import json, sys\n"
        "p, tid = sys.argv[1], sys.argv[2]\n"
        "fh = open(p, 'ab')\n"
        "sys.stdout.write('READY\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "fh.write((json.dumps({'id': tid, 'thread_name': 'Appended after rollback via surviving FD', 'updated_at': '2026-12-11T02:00:00Z'}) + '\\n').encode('utf-8'))\n"
        "fh.flush()\n"
        "fh.close()\n"
        "sys.stdout.write('DONE\\n')\n"
        "sys.stdout.flush()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", writer_script, str(sess_idx), surviving_tid_after_rb],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().strip() == "READY"

        # Execute rollback while the separate process holds an open 'ab' FD on session_index.jsonl!
        rb1 = cm.rollback_migration(Path(applied["backup_dir"]))
        assert rb1["ok"] is False
        assert rb1["complete"] is False
        assert rb1["status"] == "deferred_target_active"
        assert rb1["deferred_reason"] == "active_writer_open"
        assert rb1["rolled_back_threads"] == 0
        assert rb1["removed_files"] == 0
        assert len(rb1["deferred_jsonl_rollbacks"]) == 1
        defer = rb1["deferred_jsonl_rollbacks"][0]
        assert Path(defer["path"]).resolve() == sess_idx.resolve()
        assert defer["reason"] == "active_writer_open"
        assert proc.pid in defer["writer_pids"]
        assert any(Path(w["path"]).resolve() == sess_idx.resolve() and w["pid"] == proc.pid for w in rb1["active_writers"])
        assert sess_idx.stat().st_ino == orig_inode  # inode NEVER replaced!

        # Tell surviving writer to append AFTER rollback returned and then exit!
        proc.stdin.write("WRITE\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "DONE"
        proc.wait(timeout=10)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # Surviving writer's post-rollback append MUST be 100% visible when reading session_index.jsonl by path!
    lines_after_write = [json.loads(ln) for ln in sess_idx.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert surviving_tid_after_rb in {o["id"] for o in lines_after_write}

    # Now that the writer closed, re-running rollback completes cleanly on the SAME INODE while keeping surviving_tid_after_rb!
    rb2 = cm.rollback_migration(Path(applied["backup_dir"]))
    assert rb2["ok"] is True
    assert rb2["complete"] is True
    assert rb2["status"] == "rolled_back"
    assert rb2["active_writers"] == []
    assert rb2["deferred_jsonl_rollbacks"] == []
    assert rb2["rolled_back_threads"] == 12
    assert sess_idx.stat().st_ino == orig_inode

    final_lines = [json.loads(ln) for ln in sess_idx.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert {o["id"] for o in final_lines} == {srv["server_tid"], surviving_tid_after_rb}


def test_rollback_defers_when_rollout_writer_active_then_preserves_continued_session_once_quiescent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unified quiescence boundary: active rollout writer defers whole rollback without splitting session; retry preserves continued chat."""
    from sai_cli.codex_migrate import journal as jrnl_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    target_home = tmp_path / "server_home"
    srv = _seed_existing_target_server(target_home)
    target_codex = srv["target_codex"]
    project_root = target_home / "research" / "projects"

    sess_idx = target_codex / "session_index.jsonl"
    sess_idx.write_text(
        json.dumps({"id": srv["server_tid"], "thread_name": "Initial server chat", "updated_at": "2026-12-01T00:00:01Z"}) + "\n",
        encoding="utf-8",
    )

    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])
    applied = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=target_codex,
        target_agents_skills_dir=target_home / ".agents" / "skills",
        project_root=project_root, provider="sai",
    )
    assert applied["ok"] is True

    spatial_tid = fx["proj_thread_ids"]["SpatialRNA"]
    spatial_rollout = next((target_codex / "sessions").rglob(f"*{spatial_tid}.jsonl"))
    sess_ino_orig = sess_idx.stat().st_ino

    # 1. Separate writer process holds an open writable handle on SpatialRNA's rollout file across rollback!
    writer_script = (
        "import json, sys\n"
        "p = sys.argv[1]\n"
        "fh = open(p, 'ab')\n"
        "sys.stdout.write('READY\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "rec = {'timestamp': '2026-12-11T03:00:00Z', 'ordinal': 2, 'type': 'response_item', "
        "'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Continued live while rollback deferred'}]}}\n"
        "fh.write((json.dumps(rec, separators=(',', ':')) + '\\n').encode('utf-8'))\n"
        "fh.flush()\n"
        "fh.close()\n"
        "sys.stdout.write('DONE\\n')\n"
        "sys.stdout.flush()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", writer_script, str(spatial_rollout)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().strip() == "READY"

        # Rollback MUST defer cleanly without deleting rollout, touching index, or deleting DB rows!
        rb1 = cm.rollback_migration(Path(applied["backup_dir"]))
        assert rb1["ok"] is False
        assert rb1["complete"] is False
        assert rb1["status"] == "deferred_target_active"
        assert rb1["deferred_reason"] == "active_writer_open"
        assert rb1["rolled_back_threads"] == 0
        assert rb1["removed_files"] == 0
        assert rb1["restored_files"] == 0
        assert any(
            Path(w["path"]).resolve() == spatial_rollout.resolve() and w["pid"] == proc.pid
            for w in rb1["active_writers"]
        )

        # Verify ZERO partial mutations (entire session rollout + DB + turns + index intact!)
        assert spatial_rollout.is_file()
        sconn_mid = sqlite3.connect(str(target_codex / "state_5.sqlite"))
        try:
            assert sconn_mid.execute("SELECT count(*) FROM threads").fetchone()[0] == 13
            assert sconn_mid.execute("SELECT count(*) FROM projects").fetchone()[0] == 10
        finally:
            sconn_mid.close()
        hconn_mid = sqlite3.connect(str(target_codex / "thread_history_1.sqlite"))
        try:
            assert hconn_mid.execute("SELECT count(*) FROM thread_turns").fetchone()[0] == 14
        finally:
            hconn_mid.close()
        assert spatial_tid in sess_idx.read_text(encoding="utf-8")
        assert json.loads((Path(applied["backup_dir"]) / "journal.json").read_text(encoding="utf-8"))["status"] == "deferred_target_active"

        # Active writer appends new message to its open rollout FD and closes (target becomes quiescent)
        proc.stdin.write("WRITE\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "DONE"
        proc.wait(timeout=10)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # 2. If quiescence cannot be verified, rollback MUST ALSO defer with zero mutations!
    real_quiescence = jrnl_mod._check_target_quiescence
    monkeypatch.setattr(jrnl_mod, "_check_target_quiescence", lambda *a, **kw: ([], False))
    rb_unver = cm.rollback_migration(Path(applied["backup_dir"]))
    assert rb_unver["ok"] is False
    assert rb_unver["status"] == "deferred_target_active"
    assert rb_unver["deferred_reason"] == "quiescence_unverifiable"
    assert rb_unver["rolled_back_threads"] == 0
    monkeypatch.setattr(jrnl_mod, "_check_target_quiescence", real_quiescence)

    # 3. Target is now quiescent: retry rollback on the SAME journal!
    # Continued SpatialRNA session MUST stay 100% preserved & readable; all 11 untouched migrated sessions roll back!
    rb2 = cm.rollback_migration(Path(applied["backup_dir"]))
    assert rb2["ok"] is True
    assert rb2["complete"] is True
    assert rb2["status"] == "rolled_back"
    assert rb2["active_writers"] == []
    assert rb2["rolled_back_threads"] == 11
    assert rb2["preserved_modified_threads"] == [spatial_tid]
    assert fx["project_ids"]["SpatialRNA"] in rb2["preserved_projects"]
    assert sess_idx.stat().st_ino == sess_ino_orig

    assert spatial_rollout.is_file()
    assert "Continued live while rollback deferred" in spatial_rollout.read_text(encoding="utf-8")

    sconn_end = sqlite3.connect(str(target_codex / "state_5.sqlite"))
    try:
        assert sconn_end.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert sconn_end.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {r[0] for r in sconn_end.execute("SELECT id FROM threads")} == {srv["server_tid"], spatial_tid}
        assert {r[0] for r in sconn_end.execute("SELECT id FROM projects")} == {fx["project_ids"]["SpatialRNA"]}
    finally:
        sconn_end.close()

    hconn_end = sqlite3.connect(str(target_codex / "thread_history_1.sqlite"))
    try:
        assert {r[0] for r in hconn_end.execute("SELECT thread_id FROM thread_turns")} == {spatial_tid}
    finally:
        hconn_end.close()

    idx_ids = {json.loads(ln)["id"] for ln in sess_idx.read_text(encoding="utf-8").splitlines() if ln.strip()}
    assert idx_ids == {srv["server_tid"], spatial_tid}


def test_late_post_scan_rollout_writer_never_unlinks_rollout_and_isolated_restore_to_never_mutates_live_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline boundary + isolated-copy recovery:
    1) Late writer opening rollout AFTER pre-commit scan halts Step 9 so rollout is NEVER unlinked and new msg survives.
    2) --restore-to builds a verified rolled-back copy inside an isolated dir with strictly ZERO mutations to live CODEX_HOME,
       even while live writers hold DB/rollout/index open and keep appending; after writer exits, same journal still rolls back cleanly.
    """
    from sai_cli.codex_migrate import journal as jrnl_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    # ---- Part A: Late writer opens rollout AFTER Step 6 scan (GPT v3 exact 2152b2c0 repro!) ----
    home_a = tmp_path / "srv_late"
    srv_a = _seed_existing_target_server(home_a)
    codex_a = srv_a["target_codex"]
    sess_idx_a = codex_a / "session_index.jsonl"
    sess_idx_a.write_text(
        json.dumps({"id": srv_a["server_tid"], "thread_name": "Initial", "updated_at": "2026-12-01T00:00:01Z"}) + "\n",
        encoding="utf-8",
    )
    app_a = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=codex_a,
        target_agents_skills_dir=home_a / ".agents" / "skills",
        project_root=home_a / "research" / "projects", provider="sai",
    )
    spatial_tid = fx["proj_thread_ids"]["SpatialRNA"]
    rollout_a = next((codex_a / "sessions").rglob(f"*{spatial_tid}.jsonl"))

    late_writer_script = (
        "import json, sys\n"
        "p = sys.argv[1]\n"
        "fh = open(p, 'ab')\n"
        "sys.stdout.write('READY\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "rec = {'timestamp': '2026-12-11T04:00:00Z', 'ordinal': 2, 'type': 'response_item', "
        "'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Late post-scan rollout msg MUST survive'}]}}\n"
        "fh.write((json.dumps(rec, separators=(',', ':')) + '\\n').encode('utf-8'))\n"
        "fh.flush()\n"
        "fh.close()\n"
        "sys.stdout.write('DONE\\n')\n"
        "sys.stdout.flush()\n"
    )
    late_proc_holder: list[subprocess.Popen[str]] = []
    real_rb_jsonl = jrnl_mod._rollback_jsonl_file_same_inode

    def _spawn_late_rollout_writer_before_jsonl(*args: Any, **kwargs: Any):
        if not late_proc_holder:
            p = subprocess.Popen(
                [sys.executable, "-c", late_writer_script, str(rollout_a)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            assert p.stdout is not None and p.stdout.readline().strip() == "READY"
            late_proc_holder.append(p)
        return real_rb_jsonl(*args, **kwargs)

    monkeypatch.setattr(jrnl_mod, "_rollback_jsonl_file_same_inode", _spawn_late_rollout_writer_before_jsonl)
    try:
        rb_late = cm.rollback_migration(Path(app_a["backup_dir"]))
        assert len(late_proc_holder) == 1
        assert rb_late["ok"] is False
        assert rb_late["complete"] is False
        assert rb_late["status"] == "deferred_target_active"
        assert rb_late["recovery_mode"] == "offline_in_place"
        assert rb_late["partial_db_rollback_committed"] is True
        assert "offline" in rb_late["offline_boundary"].lower()
        assert "--restore-to" in rb_late["recommended_safe_alternative"]
        # CRITICAL: rollout file MUST NOT have been unlinked when JSONL step deferred!
        assert rollout_a.is_file()

        lp = late_proc_holder[0]
        assert lp.stdin is not None and lp.stdout is not None
        lp.stdin.write("WRITE\n")
        lp.stdin.flush()
        assert lp.stdout.readline().strip() == "DONE"
        lp.wait(timeout=10)
        assert lp.returncode == 0
    finally:
        monkeypatch.setattr(jrnl_mod, "_rollback_jsonl_file_same_inode", real_rb_jsonl)
        for lp in late_proc_holder:
            if lp.poll() is None:
                lp.kill()
                lp.wait(timeout=5)

    # New message written via the surviving handle AFTER scan MUST survive on disk!
    assert rollout_a.is_file()
    assert "Late post-scan rollout msg MUST survive" in rollout_a.read_text(encoding="utf-8")

    # ---- Part B: --restore-to isolated-copy recovery (strictly ZERO mutations to live CODEX_HOME!) ----
    home_b = tmp_path / "srv_iso"
    srv_b = _seed_existing_target_server(home_b)
    codex_b = srv_b["target_codex"]
    agents_b = home_b / ".agents" / "skills"
    proj_b = home_b / "research" / "projects"
    sess_idx_b = codex_b / "session_index.jsonl"
    sess_idx_b.write_text(
        json.dumps({"id": srv_b["server_tid"], "thread_name": "Initial", "updated_at": "2026-12-01T00:00:01Z"}) + "\n",
        encoding="utf-8",
    )
    app_b = cm.import_codex(
        bundle_path=bundle, apply=True, target_codex_home=codex_b,
        target_agents_skills_dir=agents_b, project_root=proj_b, provider="sai",
    )
    rollout_b = next((codex_b / "sessions").rglob(f"*{spatial_tid}.jsonl"))
    # Rename PEmeta on live target so isolated-copy recovery must preserve that modified thread too!
    pemeta_tid = fx["proj_thread_ids"]["PEmeta"]
    tc_b = sqlite3.connect(str(codex_b / "state_5.sqlite"))
    tc_b.execute("UPDATE threads SET title = 'Renamed PEmeta on live target' WHERE id = ?", (pemeta_tid,))
    tc_b.commit()
    tc_b.close()

    # Start a live writer holding SpatialRNA rollout + session_index.jsonl open across --restore-to!
    iso_writer_script = (
        "import json, sys\n"
        "rp, sp = sys.argv[1], sys.argv[2]\n"
        "rfh = open(rp, 'ab')\n"
        "sfh = open(sp, 'ab')\n"
        "sys.stdout.write('READY\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "rec = {'timestamp': '2026-12-11T05:00:00Z', 'ordinal': 2, 'type': 'response_item', "
        "'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Live msg during isolated restore'}]}}\n"
        "rfh.write((json.dumps(rec, separators=(',', ':')) + '\\n').encode('utf-8'))\n"
        "rfh.flush()\n"
        "rfh.close()\n"
        "sfh.close()\n"
        "sys.stdout.write('DONE\\n')\n"
        "sys.stdout.flush()\n"
    )
    iso_proc = subprocess.Popen(
        [sys.executable, "-c", iso_writer_script, str(rollout_b), str(sess_idx_b)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert iso_proc.stdout is not None and iso_proc.stdin is not None
        assert iso_proc.stdout.readline().strip() == "READY"

        live_meta_before = _snapshot_tree_meta(codex_b)

        # Reject overlapping or non-empty --restore-to paths cleanly
        with pytest.raises(cm.MigrationError) as exc_overlap:
            cm.rollback_migration(Path(app_b["backup_dir"]), restore_to=codex_b / "inside_live")
        assert exc_overlap.value.code == "unsafe_restore_target"

        non_empty_iso = tmp_path / "non_empty_iso"
        non_empty_iso.mkdir()
        (non_empty_iso / "keep.txt").write_text("existing\n", encoding="utf-8")
        with pytest.raises(cm.MigrationError) as exc_nonempty:
            cm.rollback_migration(Path(app_b["backup_dir"]), restore_to=non_empty_iso)
        assert exc_nonempty.value.code == "restore_target_not_empty"

        # Execute --restore-to via CLI (`sai migrate codex rollback ... --restore-to ...`) while live writers are open!
        iso_dir = tmp_path / "isolated_recovery"
        out_cli, err_cli = StringIO(), StringIO()
        rc_cli = sai_main(
            ["migrate", "codex", "rollback", str(app_b["backup_dir"]), "--restore-to", str(iso_dir)],
            environ={"PATH": os.environ.get("PATH", "")},
            stdout=out_cli,
            stderr=err_cli,
        )
        assert rc_cli == 0, err_cli.getvalue()
        iso_res = json.loads(out_cli.getvalue())
        assert iso_res["ok"] is True
        assert iso_res["complete"] is True
        assert iso_res["status"] == "restored_to_isolated_copy"
        assert iso_res["recovery_mode"] == "isolated_copy"
        assert iso_res["live_target_modified"] is False
        assert iso_res["isolated_copy_cost"]["cutover_required"] is True
        assert iso_res["isolated_copy_cost"]["copied_bytes"] > 0
        assert iso_res["rolled_back_threads"] == 11  # 12 migrated - 1 renamed PEmeta preserved!
        assert iso_res["preserved_modified_threads"] == [pemeta_tid]
        assert (iso_dir / "restore-report.json").is_file()

        # Live target CODEX_HOME (including journal.json!) MUST be 100% byte-for-byte & inode-for-inode UNCHANGED!
        live_meta_after = _snapshot_tree_meta(codex_b)
        assert live_meta_after == live_meta_before

        # Isolated copy MUST be valid, readable, and rolled back cleanly!
        iso_codex = Path(iso_res["restored_codex_home"])
        ic = sqlite3.connect(str(iso_codex / "state_5.sqlite"))
        try:
            assert ic.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert ic.execute("PRAGMA foreign_key_check").fetchall() == []
            assert {r[0] for r in ic.execute("SELECT id FROM threads")} == {srv_b["server_tid"], pemeta_tid}
            assert ic.execute("SELECT title FROM threads WHERE id = ?", (pemeta_tid,)).fetchone()[0] == "Renamed PEmeta on live target"
            assert {r[0] for r in ic.execute("SELECT id FROM projects")} == {fx["project_ids"]["PEmeta"]}
        finally:
            ic.close()
        iso_idx_ids = {json.loads(ln)["id"] for ln in (iso_codex / "session_index.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()}
        assert iso_idx_ids == {srv_b["server_tid"], pemeta_tid}

        # Live writer appends a new message to live rollout and closes -> target becomes offline/quiescent
        iso_proc.stdin.write("WRITE\n")
        iso_proc.stdin.flush()
        assert iso_proc.stdout.readline().strip() == "DONE"
        iso_proc.wait(timeout=10)
        assert iso_proc.returncode == 0
    finally:
        if iso_proc.poll() is None:
            iso_proc.kill()
            iso_proc.wait(timeout=5)

    assert "Live msg during isolated restore" in rollout_b.read_text(encoding="utf-8")

    # ---- Part C: Now that live writer exited, offline in-place rollback on the SAME untouched journal completes cleanly! ----
    rb_final = cm.rollback_migration(Path(app_b["backup_dir"]))
    assert rb_final["ok"] is True
    assert rb_final["complete"] is True
    assert rb_final["status"] == "rolled_back"
    assert rb_final["recovery_mode"] == "offline_in_place"
    assert set(rb_final["preserved_modified_threads"]) == {spatial_tid, pemeta_tid}
    assert rb_final["rolled_back_threads"] == 10
    assert "Live msg during isolated restore" in rollout_b.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="POSIX umask/mode and WAL sidecar permissions test")
def test_isolated_restore_to_wal_zero_source_write_umask0002_permissions_and_detached_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GPT v3 --restore-to closure under umask 0002:
    1) Cleanly closed WAL source dir (and active WAL source dir with WAL-only committed rows):
       pure OS read-only copy creates ZERO -wal/-shm in source; source file list/bytes/modes/mtimes stay 100% unchanged;
       active WAL committed rows are fully recovered and checkpointed inside isolated copy.
    2) Under umask 0002, restore root + all subdirs are 0700; 0600 private note -> 0600, 0700 skill script -> 0700,
       DBs/indexes/catalog/restore-report -> 0600 (zero group/other bits anywhere).
    3) Public CLI `verify --codex-home <iso>/codex` maps managed CODEX_HOME rollout/attachment paths strictly inside
       <iso>/codex (never falling back to original dir), passes 100% after deleting original tree, and preserves real
       external project ownership verbatim.
    4) Continuously changing source defers cleanly as deferred_source_changed (live_target_modified=False, zero partial copy).
    """
    from sai_cli.codex_migrate import journal as jrnl_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    imported_script = Path("lab-pipeline/check.sh")
    (fx["agents_skills"] / imported_script).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])

    def _snapshot_dir_strict(root: Path) -> dict[str, tuple[int, int, int, int, str]]:
        snap: dict[str, tuple[int, int, int, int, str]] = {}
        for p in sorted(root.rglob("*")):
            if p.is_file() and not p.is_symlink():
                st = p.stat()
                snap[str(p.relative_to(root))] = (
                    st.st_ino,
                    st.st_size,
                    stat.S_IMODE(st.st_mode),
                    st.st_mtime_ns,
                    cm.sha256_file(p),
                )
        return snap

    def _assert_all_private_no_sidecars(root: Path) -> None:
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        for p in sorted(root.rglob("*")):
            assert not p.name.endswith(("-wal", "-shm", "-journal")), f"Unexpected SQLite sidecar in isolated copy: {p}"
            assert ".staging-snapshot" not in p.parts, f"Leftover staging dir in isolated copy: {p}"
            mode = stat.S_IMODE(p.stat().st_mode)
            assert (mode & 0o077) == 0, f"Group/other bits leaked ({oct(mode)}) on {p}"
            if p.is_dir():
                assert mode == 0o700, f"Directory not 0700 ({oct(mode)}): {p}"

    old_umask = os.umask(0o002)
    try:
        # ---- Part 1: Cleanly closed WAL source + umask 0002 private perms + detached CLI verify ----
        home_clean = tmp_path / "srv_clean_wal"
        srv_clean = _seed_existing_target_server(home_clean)
        codex_clean = srv_clean["target_codex"]
        agents_clean = home_clean / ".agents" / "skills"
        proj_clean = home_clean / "research" / "projects"

        # Real external project directories outside home_clean
        ext_pre_proj_dir = tmp_path / "external_pre_existing_project"
        ext_pre_proj_dir.mkdir(parents=True)
        ext_pemeta_dir = tmp_path / "external_mapped_pemeta"
        ext_pemeta_dir.mkdir(parents=True)

        # Seed a native pre-existing external project + managed attachment + 0600 note + 0700 skill scripts
        att_file = codex_clean / "attachments" / "keep-note.txt"
        att_file.parent.mkdir(parents=True, exist_ok=True)
        att_file.write_text("managed attachment payload\n", encoding="utf-8")
        os.chmod(att_file, 0o600)

        priv_note = codex_clean / "memories" / "private_notes.md"
        priv_note.parent.mkdir(parents=True, exist_ok=True)
        priv_note.write_text("top-secret lab note\n", encoding="utf-8")
        os.chmod(priv_note, 0o600)

        skill_sh = codex_clean / "skills" / "local_exec" / "run.sh"
        skill_sh.parent.mkdir(parents=True, exist_ok=True)
        skill_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        os.chmod(skill_sh, 0o700)

        agents_sh = agents_clean / "local_agent_exec" / "check.sh"
        agents_sh.parent.mkdir(parents=True, exist_ok=True)
        agents_sh.write_text("#!/bin/sh\necho agent-ok\n", encoding="utf-8")
        os.chmod(agents_sh, 0o700)

        sconn = sqlite3.connect(str(codex_clean / "state_5.sqlite"))
        try:
            sconn.execute("CREATE TABLE IF NOT EXISTS thread_attachments (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, payload TEXT NOT NULL)")
            sconn.execute(
                "INSERT INTO projects (id, name, position, created_at_ms, updated_at_ms) VALUES ('proj-pre-ext', 'PreExistingExt', 0, 100, 100)"
            )
            sconn.execute(
                "INSERT INTO project_roots (project_id, position, path) VALUES ('proj-pre-ext', 0, ?)",
                (str(ext_pre_proj_dir),),
            )
            sconn.execute(
                "UPDATE threads SET cwd = ?, project_id = 'proj-pre-ext' WHERE id = ?",
                (str(ext_pre_proj_dir), srv_clean["server_tid"]),
            )
            sconn.execute(
                "INSERT INTO thread_attachments (id, thread_id, payload) VALUES ('att-1', ?, ?)",
                (srv_clean["server_tid"], json.dumps({"path": str(att_file)})),
            )
            sconn.commit()
        finally:
            sconn.close()

        app_clean = cm.import_codex(
            bundle_path=bundle,
            apply=True,
            target_codex_home=codex_clean,
            target_agents_skills_dir=agents_clean,
            project_root=proj_clean,
            map_specs=[rf"D:\OneDrive\PE.Meta-analysis={ext_pemeta_dir}"],
            provider="sai",
        )
        assert app_clean["ok"] is True
        # Keep this imported executable across rollback through a subsequent user edit.
        (agents_clean / imported_script).write_text("#!/bin/sh\necho updated\n", encoding="utf-8")
        (agents_clean / imported_script).chmod(0o700)

        # Modify PEmeta (external mapped) and SpatialRNA (under proj_clean), then cleanly close DBs in WAL mode
        pemeta_tid = fx["proj_thread_ids"]["PEmeta"]
        spatial_tid = fx["proj_thread_ids"]["SpatialRNA"]
        for db_name in ("state_5.sqlite", "thread_history_1.sqlite"):
            c = sqlite3.connect(str(codex_clean / db_name))
            try:
                assert c.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
                if db_name == "state_5.sqlite":
                    c.execute("UPDATE threads SET title = 'Kept PEmeta Ext' WHERE id = ?", (pemeta_tid,))
                    c.execute("UPDATE threads SET title = 'Kept SpatialRNA Managed' WHERE id = ?", (spatial_tid,))
                c.commit()
            finally:
                c.close()

        # Verify source DBs are cleanly closed WAL mode (header bytes 18-19 == 0x02, 0x02) with ZERO -wal/-shm sidecars!
        for db_name in ("state_5.sqlite", "thread_history_1.sqlite"):
            hdr = (codex_clean / db_name).read_bytes()[:20]
            assert hdr[18:20] == b"\x02\x02"
            assert not (codex_clean / f"{db_name}-wal").exists()
            assert not (codex_clean / f"{db_name}-shm").exists()

        clean_src_before = _snapshot_dir_strict(codex_clean)

        # Pre-create empty restore_to dir under umask 0002 (starts as 0775) to prove it is hardened to 0700!
        iso_clean = tmp_path / "iso_clean_wal"
        iso_clean.mkdir()
        assert (stat.S_IMODE(iso_clean.stat().st_mode) & 0o077) != 0

        out_rb, err_rb = StringIO(), StringIO()
        rc_rb = sai_main(
            ["migrate", "codex", "rollback", str(app_clean["backup_dir"]), "--restore-to", str(iso_clean)],
            environ={"PATH": os.environ.get("PATH", "")},
            stdout=out_rb,
            stderr=err_rb,
        )
        assert rc_rb == 0, err_rb.getvalue()
        rb_clean = json.loads(out_rb.getvalue())
        assert rb_clean["ok"] is True
        assert rb_clean["complete"] is True
        assert rb_clean["status"] == "restored_to_isolated_copy"
        assert rb_clean["live_target_modified"] is False
        assert rb_clean["isolated_verification"]["ok"] is True
        assert rb_clean["rolled_back_threads"] == 10  # 12 migrated - 2 renamed (PEmeta + SpatialRNA)
        assert set(rb_clean["preserved_modified_threads"]) == {pemeta_tid, spatial_tid}
        assert "point-in-time" in rb_clean["snapshot_consistency_boundary"].lower()

        # 1a. Cleanly closed WAL source dir MUST have ZERO mutations and ZERO newly created -wal/-shm files!
        assert not (codex_clean / "state_5.sqlite-wal").exists()
        assert not (codex_clean / "state_5.sqlite-shm").exists()
        assert not (codex_clean / "thread_history_1.sqlite-wal").exists()
        assert not (codex_clean / "thread_history_1.sqlite-shm").exists()
        assert _snapshot_dir_strict(codex_clean) == clean_src_before

        # 1b. Strict private permissions under umask 0002!
        _assert_all_private_no_sidecars(iso_clean)
        iso_codex_clean = Path(rb_clean["restored_codex_home"])
        assert stat.S_IMODE((iso_codex_clean / "memories" / "private_notes.md").stat().st_mode) == 0o600
        assert stat.S_IMODE((iso_codex_clean / "attachments" / "keep-note.txt").stat().st_mode) == 0o600
        assert stat.S_IMODE((iso_codex_clean / "skills" / "local_exec" / "run.sh").stat().st_mode) == 0o700
        assert not (iso_clean / "agents_skills/local_agent_exec/check.sh").exists()
        restored_script = iso_clean / "agents_skills" / imported_script
        assert restored_script.read_bytes() == (agents_clean / imported_script).read_bytes()
        assert stat.S_IMODE(restored_script.stat().st_mode) == 0o700
        assert stat.S_IMODE((iso_codex_clean / "state_5.sqlite").stat().st_mode) == 0o600
        assert stat.S_IMODE((iso_clean / "restore-report.json").stat().st_mode) == 0o600
        assert stat.S_IMODE((iso_clean / "projects" / "catalog.json").stat().st_mode) == 0o600

        # 1c. Prove public CLI verify NEVER falls back to original dir when a rollout or attachment is missing inside iso!
        iso_spatial_rollout = next((iso_codex_clean / "sessions").rglob(f"*{spatial_tid}.jsonl"))
        hidden_rollout = tmp_path / "hidden_rollout.jsonl"
        iso_spatial_rollout.rename(hidden_rollout)
        try:
            out_vm, err_vm = StringIO(), StringIO()
            rc_vm = sai_main(
                ["migrate", "codex", "verify", "--codex-home", str(iso_codex_clean)],
                environ={"PATH": os.environ.get("PATH", "")},
                stdout=out_vm,
                stderr=err_vm,
            )
            assert rc_vm != 0
            ver_miss = json.loads(out_vm.getvalue())
            assert ver_miss["ok"] is False
            assert ver_miss["counts"]["missing_rollouts"] >= 1
        finally:
            hidden_rollout.rename(iso_spatial_rollout)

        iso_att = iso_codex_clean / "attachments" / "keep-note.txt"
        hidden_att = tmp_path / "hidden_att.txt"
        iso_att.rename(hidden_att)
        try:
            out_va, err_va = StringIO(), StringIO()
            rc_va = sai_main(
                ["migrate", "codex", "verify", "--codex-home", str(iso_codex_clean)],
                environ={"PATH": os.environ.get("PATH", "")},
                stdout=out_va,
                stderr=err_va,
            )
            assert rc_va != 0
            ver_miss_att = json.loads(out_va.getvalue())
            assert ver_miss_att["ok"] is False
            assert ver_miss_att["counts"]["missing_attachments"] == 1
        finally:
            hidden_att.rename(iso_att)

        # 1d. Completely delete original synthetic tree -> public CLI verify on isolated copy MUST pass 100%!
        shutil.rmtree(home_clean)
        assert not home_clean.exists()

        out_v, err_v = StringIO(), StringIO()
        rc_v = sai_main(
            ["migrate", "codex", "verify", "--codex-home", str(iso_codex_clean)],
            environ={"PATH": os.environ.get("PATH", "")},
            stdout=out_v,
            stderr=err_v,
        )
        assert rc_v == 0, out_v.getvalue() + err_v.getvalue()
        ver_detached = json.loads(out_v.getvalue())
        assert ver_detached["ok"] is True
        assert ver_detached["cold_cutover_copy"] is True
        assert ver_detached["counts"]["total_threads"] == 3  # server_tid + PEmeta + SpatialRNA
        assert ver_detached["counts"]["missing_rollouts"] == 0
        assert ver_detached["counts"]["missing_attachments"] == 0
        assert ver_detached["counts"]["missing_cwd_dirs"] == 0
        assert ver_detached["counts"]["missing_project_root_dirs"] == 0
        assert ver_detached["catalog"]["ok"] is True

        # Real external project paths MUST be preserved verbatim in isolated state_5.sqlite!
        ic_clean = sqlite3.connect(str(iso_codex_clean / "state_5.sqlite"))
        try:
            assert ic_clean.execute("SELECT cwd FROM threads WHERE id = ?", (srv_clean["server_tid"],)).fetchone()[0] == str(ext_pre_proj_dir)
            assert ic_clean.execute("SELECT cwd FROM threads WHERE id = ?", (pemeta_tid,)).fetchone()[0] == str(ext_pemeta_dir)
            roots_map = {r[0]: r[1] for r in ic_clean.execute("SELECT project_id, path FROM project_roots")}
            assert roots_map["proj-pre-ext"] == str(ext_pre_proj_dir)
            assert roots_map[fx["project_ids"]["PEmeta"]] == str(ext_pemeta_dir)
        finally:
            ic_clean.close()

        # ---- Part 2: Active WAL source DB with committed data ONLY in -wal ----
        home_wal = tmp_path / "srv_active_wal"
        srv_wal = _seed_existing_target_server(home_wal)
        codex_wal = srv_wal["target_codex"]
        app_wal = cm.import_codex(
            bundle_path=bundle,
            apply=True,
            target_codex_home=codex_wal,
            target_agents_skills_dir=home_wal / ".agents" / "skills",
            project_root=home_wal / "research" / "projects",
            provider="sai",
        )
        assert app_wal["ok"] is True

        wal_post_tid = _mk_uuid(777)
        wal_post_rollout = codex_wal / "sessions" / "2026" / "12" / "11" / f"rollout-2026-12-11T08-00-00-{wal_post_tid}.jsonl"
        _write_jsonl_records(
            wal_post_rollout,
            [
                {"timestamp": "2026-12-11T08:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": wal_post_tid, "session_id": wal_post_tid, "cwd": str(home_wal), "model_provider": "sai"}},
                {"timestamp": "2026-12-11T08:00:01Z", "ordinal": 1, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Committed in active WAL only"}]}},
            ],
        )

        # Keep an active WAL writer open with wal_autocheckpoint=0 so committed rows live ONLY in state_5.sqlite-wal!
        wal_conn = sqlite3.connect(str(codex_wal / "state_5.sqlite"))
        try:
            assert wal_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            wal_conn.execute("PRAGMA wal_autocheckpoint=0")
            wal_conn.execute("UPDATE threads SET title = 'WAL-only Renamed PEmeta' WHERE id = ?", (pemeta_tid,))
            wal_conn.execute(
                "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, archived, project_id) "
                "VALUES (?, ?, 1200, 1201, 'cli', 'sai', ?, 'WAL-only Post Thread', '{}', 'on-request', 0, NULL)",
                (wal_post_tid, str(wal_post_rollout), str(home_wal)),
            )
            wal_conn.commit()
            assert (codex_wal / "state_5.sqlite-wal").is_file()
            assert (codex_wal / "state_5.sqlite-wal").stat().st_size > 0

            # Confirm main DB alone (if WAL were ignored) does NOT yet contain the WAL-only rows!
            imm_conn = sqlite3.connect((codex_wal / "state_5.sqlite").resolve().as_uri() + "?immutable=1", uri=True)
            try:
                assert imm_conn.execute("SELECT count(*) FROM threads WHERE id = ?", (wal_post_tid,)).fetchone()[0] == 0
            finally:
                imm_conn.close()

            wal_src_before = _snapshot_dir_strict(codex_wal)
            iso_wal = tmp_path / "iso_active_wal"
            out_w, err_w = StringIO(), StringIO()
            rc_w = sai_main(
                ["migrate", "codex", "rollback", str(app_wal["backup_dir"]), "--restore-to", str(iso_wal)],
                environ={"PATH": os.environ.get("PATH", "")},
                stdout=out_w,
                stderr=err_w,
            )
            assert rc_w == 0, err_w.getvalue()
            rb_wal = json.loads(out_w.getvalue())
            assert rb_wal["ok"] is True
            assert rb_wal["live_target_modified"] is False
            assert rb_wal["preserved_modified_threads"] == [pemeta_tid]
            assert set(rb_wal["preserved_post_migration_threads"]) == {srv_wal["server_tid"], wal_post_tid}

            # Active WAL source directory MUST remain strictly untouched (zero writes)!
            assert _snapshot_dir_strict(codex_wal) == wal_src_before
        finally:
            wal_conn.close()

        # Verify isolated copy recovered BOTH WAL-only committed changes and has strict 0700/0600 modes!
        _assert_all_private_no_sidecars(iso_wal)
        iso_codex_wal = Path(rb_wal["restored_codex_home"])
        ic_wal = sqlite3.connect(str(iso_codex_wal / "state_5.sqlite"))
        try:
            assert ic_wal.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert ic_wal.execute("PRAGMA foreign_key_check").fetchall() == []
            assert {r[0] for r in ic_wal.execute("SELECT id FROM threads")} == {srv_wal["server_tid"], pemeta_tid, wal_post_tid}
            assert ic_wal.execute("SELECT title FROM threads WHERE id = ?", (pemeta_tid,)).fetchone()[0] == "WAL-only Renamed PEmeta"
            assert ic_wal.execute("SELECT title FROM threads WHERE id = ?", (wal_post_tid,)).fetchone()[0] == "WAL-only Post Thread"
        finally:
            ic_wal.close()

        # Remove original home_wal and verify detached isolated copy via public CLI!
        shutil.rmtree(home_wal)
        out_wv, err_wv = StringIO(), StringIO()
        rc_wv = sai_main(
            ["migrate", "codex", "verify", "--codex-home", str(iso_codex_wal)],
            environ={"PATH": os.environ.get("PATH", "")},
            stdout=out_wv,
            stderr=err_wv,
        )
        assert rc_wv == 0, out_wv.getvalue() + err_wv.getvalue()
        assert json.loads(out_wv.getvalue())["ok"] is True

        # ---- Part 3: Continuously changing source defers cleanly with zero corrupt partial copy ----
        home_mut = tmp_path / "srv_mutating"
        srv_mut = _seed_existing_target_server(home_mut)
        app_mut = cm.import_codex(
            bundle_path=bundle,
            apply=True,
            target_codex_home=srv_mut["target_codex"],
            target_agents_skills_dir=home_mut / ".agents" / "skills",
            project_root=home_mut / "research" / "projects",
            provider="sai",
        )
        real_meta = jrnl_mod._sqlite_family_meta
        tick = {"n": 0}

        def _unstable_sqlite_meta(src_db: Path):
            files_meta, shm_sig = real_meta(src_db)
            tick["n"] += 1
            if src_db.name == "state_5.sqlite" and "" in files_meta:
                ino, sz, mtime, digest = files_meta[""]
                files_meta[""] = (ino, sz, mtime + tick["n"], digest)
            return files_meta, shm_sig

        monkeypatch.setattr(jrnl_mod, "_sqlite_family_meta", _unstable_sqlite_meta)
        iso_mut = tmp_path / "iso_mut_fail"
        rb_mut = cm.rollback_migration(Path(app_mut["backup_dir"]), restore_to=iso_mut)
        assert rb_mut["ok"] is False
        assert rb_mut["complete"] is False
        assert rb_mut["status"] == "deferred_source_changed"
        assert rb_mut["live_target_modified"] is False
        assert rb_mut["deferred_reason"] == "source_changed_during_snapshot"
        assert not iso_mut.exists()
    finally:
        os.umask(old_umask)


def test_isolated_restore_to_wal_reclaimed_between_stat_and_hash_retries_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First-sample WAL FileNotFoundError boundary:
    1) When the last SQLite connection closes and reclaims -wal right between initial stat and sha256_file,
       --restore-to catches the transient FileNotFoundError inside the retry loop and succeeds once stable.
    2) When -wal keeps vanishing across all retries, --restore-to cleans up every created dir/file (restoring
       a pre-created empty target dir to empty and deleting a tool-created target dir), exits cleanly with
       status=deferred_source_changed (never exit 7 internal_error), and re-running the exact same CLI command
       on the same directory succeeds (never exit 2 restore_target_not_empty).
    """
    from sai_cli.codex_migrate import journal as jrnl_mod

    fx = build_synthetic_windows_codex(tmp_path / "src")
    bundle = tmp_path / "bundle.zip"
    cm.export_codex(output_path=bundle, codex_home=fx["codex_home"], agents_skills_dir=fx["agents_skills"])
    pemeta_tid = fx["proj_thread_ids"]["PEmeta"]

    # ---- Case 1: One-time WAL reclamation right between first stat and hash -> retry succeeds! ----
    home_once = tmp_path / "srv_wal_once"
    srv_once = _seed_existing_target_server(home_once)
    codex_once = srv_once["target_codex"]
    app_once = cm.import_codex(
        bundle_path=bundle,
        apply=True,
        target_codex_home=codex_once,
        target_agents_skills_dir=home_once / ".agents" / "skills",
        project_root=home_once / "research" / "projects",
        provider="sai",
    )
    assert app_once["ok"] is True

    wal_conn = sqlite3.connect(str(codex_once / "state_5.sqlite"))
    real_sha256 = jrnl_mod.sha256_file
    reclaimed_once = {"fired": False, "closed": False}
    try:
        assert wal_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        wal_conn.execute("PRAGMA wal_autocheckpoint=0")
        wal_conn.execute("UPDATE threads SET title = 'Committed Before WAL Close' WHERE id = ?", (pemeta_tid,))
        wal_conn.commit()
        assert (codex_once / "state_5.sqlite-wal").is_file()

        def _reclaim_wal_before_first_hash(path: Path) -> str:
            if not reclaimed_once["fired"] and path.name == "state_5.sqlite-wal":
                reclaimed_once["fired"] = True
                wal_conn.close()
                reclaimed_once["closed"] = True
                assert not path.exists()
            return real_sha256(path)

        monkeypatch.setattr(jrnl_mod, "sha256_file", _reclaim_wal_before_first_hash)
        iso_once = tmp_path / "iso_wal_once"
        out1, err1 = StringIO(), StringIO()
        rc1 = sai_main(
            ["migrate", "codex", "rollback", str(app_once["backup_dir"]), "--restore-to", str(iso_once)],
            environ={"PATH": os.environ.get("PATH", "")},
            stdout=out1,
            stderr=err1,
        )
        assert rc1 == 0, out1.getvalue() + err1.getvalue()
        assert reclaimed_once["fired"] is True
        res1 = json.loads(out1.getvalue())
        assert res1["ok"] is True
        assert res1["complete"] is True
        assert res1["status"] == "restored_to_isolated_copy"
        assert res1["live_target_modified"] is False
        assert res1["preserved_modified_threads"] == [pemeta_tid]

        ic1 = sqlite3.connect(str(Path(res1["restored_codex_home"]) / "state_5.sqlite"))
        try:
            assert ic1.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert ic1.execute("PRAGMA foreign_key_check").fetchall() == []
            assert ic1.execute("SELECT title FROM threads WHERE id = ?", (pemeta_tid,)).fetchone()[0] == "Committed Before WAL Close"
        finally:
            ic1.close()
    finally:
        monkeypatch.setattr(jrnl_mod, "sha256_file", real_sha256)
        if not reclaimed_once["closed"]:
            wal_conn.close()

    # ---- Case 2: Persistent -wal FileNotFoundError across all retries -> clean deferral + zero leftover + exact-command retry succeeds ----
    home_pers = tmp_path / "srv_wal_persistent"
    srv_pers = _seed_existing_target_server(home_pers)
    codex_pers = srv_pers["target_codex"]
    app_pers = cm.import_codex(
        bundle_path=bundle,
        apply=True,
        target_codex_home=codex_pers,
        target_agents_skills_dir=home_pers / ".agents" / "skills",
        project_root=home_pers / "research" / "projects",
        provider="sai",
    )
    assert app_pers["ok"] is True

    wal_conn2 = sqlite3.connect(str(codex_pers / "state_5.sqlite"))
    try:
        assert wal_conn2.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        wal_conn2.execute("PRAGMA wal_autocheckpoint=0")
        wal_conn2.execute("UPDATE threads SET title = 'Persistent WAL Retry Target' WHERE id = ?", (pemeta_tid,))
        wal_conn2.commit()
        assert (codex_pers / "state_5.sqlite-wal").is_file()

        fail_wal = {"enabled": True, "hits": 0}

        def _always_vanish_wal_on_hash(path: Path) -> str:
            if fail_wal["enabled"] and path.name == "state_5.sqlite-wal":
                fail_wal["hits"] += 1
                raise FileNotFoundError(f"Simulated WAL reclaim before hash: {path}")
            return real_sha256(path)

        monkeypatch.setattr(jrnl_mod, "sha256_file", _always_vanish_wal_on_hash)

        # 2a. Pre-created empty isolated directory: cleaned back to strictly empty -> exact same CLI command retries and succeeds!
        iso_pre = tmp_path / "iso_pre_empty"
        iso_pre.mkdir()
        cmd_pre = ["migrate", "codex", "rollback", str(app_pers["backup_dir"]), "--restore-to", str(iso_pre)]
        out_p1, err_p1 = StringIO(), StringIO()
        rc_p1 = sai_main(cmd_pre, environ={"PATH": os.environ.get("PATH", "")}, stdout=out_p1, stderr=err_p1)
        assert rc_p1 == 1, err_p1.getvalue()
        assert err_p1.getvalue() == ""
        res_p1 = json.loads(out_p1.getvalue())
        assert res_p1["ok"] is False
        assert res_p1["complete"] is False
        assert res_p1["status"] == "deferred_source_changed"
        assert res_p1["live_target_modified"] is False
        assert res_p1["deferred_reason"] == "source_changed_during_snapshot"
        assert fail_wal["hits"] >= 3
        assert iso_pre.is_dir() and list(iso_pre.iterdir()) == []

        fail_wal["enabled"] = False
        out_p2, err_p2 = StringIO(), StringIO()
        rc_p2 = sai_main(cmd_pre, environ={"PATH": os.environ.get("PATH", "")}, stdout=out_p2, stderr=err_p2)
        assert rc_p2 == 0, out_p2.getvalue() + err_p2.getvalue()
        res_p2 = json.loads(out_p2.getvalue())
        assert res_p2["ok"] is True
        assert res_p2["status"] == "restored_to_isolated_copy"
        assert res_p2["preserved_modified_threads"] == [pemeta_tid]

        # 2b. Non-existent isolated directory (tool-created): deleted completely on defer -> exact same CLI command retries and succeeds!
        fail_wal["enabled"] = True
        fail_wal["hits"] = 0
        iso_new = tmp_path / "iso_tool_created"
        cmd_new = ["migrate", "codex", "rollback", str(app_pers["backup_dir"]), "--restore-to", str(iso_new)]
        out_n1, err_n1 = StringIO(), StringIO()
        rc_n1 = sai_main(cmd_new, environ={"PATH": os.environ.get("PATH", "")}, stdout=out_n1, stderr=err_n1)
        assert rc_n1 == 1, err_n1.getvalue()
        assert err_n1.getvalue() == ""
        res_n1 = json.loads(out_n1.getvalue())
        assert res_n1["ok"] is False
        assert res_n1["status"] == "deferred_source_changed"
        assert res_n1["live_target_modified"] is False
        assert fail_wal["hits"] >= 3
        assert not iso_new.exists()

        fail_wal["enabled"] = False
        out_n2, err_n2 = StringIO(), StringIO()
        rc_n2 = sai_main(cmd_new, environ={"PATH": os.environ.get("PATH", "")}, stdout=out_n2, stderr=err_n2)
        assert rc_n2 == 0, out_n2.getvalue() + err_n2.getvalue()
        res_n2 = json.loads(out_n2.getvalue())
        assert res_n2["ok"] is True
        assert res_n2["status"] == "restored_to_isolated_copy"
        assert res_n2["preserved_modified_threads"] == [pemeta_tid]
    finally:
        monkeypatch.setattr(jrnl_mod, "sha256_file", real_sha256)
        wal_conn2.close()







