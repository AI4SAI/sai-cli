from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from io import StringIO
import json
import os
from pathlib import Path
import platform
import pwd
import sys

import pytest

from sai_cli.cli import main
from sai_cli.local_jobs import _item


def number(value, *, present=True, infinite=False):
    return {"set": present, "infinite": infinite, "number": value}


@pytest.fixture
def native_job():
    return {
        "job_id": 42, "array_job_id": number(0), "array_task_id": number(0, present=False),
        "array_task_string": "", "name": "simulation", "user_name": pwd.getpwuid(os.geteuid()).pw_name,
        "account": "research", "job_state": ["RUNNING"], "priority": number(100),
        "partition": "gpu-standard", "qos": "normal", "node_count": number(2),
        "cpus": number(16), "tasks": number(8), "nodes": "compute-[a,b]", "state_reason": "None",
        "submit_time": number(1790000000), "start_time": number(1790000020),
        "end_time": number(1890000000), "suspend_time": number(0), "pre_sus_time": number(0),
        "tres_per_node": "gres/gpu:example:2", "memory_per_tres": "gpu:15360",
        "memory_per_cpu": number(0, present=False), "memory_per_node": number(15360),
        "command": "private executable", "environment": ["PRIVATE=value"],
        "standard_output": "/private/output", "current_working_directory": "/private/work",
    }


@pytest.fixture
def native_client(tmp_path, native_job):
    binary = tmp_path / "squeue"
    binary.write_text(f"#!{sys.executable}\n" + '''
import json, os, sys, time
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print(os.environ["NATIVE_SQUEUE_VERSION"])
    raise SystemExit()
Path(os.environ["NATIVE_CALL"]).write_text(json.dumps({
    "argv": sys.argv[1:], "uid": os.geteuid(), "stdin_eof": sys.stdin.read() == "",
    "sai_token_present": "SAI_TOKEN" in os.environ,
    "squeue_users_present": "SQUEUE_USERS" in os.environ,
    "slurm_conf": os.environ.get("SLURM_CONF"),
}))
mode = os.environ.get("NATIVE_SCENARIO", "valid")
if mode == "timeout":
    time.sleep(5)
elif mode == "failure":
    print("provider-private-detail", file=sys.stderr)
    raise SystemExit(1)
elif mode == "oversize":
    sys.stdout.write('{"jobs":[{"environment":"' + "x" * 1000000 + '"}]}')
elif mode == "large":
    payload = json.loads(Path(os.environ["NATIVE_PAYLOAD"]).read_text())
    job = payload.pop("jobs")[0]
    job["standard_output"] = "x" * 6144
    sys.stdout.write('{"jobs":[')
    for job_id in range(1, 6002):
        job["job_id"] = job_id
        sys.stdout.write(("," if job_id > 1 else "") + json.dumps(job))
    sys.stdout.write("]," + json.dumps(payload)[1:])
elif mode == "malformed":
    print("provider-private-detail")
else:
    print(Path(os.environ["NATIVE_PAYLOAD"]).read_text())
''')
    binary.chmod(0o755)
    payload_path = tmp_path / "payload.json"
    payload = {"meta": {"slurm": {"cluster": "cluster-a"}}, "errors": [], "warnings": [], "jobs": [native_job]}
    payload_path.write_text(json.dumps(payload))
    env = {"PATH": str(tmp_path), "NATIVE_PAYLOAD": str(payload_path), "NATIVE_CALL": str(tmp_path / "called.json"),
           "SAI_MANAGED_LOGIN_NODE": "1", "SAI_CONFIG": str(tmp_path / "absent-config"),
           "SAI_TOKEN": "test-token", "SAI_BASE_URL": "http://invalid.invalid", "SQUEUE_USERS": "someone-else",
           "USER": "someone-else", "LOGNAME": "someone-else", "SLURM_CONF": "native-slurm.conf"}
    return env, payload_path, payload


def invoke(env, *args):
    output, errors = StringIO(), StringIO()
    code = main(list(args), environ=env, stdout=output, stderr=errors)
    return code, output.getvalue(), errors.getvalue()


def test_local_read_has_no_http_config_or_auth_dependency(native_client, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("local read reached the remote stack")
    monkeypatch.setattr("sai_cli.config.resolve_settings", forbidden)
    monkeypatch.setattr("sai_cli.cli._build_transport", forbidden)
    monkeypatch.setattr("sai_cli.cli._build_oidc_client", forbidden)
    env, _, _ = native_client
    code, output, errors = invoke(env, "jobs", "local")
    assert code == 0 and not errors
    result = json.loads(output)
    who = pwd.getpwuid(os.geteuid()).pw_name
    assert result["actor"] == {"uid": os.geteuid(), "user": who}
    assert result["authority"] == "native" and result["schema_version"] == "native.jobs/v1"
    assert result["filters"]["users"] == who
    call = json.loads(Path(env["NATIVE_CALL"]).read_text())
    assert call["argv"] == ["--json", "--local", f"--user={who}"]
    assert call["stdin_eof"] and call["uid"] == os.geteuid()
    assert not call["sai_token_present"] and not call["squeue_users_present"]
    assert call["slurm_conf"] == "native-slurm.conf"
    assert "private" not in output and "environment" not in output


def test_native_gpu_memory_and_unlimited_priority(native_client):
    env, path, payload = native_client
    requested, defaulted = payload["jobs"][0], deepcopy(payload["jobs"][0])
    requested.update(memory_per_tres="gres/gpu:4096", priority="Infinity")
    defaulted.update(job_id=43, memory_per_tres="gpu:8192", priority=number(0, infinite=True))
    payload["jobs"].append(defaulted)
    path.write_text(json.dumps(payload))

    code, output, errors = invoke(env, "jobs", "local")
    assert code == 0, errors
    rows = {r["job_id"]: (r["mem_per_unit"], r["priority"]) for r in json.loads(output)["items"]}
    assert rows == {"42": ("4G/GPU", None), "43": ("8G/GPU", None)}


def test_pending_jobs_with_no_submit_time_or_memory_leave_both_unknown(native_client):
    env, path, payload = native_client
    job = payload["jobs"][0]
    job.update(job_state=["PENDING"], submit_time=number(0), memory_per_tres="",
               memory_per_node=number(0, present=False))
    payload["jobs"] = [{**job, "job_id": idx, "memory_per_cpu": number(masked)}
                       for idx, masked in enumerate((2**63 - 2, 2**63 - 1), 1)]
    path.write_text(json.dumps(payload))

    code, output, errors = invoke(env, "jobs", "local")
    assert code == 0, errors
    rows = json.loads(output)["items"]
    assert [(r["submit_time"], r["run_wait_seconds"], r["mem_per_unit"]) for r in rows] == [
        (None, None, None), (None, None, None),
    ]


def test_queue_selects_only_the_matching_installed_companion(native_client, tmp_path, monkeypatch):
    env, _, payload = native_client
    monkeypatch.setattr("sai_cli.local_jobs.__file__", str(tmp_path / "src/sai_cli/local_jobs.py"))
    for release, job_id in (("25.11", 2511), ("26.11", 2611)):
        binary = tmp_path / "libexec" / platform.machine() / release / "sai-slurm-jobs"
        binary.parent.mkdir(parents=True)
        job = {**payload["jobs"][0], "job_id": job_id, "user_id": os.geteuid()}
        document = json.dumps({**payload, "jobs": [job]})
        binary.write_text(f"#!{sys.executable}\nprint({document!r})\n")
        binary.chmod(0o755)

    for version, expected in (("25.11.9", "2511"), ("26.11.0-1", "2611"), ("26.05.6", "42")):
        code, output, errors = invoke({**env, "NATIVE_SQUEUE_VERSION": f"slurm {version}"}, "jobs", "local")
        assert code == 0, errors
        assert json.loads(output)["items"][0]["job_id"] == expected


@pytest.mark.parametrize("arguments,expected", [
    (["-A", "research"], ["--account=research"]),
    (["--accounts", "research,other", "-q", "normal"], ["--account=research,other", "--qos=normal"]),
    (["-p", "gpu-standard", "-t", "PD,R"], ["--partition=gpu-standard", "--states=PD,R"]),
    (["--user", "*"], []),
    (["-u", "alice", "-A", "research"], ["--user=alice", "--account=research"]),
    (["--status", "ST"], ["--states=ST"]),
])
def test_native_alias_filter_semantics(native_client, arguments, expected):
    env, _, _ = native_client
    assert invoke(env, "jobs", "local", *arguments)[0] == 0
    call = json.loads(Path(env["NATIVE_CALL"]).read_text())
    assert call["argv"] == ["--json", "--local", *expected]


def test_all_jobs_table_returns_every_job_above_the_old_capture_limit(native_client):
    env, _, _ = native_client
    env["NATIVE_SCENARIO"] = "large"
    code, table, errors = invoke(env, "jobs", "local", "--format", "table", "--user", "*")
    assert code == 0 and not errors
    ids = [int(fields[0]) for fields in map(str.split, table.splitlines()) if fields and fields[0].isdecimal()]
    assert sorted(ids) == list(range(1, 6002))


def test_job_stream_handles_split_utf8_and_rejects_incomplete_observations(native_job):
    from sai_cli.errors import ContractError
    from sai_cli.native_job_stream import read_job_document

    native_job["name"] = "run \N{GREEK SMALL LETTER PI}, { \"jobs\": [] }"
    payload = {"jobs": [native_job], "version": 1.25e20, "meta": {"slurm": {"cluster": "cluster-a"}},
               "warnings": [], "errors": []}
    data = json.dumps(payload, ensure_ascii=False).encode()
    rows = []
    assert read_job_document((data[i:i+1] for i in range(len(data))), rows.append,
                             max_record_bytes=65536) == ("cluster-a", 0)
    assert rows == [native_job]
    for broken in (data[:-1], data + b"!", data[:-1] + b',"jobs":[]}', data.replace(b'}],', b'},],', 1)):
        with pytest.raises(ContractError):
            read_job_document([broken], lambda row: None, max_record_bytes=65536)


def test_arguments_are_data_not_shell_source(native_client, tmp_path):
    env, _, _ = native_client
    marker = tmp_path / "must-not-exist"
    value = f"research; touch {marker}"
    assert invoke(env, "jobs", "local", "-A", value)[0] == 0
    assert not marker.exists()
    assert json.loads(Path(env["NATIVE_CALL"]).read_text())["argv"][-1] == "--account=" + value


@pytest.mark.parametrize("options", [["--timeout", "1", "jobs", "local"], ["jobs", "local", "--timeout", "1"]])
def test_native_timeout_supported_before_command_and_after_leaf(native_client, options):
    assert invoke(native_client[0], *options)[0] == 0


@pytest.mark.parametrize("options", [
    ["--site", "site-b", "jobs", "local"], ["--base-url", "https://example.invalid", "jobs", "local"],
    ["--profile", "remote", "jobs", "local"], ["--cluster", "cluster-b", "jobs", "local"],
    ["jobs", "local", "--timeout", "nan"], ["jobs", "local", "--timeout", "0"],
    ["jobs", "local", "--limit", "0"], ["jobs", "local", "-u", ""], ["jobs", "local", "-A", "bad\nvalue"],
])
def test_conflicting_or_invalid_intent_fails_before_native_execution(native_client, options):
    env, _, _ = native_client
    code, output, errors = invoke(env, *options)
    assert code == 2 and not output and json.loads(errors)["error"]["code"] == "configuration_invalid"
    assert not Path(env["NATIVE_CALL"]).exists()


@pytest.mark.parametrize("mode,expected_code,exit_code", [
    ("failure", "native_query_failed", 6), ("malformed", "native_response_invalid", 7),
    ("timeout", "native_query_timeout", 6), ("oversize", "native_response_too_large", 6),
])
def test_native_failures_never_become_empty_success_or_leak_stderr(native_client, monkeypatch, mode, expected_code, exit_code):
    env, _, _ = native_client
    env["NATIVE_SCENARIO"] = mode
    monkeypatch.setattr("sai_cli.native_process.MAX_NATIVE_BYTES", 65536)
    code, output, errors = invoke(env, "jobs", "local", "--timeout", "0.1" if mode == "timeout" else "2")
    assert code == exit_code and not output
    assert json.loads(errors)["error"]["code"] == expected_code
    assert "provider-private-detail" not in errors


def test_missing_native_client_does_not_contact_portal(native_client):
    env, _, _ = native_client
    Path(env["PATH"], "squeue").unlink()
    code, output, errors = invoke(env, "jobs", "local")
    assert code == 6 and not output
    assert json.loads(errors)["error"]["code"] == "native_client_unavailable"


@pytest.mark.parametrize("invalid", [True, -1, "12", {"set": "yes", "infinite": False, "number": 2}])
def test_malformed_row_is_not_silently_dropped(native_client, invalid):
    env, path, payload = native_client
    bad = deepcopy(payload["jobs"][0])
    bad["cpus"] = invalid
    payload["jobs"].append(bad)
    path.write_text(json.dumps(payload))
    code, output, errors = invoke(env, "jobs", "local")
    assert code == 7 and not output and json.loads(errors)["error"]["code"] == "native_response_invalid"


def test_empty_native_queue_is_success_only_when_source_has_no_errors(native_client):
    env, path, payload = native_client
    payload["jobs"] = []
    path.write_text(json.dumps(payload))
    code, output, errors = invoke(env, "jobs", "local")
    assert code == 0 and not errors and json.loads(output)["items"] == []
    payload["errors"] = [{"description": "provider-private-detail"}]
    path.write_text(json.dumps(payload))
    code, output, errors = invoke(env, "jobs", "local")
    assert code == 6 and not output and "provider-private-detail" not in errors


def test_native_array_zero_pending_forecast_and_suspension(native_job):
    native_job.update(array_job_id=number(40), array_task_id=number(0))
    assert _item(native_job, observed=1790000120).canonical_id == "40_0"
    native_job.update(job_state=["PENDING"], start_time=number(1890000000))
    pending = _item(native_job, observed=1790000120).values
    assert pending["start_time"] is None and pending["elapsed_seconds"] is None
    assert pending["run_wait_seconds"] == 120 and pending["slots"] == 8
    native_job.update(job_state=["SUSPENDED"], start_time=number(1790000020),
                      suspend_time=number(1790000060), pre_sus_time=number(40))
    assert _item(native_job, observed=1790000120).values["elapsed_seconds"] == 40
    native_job["job_state"] = ["RUNNING"]
    assert _item(native_job, observed=1790000120).values["elapsed_seconds"] == 100


def test_native_resource_units_and_unknown_values(native_job):
    row = _item(native_job, observed=1790000120).values
    assert row["mem_per_unit"] == "15G/GPU" and row["gpus_per_node"] == 2
    native_job.update(tres_per_node="gres/gpu:type-a:2,gres/gpu:type-b:1", memory_per_tres="")
    assert _item(native_job, observed=1790000120).values["gpus_per_node"] == 3
    native_job["tres_per_node"] = "gres/gpu:3,gres/gpu:type-a:2,gres/gpu:type-b:1"
    assert _item(native_job, observed=1790000120).values["gpus_per_node"] == 3
    native_job.update(tres_per_node="gres/mps:100", cpus=number(0, present=False),
                      memory_per_node=number(0, infinite=True), account=None, user_name=None)
    row = _item(native_job, observed=1790000120).values
    assert row["gpus_per_node"] is None and row["mem_per_unit"] is None and row["slots"] is None
    assert row["slurm_account"] is None and row["slurm_user"] is None


def test_human_and_json_share_projection_without_terminal_control_sequences(native_client):
    env, path, payload = native_client
    payload["jobs"][0].update(job_state=["STOPPED"], name="long-name\x1b[31m\nnext")
    path.write_text(json.dumps(payload))
    code, raw, _ = invoke(env, "jobs", "local")
    code_table, table, errors = invoke(env, "jobs", "local", "--format", "table")
    assert code == code_table == 0 and not errors
    row = json.loads(raw)["items"][0]
    assert row["state"] == "STOPPED" and "\\x1b" in row["name"]
    assert "\x1b" not in table and "STOPPED" in table and "simulation" not in table
    local_start = datetime.fromisoformat(row['start_time']).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    assert local_start in table and row['start_time'].endswith('Z')


def test_explicit_limit_is_reported_not_a_complete_queue(native_client):
    env, path, payload = native_client
    second = deepcopy(payload["jobs"][0])
    second["job_id"] = 43
    payload["jobs"].append(second)
    path.write_text(json.dumps(payload))
    code, raw, _ = invoke(env, "jobs", "local", "--limit", "1")
    assert code == 0 and json.loads(raw)["has_more"] and json.loads(raw)["count"] == 1
    assert "More jobs matched" in invoke(env, "jobs", "local", "--limit", "1", "--format", "table")[1]


def test_current_account_reason_uses_one_native_association_read_after_limit(native_client, tmp_path):
    from test_compute_restrictions import encoded
    env, source, payload = native_client
    job = payload['jobs'][0]
    job.update(job_state=['PENDING'], state_reason='AssocGrpJobsLimit', association_id=47)
    payload['jobs'].append({**job, 'job_id': 43, 'association_id': 99})
    source.write_text(json.dumps(payload))
    rows = tmp_path / 'associations.json'
    call = tmp_path / 'association-calls.jsonl'
    binary = tmp_path / 'sacctmgr'
    binary.write_text(f'#!{sys.executable}\n' + f'''
import json,sys
from pathlib import Path
with Path({str(call)!r}).open('a') as out:out.write(json.dumps(sys.argv[1:])+'\\n')
print(Path({str(rows)!r}).read_text())
''')
    binary.chmod(0o755)
    association = {'id': 47, 'cluster': 'cluster-a', 'account': 'research', 'user': job['user_name'],
        'partition': '', 'lineage': f"/org-a/research/0-{job['user_name']}/"}
    for reason in ('arrears', 'admin_blocked', None):
        association['comment'] = encoded('private note', reason, account='org-a', leaf='research', user=job['user_name'])
        rows.write_text(json.dumps({'associations': [association], 'errors': []}))
        code, output, errors = invoke(env, 'jobs', 'local', '--limit', '1')
        assert code == 0 and not errors
        item = json.loads(output)['items'][0]
        assert item.get('account_restriction', {}).get('code') == reason
        assert all(value not in output for value in ('private note', 'association_id', 'owner_ref'))
    calls = [json.loads(line) for line in call.read_text().splitlines()]
    assert len(calls) == 3 and all(argv[-2:] == ['Ids=47', 'WOPLimits'] for argv in calls)
    rows.write_text('{invalid-private-data')
    code, output, errors = invoke(env, 'jobs', 'local', '--limit', '1')
    assert code == 0 and 'account_restriction' not in json.loads(output)['items'][0]
    assert 'account_restrictions_unavailable' in errors and 'private-data' not in errors
