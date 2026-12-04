"""A mistyped command remains a bounded, recoverable CLI result."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.fixture
def run_cli(tmp_path):
    def run(arguments):
        return subprocess.run([sys.executable, "-m", "sai_cli", *arguments],
            env={"PATH": os.defpath, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                 "PYTHONDONTWRITEBYTECODE": "1", "XDG_CONFIG_HOME": str(tmp_path / "config"),
                 "XDG_DATA_HOME": str(tmp_path / "data"), "XDG_CACHE_HOME": str(tmp_path / "cache")},
            cwd=tmp_path, capture_output=True, text=True, timeout=5)
    return run


@pytest.mark.parametrize("arguments,help_command,diagnostic", [
    (["projects", "list", "--limit", "synthetic-secret\x1b[2J"], ["projects", "list"],
     "--limit expects an integer."),
    (["projects", "invite", "project-example", "--format", "json"], ["projects", "invite"],
     "Missing required arguments: --username, --role, --compute, --member-expires-at."),
    (["--timeout", "1", "projects", "list", "--format", "json", "--token=synthetic-secret\x1b[2J"],
     ["projects", "list"], "Invalid command arguments."),
    (["jobs", "list", "--scope", "synthetic-secret\x1b[2J", "--format=json"], ["jobs", "list"],
     "--scope expects one of: self, personal-account, org-account, project-account."),
    (["projects", "synthetic-secret\x1b[2J", "--format", "json"], ["projects"],
     "Invalid command arguments."),
])
def test_argument_errors_are_private_json_with_command_help(run_cli, arguments, help_command, diagnostic):
    result = run_cli(arguments)
    assert result.returncode == 2 and result.stdout == ""
    error = json.loads(result.stderr)
    assert error["ok"] is False and error["error"]["code"] == "configuration_invalid"
    assert error["error"]["message"].startswith(diagnostic)
    assert error["error"]["recovery"]["argv"] == ["sai", *help_command, "--help"]
    assert "synthetic-secret" not in result.stderr and "\x1b" not in result.stderr
    assert "usage:" not in result.stderr


def test_table_argument_error_offers_working_help_after_the_bad_value(run_cli):
    result = run_cli(["projects", "list", "--limit", "synthetic-secret\x1b[2J", "--format=table"])
    assert result.returncode == 2 and result.stdout == ""
    assert result.stderr.startswith("ERROR [configuration_invalid]:")
    assert "--limit expects an integer." in result.stderr
    assert "sai projects list --help" in result.stderr and len(result.stderr.splitlines()) == 1
    assert "synthetic-secret" not in result.stderr and "\x1b" not in result.stderr
    help_result = run_cli(["projects", "list", "--help"])
    assert help_result.returncode == 0 and help_result.stderr == ""
    assert "--limit LIMIT" in help_result.stdout


def test_argument_error_format_uses_the_leaf_command_choices_and_default(run_cli):
    tui = run_cli(["tui", "--view", "wrong"])
    assert tui.returncode == 2 and tui.stdout == ""
    assert tui.stderr.startswith("ERROR [configuration_invalid]:")
    assert "--view expects one of:" in tui.stderr and "sai tui --help" in tui.stderr

    jobs = run_cli(["jobs", "local", "--format=tui"])
    assert jobs.returncode == 2 and jobs.stdout == ""
    error = json.loads(jobs.stderr)["error"]
    assert error["code"] == "configuration_invalid"
    assert error["message"].startswith("--format expects one of: json, table.")
    assert error["recovery"]["argv"] == ["sai", "jobs", "local", "--help"]


def test_invalid_connection_option_keeps_the_leaf_format_before_and_after_command(run_cli):
    for command in (["jobs", "list", "--format", "table"], ["tui"]):
        for arguments in (["--timeout", "wrong", *command], [*command, "--timeout", "wrong"]):
            result = run_cli(arguments)
            assert result.returncode == 2 and result.stdout == ""
            assert result.stderr.startswith("ERROR [configuration_invalid]: --timeout expects a number.")


@pytest.mark.parametrize("argument,expected", [("--help", "usage: sai"), ("--version", "sai ")])
def test_help_and_version_remain_successful(run_cli, argument, expected):
    result = run_cli([argument])
    assert result.returncode == 0 and result.stderr == ""
    assert result.stdout.startswith(expected)
