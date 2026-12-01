"""DEC-08: report per-target employer, vacancy and country evidence for owner review (offline; approves nothing).

    python -m ejs.apps.evidence_review --envelope PATH SHA256 --inventory PATH SHA256 \\
        --target HANDOFF SHA256 PACKAGE SHA256 [ATTESTATION SHA256] [--target ...] --out DIR

Every input is the owner's own local file, pinned by the sha256 the owner supplies:
the envelope draft, ``inventory.json`` and, per target (at most 5), ``handoff.json``,
``eligibility.json`` and ``country-attestation.json``. Writes
``evidence-review-report.json`` (0600, never overwriting) into ``DIR``: an existing
directory owned by the caller, mode 0700, outside the repository and the approval root.
Also reads the fixed owner-published F05 record and the private qualification-detail.json
next to eligibility.json. Prints status, report sha256 and per-status counts only. The owner
reviews the original observation independently
(docs/STANDING_ENVELOPE_RUNBOOK.md, section 3).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys


class _Rejected(Exception):
    pass


class _QuietParser(argparse.ArgumentParser):
    """Argument errors never echo a supplied value: no usage, no message."""

    def error(self, message):
        raise _Rejected

    def exit(self, status=0, message=None):
        raise _Rejected


def _reject() -> int:
    print(json.dumps({"status": "REJECTED"}))
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _QuietParser(description="Report target evidence for owner review; approves nothing.",
                          add_help=False, allow_abbrev=False)
    pin = dict(nargs=2, metavar=("PATH", "SHA256"))
    parser.add_argument("--envelope", required=True, help="the envelope draft", **pin)
    parser.add_argument("--inventory", required=True, help="the approved inventory.json", **pin)
    parser.add_argument("--target", action="append", required=True, nargs="+",
                        help="HANDOFF SHA256 PACKAGE SHA256 [ATTESTATION SHA256] (repeatable)")
    parser.add_argument("--out", required=True, help="existing 0700 directory owned by you")
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
        if any(len(values) not in (4, 6) for values in args.target):
            raise _Rejected
    except _Rejected:
        return _reject()

    from ejs.services.evidence_review import ReviewInputs, read_review_target, write_evidence_review
    from ejs.services.inventory_builder import read_pinned
    try:
        def read(path, sha256):
            return read_pinned(Path(path), sha256)

        envelope = read(*args.envelope)
        inventory = read(*args.inventory)
        targets = tuple(read_review_target(values, envelope) for values in args.target)
        inputs = ReviewInputs(envelope=envelope, inventory=inventory, targets=targets)
        digests, counts = write_evidence_review(Path(args.out), inputs,
                                                now=datetime.now(timezone.utc))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return _reject()
    print(json.dumps({"status": "REPORTED", "approved": False, "sha256": digests,
                      "counts": counts}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
