"""Text views for validated execution history and metric responses."""

from datetime import datetime
from math import ceil
from statistics import mean


def _value(value: object) -> str:
    return "-" if value is None else str(value)


def render_job_executions(payload: dict) -> str:
    lines = [f"Site: {payload['site_id']}  Cluster: {payload['cluster_id']}  Scope: {payload['scope_type']}",
             f"Coverage: {payload['coverage']}"]
    for row in payload['items']:
        job = row['job_id']
        if row['array_task_id'] is not None:
            job += f"_{row['array_task_id']}"
        start = row['start_time']
        # The observation endpoints bind the first whole second in the execution.
        start_sec = ceil(datetime.fromisoformat(start).timestamp()) if start is not None else None
        evidence = row['evidence']
        nodes = _value(row['node_list'])
        if row['node_membership_changed']:
            nodes += ' (membership changed)'
        lines.extend((
            f"Job: {job}  State: {_value(row['state'])}  Nodes: {nodes}",
            f"  Start: {_value(start)}  End: {_value(row['end_time'])}  Observed: {_value(row['observed_at'])}",
            f"  DB index: {_value(row['db_index'])}  SLUID: {_value(row['sluid'])}",
            f"  Evidence: {evidence['kind']} {evidence['id']}  Execution start (epoch s): {_value(start_sec)}",
        ))
    if not payload['items']:
        lines.append('No recorded executions in this scope.')
    if payload['next_cursor'] is not None:
        lines.append(f"Next cursor: {payload['next_cursor']}")
    return '\n'.join(lines) + '\n'


def _execution_header(payload: dict) -> list[str]:
    return [
        f"Site: {payload['site_id']}  Cluster: {payload['cluster_id']}  Job: {payload['job_id']}",
        f"Evidence: {payload['evidence_kind']} {payload['evidence_id']}  "
        f"Execution (epoch s): [{payload['execution_start']}, {payload['execution_until']})",
    ]


def render_job_execution_nodes(payload: dict) -> str:
    return '\n'.join([*_execution_header(payload), f"Received (epoch s): {payload['received_at']}",
                      f"Nodes ({len(payload['nodes'])}):", *payload['nodes']]) + '\n'


def render_job_metrics(payload: dict, *, points: bool = False) -> str:
    status = payload['status']
    if payload['reason'] is not None:
        status += f" ({payload['reason']})"
    lines = [*_execution_header(payload),
             f"{payload['metric']}  Scope: {payload['scope']}  Node: {payload['node_name']}",
             f"Window (epoch s): [{payload['after']}, {payload['before']})  Received: {payload['received_at']}",
             f"Status: {status}"]
    if payload['device_ref'] is not None:
        lines.append(f"Selected device: {payload['device_ref']}")
    for series in payload['series']:
        samples = series['points']
        values = [value for _, value in samples if value is not None]
        lines.append(f"{series['resource']} ({series['unit']})  [{series['after']}, {series['before']})  "
                     f"sample={series['sample_interval_seconds']}s  bucket={series['bucket_seconds']}s  "
                     f"virtual={str(series['virtual_points']).lower()}")
        summary = f"  Returned buckets: values={len(values)}  nulls={len(samples) - len(values)}  zeros={values.count(0)}"
        if values:
            last_time, last_value = next(point for point in reversed(samples) if point[1] is not None)
            summary += (f"  min={min(values)}  mean={mean(values):.6g}  max={max(values)}"
                        f"  last={last_value} at {last_time}")
        lines.append(summary)
        if points:
            lines.append('  Bucket end (epoch s)  Value')
            lines.extend(f"  {time}  {'null' if value is None else value}" for time, value in samples)
    return '\n'.join(lines) + '\n'
