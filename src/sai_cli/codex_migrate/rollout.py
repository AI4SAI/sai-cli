"""Codex rollout segment chain engine with exact byte-offset tracking and zero message edits."""

from __future__ import annotations

import collections
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .catalog import PathRule, resolve_path
from .common import ORDINAL_BYTES_RE, MigrationError


@dataclass
class SegmentInfo:
    archive_path: str
    rel_path: str
    staged_path: Path
    is_zst: bool
    owner_id: str
    segment_id: str
    session_id: str | None
    history_base: dict[str, Any] | None
    target_rel_path: str


@dataclass
class ConvertedSegment:
    info: SegmentInfo
    converted_path: Path
    orig_total_bytes: int
    new_total_bytes: int
    next_ordinal: int
    ord_to_new_start: dict[int, int]
    ord_to_new_end: dict[int, int]
    orig_start_to_new: dict[int, int]
    orig_end_to_new: dict[int, int]
    message_records_checked: int
    metadata_records_adjusted: int

    def map_start_byte(self, ordinal: int | None, orig: int | None) -> int | None:
        if ordinal is not None and ordinal in self.ord_to_new_start:
            return self.ord_to_new_start[ordinal]
        if orig in self.orig_start_to_new:
            return self.orig_start_to_new[orig]
        return self.new_total_bytes if orig == self.orig_total_bytes else orig

    def map_end_byte(self, ordinal: int | None, orig: int | None) -> int | None:
        if ordinal is not None and ordinal in self.ord_to_new_end:
            return self.ord_to_new_end[ordinal]
        if orig in self.orig_end_to_new:
            return self.orig_end_to_new[orig]
        return self.new_total_bytes if orig == self.orig_total_bytes else orig

    def map_base_end_offset(self, end_ord_excl: int | None, orig_end: int | None) -> int:
        if end_ord_excl is not None:
            if end_ord_excl in self.ord_to_new_start:
                return self.ord_to_new_start[end_ord_excl]
            if end_ord_excl >= self.next_ordinal:
                return self.new_total_bytes
        for table in (self.orig_start_to_new, self.orig_end_to_new):
            if orig_end in table:
                return table[orig_end]
        return self.new_total_bytes


def decode_segment_header(path: Path) -> tuple[str | None, str | None, dict[str, Any] | None]:
    with path.open("rb") as fh:
        first = fh.readline()
    if not first:
        return None, None, None
    obj = json.loads(first.decode("utf-8"))
    pl = obj.get("payload") if isinstance(obj, dict) else None
    if not isinstance(pl, dict):
        return None, None, None
    hid = pl.get("id").lower() if isinstance(pl.get("id"), str) else None
    sid = pl.get("session_id").lower() if isinstance(pl.get("session_id"), str) else None
    hb = pl.get("history_base") if isinstance(pl.get("history_base"), dict) else None
    return hid, sid, hb


def topo_sort_segments(segments: dict[str, SegmentInfo]) -> list[SegmentInfo]:
    """Order segments so history_base parents are always converted before children."""
    in_deg = {sid: 0 for sid in segments}
    children: dict[str, list[str]] = collections.defaultdict(list)
    for sid, seg in segments.items():
        parent = (
            seg.history_base["thread_id"].lower()
            if seg.history_base and isinstance(seg.history_base.get("thread_id"), str)
            else ""
        )
        if parent in segments and parent != sid:
            children[parent].append(sid)
            in_deg[sid] += 1
    queue = collections.deque(sorted(sid for sid, d in in_deg.items() if d == 0))
    ordered: list[SegmentInfo] = []
    while queue:
        sid = queue.popleft()
        ordered.append(segments[sid])
        for child in sorted(children.get(sid, [])):
            in_deg[child] -= 1
            if in_deg[child] == 0:
                queue.append(child)
    if len(ordered) != len(segments):
        raise MigrationError("Detected cycle in rollout history_base chain", code="history_base_cycle")
    return ordered


def _rewrite_paths_list(
    paths: list[Any], *, rules: Sequence[PathRule], fallback: str, pid: str | None, workspaces: dict[str, str]
) -> tuple[list[Any], bool]:
    changed, out = False, []
    for item in paths:
        if isinstance(item, str):
            mapped, _, _ = resolve_path(item, rules=rules, fallback_cwd=fallback, existing_project_id=pid, project_workspaces=workspaces)
            changed = changed or (mapped != item)
            out.append(mapped)
        else:
            out.append(item)
    return out, changed


def _rewrite_metadata_record(
    obj: dict[str, Any],
    *,
    thread_cwd: str,
    thread_pid: str | None,
    provider: str | None,
    rules: Sequence[PathRule],
    workspaces: dict[str, str],
    converted_parents: dict[str, ConvertedSegment],
) -> tuple[bool, bool]:
    rec_type, pl = obj.get("type"), obj.get("payload")
    if not isinstance(pl, dict):
        return False, False
    modified = False
    if rec_type == "session_meta":
        if isinstance(pl.get("cwd"), str) and pl["cwd"] != thread_cwd:
            pl["cwd"], modified = thread_cwd, True
        if isinstance(pl.get("runtime_workspace_roots"), list):
            new_r, ch = _rewrite_paths_list(pl["runtime_workspace_roots"], rules=rules, fallback=thread_cwd, pid=thread_pid, workspaces=workspaces)
            if ch:
                pl["runtime_workspace_roots"], modified = new_r, True
        if provider and pl.get("model_provider") != provider:
            pl["model_provider"], modified = provider, True
        hb = pl.get("history_base")
        if isinstance(hb, dict) and isinstance(hb.get("thread_id"), str):
            parent = converted_parents.get(hb["thread_id"].lower())
            if parent is not None:
                new_bo = parent.map_base_end_offset(hb.get("end_ordinal_exclusive"), hb.get("end_byte_offset"))
                if hb.get("end_byte_offset") != new_bo:
                    hb["end_byte_offset"], modified = new_bo, True
        return True, modified
    if rec_type == "turn_context":
        if isinstance(pl.get("cwd"), str):
            mapped, _, _ = resolve_path(pl["cwd"], rules=rules, fallback_cwd=thread_cwd, existing_project_id=thread_pid, project_workspaces=workspaces)
            if mapped != pl["cwd"]:
                pl["cwd"], modified = mapped, True
        if isinstance(pl.get("workspace_roots"), list):
            new_r, ch = _rewrite_paths_list(pl["workspace_roots"], rules=rules, fallback=thread_cwd, pid=thread_pid, workspaces=workspaces)
            if ch:
                pl["workspace_roots"], modified = new_r, True
        sandbox = pl.get("sandbox_policy")
        if isinstance(sandbox, dict) and isinstance(sandbox.get("writable_roots"), list):
            new_wr, ch = _rewrite_paths_list(sandbox["writable_roots"], rules=rules, fallback=thread_cwd, pid=thread_pid, workspaces=workspaces)
            if ch:
                sandbox["writable_roots"], modified = new_wr, True
        return True, modified
    return False, False


def convert_segment(
    *,
    seg: SegmentInfo,
    plain_src: Path,
    converted_dst: Path,
    thread_cwd: str,
    thread_pid: str | None,
    provider: str | None,
    rules: Sequence[PathRule],
    workspaces: dict[str, str],
    converted_parents: dict[str, ConvertedSegment],
    tracked_ords: set[int],
    tracked_bytes: set[int],
) -> ConvertedSegment:
    """Convert one rollout segment, rewriting only metadata and leaving messages untouched."""
    converted_dst.parent.mkdir(parents=True, exist_ok=True)
    ord_start: dict[int, int] = {}
    ord_end: dict[int, int] = {}
    orig_start: dict[int, int] = {}
    orig_end: dict[int, int] = {}
    orig_pos = new_pos = msg_checked = meta_adjusted = lines_count = 0
    max_ord = -1

    with plain_src.open("rb") as r, converted_dst.open("wb") as w:
        for raw_line in r:
            lines_count += 1
            out_line = raw_line
            ordinal: int | None = None
            if b'"session_meta"' in raw_line or b'"turn_context"' in raw_line:
                try:
                    obj = json.loads(raw_line.decode("utf-8"))
                except Exception:
                    obj = None
                if isinstance(obj, dict):
                    if isinstance(obj.get("ordinal"), int):
                        ordinal = obj["ordinal"]
                    is_meta, modified = _rewrite_metadata_record(
                        obj, thread_cwd=thread_cwd, thread_pid=thread_pid, provider=provider,
                        rules=rules, workspaces=workspaces, converted_parents=converted_parents,
                    )
                    if is_meta:
                        if modified:
                            ending = b"\r\n" if raw_line.endswith(b"\r\n") else (b"\n" if raw_line.endswith(b"\n") else b"")
                            out_line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + ending
                            meta_adjusted += 1
                    else:
                        msg_checked += 1
                else:
                    msg_checked += 1
            else:
                msg_checked += 1
                m = ORDINAL_BYTES_RE.search(raw_line[:256]) or ORDINAL_BYTES_RE.search(raw_line[-128:])
                if m:
                    ordinal = int(m.group(1))

            w.write(out_line)
            o_end, n_end = orig_pos + len(raw_line), new_pos + len(out_line)
            if ordinal is not None:
                max_ord = max(max_ord, ordinal)
                if ordinal in tracked_ords:
                    ord_start[ordinal], ord_end[ordinal] = new_pos, n_end
            if orig_pos in tracked_bytes:
                orig_start[orig_pos] = new_pos
            if o_end in tracked_bytes:
                orig_end[o_end] = n_end
            orig_pos, new_pos = o_end, n_end

    return ConvertedSegment(
        info=seg, converted_path=converted_dst, orig_total_bytes=orig_pos, new_total_bytes=new_pos,
        next_ordinal=(max_ord + 1) if max_ord >= 0 else lines_count,
        ord_to_new_start=ord_start, ord_to_new_end=ord_end,
        orig_start_to_new=orig_start, orig_end_to_new=orig_end,
        message_records_checked=msg_checked, metadata_records_adjusted=meta_adjusted,
    )
