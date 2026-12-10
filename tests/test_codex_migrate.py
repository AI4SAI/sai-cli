"""End-to-end regression suite for standalone and CLI-integrated Codex migration."""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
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

