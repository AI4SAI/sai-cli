"""Select rows from a complete, authorized billing snapshot."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from .contracts import RunningEstimateItem, RunningEstimateResult
from .errors import ConfigError
from .job_observations import JOB_SELECTOR_RE


ESTIMATE_SORT_FIELDS = {
    "effective-estimate": "cash_before_credit_cny",
    "physical-gpu-hours": "physical_gpu_hours",
}


def validate_selection(job_id: str | None, sort_by: str | None) -> None:
    if job_id is not None and (not isinstance(job_id, str) or not JOB_SELECTOR_RE.fullmatch(job_id)):
        raise ConfigError("--job-id requires a numeric job ID or a complete array task ID")
    if sort_by is not None and sort_by not in ESTIMATE_SORT_FIELDS:
        raise ConfigError("unsupported running estimate sort")
    if job_id is not None and sort_by is not None:
        raise ConfigError("choose either --job-id or --sort")


def select_estimates(result: RunningEstimateResult, *, job_id: str | None, sort_by: str | None) -> RunningEstimateResult:
    if job_id is not None:
        return replace(result, items=tuple(item for item in result.items if item.values["job_id_raw"] == job_id))
    if sort_by is None:
        return result
    field = ESTIMATE_SORT_FIELDS[sort_by]

    def sort_key(item: RunningEstimateItem) -> tuple[bool, Decimal]:
        value = item.values.get(field)
        return (False, Decimal(0)) if value is None else (True, Decimal(value))

    return replace(result, items=tuple(sorted(result.items, key=sort_key, reverse=True)))
