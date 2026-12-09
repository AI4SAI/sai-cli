"""80% byte and inode quota threshold warnings across human quota views."""
from __future__ import annotations

from io import StringIO
import json
from pathlib import Path

import pytest
from rich.console import Console

from sai_cli.cli import main
from sai_cli.local_quota import LocalQuota, render_local_quota
from sai_cli.native_quota import NativeQuotaResult
from sai_cli.quota_warnings import reaches_warning_threshold
from sai_cli.render import render_native_quota, render_storage_quota_summary
from sai_cli.storage_summary import StorageQuotaSummary
from sai_cli.tui_quota import quota_view
from test_cli_integration import _env, _server
from test_local_quota import invoke as invoke_local, native_quota  # noqa: F401


def _local_fixture(
    *,
    used_bytes: int = 1024,
    soft_bytes: int = 10240,
    hard_bytes: int = 20480,
    used_inodes: int = 10,
    soft_inodes: int = 1000,
    hard_inodes: int = 2000,
    observed_at: str = "2026-12-10T00:00:00Z",
) -> LocalQuota:
    return LocalQuota(
        {
            "schema_version": "native.quota/v1",
            "source": "lfs_quota",
            "authority": "native",
            "coverage": "filesystem_project",
            "actor": {"user": "alice", "uid": 1000},
            "path": "/org/org-example/proj-study",
            "resolved_path": "/org/org-example/proj-study",
            "host": "login-a",
            "filesystem_device": {"major": 0, "minor": 42},
            "native_project_id": 42001,
            "observed_at": observed_at,
            "used_bytes": str(used_bytes),
            "block_soft_bytes": str(soft_bytes),
            "block_hard_bytes": str(hard_bytes),
            "block_grace": {"raw": "-", "state": "inactive", "remaining_seconds": None},
            "used_inodes": str(used_inodes),
            "inode_soft": str(soft_inodes),
            "inode_hard": str(hard_inodes),
            "inode_grace": {"raw": "-", "state": "inactive", "remaining_seconds": None},
            "native_usage_markers": {"space": False, "inodes": False},
        }
    )


def _central_fixture(**overrides: object) -> dict[str, object]:
    sample = json.loads(
        (Path(__file__).resolve().parents[1] / "contracts/storage-quota-summary/v1/sample.json").read_text()
    )
    sample.update(workspace_key="personal:user-1", site_id="site-a", **overrides)
    return sample


def _native_gateway_fixture(**item_overrides: str) -> dict[str, object]:
    sample = json.loads(
        (Path(__file__).resolve().parents[1] / "contracts/storage-native-quota/v1/sample.json").read_text()
    )
    sample["items"][0].update(item_overrides)
    return sample


@pytest.mark.parametrize(
    "name,kwargs,expected_space,expected_inodes",
    [
        ("below_both", {"used_bytes": 7999, "soft_bytes": 10000, "used_inodes": 799, "soft_inodes": 1000}, False, False),
        ("byte_only_exact_80", {"used_bytes": 8000, "soft_bytes": 10000, "hard_bytes": 12000, "used_inodes": 799, "soft_inodes": 1000}, True, False),
        ("inode_only_exact_80", {"used_bytes": 2048, "soft_bytes": 102400, "used_inodes": 800, "soft_inodes": 1000, "hard_inodes": 1200}, False, True),
        ("simultaneous_above_80", {"used_bytes": 9216, "soft_bytes": 10240, "hard_bytes": 10240, "used_inodes": 950, "soft_inodes": 1000, "hard_inodes": 1100}, True, True),
        ("zero_soft_hard_limit_80", {"used_bytes": 100, "soft_bytes": 0, "hard_bytes": 0, "used_inodes": 800, "soft_inodes": 0, "hard_inodes": 1000}, False, True),
        ("zero_as_unlimited_both", {"used_bytes": 10**15, "soft_bytes": 0, "hard_bytes": 0, "used_inodes": 10**9, "soft_inodes": 0, "hard_inodes": 0}, False, False),
    ],
)
def test_local_and_tui_quota_warnings_cover_threshold_boundaries_and_soft_hard_meanings(
    name: str, kwargs: dict[str, int], expected_space: bool, expected_inodes: bool
) -> None:
    quota = _local_fixture(**kwargs)
    rendered = render_local_quota(quota, width=120)
    assert ("Warning: space (bytes)" in rendered) is expected_space, name
    assert ("Warning: files (inodes)" in rendered) is expected_inodes, name
    if expected_space or expected_inodes:
        assert "on-demand filesystem observation (lfs_quota), observed 2026-12-10T00:00:00Z" in rendered
    if name == "zero_soft_hard_limit_80":
        assert "at 80% of hard limit (800 / 1,000)" in rendered
    if name == "inode_only_exact_80":
        assert "at 80% of soft quota (800 / 1,000; hard limit 1,200)" in rendered

    for language, marker in (("en-US", "on-demand filesystem observation"), ("zh-CN", "按需文件系统观测")):
        buf = StringIO()
        Console(file=buf, width=120, color_system=None).print(quota_view(quota, language=language))
        tui_text = buf.getvalue()
        if expected_space or expected_inodes:
            assert marker in tui_text and "2026-12-10T00:00:00Z" in tui_text
        else:
            assert "Warning:" not in tui_text and "预警：" not in tui_text


def test_exact_64bit_boundary_never_false_triggers_below_80_percent() -> None:
    limit = 10 * (2**50)  # 10 PiB exact integer
    exact = (limit * 4) // 5
    assert not reaches_warning_threshold(exact - 1, limit)
    assert reaches_warning_threshold(exact, limit)


def test_high_precision_64char_decimals_never_round_up_or_raise_invalid_operation(
    tmp_path: Path,
) -> None:
    # Counterexample 1: 30+ digit decimal strictly below 0.8 (would round to 4.0 under 28-digit Decimal).
    just_below_30 = "0.799999999999999999999999999999"
    just_below_64 = "0.7" + "9" * 61
    assert len(just_below_64) == 64
    assert not reaches_warning_threshold(just_below_30, "1")
    assert not reaches_warning_threshold(just_below_64, "1")

    for used_val in (just_below_30, just_below_64):
        below_payload = _central_fixture(
            used_tib=used_val,
            effective_total_tib="1",
            observed_soft_limit_tib="1",
            observed_hard_limit_tib="1",
            used_inodes=0,
        )
        rendered_below = render_storage_quota_summary(
            StorageQuotaSummary.from_payload(
                below_payload, workspace_key="personal:user-1", site_id="site-a", request_id="hp-below"
            )
        )
        assert "Warning:" not in rendered_below and "79.9%" not in rendered_below

    exact_above_64 = "0.8" + "0" * 60 + "1"
    assert reaches_warning_threshold(exact_above_64, "1")

    # Counterexample 2: used=1 (and 64-digit integer) with tiny positive decimal limit 1e-54 (and 1e-62).
    limit_1e_minus_54 = "0." + "0" * 53 + "1"
    limit_1e_minus_62 = "0." + "0" * 61 + "1"
    assert len(limit_1e_minus_62) == 64
    for tiny_limit, expected_pct in (
        (limit_1e_minus_54, "1" + "0" * 56 + "%"),
        (limit_1e_minus_62, "1" + "0" * 64 + "%"),
    ):
        tiny_payload = _central_fixture(
            used_tib="1",
            effective_total_tib=tiny_limit,
            observed_soft_limit_tib=tiny_limit,
            observed_hard_limit_tib=None,
            used_inodes=0,
        )
        summary = StorageQuotaSummary.from_payload(
            tiny_payload, workspace_key="personal:user-1", site_id="site-a", request_id="hp-tiny"
        )
        rendered_tiny = render_storage_quota_summary(summary)
        assert f"Warning: space (bytes) at {expected_pct} of soft quota (1 TiB / {tiny_limit} TiB)" in rendered_tiny

        with _server(tiny_payload) as (origin, _):
            out, err = StringIO(), StringIO()
            rc = main(
                ["storage", "quota-summary", "--site", "site-a", "--base-url", origin, "--workspace-key", "personal:user-1"],
                environ=_env(tmp_path),
                stdout=out,
                stderr=err,
            )
        assert rc == 0 and not err.getvalue() and json.loads(out.getvalue()) == tiny_payload


def test_central_summary_and_gateway_native_quota_identify_provenance_and_handle_missing_or_stale_data(
    tmp_path: Path,
) -> None:
    # Inode-only at 80% on a cached/stale central observation (with drift state).
    inode_warn_payload = _central_fixture(
        state="drift",
        used_tib="1.50000000",
        effective_total_tib="10.00000000",
        observed_soft_limit_tib="10.00000000",
        observed_hard_limit_tib="12.00000000",
        used_inodes=80000,
        inode_soft_limit=100000,
        inode_hard_limit=120000,
        observed_at="2026-08-01T12:00:00Z",
    )
    summary = StorageQuotaSummary.from_payload(
        inode_warn_payload, workspace_key="personal:user-1", site_id="site-a", request_id="r1"
    )
    text = render_storage_quota_summary(summary)
    assert "Warning: space" not in text
    assert (
        "Warning: files (inodes) at 80% of soft quota (80,000 / 100,000; hard limit 120,000) · "
        "cached central observation (portal_quota_observation, state=drift), observed 2026-08-01T12:00:00Z"
    ) in text

    # Just below 80% in TiB (7.99999999 / 10.00000000) and unavailable inodes (None) -> zero warnings, no invented inodes.
    below_and_null_inodes = _central_fixture(
        used_tib="7.99999999",
        used_inodes=None,
        inode_soft_limit=None,
        inode_hard_limit=None,
    )
    text_below = render_storage_quota_summary(
        StorageQuotaSummary.from_payload(
            below_and_null_inodes, workspace_key="personal:user-1", site_id="site-a", request_id="r2"
        )
    )
    assert "Warning:" not in text_below

    # High bytes with unavailable/null inodes warns ONLY on space and never invents an inode reading from bytes.
    bytes_only_null_inodes = _central_fixture(
        used_tib="8.50000000",
        observed_soft_limit_tib=None,
        observed_hard_limit_tib=None,
        effective_total_tib="10.00000000",
        used_inodes=None,
        inode_soft_limit=None,
        inode_hard_limit=None,
        observed_at=None,
    )
    text_bytes = render_storage_quota_summary(
        StorageQuotaSummary.from_payload(
            bytes_only_null_inodes, workspace_key="personal:user-1", site_id="site-a", request_id="r3"
        )
    )
    assert "Warning: space (bytes) at 85% of effective quota (8.50000000 TiB / 10.00000000 TiB)" in text_bytes
    assert "cached central observation (portal_quota_observation), observed unknown" in text_bytes
    assert "Warning: files (inodes)" not in text_bytes

    # Unavailable delivery state emits no quota threshold warning.
    unavailable_payload = _central_fixture(state="unavailable", used_tib="9.50000000", used_inodes=95000)
    text_unavail = render_storage_quota_summary(
        StorageQuotaSummary.from_payload(
            unavailable_payload, workspace_key="personal:user-1", site_id="site-a", request_id="r4"
        )
    )
    assert "Warning:" not in text_unavail

    # Script-consumed JSON output of storage quota-summary remains byte-for-byte identical to the contract payload.
    with _server(inode_warn_payload) as (origin, _):
        out, err = StringIO(), StringIO()
        rc = main(
            ["storage", "quota-summary", "--site", "site-a", "--base-url", origin, "--workspace-key", "personal:user-1"],
            environ=_env(tmp_path),
            stdout=out,
            stderr=err,
        )
    assert rc == 0 and not err.getvalue()
    assert json.loads(out.getvalue()) == inode_warn_payload

    # On-demand site-gateway native quota identifies lustre_quota and exact observation time.
    native_warn = NativeQuotaResult.from_payload(
        _native_gateway_fixture(
            used_bytes="100",
            block_soft_bytes="1048576",
            block_hard_bytes="2097152",
            used_inodes="80",
            inode_soft="100",
            inode_hard="200",
            observed_at="2026-09-23T00:00:00Z",
        ),
        site_id="site-a",
        workspace_key="project:example",
        request_id="r5",
    )
    native_text = render_native_quota(native_warn)
    assert "Warning: space" not in native_text
    assert (
        "Warning: files (inodes) at 80% of soft quota (80 / 100; hard limit 200) · "
        "on-demand filesystem observation (lustre_quota), observed 2026-09-23T00:00:00Z"
    ) in native_text


def test_local_quota_cli_preserves_json_fields_and_warns_in_table_when_inodes_hit_80_first(
    native_quota, monkeypatch
) -> None:
    env, target = native_quota
    # Bytes at 10% (1024 / 10240 KiB), inodes at 80% (800 / 1000).
    env["QUOTA_FIELDS"] = "1024|10240|20480|-|800|1000|2000|-|"
    baseline_keys = {
        "schema_version", "source", "authority", "coverage", "actor", "path", "resolved_path",
        "host", "filesystem_device", "native_project_id", "observed_at", "used_bytes",
        "block_soft_bytes", "block_hard_bytes", "block_grace", "used_inodes", "inode_soft",
        "inode_hard", "inode_grace", "native_usage_markers",
    }
    code, raw_json, err = invoke_local(env, "storage", "local-quota", str(target))
    assert code == 0 and not err
    parsed = json.loads(raw_json)
    assert set(parsed.keys()) == baseline_keys

    code, table_out, err = invoke_local(env, "storage", "local-quota", "--format", "table", str(target))
    assert code == 0 and not err
    assert "Warning: space" not in table_out
    assert "Warning: files (inodes) at 80% of soft quota (800 / 1,000; hard limit 2,000)" in table_out
    assert "on-demand filesystem observation (lfs_quota), observed " in table_out
