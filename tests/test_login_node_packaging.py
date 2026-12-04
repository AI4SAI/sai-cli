from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import stat
import sys
import tomllib
import zipfile

import pytest

import scripts.build_login_node_deb as build_module
from scripts.build_login_node_deb import build


_HAS_SETUPTOOLS = importlib.util.find_spec("setuptools") is not None


def test_dependency_wheel_permissions_without_file_type_are_valid_but_links_are_not(tmp_path):
    wheel = tmp_path / "dependency.whl"
    member = zipfile.ZipInfo("example/METADATA")
    member.external_attr = 0o644 << 16
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(member, "Name: example\n")
    assert len(build_module._safe_wheel_members(wheel)) == 1
    member.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(member, "outside")
    with pytest.raises(RuntimeError, match="non-regular"):
        build_module._safe_wheel_members(wheel)


@pytest.fixture
def local_standard_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the real backend without network only when it is locally installed."""

    if not _HAS_SETUPTOOLS:
        pytest.skip("standard PEP 517 package tests require an installed setuptools backend")
    real_run = build_module.subprocess.run

    def run(command, *args, **kwargs):
        command = list(command)
        if command[:3] == [build_module.sys.executable, "-m", "build"]:
            command.append("--no-isolation")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(build_module.subprocess, "run", run)


def test_login_node_package_is_role_scoped_and_provenance_bound(
    tmp_path: Path, local_standard_builder: None
) -> None:
    artifact, manifest_path = build(output_dir=tmp_path, allow_dirty=True)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert artifact.is_file()
    assert manifest["schema_version"] == "sai-cli-login-package/v2"
    committed = tomllib.loads(subprocess.check_output(
        ["git", "show", f"{manifest['git_commit']}:pyproject.toml"], cwd=build_module.REPO_ROOT, text=True))
    client_version = committed["project"]["version"]
    assert manifest["version"].startswith(build_module._debian_version(client_version) + "+")
    assert manifest["wheel_filename"].startswith(f"sai_cli-{client_version}-")
    assert subprocess.check_output(["dpkg-deb", "-f", str(artifact), "Version"], text=True).strip() == manifest["version"]
    assert len(manifest["git_commit"]) == 40
    assert len(manifest["source_sha256"]) == 64
    assert len(manifest["wheel_sha256"]) == 64
    assert manifest["remote_reachable"] is False
    assert manifest["runtime_dependencies"] == []
    assert manifest["credential_files"] == []
    assert manifest["rollback"]["strategy"] == "dpkg-reinstall"
    assert manifest["activation_entrypoint"] == "/opt/sai/bin/sai"
    assert manifest["compatibility_entrypoints"] == ["/usr/bin/sai"]
    assert "/usr/bin/sai" in manifest["installed_files"]
    assert not any(path.startswith("/usr/lib/sai-cli/") for path in manifest["installed_files"])

    listing = subprocess.run(
        ["dpkg-deb", "-c", str(artifact)],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
    ).stdout
    assert "./usr/bin/sai" in listing
    assert "./opt/" not in listing
    assert "./usr/share/sai-cli/package-manifest.json" in listing
    assert "sai_site_runtime" not in listing
    assert "sai_core" not in listing
    assert "/etc/sai-cli/config.toml" not in listing
    assert "DEBIAN" not in listing

    extracted = tmp_path / "extracted"
    subprocess.run(["dpkg-deb", "-x", str(artifact), str(extracted)], check=True)
    assert (extracted / "usr/bin/sai").readlink() == Path("/opt/sai/bin/sai")
    shared = tmp_path / "shared"
    with build_module._public_umask(), tarfile.open(tmp_path / manifest["shared_release"]["artifact"]) as archive:
        archive.extractall(shared, filter="data")
    wrapper = shared / "cli/releases" / manifest["version"] / "bin/sai"
    release = f"/opt/sai/cli/releases/{manifest['version']}/site-packages"
    assert release in wrapper.read_text(encoding="utf-8")
    probe = tmp_path / "sai-probe"
    probe.write_text(f'#!{sys.executable}\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n')
    probe.chmod(0o755)
    for name, arguments in (
        ("stat_job", ["jobs", "local", "--format", "table"]),
        ("stat_job_all", ["jobs", "local", "--format", "table", "--user", "*"]),
        ("stat_gpu", ["resources", "local", "--kind", "gpu", "--details", "--format", "table"]),
        ("stat_cpu", ["resources", "local", "--kind", "cpu", "--details", "--format", "table"]),
    ):
        entrypoint = wrapper.with_name(name)
        script = entrypoint.read_text().replace(
            f'/opt/sai/cli/releases/{manifest["version"]}/bin/sai', str(probe))
        assert str(probe) in script
        entrypoint.write_text(script)
        completed = subprocess.run([str(entrypoint), "space;$(literal)"],
                                   check=True, text=True, capture_output=True)
        assert json.loads(completed.stdout) == [*arguments, "space;$(literal)"]
    for path in shared.rglob("*"):
        expected_mode = 0o755 if path.is_dir() or path.parent == wrapper.parent else 0o644
        assert path.stat().st_mode & 0o777 == expected_mode


def test_login_node_wrapper_enforces_managed_mode_without_writing_bytecode(tmp_path: Path) -> None:
    package_root = tmp_path / "site-packages"
    shutil.copytree(
        Path(__file__).parents[1] / "src" / "sai_cli",
        package_root / "sai_cli",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    wrapper = tmp_path / "sai"
    template = (Path(__file__).parents[1] / "packaging/login-node/sai").read_text(
        encoding="utf-8"
    )
    wrapper.write_text(
        template.replace("@SAI_CLI_PYTHONPATH@", str(package_root)),
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    subprocess.run([str(wrapper), "--version"], check=True, text=True, stdout=subprocess.PIPE)
    rejected = subprocess.run(
        [str(wrapper), "jobs", "list", "--base-url", "https://other.example.org"],
        env={**os.environ, "SAI_MANAGED_LOGIN_NODE": "0"}, text=True, capture_output=True,
    )
    assert rejected.returncode == 2 and not rejected.stdout
    assert "managed login-node connection settings cannot be overridden" in rejected.stderr
    assert not list(package_root.rglob("*.pyc"))


def test_ignored_build_payload_is_not_packaged(
    tmp_path: Path, local_standard_builder: None
) -> None:
    stale_dir = build_module.REPO_ROOT / "build" / "lib" / "sai_cli"
    stale_dir.mkdir(parents=True, exist_ok=True)
    stale = stale_dir / f"_stale_payload_{os.getpid()}.py"
    assert not stale.exists()
    stale.write_text("raise RuntimeError('stale build payload')\n", encoding="utf-8")
    try:
        _, manifest_path = build(output_dir=tmp_path, allow_dirty=True)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        with tarfile.open(tmp_path / manifest["shared_release"]["artifact"]) as archive:
            assert not any("_stale_payload_" in name for name in archive.getnames())
    finally:
        stale.unlink()


def test_repeated_clean_head_builds_are_byte_identical(
    tmp_path: Path, local_standard_builder: None
) -> None:
    first, first_manifest = build(output_dir=tmp_path / "first", allow_dirty=True)
    second, second_manifest = build(output_dir=tmp_path / "second", allow_dirty=True)
    assert first.read_bytes() == second.read_bytes()
    assert first_manifest.read_bytes() == second_manifest.read_bytes()
    runtime = json.loads(first_manifest.read_text())["shared_release"]["artifact"]
    assert (first.parent / runtime).read_bytes() == (second.parent / runtime).read_bytes()


def test_login_node_connection_example_loads_with_capability_required(tmp_path: Path) -> None:
    from sai_cli.cli import build_parser
    from sai_cli.config import resolve_settings

    config = tmp_path / "config.toml"
    shutil.copyfile(Path(__file__).parents[1] / "packaging/login-node/config.toml.example", config)
    config.chmod(0o600)
    settings = resolve_settings(build_parser().parse_args(["--config", str(config), "jobs", "list"]), {})
    assert settings.site_id == "site-a" and settings.cluster_id == "cluster-a"
    assert settings.require_site_capability and settings.identity_issuer
    assert settings.oidc_client_id == "sai-cli"
    assert set(settings.oidc_scope.split()) == {
        "openid", "offline_access", "sai.compute.read", "sai.billing.read", "sai.storage.read",
    }


@pytest.mark.parametrize('project,expected', [
    ('0.2.0a1','0.2.0~a1'),('0.2.0b2','0.2.0~b2'),('0.2.0rc3','0.2.0~rc3'),('0.2.0','0.2.0'),
])
def test_site_package_version_preserves_real_debian_prerelease_upgrade_order(project, expected):
    converted = build_module._debian_version(project)
    assert converted == expected
    assert subprocess.run(['dpkg','--validate-version',converted], capture_output=True).returncode == 0
    if project != '0.2.0':
        subprocess.run(['dpkg','--compare-versions',converted+'+20261012000000.example','lt','0.2.0'], check=True)
    subprocess.run(['dpkg','--compare-versions','0.1.0+20261011000000.example','lt',converted], check=True)


@pytest.mark.parametrize('project', ['0.2.0.dev1','0.2.0.post1','0.2.0+private','1!0.2.0'])
def test_formal_site_package_rejects_non_release_version_forms(project):
    with pytest.raises(RuntimeError, match='project version'):
        build_module._debian_version(project)
