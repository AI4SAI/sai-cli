"""Read a selected Slurm execution through the Portal resource endpoints."""
from __future__ import annotations

import re
from urllib.parse import quote

from .errors import ConfigError
from .job_observations import (
    EVIDENCE_ID_RE, GPU_DEVICE_RE, JOB_METRICS, JOB_SELECTOR_RE, NODE_NAME_RE,
    parse_execution_nodes, parse_executions, parse_metrics,
)


def read_observation(get, operation, job_id, query, *, cursor=None, evidence_kind=None,
                     evidence_id=None, execution_start=None, metric=None, node_name=None,
                     device_ref=None, after=None, before=None):
    query = query.validated(detail=True)
    if not isinstance(job_id, str) or not JOB_SELECTOR_RE.fullmatch(job_id):
        raise ConfigError("use a numeric job ID or a complete array task ID")
    params = query.scope_parameters()
    binding = dict(site_id=query.site_id, cluster_id=query.cluster_id, job_id=job_id)
    path = f"/v1/slurm/resource/jobs/{job_id}/executions"
    if operation == "executions":
        if cursor is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", cursor):
            raise ConfigError("use the cursor returned by the previous executions page")
        response = get(path, query={**params, "limit": query.limit, "cursor": cursor})
        return parse_executions(response.payload, **binding, scope_type=params["scope_type"],
                                limit=query.limit, request_id=response.request_id)

    if evidence_kind not in {"snapshot", "event"} or not isinstance(evidence_id, str) or not EVIDENCE_ID_RE.fullmatch(evidence_id):
        raise ConfigError("select an evidence kind and ID from jobs executions")
    if type(execution_start) is not int or execution_start < 1:
        raise ConfigError("--execution-start must be a positive epoch second")
    path += f"/{evidence_kind}/{quote(evidence_id, safe='')}"
    binding.update(evidence_kind=evidence_kind, evidence_id=evidence_id, execution_start=execution_start)
    params["execution_start"] = execution_start
    if operation == "execution-nodes":
        response = get(path + "/nodes", query=params)
        return parse_execution_nodes(response.payload, **binding, request_id=response.request_id)

    if operation != "metrics":
        raise ConfigError("unknown job observation operation")
    if metric not in JOB_METRICS or not isinstance(node_name, str) or not NODE_NAME_RE.fullmatch(node_name):
        raise ConfigError("select an observation metric and a node from jobs execution-nodes")
    if device_ref is not None and (not GPU_DEVICE_RE.fullmatch(device_ref) or not metric.startswith("gpu.")):
        raise ConfigError("--device-ref selects one full GPU UUID for a GPU metric")
    if after is not None and before is not None and after >= before:
        raise ConfigError("--before must be later than --after")
    selector = dict(node_name=node_name, metric=metric, device_ref=device_ref, after=after, before=before)
    response = get(path + "/metrics", query={**params, **selector})
    return parse_metrics(response.payload, **binding, **selector, request_id=response.request_id)
