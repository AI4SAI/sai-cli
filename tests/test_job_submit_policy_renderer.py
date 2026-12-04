from __future__ import annotations

import json
from pathlib import Path
import stat
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "scripts" / "render_job_submit_policy.py"


def _valid_projection() -> dict:
    return {
        "schema_version": 3,
        "revision": "projection-42",
        "generated_at": 100,
        "gpu_policy": {"per_node_multiple": 4, "exempt_qos": ["z-qos", "a-qos", "a-qos"]},
    }


def _run(tmp_path: Path, payload: dict) -> subprocess.CompletedProcess[str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "projection.json"
    output = tmp_path / "snapshot.lua"
    source.write_text(json.dumps(payload), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(RENDERER), "--input", str(source), "--output", str(output)],
        capture_output=True,
        text=True,
    )


def test_renderer_writes_shared_policy_without_temporary_residue(tmp_path: Path) -> None:
    completed = _run(tmp_path, _valid_projection())
    assert completed.returncode == 0, completed.stderr
    output = tmp_path / "snapshot.lua"
    assert stat.S_IMODE(output.stat().st_mode) == 0o644
    assert not list(tmp_path.glob(".snapshot.lua.*"))


def test_renderer_rejects_unknown_projection_fields(tmp_path: Path) -> None:
    unknown = _valid_projection()
    unknown["extra"] = True
    completed = _run(tmp_path / "unknown", unknown)
    assert completed.returncode != 0
    assert "fields do not match" in completed.stderr


def test_renderer_rejects_code_in_qos_names(tmp_path: Path) -> None:
    payload = _valid_projection()
    payload["gpu_policy"]["exempt_qos"] = ['qos"] = os.execute("bad") --']
    completed = _run(tmp_path, payload)
    assert completed.returncode != 0 and "canonical token" in completed.stderr
    assert not (tmp_path / "snapshot.lua").exists()
