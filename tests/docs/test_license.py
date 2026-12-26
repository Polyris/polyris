"""``LICENSE``, ``NOTICE`` and the trademark policy name one owner.

The company put its name into ``LICENSE``, and for a month the other two still named
someone else: the files that say whose code and name this is disagreed.
"""
from __future__ import annotations

import re

from tests.docs._helpers import REPO_ROOT


def _copyright_lines(name: str) -> list[str]:
    text = (REPO_ROOT / name).read_text(encoding="utf-8")
    return re.findall(r"^\s*(Copyright \d{4}.*?)\s*$", text, re.M)


def test_notice_carries_the_copyright_line_of_license() -> None:
    lines = _copyright_lines("LICENSE")
    assert len(lines) == 1, f"LICENSE has {len(lines)} copyright lines, not one: {lines}"
    assert _copyright_lines("NOTICE") == lines


def test_the_trademark_policy_names_the_owner_of_license() -> None:
    owner = re.sub(r"^Copyright [\d-]+ ", "", _copyright_lines("LICENSE")[0])
    policy = (REPO_ROOT / "docs/reference/TRADEMARK.md").read_text(encoding="utf-8")
    assert f"trademarks of {owner} " in policy
