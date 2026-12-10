"""Shared loaders for docs audit tests.

Each `test_*.py` in this directory implements one drift check between docs
and code. They all share the same doc-discovery + suppression rules,
extracted here to avoid drift between them.

Suppression:
- Whole file — matches `DEFAULT_SKIP_GLOBS` (historical ADR archives,
  spikes, changelog, meta-docs).
- Single line — append `<!-- audit-docs: skip-line -->` at end of line.
"""
from __future__ import annotations

import fnmatch
import os
import subprocess
from pathlib import Path
from typing import Iterable


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DOCS_DIR = REPO_ROOT / "docs"


def git_env() -> dict[str, str]:
    """The environment without git's ``GIT_*`` variables, so git finds the repository from its working directory.

    A hook sets ``GIT_DIR`` and ``GIT_INDEX_FILE``: with them, a git call in a test's
    temporary repository would write to the index of the repository the hook runs for.
    """
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def markdown_files(root: Path = REPO_ROOT, folder: str = "docs") -> list[Path]:
    """The ``.md`` files under ``folder`` that git would commit: tracked, or new and not ignored.

    polyris.io builds the docs from a release tag, so a file git ignores and that was
    never added, such as a maintainer's notes in ``docs/work/``, never reaches it. A scan
    of the working tree read those notes too, and failed in one checkout while CI passed.
    """
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", folder],
        cwd=root, check=True, capture_output=True, env=git_env(),
    ).stdout.decode()
    return sorted({root / name for name in out.split("\0")
                   if name.endswith(".md") and (root / name).is_file()})

# Historical / frozen docs — allowed to reference removed symbols, dead
# paths, obsolete flags. `adr-[0-9]*.md` matches only numbered ADR files;
# `docs/decisions/README.md` is the live index (Principle #29) and must stay audited.
DEFAULT_SKIP_GLOBS = (
    "docs/decisions/adr-[0-9]*.md",
    "docs/design/SPIKE_*.md",
    "docs/design/COMPLETENESS_REPORT_*.md",
    "docs/CLAUDE.md",
    "CHANGELOG.md",
)

SUPPRESS_MARKER = "<!-- audit-docs: skip-line -->"


def iter_docs() -> list[Path]:
    """Every `docs/**/*.md` git would commit plus root `README.md`, minus skip globs."""
    files: list[Path] = []
    for p in markdown_files():
        rel = p.relative_to(REPO_ROOT).as_posix()
        if any(fnmatch.fnmatch(rel, g) for g in DEFAULT_SKIP_GLOBS):
            continue
        files.append(p)
    readme = REPO_ROOT / "README.md"
    if readme.exists():
        files.append(readme)
    return sorted(files)


def iter_lines(path: Path) -> Iterable[tuple[int, str]]:
    """Yield (lineno, line) — 1-indexed, empty on read error."""
    try:
        with path.open() as fh:
            for i, line in enumerate(fh, start=1):
                yield i, line
    except (OSError, UnicodeDecodeError):
        return


def rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def has_suppress(line: str) -> bool:
    return SUPPRESS_MARKER in line


def format_findings(category: str, findings: list[tuple[str, int, str]]) -> str:
    """Format `[(file, line, message), ...]` into a pytest failure body."""
    lines = [f"docs audit [{category}]: {len(findings)} finding(s)"]
    for file, lineno, message in sorted(findings):
        lines.append(f"  {file}:{lineno}  {message}")
    return "\n".join(lines)
