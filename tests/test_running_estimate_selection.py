from copy import deepcopy
from io import StringIO
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from sai_cli.cli import main
from sai_cli.errors import ContractError
from sai_cli.transport import JsonTransport
from test_site_transport import http_endpoint


def call(origin, tmp_path, *options):
    out, err = StringIO(), StringIO()
    status = main(["jobs", "cost", "--site", "site-a", "--base-url", origin, *options],
                  environ={"SAI_TOKEN": "synthetic", "XDG_CONFIG_HOME": str(tmp_path),
                           "SAI_REQUIRE_SITE_CAPABILITY": "0"}, stdout=out, stderr=err)
    return status, out.getvalue(), err.getvalue()


def test_complete_snapshot_sorts_precisely_and_keeps_equal_rows_in_source_order(tmp_path, running_estimate_payload):
    snapshot = running_estimate_payload
    base = snapshot["items"][0]
    rows = []
    for job, cash, hours in [
        ("41", "0.00000000", "0.00000000"),
        ("42_0", "9007199254740993.00000001", None),
        ("43", "9007199254740993.00000002", "0.00000001"),
        ("44", "9007199254740993.00000001", "0.00000001"),
        ("42_1", None, "2.00000000"),
    ]:
        row = {**deepcopy(base), "job_id_raw": job, "cash_before_credit_cny": cash, "physical_gpu_hours": hours}
        if cash is None:
            row.update(estimate_status="partial", uncertainty=["cash_price_restricted"], gross_cny="9999999999999999.00000000")
        rows.append(row)
    snapshot.update(items=rows, count=len(rows))
    cases = [
        ([], ["41", "42_0", "43", "44", "42_1"]),
        (["--sort", "effective-estimate"], ["43", "42_0", "44", "41", "42_1"]),
        (["--sort", "physical-gpu-hours"], ["42_1", "43", "44", "41", "42_0"]),
        (["--job-id", "42_0"], ["42_0"]),
        (["--job-id", "42"], []),
    ]
    with http_endpoint(lambda *_: (200, snapshot)) as (origin, calls):
        for options, expected in cases:
            rc, out, err = call(origin, tmp_path, *options)
            assert rc == 0, err
            data = json.loads(out)
            assert data["count"] == len(expected) and data["etag"] == snapshot["etag"]
            assert [row["job_id_raw"] for row in data["items"]] == expected
    assert len(calls) == len(cases)
    for request in calls:
        path = urlsplit(request["path"])
        assert request["method"] == "GET" and path.path == "/v1/billing/running-estimates"
        assert not {"limit", "cursor", "job_id", "sort"} & parse_qs(path.query).keys()


def test_snapshot_is_fully_bound_before_financial_job_filter(tmp_path, running_estimate_payload):
    running_estimate_payload["items"][-1]["slurm_user"] = "another-owner"
    with http_endpoint(lambda *_: (200, running_estimate_payload)) as (origin, calls):
        rc, out, err = call(origin, tmp_path, "--job-id", "12345")
    assert rc == 7 and not out and json.loads(err)["error"]["code"] == "contract_invalid"
    assert len(calls) == 1


def test_only_complete_financial_snapshots_use_the_larger_response_bound(tmp_path, running_estimate_payload):
    payload = {**running_estimate_payload, "extra": "x" * (4 * 1024 * 1024)}
    with http_endpoint(lambda *_: (200, payload)) as (origin, _):
        rc, out, err = call(origin, tmp_path, "--sort", "effective-estimate")
        assert rc == 0 and json.loads(out)["count"] == 3, err
        with pytest.raises(ContractError, match="too large"):
            JsonTransport(base_url=origin, timeout_seconds=5).request("GET", "/ordinary")
        payload["extra"] *= 4
        rc, out, err = call(origin, tmp_path, "--job-id", "12345")
        assert rc == 7 and not out and "too large" in json.loads(err)["error"]["message"]
