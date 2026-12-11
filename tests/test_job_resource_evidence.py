from copy import deepcopy

import pytest

from sai_cli.contracts import RunningEstimateItem
from sai_cli.errors import ContractError
from test_job_charges import parse as parse_charges, sample as charge_sample


@pytest.fixture(params=["estimate", "charge"])
def parsed_item(request, running_estimate_payload):
    def parse(fields):
        if request.param == "estimate":
            row = {**running_estimate_payload["items"][0], **fields}
            return RunningEstimateItem.from_payload(row, request_id="read").as_dict()
        body = charge_sample()
        body["items"][0].update(fields)
        return parse_charges(body).as_dict()["items"][0]

    return parse


def test_resource_evidence_stays_bound_to_the_server_row(parsed_item):
    recorded = {
        "allocated": {"cpu": 8, "mem_mb": "2048", "gpu": None},
        "ratios": {"gpu": "1E-8", "cpu": 0.5, "mem": "0.5000"},
        "dominant_resources": ["mem", "cpu"],
    }
    projected = deepcopy(recorded)
    projected["allocated"]["native_debug"] = "omit"
    projected["ratios"]["internal_weight"] = "omit"
    projected["audit"] = "omit"
    result = parsed_item({"physical_gpu_hours": "0.00000000", "resource_calculation": projected})
    assert result["physical_gpu_hours"] == "0.00000000"
    assert result["resource_calculation"] == recorded


def test_missing_resource_evidence_is_distinct_from_zero_or_empty_dimensions(parsed_item):
    legacy = parsed_item({})
    assert "physical_gpu_hours" not in legacy and "resource_calculation" not in legacy
    missing = parsed_item({"physical_gpu_hours": None, "resource_calculation": None})
    assert missing["physical_gpu_hours"] is None and missing["resource_calculation"] is None
    empty = {"allocated": {"gpu": 0}, "ratios": {"gpu": None}, "dominant_resources": []}
    assert parsed_item({"resource_calculation": empty})["resource_calculation"] == empty


@pytest.mark.parametrize("hours", ["-1.00000000", "NaN", "1e20", 1.25, False])
def test_physical_gpu_hours_must_be_a_recorded_nonnegative_decimal_string(parsed_item, hours):
    with pytest.raises(ContractError):
        parsed_item({"physical_gpu_hours": hours})


@pytest.mark.parametrize(("field", "malformed"), [
    ("allocated", {"cpu": False}),
    ("ratios", {"mem": "0.5\n"}),
    ("ratios", {"gpu": float("nan")}),
    ("ratios", []),
    ("dominant_resources", ["cpu", "cpu"]),
    ("dominant_resources", ["unknown"]),
    ("dominant_resources", ["mem"]),
])
def test_invalid_recorded_resource_calculation_is_reported(parsed_item, field, malformed):
    calculation = {"allocated": {}, "ratios": {"cpu": "1", "mem": None}, "dominant_resources": ["cpu"]}
    calculation[field] = malformed
    with pytest.raises(ContractError):
        parsed_item({"resource_calculation": calculation})
