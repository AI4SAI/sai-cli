"""The public commands use the same scoped resource for every page and detail."""
import json
from io import StringIO
from urllib.parse import parse_qs, urlsplit

import pytest
from sai_cli.auth import TokenLease, TokenProvider
from sai_cli.cli import main

from test_job_observation_contracts import GPU, history, measurements, nodes
from test_site_transport import http_endpoint, invoke, profile


SELECTION = ["--evidence-kind", "event", "--evidence-id", "event-a", "--execution-start", "100"]


def test_follow_an_array_execution_using_only_the_portal_resource(tmp_path):
    page = history()
    page["scope_type"] = "org_account"
    final_page = {**page, "items": [], "next_cursor": None}
    samples = {**measurements(), "device_ref": GPU}
    expected = [page, final_page, nodes(), samples]
    with http_endpoint(lambda _call, index: (200, expected[index - 1])) as (origin, calls):
        config = profile(tmp_path, origin, origin)
        scope = ["--site", "example", "--workspace-key", "org:science", "--format", "json"]
        commands = [
            ["executions", "42_0", "--limit", "1"],
            ["executions", "42_0", "--limit", "1", "--cursor", page["next_cursor"]],
            ["execution-nodes", "42_0", *SELECTION],
            ["metrics", "42_0", *SELECTION, "--node-name", "compute-a", "--metric", "gpu.utilization",
             "--device-ref", GPU, "--after", "100", "--before", "180"],
        ]
        for command, payload in zip(commands, expected, strict=True):
            rc, out, err = invoke(config, tmp_path, ["jobs", *command, *scope])
            assert rc == 0, err
            assert json.loads(out) == payload
    route = "/v1/slurm/resource/jobs/42_0/executions"
    common = dict(site_id=["example"], cluster_id=["cluster-a"], scope_type=["org_account"],
                  workspace_key=["org:science"])
    assert [(urlsplit(c["path"]).path, parse_qs(urlsplit(c["path"]).query)) for c in calls] == [
        (route, {**common, "limit": ["1"]}),
        (route, {**common, "limit": ["1"], "cursor": [page["next_cursor"]]}),
        (route + "/event/event-a/nodes", {**common, "execution_start": ["100"]}),
        (route + "/event/event-a/metrics", {**common, "execution_start": ["100"], "node_name": ["compute-a"],
         "metric": ["gpu.utilization"], "device_ref": [GPU], "after": ["100"], "before": ["180"]}),
    ]
    assert all(c["method"] == "GET" and c["body"] is None and c["capability"] is None
               and c["bearer"] == "Bearer identity-session-token" for c in calls)


@pytest.mark.parametrize(("status", "detail", "code", "exit_code"), [
    (403, {"code": "identity_scope_denied", "message": "Identity session does not grant this scope"},
     "identity_scope_denied", 4),
    (403, "Identity account is not linked to this resource", "http_403", 4),
    (404, {"code": "job_execution_not_found", "message": "The evidence is no longer available"},
     "job_execution_not_found", 5),
    (409, {"code": "job_execution_nodes_changed", "message": "Node membership changed"},
     "job_execution_nodes_changed", 2),
])
def test_observation_error_retains_the_portal_status_code_and_reason(tmp_path, status, detail, code, exit_code):
    with http_endpoint(lambda *_: (status, {"detail": detail})) as (origin, calls):
        rc, out, err = invoke(profile(tmp_path, origin, origin), tmp_path,
                              ["jobs", "execution-nodes", "42_0", *SELECTION])
    error = json.loads(err)["error"]
    assert rc == exit_code and not out and len(calls) == 1
    assert (error["http_status"], error["code"]) == (status, code)
    assert error["message"] == (detail if isinstance(detail, str) else detail["message"])


def test_cached_session_keeps_the_server_reason_and_separate_login_action(tmp_path, monkeypatch):
    monkeypatch.setattr(TokenProvider, "get", lambda self: TokenLease("example-session", None, "cache"))
    detail = {"code": "identity_scope_denied", "message": "Identity session does not grant this scope"}
    with http_endpoint(lambda *_: (403, {"detail": detail})) as (origin, calls):
        out, err = StringIO(), StringIO()
        rc = main(["jobs", "executions", "42_0", "--site", "example", "--base-url", origin],
                  environ={"XDG_CONFIG_HOME": str(tmp_path)}, stdout=out, stderr=err)
    error = json.loads(err.getvalue())["error"]
    assert rc == 4 and not out.getvalue() and len(calls) == 1
    assert (error["http_status"], error["code"], error["message"]) == (403, detail["code"], detail["message"])
    assert error["recovery"]["argv"][:6] == ["sai", "auth", "login", "--for", "jobs", "executions"]
