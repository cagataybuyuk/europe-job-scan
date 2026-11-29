"""DEC-07: draft the qualification inventory and its owner-review report (offline; approves nothing).

    python -m ejs.apps.inventory_builder --registry PATH SHA256 --proposal PATH SHA256 \\
        --cv PATH SHA256 [--approved-inventory PATH SHA256] [--evidence PATH SHA256 ...] --out DIR

Every input is the owner's own local file, pinned by the sha256 the owner supplies.
Writes ``inventory-draft.json`` and ``owner-review-report.json`` (0600, never
overwriting) into ``DIR``: an existing directory owned by the caller, mode 0700,
outside the repository and the approval root. Prints status, file names, sha256
digests and per-status counts only. New entries stay ``verified: false``; recording
the owner's approval is the manual procedure in docs/STANDING_ENVELOPE_RUNBOOK.md.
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
    parser = _QuietParser(description="Draft the qualification inventory; approves nothing.",
                          add_help=False, allow_abbrev=False)
    pin = dict(nargs=2, metavar=("PATH", "SHA256"))
    parser.add_argument("--registry", required=True, help="the current Fact Registry", **pin)
    parser.add_argument("--proposal", required=True, help="the CV-derived proposal", **pin)
    parser.add_argument("--cv", required=True, help="the CV file", **pin)
    parser.add_argument("--approved-inventory", help="the last owner-approved inventory", **pin)
    parser.add_argument("--evidence", action="append", default=[],
                        help="an authorized local evidence file (repeatable)", **pin)
    parser.add_argument("--out", required=True, help="existing 0700 directory owned by you")
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except _Rejected:
        return _reject()

    from ejs.services.inventory_builder import (
        MAX_EVIDENCE_BYTES, BuilderInputs, read_pinned, write_inventory_draft,
    )
    try:
        def read(pair, **limit):
            return read_pinned(Path(pair[0]), pair[1], **limit)

        inputs = BuilderInputs(
            registry=read(args.registry), proposal=read(args.proposal),
            cv=read(args.cv, limit=MAX_EVIDENCE_BYTES),
            evidence=tuple(read(pair, limit=MAX_EVIDENCE_BYTES) for pair in args.evidence),
            approved_inventory=read(args.approved_inventory) if args.approved_inventory else None)
        digests, counts = write_inventory_draft(Path(args.out), inputs,
                                                now=datetime.now(timezone.utc))
    except (OSError, PermissionError):
        return _reject()
    print(json.dumps({"status": "DRAFTED", "approved": False, "sha256": digests,
                      "counts": counts}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
