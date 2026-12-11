from copy import deepcopy

import pytest

from sai_cli.contracts import RunningEstimateResult
from sai_cli.job_charges import JobCharges, render_job_charges
from sai_cli.render import render_running_estimate_table
from test_job_charges import sample


def recorded_basis():
    return {
        "allocated": {"cpu": 16, "mem_mb": "46000", "gpu": 1},
        "ratios": {"cpu": "0.5", "mem": "0.5", "gpu": "0.25"},
        "dominant_resources": ["cpu", "mem"],
    }


def assert_recorded_basis(text):
    unwrapped = " ".join(text.split())
    assert "Allocated: CPU 16, Memory 46000 MiB, GPU 1" in unwrapped
    assert "Capacity ratios: CPU 0.5, Memory 0.5, GPU 0.25" in unwrapped
    assert "Dominant: CPU + Memory" in unwrapped


@pytest.mark.parametrize("width", [40, 120])
def test_running_estimates_show_current_pricing_evidence_and_independent_card_time(running_estimate_payload, width):
    result = RunningEstimateResult.from_payload(running_estimate_payload, request_id="estimate-display")
    result.items[0].values.update(resource_calculation=recorded_basis(), physical_gpu_hours="1.25000001")
    result.items[1].values.update(resource_calculation=None, physical_gpu_hours="0.00000000")
    before = deepcopy(result.as_dict())
    text = render_running_estimate_table(result, width=width)
    assert_recorded_basis(text)
    assert "Physical GPU-h" in text and "1.25000001" in text
    assert "Resource basis: Not recorded" in text
    assert max(map(len, text.splitlines())) <= width
    if width == 40:
        assert "Physical GPU-h: 0\n" in text
        assert "Physical GPU-h: Not recorded" in text
    assert result.as_dict() == before


@pytest.mark.parametrize("detail,width", [(False, 40), (False, 120), (True, 80)])
def test_charge_list_and_exact_charge_show_frozen_allocation_and_all_dominant_resources(detail, width):
    data = sample()
    row = data["items"][0]
    row.update(resource_calculation=recorded_basis(), physical_gpu_hours="0.00000001")
    row["amounts"]["quantity"] = "16.00000000"
    before = deepcopy(data)
    text = render_job_charges(JobCharges(data), detail=detail, width=width)
    assert "Physical GPU-h" in text and "0.00000001" in text
    assert_recorded_basis(text)
    if not detail:
        assert max(map(len, text.splitlines())) <= width
    assert data == before


def test_old_settled_charge_keeps_unknown_card_time_and_zero_allocation_separate():
    data = sample()
    text = render_job_charges(JobCharges(data), detail=True)
    assert "Physical GPU-h: Not recorded" in text
    assert "Resource basis: Not recorded" in text
    data["items"][0]["resource_calculation"] = {
        "allocated": {"cpu": 2, "gpu": 0}, "ratios": {"cpu": "0.125", "gpu": "0"},
        "dominant_resources": ["cpu"],
    }
    text = render_job_charges(JobCharges(data), detail=True)
    assert "Physical GPU-h: Not recorded" in text
    assert "Allocated: CPU 2, GPU 0" in text and "Capacity ratios: CPU 0.125, GPU 0" in text
    assert "Dominant: CPU" in text and "Memory 0" not in text
