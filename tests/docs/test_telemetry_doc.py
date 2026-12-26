"""docs/reference/TELEMETRY.md names every field the ping carries, and no other (ADR #143 §8, Principle #28).

The ping is what ``polyris.telemetry.build`` makes; the page's field table and its
example must list the same fields, and each object's keys, in the same order.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from polyris import telemetry
from tests.docs._helpers import REPO_ROOT

#: https://polyris.io/telemetry, the link every release prints (``telemetry.LINK``), redirects to this file on
#: ``main`` (the website, Polyris/Polyris.github.io: ``siteConfig.telemetry``). Moving or renaming it breaks that
#: link in every release until the website's redirect moves too.
DOC = REPO_ROOT / "docs" / "reference" / "TELEMETRY.md"


def _section(text: str, heading: str) -> str:
    start = text.index(f"## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start:end if end != -1 else len(text)]


def _ping() -> dict:
    return telemetry.build(row=None, pipelines=[], runs=[], now=datetime(2026, 12, 10, tzinfo=timezone.utc),
                           region="eu-central-1")


def test_the_field_table_lists_every_field_of_the_ping_in_order():
    section = _section(DOC.read_text(), "What the ping holds")
    rows = re.findall(r"^\| `(\w+)` \| (.+) \|$", section, re.MULTILINE)
    assert [name for name, _ in rows] == list(telemetry.FIELDS)
    described = dict(rows)
    for field, keys in (("tasks_per_pipeline", telemetry.TASKS_PER_PIPELINE), ("schedules", telemetry.SCHEDULES),
                        ("tasks_by_type", telemetry.TASK_TYPES), ("runs_24h", telemetry.RUN_STATUSES),
                        ("features", telemetry.FEATURES)):
        named = re.findall(r"`(\w+)`", described[field])
        assert list(dict.fromkeys(key for key in named if key in keys)) == list(keys), f"{field} names {named}"


def test_the_example_has_the_shape_of_a_ping():
    section = _section(DOC.read_text(), "What the ping holds")
    example = json.loads(re.search(r"```json\n(.+?)\n```", section, re.DOTALL).group(1))
    ping = _ping()
    assert list(example) == list(ping)
    for field, value in ping.items():
        if isinstance(value, dict):
            assert list(example[field]) == list(value), field
    assert len(json.dumps(example, separators=(",", ":"))) <= telemetry.MAX_BYTES


def test_the_page_names_the_answers_the_console_shows():
    section = _section(DOC.read_text(), "What the console shows")
    for status in ("202", "409", "400", "403", "405", "413", "429", "502", "503", "504"):
        assert f"`{status}`" in section
