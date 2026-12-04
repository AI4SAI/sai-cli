"""Terminal cancellation preserves the original management intent and its readback."""
from io import StringIO
import json
import os
import signal
import subprocess
import threading

import pytest

from sai_cli.cli import main
from test_default_account import acceptance
from test_invitations import sample as invitation_sample
from test_project_compute import sample as project_sample
from test_project_invitation import invite_args, sample as sent_invitation_sample
from test_recovery_actions import _environment, _run
from test_site_transport import http_endpoint


pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX CLI signal contract")


def interrupt_cli(command, env, cwd, recorded, release):
    process = subprocess.Popen(command, env=env, cwd=cwd, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert recorded.wait(5), "the local service did not receive the request"
        process.send_signal(signal.SIGINT)
        output, error = process.communicate(timeout=5)
    finally:
        release.set()
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)
    assert process.returncode == 130, error
    assert output == "" and "test-interrupted-user" not in error
    failure = json.loads(error)["error"]
    assert failure["code"] == "interrupted"
    return failure


@pytest.fixture
def cli_env(tmp_path):
    return {**_environment(tmp_path), "SAI_TOKEN": "test-interrupted-user"}


def test_interrupted_default_change_replays_original_intent_without_reapplying_later_value(tmp_path, cli_env):
    recorded, release = threading.Event(), threading.Event()
    current, accepted, changes = [None], {}, []

    def reply(call, _):
        assert call["method"] == "PUT" and call["path"] == "/v1/account/cli/defaults"
        assert call["body"] == {"account_id": "account-research", "expected_account_id": None}
        key = call["idempotency_key"]
        if key not in accepted:
            assert current[0] is None
            current[0] = call["body"]["account_id"]
            changes.append(call["body"])
            accepted[key] = acceptance(call)
            recorded.set()
            assert release.wait(8)
        return 200, accepted[key]

    with http_endpoint(reply) as (origin, calls):
        command = ["sai", "account", "set-default", "account-research", "--if-current", "auto",
                   "--request-id", "request-example", "--base-url", origin]
        error = interrupt_cli(command, cli_env, tmp_path, recorded, release)
        assert error["recovery"]["argv"] == command
        assert len(calls) == len(changes) == 1
        current[0] = "account-later"
        recovered = _run(error["recovery"]["argv"], cli_env, cwd=tmp_path)
        assert json.loads(recovered.stdout) == accepted["request-example"]
        assert current == ["account-later"] and len(changes) == 1
        assert len(calls) == 2 and calls[0] == calls[1]


def test_interrupted_project_invitation_reads_the_original_creation_request(tmp_path, cli_env):
    recorded, release = threading.Event(), threading.Event()
    created, writes = sent_invitation_sample("created"), []
    key = created["request_id"]

    def reply(call, _):
        if call["method"] == "POST":
            assert call["path"] == "/v1/account/cli/projects/project-example/invitations"
            assert call["idempotency_key"] == key and call["body"]["invitee_user_id"] == "user-example"
            writes.append(call)
            recorded.set()
            assert release.wait(8)
        else:
            assert call["method"] == "GET" and len(writes) == 1
            assert call["path"] == "/v1/account/cli/project-invitation-requests/" + key
        return 200, created

    with http_endpoint(reply) as (origin, calls):
        command = ["sai", *invite_args(), "--apply", "--invitee-id", "user-example",
                   "--request-id", key, "--base-url", origin]
        error = interrupt_cli(command, cli_env, tmp_path, recorded, release)
        recovery = ["sai", "projects", "invite-request", key, "--base-url", origin]
        assert error["recovery"]["argv"] == recovery
        recovered = _run(recovery, cli_env, cwd=tmp_path)
        assert json.loads(recovered.stdout) == created
        assert [call["method"] for call in calls] == ["POST", "GET"] and len(writes) == 1


def test_interrupted_compute_enable_reads_the_original_acceptance_and_tasks(tmp_path, cli_env):
    recorded, release = threading.Event(), threading.Event()
    member, accepted, writes = project_sample("project-member"), project_sample("project-compute-enable"), []
    key = accepted["request_id"]

    def reply(call, _):
        if call["path"] == "/v1/account/cli/project-compute/requests/" + key:
            assert call["method"] == "GET"
            return (200, accepted) if writes else (404, {"detail": {"code": "project_compute_request_not_found"}})
        if call["method"] == "POST":
            assert call["path"] == "/v1/account/cli/projects/project-example/members/member-example/enable-compute"
            assert call["idempotency_key"] == key
            assert call["body"] == {"site_id": "site-a", "expected": {
                field: member["member"][field] for field in ("role", "compute_enabled", "valid_from", "expires_at")}}
            writes.append(call)
            recorded.set()
            assert release.wait(8)
            return 200, accepted
        assert call["method"] == "GET" and not writes
        assert call["path"] == "/v1/account/cli/projects/project-example/members/member-example?site_id=site-a"
        return 200, member

    with http_endpoint(reply) as (origin, calls):
        command = ["sai", "projects", "enable-compute", "project-example", "member-example", "--site", "site-a",
                   "--apply", "--request-id", key, "--base-url", origin]
        error = interrupt_cli(command, cli_env, tmp_path, recorded, release)
        recovery = ["sai", "projects", "request", key, "--base-url", origin]
        assert "result is unknown" in error["message"]
        assert error["recovery"]["argv"] == recovery
        recovered = _run(recovery, cli_env, cwd=tmp_path)
        assert json.loads(recovered.stdout) == accepted
        assert [call["method"] for call in calls] == ["GET", "GET", "POST", "GET"] and len(writes) == 1


def test_interrupted_recipient_acceptance_reads_the_same_invitation(tmp_path, cli_env):
    recorded, release = threading.Event(), threading.Event()
    detail = invitation_sample()
    identifier = detail["invitation"]["invitation_id"]
    path = "/v1/account/cli/invitations/" + identifier

    def reply(call, _):
        if call["method"] == "POST":
            assert call["path"] == path + "/accept"
            assert call["body"] == {"schema_version": "collaboration.invitation-accept/v2", "compute_enabled": False}
            detail["invitation"].update(status="accepted", accepted_at="2030-01-01T00:00:00Z")
            detail["next_action"] = "observe"
            recorded.set()
            assert release.wait(8)
        else:
            assert call["method"] == "GET" and call["path"] == path
        return 200, detail

    with http_endpoint(reply) as (origin, calls):
        command = ["sai", "invitations", "accept", identifier, "--apply", "--base-url", origin]
        error = interrupt_cli(command, cli_env, tmp_path, recorded, release)
        recovery = ["sai", "invitations", "show", identifier, "--base-url", origin]
        assert error["recovery"]["argv"] == recovery
        recovered = _run(recovery, cli_env, cwd=tmp_path)
        assert json.loads(recovered.stdout)["invitation"]["status"] == "accepted"
        assert [call["method"] for call in calls] == ["GET", "POST", "GET"]


@pytest.mark.parametrize("command,method,path", [
    (["invitations", "accept", "invitation-example", "--apply"], "GET", "/v1/account/cli/invitations/invitation-example"),
    (invite_args(), "POST", "/v1/account/cli/projects/project-example/invitations/preview"),
])
def test_interrupted_preflight_or_preview_does_not_offer_business_recovery(tmp_path, cli_env, command, method, path):
    recorded, release = threading.Event(), threading.Event()

    def reply(call, _):
        assert call["method"] == method and call["path"] == path
        recorded.set()
        assert release.wait(8)
        return 200, {}

    with http_endpoint(reply) as (origin, calls):
        error = interrupt_cli(["sai", *command, "--base-url", origin], cli_env, tmp_path, recorded, release)
        assert "recovery" not in error and "unknown" not in error["message"]
        assert len(calls) == 1


def test_cancel_while_obtaining_credentials_never_starts_or_recovers_a_business_write(tmp_path, monkeypatch):
    def cancel(*args, **kwargs):
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr("sai_cli.auth.TokenProvider.get", cancel)
    with http_endpoint(lambda *_: pytest.fail("credential cancellation reached a business request")) as (origin, calls):
        out, err = StringIO(), StringIO()
        command = ["account", "set-default", "account-research", "--if-current", "auto",
                   "--request-id", "request-example", "--base-url", origin]
        result = main(command, environ={"XDG_CONFIG_HOME": str(tmp_path / "config")}, stdout=out, stderr=err)
        assert result == 130 and not out.getvalue() and not calls
        error = json.loads(err.getvalue())["error"]
        assert error == {"code": "interrupted", "message": "operation interrupted"}
