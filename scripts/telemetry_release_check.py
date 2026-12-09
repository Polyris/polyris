#!/usr/bin/env python3
"""Refuse a release whose telemetry receiver is not on the project's domain — called by scripts/release.sh.

    python3 scripts/telemetry_release_check.py

A release sends its pings to the address compiled into it, for good, and prints
the "What we collect" link for good (ADR #143 §7). Both are constants of
``polyris.telemetry``. Until the project's domain exists, the receiver is a test
address on ``cloudfront.net``; this check fails until both constants are https
addresses on one domain, the link's.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]


def refusal(receiver: str, link: str) -> Optional[str]:
    """Why a release with these addresses must not ship, or None."""
    for name, url in (("RECEIVER_URL", receiver), ("LINK", link)):
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return f"polyris.telemetry.{name} is not an https address: {url!r}"
    domain = ".".join(str(urlparse(link).hostname).split(".")[-2:])
    host = str(urlparse(receiver).hostname)
    if host != domain and not host.endswith(f".{domain}"):
        return (f"polyris.telemetry.RECEIVER_URL ({host}) is not on the project's domain, {domain}: "
                "a release would send there for good. Put the receiver behind the domain first.")
    return None


def main() -> int:
    sys.path.insert(0, str(ROOT))           # this checkout's polyris, never an installed one
    from polyris import telemetry

    reason = refusal(telemetry.RECEIVER_URL, telemetry.LINK)
    if reason:
        print(f"❌ {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
