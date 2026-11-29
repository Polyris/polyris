"""The Retry of a DynamoDB state, as CLAUDE.md, *SFN Templates — Common Pitfalls*, 8 states it.

A failed condition is an answer, and an expression error or an oversized payload does not pass on a retry:
those are listed first with ``MaxAttempts: 0``; any other error is retried under ``States.ALL``, whatever name
AWS gives it. The tests of the generated ASL and of the templates check each DynamoDB state with this one
helper, and keep for themselves only which states they walk and how long each may wait.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable


def dynamodb_retry_wait(state: Dict[str, Any], *, never: Iterable[str], name: str) -> float:
    """Check the shape of ``state``'s Retry and return its longest wait in seconds (before jitter)."""
    first, rest = state["Retry"]
    assert set(first["ErrorEquals"]) == set(never) and first["MaxAttempts"] == 0, name
    assert rest["ErrorEquals"] == ["States.ALL"] and rest["MaxDelaySeconds"] == 60, name
    return sum(min(rest["IntervalSeconds"] * rest["BackoffRate"] ** i, rest["MaxDelaySeconds"])
               for i in range(rest["MaxAttempts"]))
