"""Local exact-job observation using the site's shared native projection."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import argparse
import os
import re
from typing import Mapping, TextIO

from sai_native_slurm import normalize_job_allocation, bind_job_topology, node_topology_command, select_job_visibility_item
from .errors import ConfigError, NotFoundError, UnavailableError
from .local_jobs import _item, _account_context
from .native_process import read_native_json, read_native_output
from .native_values import local_options, native_environment, native_header, native_user, invalid_native


@dataclass(frozen=True)
class NativeTopology:
    values: dict

    def as_dict(self) -> dict:
        return self.values


def read_local_job_topology(args: argparse.Namespace, *, environ: Mapping[str, str], stderr: TextIO | None = None) -> NativeTopology:
    timeout = local_options(args, command="jobs local")
    job_id = args.job_id
    if not isinstance(job_id, str) or re.fullmatch(r"[0-9]{1,20}(?:_[0-9]{1,20})?", job_id) is None:
        raise ConfigError("--job-id requires one numeric job ID or array task ID")
    numbers = [int(part) for part in job_id.split("_")]
    # A zero job ID asks scontrol for the whole queue. NO_VAL and INFINITE are reserved.
    if numbers[0] == 0 or any(number >= 0xfffffffe for number in numbers):
        raise ConfigError("--job-id is outside Slurm's numeric ID range")
    job_id = "_".join(str(number) for number in numbers)
    if any(getattr(args, key, None) not in (None, False) for key in
           ("accounts", "users", "partition", "qos", "states", "with_subaccounts", "limit")):
        raise ConfigError("--job-id cannot be combined with queue filters")
    env = native_environment(environ, filter_prefix="SQUEUE_")
    env = {key: value for key, value in env.items() if not key.startswith("SINFO_")}
    payload = read_native_json(["scontrol", "--local", "show", "job", job_id, "--json"], environ=env, timeout=timeout)
    cluster, warnings = native_header(payload)
    observed = datetime.now(timezone.utc).replace(microsecond=0)
    if not isinstance(payload.get("jobs"), list):
        raise invalid_native()
    if not payload["jobs"]:
        # scontrol can serialize a failed job RPC as an error-free empty list.
        ping = read_native_json(["scontrol", "--local", "--json", "ping"], environ=env, timeout=timeout)
        ping_cluster, _ = native_header(ping)
        controllers = ping.get("pings")
        if (ping_cluster != cluster or not isinstance(controllers, list) or not controllers
                or any(not isinstance(row, dict) or type(row.get("responding")) is not bool for row in controllers)):
            raise invalid_native()
        if not any(row["responding"] for row in controllers):
            raise UnavailableError("The Slurm controller is unreachable.", code="native_query_failed")
    if any(not isinstance(raw, dict) for raw in payload["jobs"]):
        raise invalid_native()
    selected = [chosen for raw in payload["jobs"] if (chosen := select_job_visibility_item(raw, job_id)) is not None]
    jobs = [(raw, _item(raw, observed=int(observed.timestamp()))) for raw in selected]
    jobs = [(raw, job) for raw, job in jobs if job.canonical_id == job_id]
    if not jobs:
        raise NotFoundError("Slurm returned no visible record for this job.")
    if len(jobs) != 1:
        raise invalid_native()
    raw, job = jobs[0]
    job, = _account_context((job,), association_ids=[raw.get("association_id")], cluster=cluster, environ=env,
                            timeout=timeout, stderr=stderr)
    try:
        allocation = normalize_job_allocation(raw)
        if allocation["status"] == "allocated":
            names = read_native_output(["scontrol", "show", "hostnames", allocation["node_list"]], environ=env,
                timeout=timeout, max_output_bytes=1024 * 1024, reject_stderr=True).decode("utf-8").splitlines()
            command = node_topology_command(names)
            if set(names) != {row["name"] for row in allocation["nodes"]}:
                allocation = {**allocation, "status": "unavailable", "nodes": None}
            else:
                nodes = read_native_json(command, environ=env, timeout=timeout)
                node_cluster, node_warnings = native_header(nodes)
                warnings += node_warnings
                if node_cluster != cluster:
                    raise ValueError("native cluster changed")
                allocation = bind_job_topology(raw, allocation, names, nodes)
    except (ValueError, UnicodeError) as exc:
        raise invalid_native() from exc
    result = {"schema_version": "native.job-allocation/v1", "source": "scontrol", "authority": "native",
        "cluster": cluster, "actor": {"user": native_user(), "uid": os.geteuid()}, "job": job.as_dict(),
        "observed_at": observed.isoformat().replace("+00:00", "Z"), "warning_count": warnings,
        "scheduler_states": allocation["scheduler_states"], "restart_count": allocation["restart_count"],
        "allocation": {key: allocation[key] for key in ("status", "nodes")}}
    if getattr(args, "with_interconnect", False):
        result["interconnect"] = local_interconnect(allocation["nodes"], cluster=cluster, env=env, timeout=timeout)
    return NativeTopology(result)


def local_interconnect(nodes, *, cluster: str, env: Mapping[str, str], timeout: float) -> dict:
    from sai_native_topology import join_interconnect
    try:
        return join_interconnect({"nodes": nodes}, cluster=cluster,
            read_node_state=lambda names: read_native_json(
                ["scontrol", "--local", "show", "node", ",".join(names), "--json"], environ=env, timeout=timeout))
    except (ValueError, KeyError, TypeError) as exc:
        raise invalid_native() from exc
