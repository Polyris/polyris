"""The docs and the examples install the release this repository is at (``scripts/docs_version.py``).

The 1.4.0 docs told readers to install 1.3.0 in fourteen places, the CI example among
them, whose ``polyris-deploy`` cannot deploy a scheduled pipeline under the 1.4 deploy
policy (the review of polyris.io/docs, 2026-12-10).
"""
from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

from polyris.platform import is_downgrade
from tests.docs._helpers import REPO_ROOT, git_env

_spec = importlib.util.spec_from_file_location("docs_version", REPO_ROOT / "scripts" / "docs_version.py")
assert _spec and _spec.loader
docs_version = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(docs_version)


def _version() -> str:
    match = re.search(r'^version = "(.+)"', (REPO_ROOT / "pyproject.toml").read_text(), re.M)
    assert match, "pyproject.toml has no version"
    return match.group(1)


def test_every_pin_names_the_release_this_repo_is_at() -> None:
    """Between releases the repository may carry a pre-release version (1.5.0rc1), which has no
    tag to install: the pins then stay together on the last release, and release.sh moves them."""
    pins = docs_version.pins()
    assert pins, "no pinned version found: the patterns of scripts/docs_version.py no longer match the docs"
    version = _version()
    if re.fullmatch(r"\d+\.\d+\.\d+", version):
        wrong = [pin for pin in pins if pin.version != version]
    else:
        pinned = {pin.version for pin in pins}
        assert len(pinned) == 1 and is_downgrade(version, next(iter(pinned))), pinned
        wrong = []
    assert not wrong, f"these pins are not v{version}; run python3 scripts/docs_version.py set v{version}:\n  " + \
        "\n  ".join(f"{pin.path}:{pin.line} v{pin.version}" for pin in wrong)


def test_set_moves_every_kind_of_pin_and_nothing_else(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, env=git_env())

    git("init", "-q")
    pinned = (
        'pip install "polyris @ https://github.com/Polyris/polyris/archive/refs/tags/v1.3.0.tar.gz"\n'
        "RUN pip install 'polyris @ git+https://github.com/Polyris/polyris@v1.3.0'\n"
        '"--extra-py-files": "s3://bucket/polyris-1.0.0-py3-none-any.whl"\n'
        "✅ Polyris v1.3.0 is up: acme-dev\n"
        'polyris --version    # e.g. "polyris 1.3.0"\n'
    )
    kept = "Upgrade to 1.3 first; a pre-release such as `1.3.0rc1` sorts before `1.3.0`.\n"
    for name, text in {"docs/page.md": pinned + kept, "docs/decisions/adr-1-x.md": pinned,
                       "examples/1/run.py": pinned}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    git("add", ".")

    assert docs_version.set_version("1.4.0", root=tmp_path) == ["docs/page.md", "examples/1/run.py"]
    assert (tmp_path / "docs/page.md").read_text() == pinned.replace("1.3.0", "1.4.0").replace("1.0.0", "1.4.0") + kept
    assert (tmp_path / "docs/decisions/adr-1-x.md").read_text() == pinned
    assert {pin.version for pin in docs_version.pins(tmp_path)} == {"1.4.0"}


@pytest.mark.parametrize("command", ["python3 scripts/docs_version.py files", 'python3 scripts/docs_version.py set "$VERSION"'])
def test_the_release_script_sets_the_pins_and_commits_them(command: str) -> None:
    release = (REPO_ROOT / "scripts" / "release.sh").read_text()
    assert command in release
    assert '"${DOC_PIN_FILES[@]}"' in release.split("RELEASE_FILES=(", 1)[1].split(")", 1)[0]
