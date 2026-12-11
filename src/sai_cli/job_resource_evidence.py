"""Public allocation evidence shared by estimates and settled job charges."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

from .errors import ContractError


_HOURS = re.compile(r"(?:0|[1-9][0-9]*)\.[0-9]{8}")
_ALLOCATED = ("cpu", "mem_mb", "gpu")
_RATIOS = ("cpu", "mem", "gpu")


def _dimensions(source: object, keys: tuple[str, ...], request_id: str) -> dict:
    if not isinstance(source, dict):
        raise ContractError(request_id=request_id)
    values = {key: source[key] for key in keys if key in source}
    for value in values.values():
        if value is None:
            continue
        if type(value) not in (int, float, str):
            raise ContractError(request_id=request_id)
        text = str(value)
        if len(text) > 128 or not text.isprintable():
            raise ContractError(request_id=request_id)
        try:
            if not Decimal(text).is_finite():
                raise ContractError(request_id=request_id)
        except InvalidOperation as exc:
            raise ContractError(request_id=request_id) from exc
    return values


def job_resource_evidence(row: dict, request_id: str) -> dict:
    """Project only recorded fields. Older Portal responses can omit either one."""
    fields = {}
    if "physical_gpu_hours" in row:
        hours = row["physical_gpu_hours"]
        if hours is not None and (
            not isinstance(hours, str) or len(hours) > 64 or not _HOURS.fullmatch(hours)
        ):
            raise ContractError(request_id=request_id)
        fields["physical_gpu_hours"] = hours
    if "resource_calculation" in row:
        calculation = row["resource_calculation"]
        if calculation is not None:
            if not isinstance(calculation, dict):
                raise ContractError(request_id=request_id)
            allocated = _dimensions(calculation.get("allocated"), _ALLOCATED, request_id)
            ratios = _dimensions(calculation.get("ratios"), _RATIOS, request_id)
            dominant = calculation.get("dominant_resources")
            if (not isinstance(dominant, list) or len(dominant) > len(_RATIOS)
                    or any(key not in _RATIOS or ratios.get(key) is None for key in dominant)
                    or len(set(dominant)) != len(dominant)):
                raise ContractError(request_id=request_id)
            calculation = {"allocated": allocated, "ratios": ratios, "dominant_resources": list(dominant)}
        fields["resource_calculation"] = calculation
    return fields
