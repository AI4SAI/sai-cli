"""Shared 80% byte and inode quota threshold warnings for human quota views."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Callable, Mapping


@dataclass(frozen=True)
class QuotaDimensionWarning:
    dimension: str
    used_display: str
    limit_display: str
    limit_kind: str
    percent_display: str
    secondary_limit_display: str | None
    secondary_limit_kind: str | None
    secondary_percent_display: str | None
    origin_kind: str
    source: str
    observed_at: str | None
    delivery_state: str | None = None


def _to_fraction(value: str | int | Fraction) -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Fraction(value)
    return Fraction(str(value))


def reaches_warning_threshold(
    used: str | int | Fraction, limit: str | int | Fraction
) -> bool:
    """Return True at or above 80% of a positive limit using exact rational arithmetic."""
    used_frac = _to_fraction(used)
    limit_frac = _to_fraction(limit)
    if limit_frac <= 0 or used_frac < 0:
        return False
    return used_frac * 5 >= limit_frac * 4


def _format_percent(used: str | int | Fraction, limit: str | int | Fraction) -> str:
    ratio = _to_fraction(used) / _to_fraction(limit)
    tenths = (ratio.numerator * 1000) // ratio.denominator
    whole, frac = divmod(tenths, 10)
    return f"{whole}" if frac == 0 else f"{whole}.{frac}"


def _positive_fraction(value: str | int | None) -> Fraction | None:
    if value is None:
        return None
    amount = _to_fraction(value)
    return amount if amount > 0 else None


def _evaluate_dimension(
    *,
    dimension: str,
    used_raw: str | int | None,
    soft_raw: str | int | None,
    hard_raw: str | int | None,
    effective_raw: str | int | None = None,
    formatter: Callable[[str | int], str],
    origin_kind: str,
    source: str,
    observed_at: str | None,
    delivery_state: str | None = None,
) -> QuotaDimensionWarning | None:
    if used_raw is None:
        return None
    used = _to_fraction(used_raw)
    soft = _positive_fraction(soft_raw)
    hard = _positive_fraction(hard_raw)
    effective = _positive_fraction(effective_raw)

    soft_warn = soft is not None and reaches_warning_threshold(used, soft)
    hard_warn = hard is not None and reaches_warning_threshold(used, hard)

    if soft_warn:
        assert soft is not None and soft_raw is not None
        if hard is not None and hard_raw is not None and hard == soft:
            return QuotaDimensionWarning(
                dimension=dimension,
                used_display=formatter(used_raw),
                limit_display=formatter(soft_raw),
                limit_kind="soft_hard",
                percent_display=_format_percent(used, soft),
                secondary_limit_display=None,
                secondary_limit_kind=None,
                secondary_percent_display=None,
                origin_kind=origin_kind,
                source=source,
                observed_at=observed_at,
                delivery_state=delivery_state,
            )
        return QuotaDimensionWarning(
            dimension=dimension,
            used_display=formatter(used_raw),
            limit_display=formatter(soft_raw),
            limit_kind="soft",
            percent_display=_format_percent(used, soft),
            secondary_limit_display=formatter(hard_raw) if hard is not None and hard_raw is not None else None,
            secondary_limit_kind="hard" if hard is not None else None,
            secondary_percent_display=_format_percent(used, hard) if hard_warn and hard is not None else None,
            origin_kind=origin_kind,
            source=source,
            observed_at=observed_at,
            delivery_state=delivery_state,
        )

    if hard_warn:
        assert hard is not None and hard_raw is not None
        return QuotaDimensionWarning(
            dimension=dimension,
            used_display=formatter(used_raw),
            limit_display=formatter(hard_raw),
            limit_kind="hard",
            percent_display=_format_percent(used, hard),
            secondary_limit_display=None,
            secondary_limit_kind=None,
            secondary_percent_display=None,
            origin_kind=origin_kind,
            source=source,
            observed_at=observed_at,
            delivery_state=delivery_state,
        )

    if effective is not None and effective_raw is not None:
        if reaches_warning_threshold(used, effective):
            return QuotaDimensionWarning(
                dimension=dimension,
                used_display=formatter(used_raw),
                limit_display=formatter(effective_raw),
                limit_kind="effective",
                percent_display=_format_percent(used, effective),
                secondary_limit_display=None,
                secondary_limit_kind=None,
                secondary_percent_display=None,
                origin_kind=origin_kind,
                source=source,
                observed_at=observed_at,
                delivery_state=delivery_state,
            )
    return None


def render_warning_line(warning: QuotaDimensionWarning, *, language: str = "en-US") -> str:
    observed = warning.observed_at or ("未知" if language == "zh-CN" else "unknown")
    if language == "zh-CN":
        dim_label = "空间 (bytes)" if warning.dimension == "space" else "文件数 (inodes)"
        kind_label = {
            "soft": "软配额",
            "hard": "硬上限",
            "soft_hard": "软/硬上限",
            "effective": "生效配额",
        }[warning.limit_kind]
        extra = ""
        if warning.secondary_limit_display is not None:
            extra = f"；硬上限 {warning.secondary_limit_display}"
            if warning.secondary_percent_display is not None:
                extra += f" ({warning.secondary_percent_display}%)"
        origin_label = "缓存中心观测" if warning.origin_kind == "cached_central" else "按需文件系统观测"
        state_suffix = (
            f", state={warning.delivery_state}"
            if warning.delivery_state and warning.delivery_state != "ready"
            else ""
        )
        return (
            f"预警：{dim_label}已达{kind_label} {warning.percent_display}% "
            f"({warning.used_display} / {warning.limit_display}{extra}) · "
            f"{origin_label} ({warning.source}{state_suffix})，观测于 {observed}"
        )

    dim_label = "space (bytes)" if warning.dimension == "space" else "files (inodes)"
    kind_label = {
        "soft": "soft quota",
        "hard": "hard limit",
        "soft_hard": "soft/hard limit",
        "effective": "effective quota",
    }[warning.limit_kind]
    extra = ""
    if warning.secondary_limit_display is not None:
        extra = f"; hard limit {warning.secondary_limit_display}"
        if warning.secondary_percent_display is not None:
            extra += f" ({warning.secondary_percent_display}%)"
    origin_label = (
        "cached central observation"
        if warning.origin_kind == "cached_central"
        else "on-demand filesystem observation"
    )
    state_suffix = (
        f", state={warning.delivery_state}"
        if warning.delivery_state and warning.delivery_state != "ready"
        else ""
    )
    return (
        f"Warning: {dim_label} at {warning.percent_display}% of {kind_label} "
        f"({warning.used_display} / {warning.limit_display}{extra}) · "
        f"{origin_label} ({warning.source}{state_suffix}), observed {observed}"
    )


def evaluate_native_quota_item(
    values: Mapping[str, object],
    *,
    source: str,
    size_formatter: Callable[[str], str],
) -> list[QuotaDimensionWarning]:
    """Evaluate exact native byte/inode counters where 0 means unlimited."""
    observed_at = str(values["observed_at"]) if values.get("observed_at") else None
    warnings: list[QuotaDimensionWarning] = []
    space = _evaluate_dimension(
        dimension="space",
        used_raw=str(values["used_bytes"]),
        soft_raw=str(values["block_soft_bytes"]),
        hard_raw=str(values["block_hard_bytes"]),
        formatter=lambda v: size_formatter(str(v)),
        origin_kind="on_demand_filesystem",
        source=source,
        observed_at=observed_at,
    )
    if space is not None:
        warnings.append(space)
    inodes = _evaluate_dimension(
        dimension="inodes",
        used_raw=str(values["used_inodes"]),
        soft_raw=str(values["inode_soft"]),
        hard_raw=str(values["inode_hard"]),
        formatter=lambda v: f"{int(v):,}",
        origin_kind="on_demand_filesystem",
        source=source,
        observed_at=observed_at,
    )
    if inodes is not None:
        warnings.append(inodes)
    return warnings


def evaluate_central_quota_summary(values: Mapping[str, object]) -> list[QuotaDimensionWarning]:
    """Evaluate stored Portal quota observations without inventing missing metrics."""
    state = str(values.get("state") or "")
    if state == "unavailable":
        return []
    source = str(values.get("source") or "portal_quota_observation")
    observed_at = str(values["observed_at"]) if values.get("observed_at") is not None else None
    warnings: list[QuotaDimensionWarning] = []
    space = _evaluate_dimension(
        dimension="space",
        used_raw=values.get("used_tib"),  # type: ignore[arg-type]
        soft_raw=values.get("observed_soft_limit_tib"),  # type: ignore[arg-type]
        hard_raw=values.get("observed_hard_limit_tib"),  # type: ignore[arg-type]
        effective_raw=values.get("effective_total_tib"),  # type: ignore[arg-type]
        formatter=lambda v: f"{v} TiB",
        origin_kind="cached_central",
        source=source,
        observed_at=observed_at,
        delivery_state=state,
    )
    if space is not None:
        warnings.append(space)
    inodes = _evaluate_dimension(
        dimension="inodes",
        used_raw=values.get("used_inodes"),  # type: ignore[arg-type]
        soft_raw=values.get("inode_soft_limit"),  # type: ignore[arg-type]
        hard_raw=values.get("inode_hard_limit"),  # type: ignore[arg-type]
        formatter=lambda v: f"{int(v):,}",
        origin_kind="cached_central",
        source=source,
        observed_at=observed_at,
        delivery_state=state,
    )
    if inodes is not None:
        warnings.append(inodes)
    return warnings
