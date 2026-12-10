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


def _share_item(
    *,
    path: str = "/org/org-example/share",
    role: str = "write",
    label: str = "Org Share",
    ref_suffix: str = "org-example",
) -> dict:
    base = deepcopy(sample()["items"][0])
    writable = role == "write"
    reason = None if writable else "read_only"
    base.update(
        workspace_ref=f"file:share-{ref_suffix}",
        workspace_mount_ref=f"wm1:share-{ref_suffix}:" + "b" * 64,
        kind="org_share",
        label=label,
        path_label=f"{ref_suffix}/share",
        scope_ref=f"org:{ref_suffix}",
        scope_label=f"Org {ref_suffix}",
        path=path,
        role=role,
        account_workspace_key=f"org:{ref_suffix}",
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

    # User WITHOUT share access globally (only project_root / home across all pages) is NOT offered any share.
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
        assert "--copy" in rendered
        assert "requires a share maintainer with write access to publish" in rendered
        assert 'CONDA_PKGS_DIRS="$HOME/.conda/pkgs"' in rendered
        assert 'PYTHONUSERBASE="$HOME/.local"' in rendered


def test_two_organization_pagination_preserves_cursor_limit_and_page_scoped_absence(tmp_path):
    cursor_2 = "workspace-two~" + "2" * 64
    cursor_3 = "workspace-three~" + "3" * 64
    pages = {
        None: {
            "schema_version": "file-workspace-discovery/v1",
            "site_id": "site-a",
            "items": [_share_item(path="/org/org-alpha/share", role="write", label="Alpha Share", ref_suffix="alpha")],
            "next_cursor": cursor_2,
        },
        cursor_2: {
            "schema_version": "file-workspace-discovery/v1",
            "site_id": "site-a",
            "items": [_share_item(path="/org/org-beta/share", role="read", label="Beta Share", ref_suffix="beta")],
            "next_cursor": cursor_3,
        },
        cursor_3: {
            "schema_version": "file-workspace-discovery/v1",
            "site_id": "site-a",
            "items": deepcopy(sample()["items"]),  # project_root only, no org_share on this last page
            "next_cursor": None,
        },
    }

    def respond(call, _count):
        query = parse_qs(urlsplit(call["path"]).query)
        assert query["site_id"] == ["site-a"] and query["limit"] == ["1"]
        cursor = query.get("cursor", [None])[0]
        return 200, pages[cursor]

    with http_endpoint(respond) as (origin, _calls):
        env = _env(tmp_path)

        # Page 1 table: hint retains --limit 1; Next page advances to cursor_2.
        p1_out, err = StringIO(), StringIO()
        assert main(
            ["storage", "directories", "--site", "site-a", "--base-url", origin, "--limit", "1", "--format", "table"],
            environ=env,
            stdout=p1_out,
            stderr=err,
        ) == 0, err.getvalue()
        p1_text = p1_out.getvalue()
        p1_example = shlex.split(p1_text.split("Shared Conda example: ", 1)[1].splitlines()[0])
        assert "--limit" in p1_example and "1" in p1_example and "--cursor" not in p1_example

        p1_conda = StringIO()
        assert main(p1_example[1:], environ=env, stdout=p1_conda, stderr=err) == 0
        assert "/org/org-alpha/share/conda/envs/app-v1" in p1_conda.getvalue()
        assert "/org/org-beta/share" not in p1_conda.getvalue()

        # Advance to Page 2 table via Next page: hint MUST retain BOTH --limit 1 AND --cursor cursor_2.
        p2_nav = shlex.split(p1_text.split("Next page: ", 1)[1].splitlines()[0])
        p2_out = StringIO()
        assert main(p2_nav[1:], environ=env, stdout=p2_out, stderr=err) == 0
        p2_text = p2_out.getvalue()
        p2_example = shlex.split(p2_text.split("Shared Conda example: ", 1)[1].splitlines()[0])
        assert "--limit" in p2_example and "--cursor" in p2_example and cursor_2 in p2_example

        # Running Page 2's Shared Conda example opens Org Beta directly (not Org Alpha on page 1).
        p2_conda = StringIO()
        assert main(p2_example[1:], environ=env, stdout=p2_conda, stderr=err) == 0
        assert "/org/org-beta/share/conda/envs/app-v1" in p2_conda.getvalue()
        assert "/org/org-alpha/share" not in p2_conda.getvalue()

        # Advance to Page 3 (explicit --cursor cursor_3, project_root only, next_cursor=None):
        # Must report page-scoped absence, never claiming global site-wide absence.
        p3_conda_nav = shlex.split(p2_conda.getvalue().split("Next page: ", 1)[1].splitlines()[0])
        p3_conda = StringIO()
        assert main(p3_conda_nav[1:], environ=env, stdout=p3_conda, stderr=err) == 0
        assert p3_conda.getvalue().strip() == "No authorized organization share on this page."
        assert "available at this site" not in p3_conda.getvalue()


def _build_local_conda_channel(channel_root: Path, *, platform_subdir: str) -> None:
    import hashlib
    import io
    import tarfile

    noarch = channel_root / "noarch"
    noarch.mkdir(parents=True)
    script = (
        b"#!/bin/sh\nset -eu\n"
        b'DATA_FILE="$CONDA_PREFIX/lib/research_suite/data.json"\n'
        b'test -r "$DATA_FILE"\n'
        b'mkdir -p "$PYTHONUSERBASE/share"\n'
        b'cp "$DATA_FILE" "$PYTHONUSERBASE/share/copied-data.json"\n'
        b'printf "ACTIVE=%s|CACHE=%s\\n" "$CONDA_PREFIX" "$CONDA_PKGS_DIRS"\n'
    )
    data_payload = b'{"suite":"research-suite","version":"1.2.0"}\n'
    index_bytes = json.dumps(
        {
            "name": "research-suite",
            "version": "1.2.0",
            "build": "0",
            "build_number": 0,
            "depends": [],
            "noarch": "generic",
            "subdir": "noarch",
        }
    ).encode("utf-8")
    paths_bytes = json.dumps(
        {
            "paths": [
                {
                    "_path": "bin/research-cli",
                    "path_type": "hardlink",
                    "sha256": hashlib.sha256(script).hexdigest(),
                    "size_in_bytes": len(script),
                },
                {
                    "_path": "lib/research_suite/data.json",
                    "path_type": "hardlink",
                    "sha256": hashlib.sha256(data_payload).hexdigest(),
                    "size_in_bytes": len(data_payload),
                },
            ],
            "paths_version": 1,
        }
    ).encode("utf-8")

    archive_buf = io.BytesIO()
    with tarfile.open(fileobj=archive_buf, mode="w:bz2") as archive:
        for rel_name, raw_bytes, mode in (
            ("info/index.json", index_bytes, 0o644),
            ("info/paths.json", paths_bytes, 0o644),
            ("info/files", b"bin/research-cli\nlib/research_suite/data.json\n", 0o644),
            ("bin/research-cli", script, 0o755),
            ("lib/research_suite/data.json", data_payload, 0o644),
        ):
            info = tarfile.TarInfo(rel_name)
            info.size = len(raw_bytes)
            info.mode = mode
            archive.addfile(info, io.BytesIO(raw_bytes))

    pkg_bytes = archive_buf.getvalue()
    pkg_name = "research-suite-1.2.0-0.tar.bz2"
    (noarch / pkg_name).write_bytes(pkg_bytes)
    (noarch / "repodata.json").write_text(
        json.dumps(
            {
                "info": {"subdir": "noarch"},
                "packages": {
                    pkg_name: {
                        "name": "research-suite",
                        "version": "1.2.0",
                        "build": "0",
                        "build_number": 0,
                        "depends": [],
                        "noarch": "generic",
                        "subdir": "noarch",
                        "size": len(pkg_bytes),
                        "sha256": hashlib.sha256(pkg_bytes).hexdigest(),
                        "md5": hashlib.md5(pkg_bytes).hexdigest(),
                    }
                },
                "packages.conda": {},
                "repodata_version": 1,
            }
        ),
        encoding="utf-8",
    )
    plat_dir = channel_root / platform_subdir
    plat_dir.mkdir(parents=True, exist_ok=True)
    (plat_dir / "repodata.json").write_text(
        json.dumps({"info": {"subdir": platform_subdir}, "packages": {}, "packages.conda": {}, "repodata_version": 1}),
        encoding="utf-8",
    )


def _posix_can_access(target: Path, *, root_anchor: Path, uid: int, gids: set[int], mask: int) -> bool:
    """Evaluate kernel POSIX r/w/x bits along root_anchor..target for an arbitrary (uid, gids)."""
    chain = [root_anchor]
    for part in target.relative_to(root_anchor).parts:
        chain.append(chain[-1] / part)
    for index, entry in enumerate(chain):
        st = entry.lstat()
        mode = st.st_mode & 0o777
        if uid == st.st_uid:
            bits = (mode >> 6) & 0o7
        elif st.st_gid in gids:
            bits = (mode >> 3) & 0o7
        else:
            bits = mode & 0o7
        required = 0o1 if index < len(chain) - 1 else mask
        if (bits & required) != required:
            return False
    return True


def test_shared_conda_workflow_end_to_end_with_real_conda_package_copy_and_group_inheritance(tmp_path):
    import shutil
    import stat

    conda = next(
        (
            candidate
            for candidate in (
                shutil.which("conda"),
                str(Path(os.environ["CONDA"]) / "bin" / "conda") if os.environ.get("CONDA") else None,
                "/usr/share/miniconda/bin/conda",
                str(Path.home() / "miniconda3" / "bin" / "conda"),
            )
            if candidate and Path(candidate).is_file()
        ),
        None,
    )
    if not conda:
        pytest.skip("conda executable is not installed on this runner")

    info_proc = subprocess.run([conda, "info", "--json"], capture_output=True, text=True, check=True, timeout=15)
    platform_subdir = json.loads(info_proc.stdout)["platform"]
    channel_root = tmp_path / "local-channel"
    _build_local_conda_channel(channel_root, platform_subdir=platform_subdir)

    # Set up setgid organization share (0o2770) using a distinct supplementary group when available.
    primary_gid = os.getegid()
    secondary_gids = [gid for gid in os.getgroups() if gid != primary_gid]
    org_gid = secondary_gids[0] if secondary_gids else primary_gid

    share_root = tmp_path / "org" / "org-example" / "share"
    share_root.mkdir(parents=True)
    os.chown(share_root, -1, org_gid)
    share_root.chmod(0o2770)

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

    # 1. Maintainer and member discover the workflow from sai storage directories.
    with _server(maintainer_listing) as (origin, _):
        list_out, err = StringIO(), StringIO()
        assert main(
            ["storage", "directories", "--site", "site-a", "--base-url", origin, "--format", "table"],
            environ=_env(tmp_path),
            stdout=list_out,
            stderr=err,
        ) == 0
        follow = shlex.split(list_out.getvalue().split("Shared Conda example: ", 1)[1].splitlines()[0])
        guide_out = StringIO()
        assert main(follow[1:], environ=_env(tmp_path), stdout=guide_out, stderr=err) == 0
        maintainer_guide = guide_out.getvalue()

    expected_env = share_root / "conda" / "envs" / "app-v1"
    assert "--copy" in maintainer_guide
    assert f"chmod u+rwx,g+rx,g-w,o-rwx {shlex.quote(str(share_root / 'conda'))}" in maintainer_guide
    assert str(expected_env) in maintainer_guide and "access: Read/write" in maintainer_guide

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
        # 2. Maintainer publishes real package research-suite=1.2.0 using --copy (testing both umask 0002 and 0077).
        maintainer_pkgs = maintainer_home / ".conda" / "pkgs"
        maintainer_pkgs.mkdir(parents=True)
        publish_script = (
            "set -eu\n"
            "umask 0002\n"
            f"mkdir -p {shlex.quote(str(share_root / 'conda'))}\n"
            "umask 0077\n"
            f"mkdir -p {shlex.quote(str(share_root / 'conda' / 'envs'))}\n"
            f"chmod u+rwx,g+rx,g-w,o-rwx {shlex.quote(str(share_root / 'conda'))} {shlex.quote(str(share_root / 'conda' / 'envs'))}\n"
            f"{shlex.quote(conda)} create --yes --copy --quiet --override-channels "
            f"-c {shlex.quote('file://' + str(channel_root))} --prefix {shlex.quote(str(expected_env))} research-suite=1.2.0\n"
            f"chmod -R u+rX,g+rX,a-w,o-rwx {shlex.quote(str(expected_env))}\n"
        )
        publish = subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", publish_script],
            env={**os.environ, "HOME": str(maintainer_home), "CONDA_PKGS_DIRS": str(maintainer_pkgs)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert publish.returncode == 0, publish.stderr

        installed_cli = expected_env / "bin" / "research-cli"
        installed_data = expected_env / "lib" / "research_suite" / "data.json"
        installed_meta = expected_env / "conda-meta" / "research-suite-1.2.0-0.json"
        cached_cli = maintainer_pkgs / "research-suite-1.2.0-0" / "bin" / "research-cli"
        cached_data = maintainer_pkgs / "research-suite-1.2.0-0" / "lib" / "research_suite" / "data.json"

        assert installed_cli.is_file() and installed_data.is_file() and installed_meta.is_file()
        assert cached_cli.is_file() and cached_data.is_file()

        # 3. Verify --copy isolation: distinct inodes, nlink == 1, personal cache kept writable & primary group.
        assert installed_cli.stat().st_ino != cached_cli.stat().st_ino
        assert installed_data.stat().st_ino != cached_data.stat().st_ino
        assert installed_cli.stat().st_nlink == 1 and installed_data.stat().st_nlink == 1
        assert bool(cached_cli.stat().st_mode & stat.S_IWUSR)
        assert bool(cached_data.stat().st_mode & stat.S_IWUSR)
        assert cached_cli.stat().st_gid == primary_gid

        # 4. Verify setgid org_gid inheritance and distinct-UID POSIX permissions for org member vs outsider.
        for path in (
            share_root / "conda",
            share_root / "conda" / "envs",
            expected_env,
            expected_env / "bin",
            expected_env / "lib" / "research_suite",
            expected_env / "conda-meta",
            installed_cli,
            installed_data,
            installed_meta,
        ):
            assert path.stat().st_gid == org_gid, f"{path} did not inherit org_gid"
            if path.is_dir():
                assert bool(path.stat().st_mode & stat.S_ISGID), f"{path} lost setgid"

        other_member_uid = os.geteuid() + 10000
        outsider_uid = os.geteuid() + 20000
        outsider_gid = org_gid + 30000

        # Another UID in org_gid can read & execute the real package files, but CANNOT write anywhere in app-v1.
        assert _posix_can_access(installed_cli, root_anchor=share_root, uid=other_member_uid, gids={org_gid}, mask=0o5)
        assert _posix_can_access(installed_data, root_anchor=share_root, uid=other_member_uid, gids={org_gid}, mask=0o4)
        assert _posix_can_access(installed_meta, root_anchor=share_root, uid=other_member_uid, gids={org_gid}, mask=0o4)
        for protected in (
            share_root / "conda",
            share_root / "conda" / "envs",
            expected_env,
            expected_env / "bin",
            expected_env / "conda-meta",
            installed_cli,
            installed_data,
        ):
            assert not _posix_can_access(
                protected, root_anchor=share_root, uid=other_member_uid, gids={org_gid}, mask=0o2
            )

        # An outsider UID not in org_gid has zero read/write/traverse access.
        for protected in (share_root / "conda", expected_env, installed_cli, installed_data):
            assert not _posix_can_access(
                protected, root_anchor=share_root, uid=outsider_uid, gids={outsider_gid}, mask=0o4
            )
            assert not _posix_can_access(
                protected, root_anchor=share_root, uid=outsider_uid, gids={outsider_gid}, mask=0o1
            )

        # 5. Ordinary Conda activation executes the real packaged binary and writes user state to PYTHONUSERBASE.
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
                f"conda activate {shlex.quote(str(expected_env))} && research-cli",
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
        copied_json = json.loads((member_home / ".local" / "share" / "copied-data.json").read_text(encoding="utf-8"))
        assert copied_json == {"suite": "research-suite", "version": "1.2.0"}

        # 6. Conda package removal / mutation against the sealed shared prefix is rejected.
        remove_attempt = subprocess.run(
            [conda, "remove", "--yes", "--prefix", str(expected_env), "research-suite"],
            env=member_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert remove_attempt.returncode != 0
        assert installed_cli.is_file() and installed_meta.is_file()
    finally:
        if share_root.exists():
            subprocess.run(["chmod", "-R", "u+w", str(share_root)], check=True)
