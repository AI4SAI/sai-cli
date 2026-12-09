"""Directory discovery preserves server facts and continues empty HTTP pages."""
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import subprocess
from urllib.parse import parse_qs, urlsplit

import pytest

from sai_cli.cli import build_parser, main
from sai_cli.discovery import authorization_scopes, describe
from sai_cli.errors import ContractError
from sai_cli.file_workspaces import FileWorkspaces, render_directories
from test_cli_integration import _env, _server
from test_site_transport import http_endpoint


CURSOR = "workspace-example~" + "a" * 64


def sample():
    root = Path(__file__).resolve().parents[1]/"contracts/file-workspace-discovery/v1"
    return {**json.loads((root/"example.json").read_text()), "site_id": "site-a"}


def parse(value, *, cursor=None):
    return FileWorkspaces.from_payload(value, site_id="site-a", limit=50, cursor=cursor, request_id="directory-read")


def test_directory_contract_keeps_path_and_permission_facts_and_drops_unknown_fields():
    value = sample()
    value["items"][0].update(label="result\n\x1b[31m\x85\tname", path="/data/ name 'a' $x `x`/line\n\t\x1b[2J")
    expected = deepcopy(value)
    value["wallet"] = "private-wallet"
    value["items"][0]["credentials"] = "private-token"
    value["items"][0]["actions"]["compute"]["funding_ready"] = True
    parsed = parse(value)
    assert parsed.as_dict() == expected
    assert parsed.values["items"][0]["path_label"] == expected["items"][0]["path_label"]
    output = render_directories(parsed)
    assert "\x1b" not in output and "\x85" not in output and "\t" not in output
    assert r"result\n\x1b[31m\x85\tname" in output
    assert r"line\n\t\x1b[2J" in output and "private" not in output
    assert "needs_project_compute_permission" not in output and "funding_ready" not in output
    exported = parsed.as_dict()
    exported["items"][0]["actions"]["compute"]["allowed"] = True
    assert not parsed.values["items"][0]["actions"]["compute"]["allowed"]


@pytest.mark.parametrize("patch", [
    {"schema_version": "file-workspace-discovery/v2"}, {"site_id": "site-other"},
    {"items": {}}, {"items": [None]}, {"next_cursor": "bad"}, {"next_cursor": []},
])
def test_directory_page_rejects_malformed_scope_or_pagination(patch):
    with pytest.raises(ContractError):
        parse({**sample(), **patch})


def test_directory_items_reject_missing_fields_types_and_contradictory_actions():
    for patch in ({"kind": []}, {"role": True}, {"workspace_ref": "x" * 257}, {"path": "relative"},
                  {"path": "/"}, {"path": "/bad\0path"}, {"label": None}, {"actions": []}):
        value = sample()
        value["items"][0].update(patch)
        with pytest.raises(ContractError):
            parse(value)
    for patch in ({"allowed": 1}, {"reason": []}, {"reason": "wallet_ready"}, {"allowed": True}):
        value = sample()
        value["items"][0]["actions"]["compute"].update(patch)
        with pytest.raises(ContractError):
            parse(value)
    for key in sample()["items"][0]:
        value = sample()
        del value["items"][0][key]
        with pytest.raises(ContractError):
            parse(value)
    with pytest.raises(ContractError):
        parse({**sample(), "next_cursor": CURSOR}, cursor=CURSOR)


@pytest.mark.parametrize("prefix", [False, True])
def test_real_http_empty_page_continues_with_profile_format_site_and_limit(tmp_path, prefix):
    def respond(call, count):
        url = urlsplit(call["path"])
        assert call["method"] == "GET" and url.path == "/v1/account/cli/file-workspaces"
        assert call["bearer"] == "Bearer test-bearer-token" and call["capability"] is None
        assert parse_qs(url.query) == {"site_id": ["site-a"], "limit": ["2"], **({"cursor": [CURSOR]} if count == 2 else {})}
        return 200, {**sample(), "items": [], "next_cursor": CURSOR} if count == 1 else sample()
    with http_endpoint(respond) as (origin, calls):
        config = tmp_path/"profile with spaces.toml"
        config.write_text(f'[profiles.selected]\nbase_url={json.dumps(origin)}\nrequire_site_capability=true\n')
        config.chmod(0o600)
        flags = ["--site", "site-a", "--config", str(config), "--profile", "selected"]
        command = ["storage", "directories", "--limit", "2", "--format", "table"]
        out, err = StringIO(), StringIO()
        assert main(flags+command if prefix else command+flags, environ=_env(tmp_path), stdout=out, stderr=err) == 0, err.getvalue()
        assert not err.getvalue() and "No directories on this page." in out.getvalue()
        follow = shlex.split(out.getvalue().split("Next page: ", 1)[1].strip())
        assert follow[0] == "sai" and "--format" in follow and "selected" in follow
        out = StringIO()
        assert main(follow[1:], environ=_env(tmp_path), stdout=out, stderr=err) == 0, err.getvalue()
        assert sample()["items"][0]["path"] in out.getvalue() and "Next page:" not in out.getvalue()
        assert len(calls) == 2


@pytest.mark.parametrize("status,code,exit_code", [(403, "identity_scope_denied", 4), (503, "directory_unavailable", 6)])
def test_directory_http_denial_has_no_fallback_or_private_body(tmp_path, status, code, exit_code):
    with _server({"detail": {"code": code, "message": "Unavailable", "raw": "private-content"}}, status=status) as (origin, server):
        out, err = StringIO(), StringIO()
        result = main(["storage", "directories", "--site", "site-a", "--base-url", origin],
            environ=_env(tmp_path), stdout=out, stderr=err)
    assert result == exit_code and not out.getvalue() and "private-content" not in err.getvalue()
    assert len(server.requests) == 1 and json.loads(err.getvalue())["error"]["code"] == code


def test_directory_json_and_offline_authorization_discovery(tmp_path):
    with _server(sample()) as (origin, server):
        out, err = StringIO(), StringIO()
        assert main(["storage", "directories", "--site", "site-a", "--base-url", origin],
                    environ=_env(tmp_path), stdout=out, stderr=err) == 0
    assert json.loads(out.getvalue()) == sample() and not err.getvalue() and len(server.requests) == 1
    parser = build_parser()
    operation = describe(parser, ["storage", "directories"])["operations"][0]
    assert operation["source"] == "portal" and operation["effect"] == "read"
    assert operation["required_scopes"] == ["sai.ssh.mounts.read"]
    assert authorization_scopes(parser, ["storage", "directories"]) == ("sai.ssh.mounts.read",)
    assert {item["name"] for item in operation["parameters"]} >= {"site", "limit", "cursor", "example", "format"}


@pytest.mark.parametrize("field,bad", [("kind", []), ("role", {}), ("reason", [])])
def test_malformed_http_enum_types_are_contract_errors(tmp_path, field, bad):
    value = sample()
    target = value["items"][0]["actions"]["compute"] if field == "reason" else value["items"][0]
    target[field] = bad
    with _server(value) as (origin, server):
        out, err = StringIO(), StringIO()
        result = main(["storage", "directories", "--site", "site-a", "--base-url", origin],
            environ=_env(tmp_path), stdout=out, stderr=err)
    assert result == 7 and not out.getvalue() and len(server.requests) == 1
    assert json.loads(err.getvalue())["error"]["code"] == "contract_invalid"


def test_installed_directory_reader_continues_and_surfaces_scope_or_source_failure(tmp_path):
    interpreter = os.environ.get("SAI_TEST_CLI_PYTHON")
    if not interpreter:
        pytest.skip("requires the installed paired CLI wheel")
    responses = [(200, {**sample(), "items": [], "next_cursor": CURSOR}), (200, sample()),
        (403, {"detail": {"code": "identity_scope_denied", "message": "Missing consent"}}),
        (503, {"detail": {"code": "directory_unavailable", "raw": "private-provider-data"}})]
    def respond(call, count):
        assert call["method"] == "GET" and call["capability"] is None
        return responses[count-1]
    with http_endpoint(respond) as (origin, calls):
        command = [interpreter, "-I", "-m", "sai_cli", "storage", "directories", "--site", "site-a", "--base-url", origin]
        env = {**_env(tmp_path), "PATH": "", "NO_PROXY": "127.0.0.1,localhost"}
        first = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=15)
        assert first.returncode == 0, first.stderr
        page = json.loads(first.stdout)
        assert page["items"] == [] and page["next_cursor"] == CURSOR
        second = subprocess.run([*command, "--cursor", page["next_cursor"]], env=env, cwd=tmp_path,
                                capture_output=True, text=True, timeout=15)
        assert second.returncode == 0 and json.loads(second.stdout) == sample(), second.stderr
        for code, expected in ((4, "identity_scope_denied"), (6, "directory_unavailable")):
            result = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=15)
            assert result.returncode == code and not result.stdout
            assert json.loads(result.stderr)["error"]["code"] == expected
            assert "private-provider-data" not in result.stderr
        assert len(calls) == 4


def _share_item(*, path: str = "/org/org-example/share", role: str = "write", label: str = "Org Share") -> dict:
    base = deepcopy(sample()["items"][0])
    writable = role == "write"
    reason = None if writable else "read_only"
    base.update(
        workspace_ref="file:share-org-example",
        workspace_mount_ref="wm1:share-org-example:" + "b" * 64,
        kind="org_share",
        label=label,
        path_label="org-example/share",
        scope_ref="org:org-example",
        scope_label="Org Example",
        path=path,
        role=role,
        account_workspace_key="org:org-example",
    )
    base["actions"] = {
        "browse": {"allowed": True, "reason": None},
        "reference": {"allowed": True, "reason": None},
        "work_directory": {"allowed": writable, "reason": reason},
        "edit": {"allowed": writable, "reason": reason},
        "terminal": {"allowed": writable, "reason": reason},
        "byok": {"allowed": writable, "reason": reason},
        "sai_model": {"allowed": True, "reason": None},
        "compute": {"allowed": True, "reason": None},
    }
    return base


def test_shared_conda_guidance_respects_share_access_pagination_and_format_rules(tmp_path):
    # JSON format rejects --example without making any HTTP request.
    with _server(sample()) as (origin, server):
        out, err = StringIO(), StringIO()
        rc = main(
            ["storage", "directories", "--site", "site-a", "--base-url", origin, "--example", "conda"],
            environ=_env(tmp_path),
            stdout=out,
            stderr=err,
        )
    assert rc == 2 and not out.getvalue() and len(server.requests) == 0

    # User WITHOUT share access (only project_root / home) is NOT offered any shared Conda environment.
    no_share = sample()
    with _server(no_share) as (origin, _):
        table_out, err = StringIO(), StringIO()
        assert main(
            ["storage", "directories", "--site", "site-a", "--base-url", origin, "--format", "table"],
            environ=_env(tmp_path),
            stdout=table_out,
            stderr=err,
        ) == 0
        assert "Shared Conda example:" not in table_out.getvalue()

        example_out = StringIO()
        assert main(
            ["storage", "directories", "--site", "site-a", "--base-url", origin, "--example", "conda", "--format", "table"],
            environ=_env(tmp_path),
            stdout=example_out,
            stderr=err,
        ) == 0
        assert example_out.getvalue().strip() == "No authorized organization share is available at this site."
        assert "/org/org-example/share" not in example_out.getvalue()

    # Read-only member after an empty filtered page 1 discovers the share on page 2.
    member_page = {"schema_version": "file-workspace-discovery/v1", "site_id": "site-a",
                   "items": [_share_item(role="read", label="Group\x1b[31mShare")], "next_cursor": None}

    def paginated_member(call, count):
        return (200, {**sample(), "items": [], "next_cursor": CURSOR}) if count == 1 else (200, member_page)

    with http_endpoint(paginated_member) as (origin, calls):
        out, err = StringIO(), StringIO()
        assert main(
            ["storage", "directories", "--site", "site-a", "--base-url", origin, "--example", "conda", "--format", "table"],
            environ=_env(tmp_path),
            stdout=out,
            stderr=err,
        ) == 0, err.getvalue()
        rendered = out.getvalue()
        assert len(calls) == 2 and "\x1b" not in rendered
        assert "/org/org-example/share/conda/envs/app-v1" in rendered
        assert "requires a share maintainer with write access to publish" in rendered
        assert 'CONDA_PKGS_DIRS="$HOME/.conda/pkgs"' in rendered
        assert 'PYTHONUSERBASE="$HOME/.local"' in rendered


def test_shared_conda_workflow_end_to_end_with_real_conda(tmp_path):
    import shutil

    conda = (
        shutil.which("conda")
        or (str(Path(os.environ["CONDA"]) / "bin" / "conda") if os.environ.get("CONDA") else None)
        or (str(Path.home() / "miniconda3" / "bin" / "conda"))
    )
    if not conda or not Path(conda).is_file():
        pytest.skip("conda executable is not installed on this runner")

    share_root = tmp_path / "org" / "org-example" / "share"
    share_root.mkdir(parents=True)
    maintainer_home = tmp_path / "maintainer_home"
    member_home = tmp_path / "member_home"
    maintainer_home.mkdir()
    member_home.mkdir()

    maintainer_listing = {
        "schema_version": "file-workspace-discovery/v1",
        "site_id": "site-a",
        "items": [_share_item(path=str(share_root), role="write")],
        "next_cursor": None,
    }
    member_listing = {
        "schema_version": "file-workspace-discovery/v1",
        "site_id": "site-a",
        "items": [_share_item(path=str(share_root), role="read")],
        "next_cursor": None,
    }

    # 1. Maintainer discovers the share and follow-up command via sai storage directories.
    with _server(maintainer_listing) as (origin, _):
        list_out, err = StringIO(), StringIO()
        assert main(
            ["storage", "directories", "--site", "site-a", "--base-url", origin, "--format", "table"],
            environ=_env(tmp_path),
            stdout=list_out,
            stderr=err,
        ) == 0
        assert "Shared Conda example:" in list_out.getvalue()
        follow = shlex.split(list_out.getvalue().split("Shared Conda example: ", 1)[1].splitlines()[0])
        guide_out = StringIO()
        assert main(follow[1:], environ=_env(tmp_path), stdout=guide_out, stderr=err) == 0
        maintainer_guide = guide_out.getvalue()

    expected_env = share_root / "conda" / "envs" / "app-v1"
    assert str(expected_env) in maintainer_guide and "access: Read/write" in maintainer_guide

    # 2. Ordinary member discovers the same canonical activation path from their read-only share.
    with _server(member_listing) as (origin, _):
        member_out, err = StringIO(), StringIO()
        assert main(
            ["storage", "directories", "--site", "site-a", "--base-url", origin, "--example", "conda", "--format", "table"],
            environ=_env(tmp_path),
            stdout=member_out,
            stderr=err,
        ) == 0
        assert f"conda activate {shlex.quote(str(expected_env))}" in member_out.getvalue()

    try:
        # 3. Maintainer publishes version app-v1 using personal CONDA_PKGS_DIRS and seals it read-only.
        maintainer_pkgs = maintainer_home / ".conda" / "pkgs"
        maintainer_pkgs.mkdir(parents=True)
        create = subprocess.run(
            [
                conda,
                "create",
                "--yes",
                "--offline",
                "--quiet",
                "--override-channels",
                "-c",
                "conda-forge",
                "--prefix",
                str(expected_env),
            ],
            env={**os.environ, "HOME": str(maintainer_home), "CONDA_PKGS_DIRS": str(maintainer_pkgs)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert create.returncode == 0, create.stderr
        program = expected_env / "bin" / "group-tool"
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text(
            '#!/bin/sh\nset -eu\nmkdir -p "$PYTHONUSERBASE/share"\n'
            'printf "personal-ok" > "$PYTHONUSERBASE/share/note.txt"\n'
            'printf "ACTIVE=%s|CACHE=%s\\n" "$CONDA_PREFIX" "$CONDA_PKGS_DIRS"\n',
            encoding="utf-8",
        )
        program.chmod(0o755)
        subprocess.run(["chmod", "-R", "u+rX,g+rX,a-w,o-rwx", str(expected_env)], check=True)

        # 4. Member activates app-v1 with ordinary Conda and runs the installed program; user writes stay personal.
        member_env = {
            **os.environ,
            "HOME": str(member_home),
            "CONDA_PKGS_DIRS": str(member_home / ".conda" / "pkgs"),
            "CONDA_ENVS_DIRS": str(member_home / ".conda" / "envs"),
            "PIP_CACHE_DIR": str(member_home / ".cache" / "pip"),
            "PYTHONUSERBASE": str(member_home / ".local"),
        }
        activate_and_run = subprocess.run(
            [
                "bash",
                "--noprofile",
                "--norc",
                "-c",
                f'eval "$({shlex.quote(conda)} shell.bash hook)" && '
                f"conda activate {shlex.quote(str(expected_env))} && group-tool",
            ],
            env=member_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert activate_and_run.returncode == 0, activate_and_run.stderr
        assert (
            activate_and_run.stdout.strip()
            == f"ACTIVE={expected_env}|CACHE={member_home / '.conda' / 'pkgs'}"
        )
        assert (member_home / ".local" / "share" / "note.txt").read_text(encoding="utf-8") == "personal-ok"

        # 5. Member cannot modify packages or files inside the sealed shared environment.
        mutate = subprocess.run(
            [
                conda,
                "install",
                "--yes",
                "--offline",
                "--override-channels",
                "-c",
                "conda-forge",
                "--prefix",
                str(expected_env),
                "python",
            ],
            env=member_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert mutate.returncode != 0
        with pytest.raises(PermissionError):
            (expected_env / "bin" / "tamper").write_text("denied", encoding="utf-8")
    finally:
        if expected_env.exists():
            subprocess.run(["chmod", "-R", "u+w", str(expected_env)], check=True)
