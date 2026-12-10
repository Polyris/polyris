#!/usr/bin/env python3
"""The polyris version that the docs and the examples tell a reader to install.

A copied install command must install the release the reader's platform runs. The 1.4.0
docs pinned 1.3.0, whose ``polyris-deploy`` cannot deploy a scheduled pipeline under the
1.4 deploy policy (the review of polyris.io/docs, 2026-12-10). ``scripts/release.sh`` sets
every pin to the release it cuts, and ``tests/docs/test_docs_version.py`` holds them to the
repository's version in between.

Usage:
    python3 scripts/docs_version.py files        # the tracked files that hold a pin
    python3 scripts/docs_version.py set vX.Y.Z   # set every pin to X.Y.Z
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent

#: Where a reader copies a version from: the README, the published docs and the examples.
SCOPE = ("README.md", "docs", "examples")
#: Not read by a user: the decision records and design notes keep the versions of their time.
UNSCANNED = ("docs/decisions/", "docs/design/", "docs/reference/STATE.md")

#: Each pattern's ``version`` group is the pinned release.
PATTERNS = (
    re.compile(r"archive/refs/tags/v(?P<version>\d+\.\d+\.\d+)\.tar\.gz"),
    re.compile(r"github\.com/Polyris/polyris@v(?P<version>\d+\.\d+\.\d+)"),
    re.compile(r"polyris-(?P<version>\d+\.\d+\.\d+)-py3-none-any\.whl"),
    re.compile(r"Polyris v(?P<version>\d+\.\d+\.\d+) is up"),
    re.compile(r'e\.g\. "polyris (?P<version>\d+\.\d+\.\d+)"'),
)


class Pin(NamedTuple):
    path: str
    line: int
    version: str


def files(root: Path = ROOT) -> list[str]:
    """The files of ``SCOPE`` that git tracks, apart from ``UNSCANNED``."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}  # a hook's GIT_DIR
    out = subprocess.run(["git", "ls-files", "-z", "--", *SCOPE], cwd=root, check=True,
                         capture_output=True, env=env).stdout.decode()
    return sorted(name for name in out.split("\0")
                  if name and not name.startswith(UNSCANNED) and (root / name).is_file())


def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def pins(root: Path = ROOT) -> list[Pin]:
    """Every pinned release in ``files()``."""
    found: list[Pin] = []
    for name in files(root):
        text = _text(root / name)
        for number, line in enumerate((text or "").splitlines(), start=1):
            found.extend(Pin(name, number, m.group("version")) for p in PATTERNS for m in p.finditer(line))
    return found


def pinned_files(root: Path = ROOT) -> list[str]:
    """The files that hold at least one pin."""
    return sorted({pin.path for pin in pins(root)})


def set_version(version: str, root: Path = ROOT) -> list[str]:
    """Set every pin to ``version`` (``X.Y.Z``) and return the files it changed."""
    changed = []
    for name in pinned_files(root):
        path = root / name
        text = path.read_text(encoding="utf-8")
        new = text
        for pattern in PATTERNS:
            new = pattern.sub(lambda m: m.group(0).replace(m.group("version"), version), new)
        if new != text:
            path.write_text(new, encoding="utf-8")
            changed.append(name)
    return changed


def main(argv: list[str]) -> int:
    if argv[:1] == ["files"] and len(argv) == 1:
        print("\n".join(pinned_files()))
        return 0
    if argv[:1] == ["set"] and len(argv) == 2 and re.fullmatch(r"v\d+\.\d+\.\d+", argv[1]):
        for name in set_version(argv[1][1:]):
            print(f"  {name}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
