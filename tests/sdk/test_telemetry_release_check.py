"""scripts/telemetry_release_check.py — no release sends its pings off the project's domain (ADR #143 §7)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("telemetry_release_check",
                                               REPO_ROOT / "scripts" / "telemetry_release_check.py")
assert _spec and _spec.loader
check = importlib.util.module_from_spec(_spec)
sys.modules["telemetry_release_check"] = check
_spec.loader.exec_module(check)

LINK = "https://polyris.io/telemetry"


@pytest.mark.parametrize("receiver", ["https://telemetry.polyris.io/", "https://polyris.io/ping"])
def test_a_receiver_on_the_links_domain_may_ship(receiver):
    assert check.refusal(receiver, LINK) is None
    assert check.refusal(receiver, "https://docs.polyris.io/telemetry") is None


@pytest.mark.parametrize("receiver,link,says", [
    ("https://d2tfr3fn9jh9ai.cloudfront.net/", LINK, "is not on the project's domain, polyris.io"),
    ("https://polyris.io.example.com/", LINK, "is not on the project's domain"),
    ("http://telemetry.polyris.io/", LINK, "RECEIVER_URL is not an https address"),
    ("https://telemetry.polyris.io/", "polyris.io/telemetry", "LINK is not an https address"),
])
def test_a_receiver_off_the_domain_or_without_https_refuses_the_release(receiver, link, says):
    assert says in str(check.refusal(receiver, link))


def test_the_check_reads_this_checkouts_constants(capsys):
    from polyris import telemetry

    assert check.main() == (1 if check.refusal(telemetry.RECEIVER_URL, telemetry.LINK) else 0)


def test_release_sh_runs_it_before_the_gates():
    release = (REPO_ROOT / "scripts" / "release.sh").read_text(encoding="utf-8")
    assert release.index("python3 scripts/telemetry_release_check.py") < release.index("make check\n")


def test_the_release_workflow_runs_it_before_it_publishes():
    """A tag pushed without release.sh still meets the check: the workflow publishes an immutable release."""
    workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert workflow.index("python scripts/telemetry_release_check.py") < workflow.index("name: Create draft release")
