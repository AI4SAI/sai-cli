import json
import os
from pathlib import Path
import platform
import subprocess

import pytest

from test_local_jobs import invoke


@pytest.fixture(scope="module")
def compiled_reader(tmp_path_factory):
    include = os.environ.get("SAI_TEST_SLURM_INCLUDE_DIR")
    if not include:
        pytest.skip("site reader qualification requires matching Slurm headers and library")
    root = tmp_path_factory.mktemp("native-jobs")
    helper = root / "sai-slurm-jobs"
    source = Path(__file__).with_name("native_jobs_fixture.c")
    libdir = os.environ.get("SAI_TEST_SLURM_LIBRARY_DIR")
    library = str(Path(libdir) / "libslurm.so") if libdir else "-lslurm"
    subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-I", include,
                    str(source), library, "-o", str(helper)], check=True)
    header = json.loads(subprocess.check_output([str(helper), "--version"]))["slurm_header_version"]
    series = f"{header >> 16}.{(header >> 8) & 0xff:02d}"
    directory = root / "libexec" / platform.machine() / series
    directory.mkdir(parents=True)
    helper.rename(directory / helper.name)
    return root, f"{series}.{header & 0xff}-1"


@pytest.fixture
def native_library(compiled_reader, monkeypatch, tmp_path):
    root, version = compiled_reader
    monkeypatch.setattr("sai_cli.local_jobs.__file__", str(root / "site-packages/sai_cli/local_jobs.py"))
    command = tmp_path / "squeue"
    command.write_text('''#!/bin/sh
if [ "$1" = --version ]; then
    printf 'slurm %s\\n' "$NATIVE_FIXTURE_VERSION"
else
    printf '%s\\n' '{"meta":{"slurm":{"cluster":"cluster-a"}},"warnings":[],"errors":[],"jobs":[]}'
fi
''')
    command.chmod(0o755)
    env = {"PATH": str(tmp_path), "SLURM_CONF": "unused-fixture-config", "NATIVE_FIXTURE_VERSION": version}
    if "LD_LIBRARY_PATH" in os.environ:
        env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
    return env


def test_compiled_queue_preserves_resources_arrays_flags_and_text(native_library):
    code, output, errors = invoke(native_library, "jobs", "local", "-u", "*")
    assert code == 0, errors
    result = json.loads(output)
    assert result["source"] == "libslurm" and result["count"] == 4
    items = {row["job_id"] + "_" + str(row["array_task_id"]): row for row in result["items"]}
    assert items["42_None"]["mem_per_unit"] == "2G/CPU"
    assert items["44_None"]["mem_per_unit"] == "8G/node"
    assert items["44_None"]["state_label"] == "RUNNING,COMPLETING"
    assert items["40_0"]["start_time"] is None
    assert items["40_0"]["mem_per_unit"] == "15G/GPU"
    assert items["42_None"]["gpus_per_node"] == 3
    assert items["40_[2-8:2%2]"]["mem_per_unit"] is None
    assert items["40_[2-8:2%2]"]["reason_or_nodelist"] == "AssocGrpJobsLimit"
    assert items["42_None"]["name"] == 'sim|"\\\\x0a\\x1f中文'
    assert "private" not in output and "untrusted" not in output


@pytest.mark.parametrize("arguments,count", [
    ([], 3), (["-A", "RESEARCH", "-q", "NORMAL"], 4),
    (["-p", "other"], 4), (["-p", "elsewhere"], 0), (["-A", "elsewhere"], 0),
    (["-t", "R"], 1), (["-t", "CG"], 1), (["-t", "pd,cg"], 3), (["-t", "all"], 4),
])
def test_compiled_reader_applies_native_selectors(native_library, arguments, count):
    code, output, errors = invoke(native_library, "jobs", "local", *arguments)
    assert code == 0, errors
    assert json.loads(output)["count"] == count


def test_compiled_reader_empty_error_and_table_entry(native_library):
    code, output, errors = invoke(native_library, "jobs", "local", "-u", "*", "--format", "table")
    assert code == 0 and "2G/CPU" in output and "8G/node" in output and "15G/GPU" in output
    assert "\\x0a" in output and "\x1f" not in output
    code, output, errors = invoke({**native_library, "NATIVE_FIXTURE_EMPTY": "1"}, "jobs", "local")
    assert code == 0 and json.loads(output)["items"] == []
    code, output, errors = invoke({**native_library, "NATIVE_FIXTURE_FAILURE": "1"}, "jobs", "local")
    assert code == 6 and not output and "native_query_failed" in errors


def test_other_slurm_versions_use_the_installed_client(native_library):
    other = "25.11.0" if native_library["NATIVE_FIXTURE_VERSION"].startswith("26.") else "26.11.0"
    code, output, errors = invoke({**native_library, "NATIVE_FIXTURE_VERSION": other}, "jobs", "local")
    assert code == 0 and not errors
    assert json.loads(output)["source"] == "squeue"


def test_other_architectures_use_the_installed_client(native_library, monkeypatch):
    monkeypatch.setattr("sai_cli.local_jobs.platform.machine", lambda: "other")
    code, output, errors = invoke(native_library, "jobs", "local")
    assert code == 0 and not errors
    assert json.loads(output)["source"] == "squeue"


def test_explicit_native_cluster_selection_stays_with_squeue(native_library):
    code, output, errors = invoke({**native_library, "SLURM_CLUSTERS": "cluster-b"}, "jobs", "local")
    assert code == 0 and not errors
    assert json.loads(output)["source"] == "squeue"
