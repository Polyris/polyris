"""Every Markdown file under ``docs/`` is a page of ``docs/README.md``, or internal.

polyris.io builds its /docs from ``docs/`` at the latest release tag, and its build
fails on a ``.md`` file under ``docs/`` that the index does not list and that is not
internal (``docs/CLAUDE.md``, *polyris.io publishes these docs*). This test fails on
it in the pull request instead of at the release. It reads the files git would commit:
one git ignores and that was never added, such as the notes in ``docs/work/``,
never reaches the site.

The index is read as the website reads it (``scripts/docs/transform.ts`` in
Polyris.github.io): a page is the first link in the first column of a table row
under a ``## Section``, of any section; a link in prose adds no page.
"""
from __future__ import annotations

import posixpath
import re
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

import pytest

from tests.docs._helpers import DOCS_DIR, git_env, markdown_files, rel

INDEX = DOCS_DIR / "README.md"

#: The Markdown the site leaves out on purpose. ``UNPUBLISHED`` in the website's
#: ``scripts/docs/transform.ts`` holds the same list: change both together.
#: An entry ending in "/" covers its folder.
INTERNAL = ("docs/CLAUDE.md", "docs/reference/STATE.md", "docs/design/", "docs/decisions/")

_FENCE = re.compile(r"^ {0,3}(```|~~~)")
_SECTION = re.compile(r"^ {0,3}## ")
_ROW = re.compile(r"^\s*\|")
_DELIMITER = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_CELL_BORDER = re.compile(r"(?<!\\)\|")
_LINK = re.compile(r"(?<!!)\[(?:[^\]\\]|\\.)*\]\(\s*<?([^)\s>]*)")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)


def _page(url: str) -> Optional[str]:
    """The repository path a link of the index leads to, or None for a URL, an anchor or a path out of the repository."""
    if not url or url.startswith("#") or _SCHEME.match(url):
        return None
    path = posixpath.normpath(posixpath.join("docs", unquote(url.split("#")[0])))
    return None if path == ".." or path.startswith("../") else path


def indexed_pages(index: str) -> set[str]:
    """The repository paths that ``index``, the text of ``docs/README.md``, lists as pages."""
    pages: set[str] = set()
    in_section = in_fence = False
    table: list[str] = []
    for line in [*index.splitlines(), ""]:
        if _FENCE.match(line):
            in_fence = not in_fence
        if not in_fence and _ROW.match(line):
            table.append(line)
            continue
        if in_section and len(table) > 2 and _DELIMITER.match(table[1]):
            for row in table[2:]:
                cells = _CELL_BORDER.split(row.strip())
                link = _LINK.search(cells[1] if row.strip().startswith("|") else cells[0])
                page = _page(link.group(1)) if link else None
                if page:
                    pages.add(page)
        table = []
        if not in_fence and _SECTION.match(line):
            in_section = True
    return pages


def _internal(path: str) -> bool:
    return any(path.startswith(entry) if entry.endswith("/") else path == entry for entry in INTERNAL)


def test_every_markdown_file_under_docs_is_in_the_index_or_internal() -> None:
    listed = indexed_pages(INDEX.read_text(encoding="utf-8"))
    unlisted = [rel(path) for path in markdown_files()
                if path != INDEX and rel(path) not in listed and not _internal(rel(path))]
    assert not unlisted, (
        "polyris.io does not build with a .md file under docs/ that docs/README.md does not list "
        "(docs/CLAUDE.md, *polyris.io publishes these docs*). Add each to a table of docs/README.md, "
        "or move it where internal Markdown lives (" + ", ".join(INTERNAL) + "):\n  " + "\n  ".join(unlisted))


@pytest.mark.parametrize(("index", "pages"), [
    pytest.param("## A\n\n| Document | What |\n|---|---|\n| [X](x.md) and [Y](y.md) | [Z](z.md) |\n",
                 {"docs/x.md"}, id="the first link of the first column"),
    pytest.param("[X](x.md)\n\n## A\n\nSee [Y](y.md).\n", set(), id="a link in prose"),
    pytest.param("| Document | What |\n|---|---|\n| [X](x.md) | x |\n\n## A\n", set(),
                 id="a table before the first section"),
    pytest.param("## A\n\n| Document | What |\n|---|---|\n| [G](../GLOSSARY.md#terms) | g |\n"
                 "| [W](https://example.com/w.md) | w |\n| [T](#top) | t |\n",
                 {"GLOSSARY.md"}, id="a path out of docs, a URL and an anchor"),
])
def test_the_index_is_read_as_the_website_reads_it(index: str, pages: set[str]) -> None:
    assert indexed_pages(index) == pages


def test_the_files_read_are_those_git_would_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=git_env()).stdout.decode()

    hook_repo, repo = tmp_path / "hook-repo", tmp_path / "repo"
    for path in (hook_repo, repo):
        path.mkdir()
        git(path, "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(hook_repo / ".git"))  # as a git hook sets them
    monkeypatch.setenv("GIT_INDEX_FILE", str(hook_repo / ".git" / "index"))
    (repo / ".gitignore").write_text("docs/work/\n")
    for name in ("docs/kept.md", "docs/gone.md", "docs/new.md", "docs/work/notes.md", "docs/work/added.md",
                 "docs/image.png"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("# Title\n")
    git(repo, "add", "docs/kept.md", "docs/gone.md")
    git(repo, "add", "--force", "docs/work/added.md")
    (repo / "docs/gone.md").unlink()

    assert markdown_files(repo) == [repo / "docs/kept.md", repo / "docs/new.md", repo / "docs/work/added.md"]
    assert git(hook_repo, "ls-files") == ""
