"""Cron cadence inference for pipeline backfill partition expansion.

Per ADR #52: pipeline backfill needs to know cadence to expand date range
into partition keys (one per cron firing, not blindly one per day).

This module provides ``infer_cron_cadence(cron_string)`` that returns
``"hourly" | "daily" | "weekly" | "monthly" | None``. ``None`` means
ambiguous cron — caller falls back to ``"daily"`` with warning surfaced
in backfill preview.

Inference is best-effort. We do NOT try to support pathological cron
patterns; if pattern is irregular, return ``None`` and let the caller
handle it. See ADR #52 "edge cases" section for the supported matrix.

Supported input formats:
- Standard 5-field cron: ``"0 8 * * *"``
- AWS EventBridge 6-field cron (Year as 6th field): ``"cron(0 0 1 * ? *)"``
  — bare 6-field without the wrapper is also accepted.
- AWS EventBridge ``rate(N unit)`` expressions: ``"rate(1 day)"``,
  ``"rate(7 days)"`` (→ "weekly"), ``"rate(1 hour)"``
- ``@shorthand`` aliases: ``@daily``, ``@weekly``, ``@monthly``, etc.
"""

import re
from typing import Optional

from .constants import SCHEDULE_PRESETS

Granularity = str  # Literal["hourly", "daily", "weekly", "monthly"]

# AWS EventBridge rate() expressions — map common units to granularity.
_RATE_PATTERN = re.compile(r"^rate\(\s*(\d+)\s+(minute|minutes|hour|hours|day|days)\s*\)$")

# A cron shorthand of other schedulers that is no polyris preset (SCHEDULE_PRESETS).
_CRON_SHORTHANDS = {
    "@midnight": "daily",
}


def _is_single_value(field: str) -> bool:
    """Field represents exactly one value (number or named day)."""
    if not field or field == "*":
        return False
    if "," in field or "-" in field or "/" in field or "?" in field:
        return False
    # Reject "L" (last-day), "#" (nth weekday-of-month) — not single-value semantically
    if "L" in field.upper() or "#" in field:
        return False
    return True


def _is_wildcard_step(field: str) -> bool:
    """Field is ``*/N`` step pattern."""
    return bool(re.match(r"^\*/\d+$", field))


def infer_cron_cadence(cron: Optional[str]) -> Optional[Granularity]:
    """Infer a backfill granularity from a cron string.

    Args:
        cron: Standard 5-field cron, AWS EventBridge ``cron(...)``,
              AWS EventBridge ``rate(...)``, or ``@shorthand``.
              Empty, ``None`` or ``"@once"`` (no schedule) returns ``"daily"``.

    Returns:
        ``"hourly" | "daily" | "weekly" | "monthly"`` for recognized
        patterns; ``None`` for ambiguous ones. The caller defaults
        ``None`` to ``"daily"`` and surfaces a warning.
    """
    if cron is not None:
        cron = cron.strip()
        # The registry keeps a preset as written: read it as the expression it stands for. @once stands
        # for none, and its pipeline has no schedule, as one without a schedule (DAG.schedule_expression).
        cron = SCHEDULE_PRESETS.get(cron, cron)
    if not cron:
        return "daily"

    # Shorthand: @midnight.
    if cron in _CRON_SHORTHANDS:
        return _CRON_SHORTHANDS[cron]

    # AWS rate(N unit) expression
    m = _RATE_PATTERN.match(cron)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        if unit.startswith("minute"):
            return "hourly"  # sub-hourly cadence buckets as hourly
        if unit.startswith("hour"):
            if n == 1:
                return "hourly"
            return None  # sub-daily cadence; same logic as */N in hours field
        if unit.startswith("day"):
            if n == 1:
                return "daily"
            if n == 7:
                return "weekly"  # rate(7 days) runs once a week
            return None
        return None  # pragma: no cover -- _RATE_PATTERN only admits minute/hour/day units, all handled above, so this fallthrough is unreachable

    # Strip AWS EventBridge cron(...) wrapper if present.
    if cron.startswith("cron(") and cron.endswith(")"):
        cron = cron[5:-1].strip()

    parts = cron.split()

    # Accept 6-field EventBridge cron (Minutes Hours Day-of-month Month Day-of-week Year).
    # Year pinned to a specific value means a non-recurring one-off — ambiguous for backfill.
    if len(parts) == 6:
        if parts[5] != "*":
            return None
        parts = parts[:5]
    elif len(parts) != 5:
        return None

    # EventBridge uses "?" (no specific value) for mutually-exclusive day fields; treat as "*".
    parts = ["*" if f == "?" else f for f in parts]

    minute, hour, day_month, month, day_week = parts

    # Month must be wildcard for our four granularities (no quarterly/yearly)
    if month != "*":
        return None

    # Hourly: hour field fires on every hour (wildcard or */1).
    # Sub-daily steps like */6 fire every N hours — not classifiable as hourly
    # and would over-expand backfill partitions by N×.
    if hour in ("*", "*/1"):
        return "hourly"

    if _is_wildcard_step(hour):
        return None  # sub-daily cadence; caller falls back to daily with warning

    # From here, hour must be a single fixed value
    if not _is_single_value(hour):
        return None

    # Daily: both day fields wildcard
    if day_month == "*" and day_week == "*":
        return "daily"

    # Weekly: day-of-week single (named or numeric), day-of-month wildcard
    if day_month == "*" and _is_single_value(day_week):
        return "weekly"

    # Monthly: day-of-month single number, day-of-week wildcard
    if _is_single_value(day_month) and day_week == "*":
        return "monthly"

    # Anything else (multi-day weekdays, twice-monthly, etc.) → ambiguous
    return None
