"""Wire contracts for recorded Slurm executions and their bounded observations."""
from __future__ import annotations

import re
import sys

from .contracts import _nullable_text
from .errors import ContractError
from .managed_runs import _boolean, _integer, _object, _text, _time, _token


JOB_SELECTOR_RE = re.compile(r"[1-9][0-9]{0,19}(?:_(?:0|[1-9][0-9]{0,19}))?")
EVIDENCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,35}")
NODE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
GPU_DEVICE_RE = re.compile(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
MAX_EPOCH = 253402300799

_SLUID = re.compile(r"s[0-9A-HJKMNP-TV-Z]{13}")
_DB_INDEX = re.compile(r"0|[1-9][0-9]{0,19}")
_UINT64_MAX = "18446744073709551615"
_NODE_LIST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\[\],-]{0,4095}")
_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,256}")

_GPU_UNITS = {"gpu.utilization": "%", "gpu.power": "W", "gpu.memory": "MiB", "gpu.temperature": "\N{DEGREE SIGN}C"}
_SCOPES = {
    **dict.fromkeys(("cpu.user", "cpu.system", "memory.available", "ib.received", "ib.sent",
                     "disk.read", "disk.write"), "node_context"),
    **dict.fromkeys(_GPU_UNITS, "allocated_device"),
    **dict.fromkeys(("job.cpu.user", "job.cpu.system", "job.memory.ram"), "job_cgroup"),
    **dict.fromkeys(("task.cpu_utilization", "task.rss"), "job_task"),
}
JOB_METRICS = frozenset(_SCOPES)
_REASONS = {
    "source_binding_missing", "device_binding_missing", "source_identity_changed",
    "source_unavailable", "source_contract_invalid", "coverage_gap", "no_samples", "coverage_unknown",
}


def _bound_fields(data: dict, expected: dict, request_id: str) -> dict:
    for key, value in expected.items():
        if key not in data or type(data[key]) is not type(value) or data[key] != value:
            raise ContractError(request_id=request_id)
    return dict(expected)


def _cluster(data: dict, requested: str | None, request_id: str) -> str:
    cluster = _token(data, "cluster_id", request_id)
    if len(cluster) > 64 or (requested is not None and cluster != requested):
        raise ContractError(request_id=request_id)
    return cluster


def _execution_item(value: object, job_id: str, request_id: str) -> dict:
    row = _object(value, request_id)
    job, _, task = job_id.partition("_")
    item = _bound_fields(row, {"job_id": job, "array_task_id": task or None}, request_id)
    item["snapshot_id"] = _token(row, "snapshot_id", request_id, pattern=EVIDENCE_ID_RE)
    evidence = _object(row.get("evidence"), request_id)
    kind = _text(evidence, "kind", request_id)
    evidence_id = _token(evidence, "id", request_id, pattern=EVIDENCE_ID_RE)
    if kind not in ("event", "snapshot") or kind == "snapshot" and evidence_id != item["snapshot_id"]:
        raise ContractError(request_id=request_id)
    item["evidence"] = {"kind": kind, "id": evidence_id}
    index = _token(row, "db_index", request_id, nullable=True, pattern=_DB_INDEX)
    if index is not None and len(index) == len(_UINT64_MAX) and index > _UINT64_MAX:
        raise ContractError(request_id=request_id)
    item["db_index"] = index
    item["sluid"] = _token(row, "sluid", request_id, nullable=True, pattern=_SLUID)
    for key in ("slurm_user", "slurm_account", "partition", "state"):
        item[key] = _nullable_text(row, key, maximum=64, request_id=request_id)
    for key in ("submit_time", "start_time", "end_time", "observed_at"):
        item[key] = _time(row, key, request_id, nullable=True)
    item["node_list"] = _nullable_text(row, "node_list", maximum=65535, request_id=request_id)
    item["alloc_tres"] = _nullable_text(row, "alloc_tres", maximum=65535, request_id=request_id)
    item["node_membership_changed"] = _boolean(row, "node_membership_changed", request_id)
    return item


def parse_executions(payload: object, *, site_id: str, cluster_id: str | None, scope_type: str,
                     job_id: str, limit: int, request_id: str) -> dict:
    data = _object(payload, request_id)
    page = _bound_fields(data, {"schema_version": "jobs.executions/v1", "source": "slurm_accounting",
                                "coverage": "recorded_executions", "site_id": site_id, "scope_type": scope_type},
                         request_id)
    page["cluster_id"] = _cluster(data, cluster_id, request_id)
    rows = data.get("items")
    if not isinstance(rows, list) or len(rows) > limit:
        raise ContractError(request_id=request_id)
    page["items"] = [_execution_item(row, job_id, request_id) for row in rows]
    cursor = _text(data, "next_cursor", request_id, nullable=True, maximum=256)
    if cursor is not None and (_CURSOR.fullmatch(cursor) is None or not rows):
        raise ContractError(request_id=request_id)
    page["next_cursor"] = cursor
    return page


def _execution_context(data: dict, schema: str, site_id: str, cluster_id: str | None, job_id: str,
                       evidence_kind: str, evidence_id: str, execution_start: int, request_id: str) -> dict:
    result = _bound_fields(data, {"schema_version": schema, "site_id": site_id, "job_id": job_id,
                                  "evidence_kind": evidence_kind, "evidence_id": evidence_id,
                                  "execution_start": execution_start}, request_id)
    result["cluster_id"] = _cluster(data, cluster_id, request_id)
    result["execution_until"] = _integer(data, "execution_until", request_id, minimum=execution_start + 1,
                                          maximum=MAX_EPOCH)
    return result


def parse_execution_nodes(payload: object, *, site_id: str, cluster_id: str | None, job_id: str,
                          evidence_kind: str, evidence_id: str, execution_start: int, request_id: str) -> dict:
    data = _object(payload, request_id)
    result = _execution_context(data, "jobs.execution-nodes/v1", site_id, cluster_id, job_id, evidence_kind,
                                evidence_id, execution_start, request_id)
    result["received_at"] = _integer(data, "received_at", request_id, minimum=result["execution_until"],
                                      maximum=MAX_EPOCH)
    node_list = _text(data, "node_list", request_id, maximum=4096)
    nodes = data.get("nodes")
    if (_NODE_LIST.fullmatch(node_list) is None or not isinstance(nodes, list) or not 1 <= len(nodes) <= 4096
            or any(not isinstance(node, str) or NODE_NAME_RE.fullmatch(node) is None for node in nodes)
            or len(set(nodes)) != len(nodes) or data.get("gpu_devices") != []):
        raise ContractError(request_id=request_id)
    # This endpoint lists allocation nodes. Only a metrics read supplies measured devices.
    result.update(node_list=node_list, nodes=nodes, gpu_devices=[])
    return result


def _metric_series(value: object, bound: dict, request_id: str) -> dict:
    row = _object(value, request_id)
    resource = _token(row, "resource", request_id)
    unit = _text(row, "unit", request_id, maximum=64)
    if not unit.isprintable():
        raise ContractError(request_id=request_id)
    if bound["scope"] == "allocated_device" and (
        unit != _GPU_UNITS[bound["metric"]] or GPU_DEVICE_RE.fullmatch(resource) is None
        or (bound["device_ref"] is not None and resource != bound["device_ref"])
    ):
        raise ContractError(request_id=request_id)
    if bound["scope"] == "job_cgroup" and (
        resource != bound["node_name"] or unit != ("MiB" if bound["metric"] == "job.memory.ram" else "%")
    ):
        raise ContractError(request_id=request_id)
    after = _integer(row, "after", request_id, minimum=bound["after"], maximum=bound["before"] - 1)
    before = _integer(row, "before", request_id, minimum=after + 1, maximum=bound["before"])
    sample = _integer(row, "sample_interval_seconds", request_id, minimum=1)
    bucket = _integer(row, "bucket_seconds", request_id, minimum=1)
    virtual = _boolean(row, "virtual_points", request_id)
    points = row.get("points")
    if not isinstance(points, list) or not points:
        raise ContractError(request_id=request_id)
    # Timestamps are bucket ends. Every represented bucket must fit inside this series.
    width = max(sample, bucket)
    previous = after - 1
    for point in points:
        if not isinstance(point, list) or len(point) != 2:
            raise ContractError(request_id=request_id)
        stamp, reading = point
        if type(stamp) is not int or not previous < stamp < before or stamp - width + 1 < after:
            raise ContractError(request_id=request_id)
        if reading is None:
            if bound["status"] == "available":
                raise ContractError(request_id=request_id)
        elif type(reading) not in (int, float) or not -sys.float_info.max <= reading <= sys.float_info.max:
            raise ContractError(request_id=request_id)
        previous = stamp
    return {"resource": resource, "unit": unit, "after": after, "before": before,
            "sample_interval_seconds": sample, "bucket_seconds": bucket, "virtual_points": virtual, "points": points}


def parse_metrics(payload: object, *, site_id: str, cluster_id: str | None, job_id: str,
                  evidence_kind: str, evidence_id: str, execution_start: int, node_name: str, metric: str,
                  request_id: str, device_ref: str | None = None, after: int | None = None,
                  before: int | None = None) -> dict:
    data = _object(payload, request_id)
    result = _execution_context(data, "jobs.metrics/v1", site_id, cluster_id, job_id, evidence_kind, evidence_id,
                                execution_start, request_id)
    until = result["execution_until"]
    start = execution_start if after is None else max(execution_start, after)
    end = until if before is None else min(until, before)
    if start >= end or metric not in JOB_METRICS:
        raise ContractError(request_id=request_id)
    result.update(_bound_fields(data, {"node_name": node_name, "metric": metric, "scope": _SCOPES[metric],
                                       "device_ref": device_ref, "after": start, "before": end}, request_id))
    result["received_at"] = _integer(data, "received_at", request_id, minimum=end, maximum=MAX_EPOCH)
    status = _text(data, "status", request_id)
    reason = _text(data, "reason", request_id, nullable=True)
    series = data.get("series")
    if (status not in ("available", "partial", "unavailable") or reason is not None and reason not in _REASONS
            or not isinstance(series, list) or (status == "available") != (reason is None)
            or (status == "unavailable") != (not series)
            or result["scope"] == "job_task" and (status, reason) != ("unavailable", "source_binding_missing")):
        raise ContractError(request_id=request_id)
    result.update(status=status, reason=reason)
    result["series"] = [_metric_series(row, result, request_id) for row in series]
    return result
