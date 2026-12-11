"""Consumer tests for the Portal's three recorded-execution response contracts."""
import pytest

from sai_cli.errors import ContractError
from sai_cli.job_observations import parse_execution_nodes, parse_executions, parse_metrics


GPU = "GPU-01234567-89ab-cdef-0123-456789ABCDEF"
EXECUTION = dict(site_id="example", cluster_id="cluster-a", job_id="42_0", evidence_kind="event",
                 evidence_id="event-a", execution_start=100)
HISTORY = dict(site_id="example", cluster_id="cluster-a", scope_type="self", job_id="42_0", limit=1)


def history():
    return {
        "schema_version": "jobs.executions/v1", "source": "slurm_accounting", "coverage": "recorded_executions",
        "site_id": "example", "cluster_id": "cluster-a", "scope_type": "self", "next_cursor": "WyJhIl0",
        "items": [{"snapshot_id": "snapshot-a", "db_index": "18446744073709551615",
                   "evidence": {"kind": "event", "id": "event-a"}, "sluid": "s0000000000042",
                   "job_id": "42", "array_task_id": "0", "slurm_account": "research", "slurm_user": "reader",
                   "partition": None, "state": "RUNNING", "submit_time": None, "start_time": "2020-01-01T00:00:00Z",
                   "end_time": None, "node_list": "compute-[a,b]", "alloc_tres": "cpu=2,gres/gpu=1",
                   "observed_at": "2020-01-01T01:00:00.100000Z", "node_membership_changed": False}],
    }


def nodes():
    return {"schema_version": "jobs.execution-nodes/v1", **EXECUTION, "execution_until": 180, "received_at": 181,
            "node_list": "compute-[a,b]", "nodes": ["compute-a", "compute-b"], "gpu_devices": []}


def measurements():
    return {"schema_version": "jobs.metrics/v1", **EXECUTION, "execution_until": 180, "received_at": 181,
            "scope": "allocated_device", "metric": "gpu.utilization", "node_name": "compute-a",
            "device_ref": None, "after": 100, "before": 180, "status": "partial", "reason": "coverage_unknown",
            "series": [{"resource": GPU, "unit": "%", "after": 102, "before": 165, "sample_interval_seconds": 3,
                        "bucket_seconds": 5, "virtual_points": True, "points": [[106, 0], [111, None], [116, 4.25]]}]}


def parse_samples(data, **options):
    return parse_metrics(data, **EXECUTION, node_name="compute-a", metric=data["metric"], request_id="req", **options)


def test_history_keeps_native_unsigned_identity_array_zero_cursor_and_nullable_evidence():
    expected = history()
    assert parse_executions(expected, **HISTORY, request_id="req") == expected
    expected["next_cursor"] = None
    row = expected["items"][0]
    for field in ("db_index", "sluid", "state", "node_list", "alloc_tres", "observed_at"):
        row[field] = None
    assert parse_executions(expected, **HISTORY, request_id="req") == expected


@pytest.mark.parametrize(("field", "value"), [("db_index", 2**64 - 1), ("db_index", "18446744073709551616"),
    ("array_task_id", 0), ("array_task_id", None), ("job_id", "42_0"), ("evidence", {"id": "event-a"}),
    ("start_time", "not-a-time"), ("slurm_user", "bad\x1bname"), ("node_membership_changed", 1)])
def test_history_rejects_invalid_or_misbound_execution(field, value):
    data = history()
    data["items"][0][field] = value
    with pytest.raises(ContractError):
        parse_executions(data, **HISTORY, request_id="req")


def test_nodes_are_only_allocation_and_checked_against_requested_execution():
    data = nodes()
    assert parse_execution_nodes(data, **EXECUTION, request_id="req") == data
    for mismatch in ({"job_id": "42"}, {"evidence_id": "event-b"}, {"execution_start": 101},
                     {"received_at": 177}, {"nodes": ["compute-a", "compute-a"]}, {"nodes": [False]}):
        with pytest.raises(ContractError):
            parse_execution_nodes({**data, **mismatch}, **EXECUTION, request_id="req")


def test_metric_series_preserves_samples_and_distinct_source_windows():
    data = measurements()
    data["series"].append({**data["series"][0], "after": 170, "before": 180, "points": [[175, 6]]})
    assert parse_samples(data, after=1, before=300) == data
    data.update(status="unavailable", reason="source_binding_missing", series=[], device_ref=None)
    assert parse_samples(data) == data


@pytest.mark.parametrize(("metric", "unit"), [
    ("gpu.utilization", "%"), ("gpu.memory", "MiB"), ("gpu.power", "W"), ("gpu.temperature", "\u00b0C"),
])
def test_fixed_gpu_units_and_complete_samples(metric, unit):
    data = measurements()
    data.update(status="available", reason=None, metric=metric, device_ref=GPU)
    row = data["series"][0]
    row.update(after=100, before=180, unit=unit, points=[[t, 0] for t in range(104, 180, 5)])
    assert parse_samples(data, device_ref=GPU) == data
    row["unit"] = "Hz"
    with pytest.raises(ContractError):
        parse_samples(data, device_ref=GPU)


def test_missing_samples_need_a_coverage_reason():
    data = measurements()
    data.update(status="available", reason=None)
    with pytest.raises(ContractError):
        parse_samples(data)
    data["series"][0]["points"] = [[106, None], [111, None]]
    data.update(status="partial", reason="no_samples")
    assert parse_samples(data) == data


@pytest.mark.parametrize("changes", [
    {"resource": "GPU-01234567"}, {"bucket_seconds": True}, {"sample_interval_seconds": 0},
    {"virtual_points": 1}, {"after": 99}, {"points": [[105, 0]]}, {"points": [[106, 1], [106, 2]]},
    {"points": [[165, 12]]}, {"points": [[106, float("nan")]]}, {"points": [[106, False]]},
    {"unit": "\x1b[2J"},
])
def test_metric_series_rejects_invalid_or_out_of_window_samples(changes):
    data = measurements()
    data["series"][0].update(changes)
    with pytest.raises(ContractError):
        parse_samples(data)


def test_metric_status_reason_scope_and_requested_device_must_match():
    data = measurements()
    for changes in ({"device_ref": GPU}, {"site_id": "elsewhere"}, {"scope": "job_cgroup"}, {"after": 102},
                    {"status": "available"}, {"status": "unavailable"}, {"reason": None}, {"reason": {"raw": True}}):
        with pytest.raises(ContractError):
            parse_samples({**data, **changes})
    with pytest.raises(ContractError):
        parse_samples({**data, "metric": "job.memory.ram", "scope": "job_cgroup"})


def test_unknown_server_fields_stay_out_of_validated_dtos():
    data = measurements()
    data["additional"] = "internal"
    data["series"][0]["additional"] = "internal"
    assert parse_samples(data) == measurements()
