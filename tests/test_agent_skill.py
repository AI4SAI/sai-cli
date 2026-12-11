"""Shipped guidance must remain usable before configuration or authorization."""

from io import StringIO
import json
import shlex
from string import Template

import pytest

from sai_cli import __version__
from sai_cli.cli import build_parser, main


def test_skill_is_offline_with_unusable_configuration_and_no_credentials(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("bundled skill initialized a provider")

    monkeypatch.setattr("sai_cli.config.resolve_settings", forbidden)
    monkeypatch.setattr("sai_cli.cli._build_transport", forbidden)
    monkeypatch.setattr("sai_cli.native_process.read_native_json", forbidden)
    output, errors = StringIO(), StringIO()
    env = {"SAI_CONFIG": str(tmp_path / "absent"), "SAI_TOKEN": "private-test-value",
           "SAI_MANAGED_LOGIN_NODE": "1", "PATH": ""}
    assert main(["skill"], environ=env, stdout=output, stderr=errors) == 0
    payload = json.loads(output.getvalue())
    assert payload["schema_version"] == "cli.skill/v1"
    assert payload["client_version"] == __version__ and payload["name"] == "sai-cli"
    assert "private-test-value" not in output.getvalue() and str(tmp_path) not in output.getvalue()
    assert not errors.getvalue() and not list(tmp_path.iterdir())

    markdown = StringIO()
    assert main(["skill", "--format", "markdown"], environ=env, stdout=markdown, stderr=errors) == 0
    assert markdown.getvalue() == payload["content"]
    assert markdown.getvalue().startswith("---\nname: sai-cli\n")


def test_skill_export_is_discoverable_as_non_mutating_client_operation():
    output, errors = StringIO(), StringIO()
    assert main(["describe", "skill"], environ={}, stdout=output, stderr=errors) == 0
    operation = json.loads(output.getvalue())["operations"][0]
    assert operation["source"] == "client" and operation["effect"] == "introspection"
    assert not operation["required_scopes"] and not operation["site_required"]
    assert {row["name"] for row in operation["parameters"]} == {"format"}
    assert operation["parameters"][0]["choices"] == ["json", "markdown"]
    assert not errors.getvalue()


def test_skill_job_observation_examples_match_installed_commands():
    skill = StringIO()
    assert main(["skill", "--format", "markdown"], environ={}, stdout=skill) == 0
    operations = {
        "executions": {"limit", "cursor"},
        "execution-nodes": {"evidence_kind", "evidence_id", "execution_start"},
        "metrics": {"evidence_kind", "evidence_id", "execution_start", "node_name", "metric",
                    "after", "before", "device_ref", "points"},
    }
    selected = dict(JOB_ID="42_0", SITE="site-a", KIND="event", EVIDENCE_ID="event-a",
                    START="1234567890", NODE="compute-a")
    parser = build_parser()
    seen = set()
    prefixes = tuple(f"sai jobs {name} " for name in operations)
    for line in skill.getvalue().replace("\\\n", " ").splitlines():
        if not line.startswith(prefixes):
            continue
        argv = shlex.split(Template(line).substitute(selected))[1:]
        args = parser.parse_args(argv)
        assert (args.job_id, args.site, args.format) == (selected["JOB_ID"], selected["SITE"], "json")
        result = StringIO()
        assert main(["describe", *argv[:2]], environ={}, stdout=result) == 0
        op, = json.loads(result.getvalue())["operations"]
        assert op["source"] == "portal" and op["effect"] == "read"
        assert op["required_scopes"] == ["sai.compute.read"]
        assert op["site_required"] and op["cluster_option"]
        assert operations[args.jobs_command] <= {p["name"] for p in op["parameters"]}
        seen.add(args.jobs_command)
    assert seen == operations.keys()
