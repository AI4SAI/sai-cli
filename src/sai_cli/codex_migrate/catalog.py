"""Project tree workspace mapping and distributed research data catalog generator."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import (
    CATALOG_SCHEMA,
    MigrationError,
    is_windows_path,
    normalize_match_path,
    path_relative_suffix,
    safe_dir_name,
    slugify_id,
    utc_now_iso,
)


@dataclass
class PathRule:
    source: str
    norm_source: str
    target: str
    project_id: str | None = None
    explicit: bool = False


@dataclass
class ProjectPlan:
    project_id: str
    name: str
    position: int
    metadata: str
    created_at_ms: int
    updated_at_ms: int
    source_roots: list[str]
    cloud_workspace: str
    cloud_drive_view: str | None
    target_roots: list[str]
    extra_datasets: list[dict[str, str]] = field(default_factory=list)
    restored_root_threads: int = 0
    restored_total_threads: int = 0


def parse_map_specs(specs: Sequence[str]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for raw in specs:
        if "=" not in raw:
            raise MigrationError(f"Invalid --map value (expected OLD=NEW): {raw!r}", code="invalid_argument")
        old, new = (part.strip() for part in raw.split("=", 1))
        if not old or not new:
            raise MigrationError(f"Invalid --map value (empty side): {raw!r}", code="invalid_argument")
        pairs.append((old, str(Path(new).expanduser())))
    return pairs


def parse_dataset_specs(specs: Sequence[str]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for raw in specs:
        if "=" not in raw:
            raise MigrationError(f"Invalid --dataset value (expected PROJECT=PATH[:ROLE]): {raw!r}", code="invalid_argument")
        proj, rhs = (part.strip() for part in raw.split("=", 1))
        if not proj or not rhs:
            raise MigrationError(f"Invalid --dataset value: {raw!r}", code="invalid_argument")
        role, path_val = "authoritative_raw_data", rhs
        colon_idx = rhs.rfind(":")
        if colon_idx > 1:
            cand = rhs[colon_idx + 1 :].strip()
            if cand and "/" not in cand and "\\" not in cand:
                path_val, role = rhs[:colon_idx].strip(), cand
        items.append({"project_ref": proj, "path": path_val, "role": role})
    return items


def _cloud_drive_view(cloud_workspace: str, target_home: Path, cloud_drive: str | None) -> str | None:
    if not cloud_drive:
        return None
    drive = cloud_drive.strip().rstrip("\\/")
    drive = drive if drive.endswith(":") else f"{drive}:"
    try:
        rel = Path(cloud_workspace).resolve().relative_to(target_home.resolve())
        return f"{drive}\\" + "\\".join(rel.parts) if rel.parts else f"{drive}\\"
    except ValueError:
        return None


def _match_rule(raw_path: str, rules: Sequence[PathRule]) -> PathRule | None:
    if not raw_path:
        return None
    return next((r for r in rules if path_relative_suffix(raw_path, r.source) is not None), None)


def build_project_plans(
    *,
    source_projects: Sequence[dict[str, Any]],
    source_roots_by_project: dict[str, list[str]],
    project_root: Path,
    target_home: Path,
    explicit_maps: Sequence[tuple[str, str]],
    dataset_specs: Sequence[dict[str, str]],
    cloud_drive: str | None,
) -> tuple[list[ProjectPlan], list[PathRule]]:
    explicit_rules = sorted(
        [PathRule(old, normalize_match_path(old), new, explicit=True) for old, new in explicit_maps],
        key=lambda r: len(r.norm_source),
        reverse=True,
    )
    used_names: set[str] = set()
    plans: list[ProjectPlan] = []
    project_rules: list[PathRule] = []

    for proj in source_projects:
        pid, name = proj["id"], proj["name"]
        roots = list(source_roots_by_project.get(pid, []))
        workspace: str | None = None
        target_roots: list[str] = []
        for root_path in roots:
            hit = _match_rule(root_path, explicit_rules)
            if hit is not None:
                rel = path_relative_suffix(root_path, hit.source) or ""
                dest = str(Path(hit.target) / rel) if rel else hit.target
                workspace = workspace or dest
                if dest not in target_roots:
                    target_roots.append(dest)
        if workspace is None:
            base = safe_dir_name(name, f"project-{pid[:8]}")
            cand = base if base.lower() not in used_names else f"{base}-{pid[:8]}"
            used_names.add(cand.lower())
            workspace = str(project_root / cand)
            target_roots.insert(0, workspace)
        else:
            used_names.add(Path(workspace).name.lower())

        for root_path in roots:
            hit = _match_rule(root_path, explicit_rules)
            target_for_root = workspace
            if hit is not None:
                rel = path_relative_suffix(root_path, hit.source) or ""
                target_for_root = str(Path(hit.target) / rel) if rel else hit.target
            project_rules.append(PathRule(root_path, normalize_match_path(root_path), target_for_root, pid, hit is not None))

        plans.append(ProjectPlan(
            project_id=pid, name=name, position=int(proj.get("position", 0)),
            metadata=proj.get("metadata", "{}") or "{}",
            created_at_ms=int(proj.get("created_at_ms", 0)), updated_at_ms=int(proj.get("updated_at_ms", 0)),
            source_roots=roots, cloud_workspace=workspace,
            cloud_drive_view=_cloud_drive_view(workspace, target_home, cloud_drive),
            target_roots=target_roots,
        ))

    by_id = {p.project_id: p for p in plans}
    by_name = {p.name.casefold(): p for p in plans}
    for spec in dataset_specs:
        plan = by_id.get(spec["project_ref"]) or by_name.get(spec["project_ref"].casefold())
        if plan is not None:
            plan.extra_datasets.append({"path": spec["path"], "role": spec["role"]})

    all_rules = sorted([*explicit_rules, *project_rules], key=lambda r: (len(r.norm_source), int(r.explicit)), reverse=True)
    return plans, all_rules


def resolve_path(
    raw_path: str,
    *,
    rules: Sequence[PathRule],
    fallback_cwd: str,
    existing_project_id: str | None = None,
    project_workspaces: dict[str, str] | None = None,
) -> tuple[str, str | None, bool]:
    if not raw_path:
        if existing_project_id and project_workspaces and existing_project_id in project_workspaces:
            return project_workspaces[existing_project_id], existing_project_id, False
        return fallback_cwd, existing_project_id, True

    proj_match = _match_rule(raw_path, [r for r in rules if r.project_id is not None])
    path_match = _match_rule(raw_path, rules)
    pid = existing_project_id or (proj_match.project_id if proj_match else None)
    if path_match is not None:
        rel = path_relative_suffix(raw_path, path_match.source) or ""
        if rel and (Path(path_match.target) / rel).exists():
            return str(Path(path_match.target) / rel), pid, False
        return path_match.target, pid, False
    if pid and project_workspaces and pid in project_workspaces:
        return project_workspaces[pid], pid, False
    if not is_windows_path(raw_path) and Path(raw_path).exists():
        return raw_path, pid, False
    return fallback_cwd, pid, True


def _infer_sync_policy(path_str: str, role: str) -> str:
    if role == "cloud_workspace":
        return "primary_for_chats_code_notes_and_final_outputs"
    low = path_str.lower()
    if any(cloud in low for cloud in ("onedrive", "dropbox", "icloud")):
        return "preserve_existing_cloud_owner_no_second_bidirectional_sync"
    if role == "authoritative_raw_data":
        return "keep_raw_data_on_origin_publish_metadata_and_derivatives"
    return "retain_on_origin_no_blind_upload"


def build_distributed_catalog(
    *,
    plans: Sequence[ProjectPlan],
    project_root: Path,
    source_device: str,
    cloud_drive: str | None,
    existing_catalog_path: Path | None = None,
) -> dict[str, Any]:
    existing: dict[str, dict[str, Any]] = {}
    if existing_catalog_path and existing_catalog_path.is_file():
        try:
            for item in json.loads(existing_catalog_path.read_text(encoding="utf-8")).get("projects", []):
                if isinstance(item, dict) and item.get("project_id"):
                    existing[item["project_id"]] = item
        except Exception:
            pass

    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for plan in plans:
        seen_ids.add(plan.project_id)
        slug = slugify_id(plan.name, f"project-{plan.project_id[:8]}")
        datasets: list[dict[str, Any]] = [{
            "dataset_id": f"{slug}-cloud-workspace", "label": f"{plan.name} cloud workspace",
            "device": "sai", "path": plan.cloud_workspace,
            **({"cloud_drive_view": plan.cloud_drive_view} if plan.cloud_drive_view else {}),
            "role": "cloud_workspace", "authoritative_owner": "sai",
            "sync_policy": _infer_sync_policy(plan.cloud_workspace, "cloud_workspace"),
        }]
        seen_paths = {normalize_match_path(plan.cloud_workspace)}
        for idx, src_root in enumerate(plan.source_roots):
            norm = normalize_match_path(src_root)
            if norm not in seen_paths:
                seen_paths.add(norm)
                datasets.append({
                    "dataset_id": f"{slug}-origin-root-{idx}", "label": f"{plan.name} origin directory",
                    "device": source_device, "path": src_root, "role": "source_project_root",
                    "authoritative_owner": source_device, "sync_policy": _infer_sync_policy(src_root, "source_project_root"),
                })
        for idx, extra in enumerate(plan.extra_datasets):
            norm = normalize_match_path(extra["path"])
            if norm not in seen_paths:
                seen_paths.add(norm)
                leaf = Path(extra["path"].replace("\\", "/")).name or f"dataset-{idx}"
                datasets.append({
                    "dataset_id": f"{slug}-{slugify_id(leaf, f'data-{idx}')}", "label": leaf,
                    "device": source_device, "path": extra["path"], "role": extra["role"],
                    "authoritative_owner": source_device, "sync_policy": _infer_sync_policy(extra["path"], extra["role"]),
                })
        if plan.project_id in existing:
            for prev_ds in existing[plan.project_id].get("datasets", []):
                p_norm = normalize_match_path(str(prev_ds.get("path", "")))
                if p_norm and p_norm not in seen_paths:
                    seen_paths.add(p_norm)
                    datasets.append(prev_ds)
        entries.append({
            "project_id": plan.project_id, "name": plan.name, "position": plan.position,
            "cloud_workspace": plan.cloud_workspace,
            "target_roots": list(plan.target_roots),
            **({"cloud_drive_view": plan.cloud_drive_view} if plan.cloud_drive_view else {}),
            "restored_root_threads": plan.restored_root_threads,
            "restored_total_threads": plan.restored_total_threads,
            "datasets": datasets,
        })
    entries.extend(prev for pid, prev in existing.items() if pid not in seen_ids)
    return {
        "schema": CATALOG_SCHEMA, "updated_at": utc_now_iso(), "project_root": str(project_root),
        **({"cloud_drive": cloud_drive} if cloud_drive else {}),
        "executors": [
            {"id": "sai", "role": "central_brain_and_portable_compute"},
            {"id": source_device, "role": "local_raw_data_and_desktop_tools"},
        ],
        "projects": entries,
    }


def render_project_data_locations_md(entry: dict[str, Any]) -> str:
    lines = [
        f"# {entry['name']} — Data Locations", "",
        f"- Project ID: `{entry['project_id']}`",
        f"- Cloud workspace (POSIX): `{entry['cloud_workspace']}`",
    ]
    if entry.get("cloud_drive_view"):
        lines.append(f"- Cloud workspace (Windows drive view): `{entry['cloud_drive_view']}`")
    lines.extend([
        f"- Restored chats: {entry.get('restored_root_threads', 0)} root / {entry.get('restored_total_threads', 0)} total threads",
        "", "## Registered Locations", "",
        "| Dataset ID | Device | Path | Role | Authoritative Owner | Policy |",
        "|---|---|---|---|---|---|",
    ])
    for ds in entry.get("datasets", []):
        p = ds["path"].replace("|", "\\|")
        lines.append(f"| `{ds['dataset_id']}` | `{ds['device']}` | `{p}` | `{ds['role']}` | `{ds['authoritative_owner']}` | `{ds['sync_policy']}` |")
    lines.extend([
        "", "## Ownership & Sync Rules", "",
        "- Keep one authoritative master per file; do not layer blind two-way sync over OneDrive or NAS roots.",
        "- Keep chats, code, analysis tables, notes, and final deliverables in the SAI cloud workspace.",
        "- Leave large raw datasets on their origin device and record metadata or selected derivatives here.", "",
    ])
    return "\n".join(lines)
