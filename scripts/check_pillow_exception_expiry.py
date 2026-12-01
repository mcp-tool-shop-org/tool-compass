#!/usr/bin/env python3
"""check_pillow_exception_expiry.py — date gate for the dated Pillow
exception (#157) in .github/workflows/ci.yml.

.github/workflows/ci.yml's "Audit Web UI extra for vulnerabilities" step
carries a block of ``--ignore-vuln`` flags, justified by a comment that
reads "until 2026-12-10 (#157)". A comment is not enforcement: nothing
stopped that date from quietly sliding into the past while the flags kept
suppressing the same 40 advisories forever. This script is the
enforcement — it fails loudly, naming #157 and the expiry date, once the
clock runs out while the flags are still there.

Usage:
    python scripts/check_pillow_exception_expiry.py [path/to/ci.yml]

Exit codes:
    0  no dated exception present, or still within its date budget
    1  the --ignore-vuln flags are still present AND today (UTC) has
       reached or passed the expiry date (2026-12-10)
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

# Keep in sync with the comment above the --ignore-vuln block in
# .github/workflows/ci.yml ("Dated exception until 2026-12-10 (#157)").
# This script enforces that date; it does NOT touch the --ignore-vuln
# list itself.
EXPIRY_DATE = date(2026, 12, 10)
ISSUE_REF = "#157"

_IGNORE_VULN_RE = re.compile(r"--ignore-vuln\b")


def ignore_vuln_present(ci_yaml_text: str) -> bool:
    """Return True if ``ci_yaml_text`` still carries any active --ignore-vuln flag (ignoring YAML # comments)."""
    for line in ci_yaml_text.splitlines():
        code = line.split("#", 1)[0]
        if _IGNORE_VULN_RE.search(code):
            return True
    return False


def check_expiry(ci_yaml_text: str, today: date) -> str | None:
    """Return an actionable failure message, or None if the gate passes.

    The dated Pillow exception is only valid while BOTH hold:
      * the workflow text still carries ``--ignore-vuln`` flags, and
      * ``today`` (UTC) is strictly before ``EXPIRY_DATE``.

    Once the flags are removed there is nothing left to re-read, so the
    date no longer matters — the gate passes unconditionally. This keeps
    the check from nagging forever after someone has already done the
    work of dropping the exception.
    """
    if not ignore_vuln_present(ci_yaml_text):
        return None
    if today >= EXPIRY_DATE:
        return (
            f"Dated Pillow exception ({ISSUE_REF}) in "
            f".github/workflows/ci.yml expired on {EXPIRY_DATE.isoformat()} "
            f"(today UTC: {today.isoformat()}), but its --ignore-vuln flags "
            f"are still present. Re-read the exception against {ISSUE_REF}: "
            f"either drop the --ignore-vuln flags now that gradio/pillow "
            f"advisories are fixed upstream, or renew the exception with a "
            f"new reviewed date."
        )
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "ci_yaml",
        nargs="?",
        default=str(
            Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
        ),
        help="Path to the workflow file to check (default: .github/workflows/ci.yml)",
    )
    parser.add_argument(
        "--today",
        default=None,
        metavar="YYYY-MM-DD",
        help="Override today's UTC date (testing only; defaults to the "
        "real current UTC date).",
    )
    args = parser.parse_args(argv)

    ci_yaml_path = Path(args.ci_yaml)
    text = ci_yaml_path.read_text(encoding="utf-8")
    today = (
        date.fromisoformat(args.today)
        if args.today is not None
        else datetime.now(UTC).date()
    )

    message = check_expiry(text, today)
    if message is not None:
        print(f"::error::{message}", file=sys.stderr)
        return 1

    print(
        f"Pillow exception ({ISSUE_REF}) date check OK "
        f"(today UTC: {today.isoformat()}, expires {EXPIRY_DATE.isoformat()})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
