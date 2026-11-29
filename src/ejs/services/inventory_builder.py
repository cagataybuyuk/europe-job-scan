"""DEC-07 (AIW-118): offline draft of the qualification inventory for owner review.

From the pinned, current Fact Registry, a CV-derived proposal, the CV and authorized
local evidence files, this drafts an ``EJS-QUALIFICATION-INVENTORY-1`` and an
owner-review report. It drafts only. Owner decision (2026-11-29, Q1
``owner_approved_inventory``): an entry keeps ``verified: true`` only when the exact
entry (key, held, texts, source_ref) is in the pinned owner-approved inventory with
``verified: true`` and a fresh ``verified_at`` (at most 30 days), and the proposal
repeats it with non-empty evidence pinned in this run. Missing or unpinned evidence
is checked first and always wins; there is no evidence exemption for approved
entries. Every other entry is ``verified: false`` or left out. Texts are copied byte for
byte; nothing is inferred, merged or paraphrased. There is no approval code path:
recording the owner's approval is the manual procedure in
docs/STANDING_ENVELOPE_RUNBOOK.md. A draft with any unverified entry is rejected by
``inventory_eligibility`` as a whole, so it cannot yield a ``met`` result.

The Fact Registry (EJS-VERIFIED-FACTS-1) has no qualification rows. It must pass the
existing registry validator as a whole and anchors the candidate profile version.
No fact text, key, path or digest appears in errors.
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat

from ejs.services.current_fact_approval import MAX_REGISTRY_BYTES
from ejs.services.execution_manifest import (
    _EVIDENCE_REF, _HEX_64, _OPAQUE, _exact_object, _finite_float, _reject_constant,
    _unique_pairs, _utc,
)
from ejs.services.inventory_eligibility import (
    _ENTRY_KEYS, _EVIDENCE_KEYS, _INVENTORY_KEYS, INVENTORY_SCHEMA, MATCHING_RULE,
    MAX_ENTRIES, MAX_INVENTORY_EVIDENCE_AGE, MAX_LINES, _line, canonical_text,
)
from ejs.services.single_application_inputs import _EXPLICIT_SOURCE, _validate_facts
from ejs.services import standing_envelope_draft
from ejs.services.standing_envelope import _APPROVAL_ROOT

ERROR = "INVENTORY_BUILD_REVIEW_REQUIRED"
PROPOSAL_SCHEMA = "EJS-INVENTORY-PROPOSAL-1"
REPORT_SCHEMA = "EJS-INVENTORY-REVIEW-REPORT-1"
FILES = ("inventory-draft.json", "owner-review-report.json")
STATUSES = ("already_verified", "needs_owner_approval", "contradictory", "outdated",
            "missing_evidence")
MAX_JSON_BYTES = MAX_REGISTRY_BYTES
MAX_EVIDENCE_BYTES = 25_000_000
MAX_EVIDENCE_FILES = 50
_REPO_ROOT = Path(__file__).resolve().parents[3]

_PROPOSAL_KEYS = frozenset({"schema_version", "candidate_profile_version", "cv_sha256", "entries"})
_PROPOSAL_ENTRY_KEYS = frozenset({"key", "held", "requirement_texts", "source_ref",
                                  "evidence_sha256s"})
_DRAFTED = frozenset({"already_verified", "needs_owner_approval", "outdated"})
_NOTE = ("Draft only. The builder approved nothing. Only entries already verified in the "
         "pinned approved inventory keep verified: true.")


@dataclass(frozen=True, repr=False)
class PinnedBytes:
    """Exact input bytes and the sha256 the owner supplied for them."""
    raw: bytes
    sha256: str


@dataclass(frozen=True, repr=False)
class BuilderInputs:
    registry: PinnedBytes
    proposal: PinnedBytes
    cv: PinnedBytes
    evidence: tuple[PinnedBytes, ...] = ()
    approved_inventory: PinnedBytes | None = None


def _require(condition: object) -> None:
    if not condition:
        raise PermissionError(ERROR)


def _digest(value: object) -> bool:
    return type(value) is str and bool(_HEX_64.fullmatch(value))


def _pinned(item: object, limit: int) -> bytes:
    _require(type(item) is PinnedBytes and type(item.raw) is bytes
             and 0 < len(item.raw) <= limit and _digest(item.sha256))
    _require(hmac.compare_digest(hashlib.sha256(item.raw).hexdigest(), item.sha256))
    return item.raw


def _load(raw: bytes, *, floats: bool = False) -> dict:
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                     parse_constant=_reject_constant,
                     parse_float=_finite_float if floats else _reject_constant)
    _require(type(doc) is dict)
    return doc


def _encode(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
            + "\n").encode("utf-8")


def _common_entry(entry: dict) -> None:
    key, texts, source = entry["key"], entry["requirement_texts"], entry["source_ref"]
    _require(type(key) is str and _OPAQUE.fullmatch(key) and type(entry["held"]) is bool
             and type(source) is str and len(source) <= 512 and source.isprintable()
             and _EXPLICIT_SOURCE.fullmatch(source)
             and type(texts) is list and 0 < len(texts) <= MAX_LINES and all(map(_line, texts)))


def _proposal(raw: bytes, profile: str, cv_sha256: str) -> list[dict]:
    doc = _exact_object(_load(raw), _PROPOSAL_KEYS)
    _require(doc["schema_version"] == PROPOSAL_SCHEMA
             and doc["candidate_profile_version"] == profile
             and type(doc["cv_sha256"]) is str
             and hmac.compare_digest(doc["cv_sha256"], cv_sha256))
    entries = doc["entries"]
    _require(type(entries) is list and 0 < len(entries) <= MAX_ENTRIES)
    for entry in entries:
        _common_entry(_exact_object(entry, _PROPOSAL_ENTRY_KEYS))
        pins = entry["evidence_sha256s"]
        _require(type(pins) is list and len(pins) <= MAX_EVIDENCE_FILES
                 and all(map(_digest, pins)) and len(set(pins)) == len(pins))
    return entries


def _approved(raw: bytes, profile: str, now: datetime) -> tuple[dict, list[dict]]:
    """Return ``{key: (entry, fresh)}`` and the evidence rows of an owner-approved inventory."""
    doc = _exact_object(_load(raw), _INVENTORY_KEYS)
    _require(doc["schema_version"] == INVENTORY_SCHEMA
             and doc["matching_rule_version"] == MATCHING_RULE
             and doc["candidate_profile_version"] == profile)
    entries = doc["entries"]
    _require(type(entries) is list and len(entries) <= MAX_ENTRIES)
    by_key = {}
    for entry in entries:
        _common_entry(_exact_object(entry, _ENTRY_KEYS))
        # An approved inventory holds only owner-verified entries; anything else is
        # not an approval record.
        _require(entry["verified"] is True and entry["key"] not in by_key)
        moment = _utc(entry["verified_at"])
        by_key[entry["key"]] = (entry, moment <= now and now - moment <= MAX_INVENTORY_EVIDENCE_AGE)
    evidence = doc["evidence_texts"]
    _require(type(evidence) is list)
    refs = set()
    for item in evidence:
        _exact_object(item, _EVIDENCE_KEYS)
        ref, owner = item["ref"], item["entry_key"]
        _require(type(ref) is str and _EVIDENCE_REF.fullmatch(ref) and ref not in refs
                 and _digest(item["text_sha256"]) and type(owner) is str and owner in by_key
                 and by_key[owner][0]["held"] is True)
        refs.add(ref)
    return by_key, evidence


def _same(proposed: dict, approved: dict) -> bool:
    return (proposed["held"] is approved["held"]
            and proposed["requirement_texts"] == approved["requirement_texts"]
            and proposed["source_ref"] == approved["source_ref"])


def _row(entry: dict, origin: str, status: str, reason: str) -> dict:
    return dict(key=entry["key"], held=entry["held"],
                requirement_texts=list(entry["requirement_texts"]),
                source_ref=entry["source_ref"],
                evidence_sha256s=sorted(entry.get("evidence_sha256s", ())),
                origin=origin, status=status, reason=reason)


def _classify(proposals: list[dict], approved: dict, pins: set[str]) -> list[dict]:
    counts = Counter(entry["key"] for entry in proposals)
    rows = []
    for entry in proposals:
        key = entry["key"]
        # Evidence is checked before the approval match: an exact, fresh approved entry
        # without evidence pinned in this run is still missing_evidence.
        if counts[key] > 1:
            rows.append(_row(entry, "proposal", "contradictory", "duplicate_key"))
        elif not entry["evidence_sha256s"]:
            rows.append(_row(entry, "proposal", "missing_evidence", "no_evidence"))
        elif not set(entry["evidence_sha256s"]) <= pins:
            rows.append(_row(entry, "proposal", "missing_evidence", "evidence_not_pinned"))
        elif key in approved:
            known, fresh = approved[key]
            if not _same(entry, known):
                rows.append(_row(entry, "proposal", "contradictory", "differs_from_approved"))
            elif fresh:
                rows.append(_row(entry, "proposal", "already_verified", "exact_approved_entry"))
            else:
                rows.append(_row(entry, "proposal", "outdated", "verified_at_not_fresh"))
        else:
            rows.append(_row(entry, "proposal", "needs_owner_approval", "new_entry"))
    # The approved inventory schema carries no evidence digests, so an approved entry
    # the proposal does not repeat has no evidence in this run: it is reported, never
    # carried into the draft.
    for key, (known, _fresh) in approved.items():
        if key not in counts:
            rows.append(_row(known, "approved_inventory", "missing_evidence",
                             "approved_entry_not_in_proposal"))
    # One canonical text maps to one entry (as in inventory_eligibility). Any overlap
    # among drafted entries is ambiguous, so every entry involved is excluded.
    owners: dict[str, set[str]] = {}
    for row in rows:
        if row["status"] in _DRAFTED:
            texts = [canonical_text(text) for text in row["requirement_texts"]]
            if len(set(texts)) != len(texts):
                row.update(status="contradictory", reason="duplicate_text")
                continue
            for text in texts:
                owners.setdefault(text, set()).add(row["key"])
    shared = {key for keys in owners.values() if len(keys) > 1 for key in keys}
    for row in rows:
        if row["status"] in _DRAFTED and row["key"] in shared:
            row.update(status="contradictory", reason="text_overlap")
    order = {id(row): index for index, row in enumerate(rows)}
    return sorted(rows, key=lambda row: (row["key"], row["origin"], order[id(row)]))


def _build(inputs: BuilderInputs, now: datetime) -> tuple[bytes, bytes]:
    _require(isinstance(now, datetime) and now.utcoffset() == timedelta(0))
    _require(type(inputs) is BuilderInputs and type(inputs.evidence) is tuple
             and len(inputs.evidence) <= MAX_EVIDENCE_FILES)
    registry = _load(_pinned(inputs.registry, MAX_JSON_BYTES), floats=True)
    try:
        _validate_facts(registry, now)
    except PermissionError:
        raise PermissionError(ERROR) from None
    profile = registry["candidate_profile_version"]
    _pinned(inputs.cv, MAX_EVIDENCE_BYTES)
    proposals = _proposal(_pinned(inputs.proposal, MAX_JSON_BYTES), profile, inputs.cv.sha256)
    for item in inputs.evidence:
        _pinned(item, MAX_EVIDENCE_BYTES)
    pins = {inputs.cv.sha256, *(item.sha256 for item in inputs.evidence)}
    approved, evidence_rows = {}, []
    if inputs.approved_inventory is not None:
        approved, evidence_rows = _approved(_pinned(inputs.approved_inventory, MAX_JSON_BYTES),
                                            profile, now)

    rows = _classify(proposals, approved, pins)
    entries, verified_held = [], set()
    for row in rows:
        if row["status"] == "already_verified":
            entries.append(dict(approved[row["key"]][0]))  # the owner's exact entry
            if row["held"]:
                verified_held.add(row["key"])
        elif row["status"] in _DRAFTED:
            entries.append(dict(key=row["key"], held=row["held"],
                                requirement_texts=list(row["requirement_texts"]),
                                source_ref=row["source_ref"], verified=False, verified_at=None))
    _require(len(entries) <= MAX_ENTRIES)
    draft = dict(schema_version=INVENTORY_SCHEMA, candidate_profile_version=profile,
                 matching_rule_version=MATCHING_RULE, entries=entries,
                 evidence_texts=sorted((dict(item) for item in evidence_rows
                                        if item["entry_key"] in verified_held),
                                       key=lambda item: item["ref"]))
    draft_raw = _encode(draft)
    _require(len(draft_raw) <= MAX_JSON_BYTES)
    counts = {status: sum(row["status"] == status for row in rows) for status in STATUSES}
    report = dict(
        schema_version=REPORT_SCHEMA, generated_at=now.isoformat(),
        candidate_profile_version=profile, matching_rule_version=MATCHING_RULE,
        inputs=dict(registry_sha256=inputs.registry.sha256, proposal_sha256=inputs.proposal.sha256,
                    cv_sha256=inputs.cv.sha256,
                    approved_inventory_sha256=(inputs.approved_inventory.sha256
                                               if inputs.approved_inventory else None),
                    evidence_sha256s=sorted({item.sha256 for item in inputs.evidence})),
        draft_inventory_sha256=hashlib.sha256(draft_raw).hexdigest(),
        owner_action_required=any(row["status"] != "already_verified" for row in rows),
        counts=counts, entries=rows, note=_NOTE)
    return draft_raw, _encode(report)


def build_inventory_draft(inputs: BuilderInputs, *, now: datetime) -> tuple[bytes, bytes]:
    """Return ``(inventory draft, owner-review report)`` bytes, without I/O.

    The caller supplies every sha256 independently (the owner's own record), never
    from the files themselves. Same inputs and ``now`` give identical bytes.
    """
    try:
        return _build(inputs, now)
    except (PermissionError, ValueError, TypeError, KeyError, AttributeError,
            OverflowError, RecursionError):
        pass
    # JSON errors can retain the private input; keep it out of the public frame.
    del inputs, now
    raise PermissionError(ERROR) from None


def read_pinned(path: Path, sha256: str, *, limit: int = MAX_JSON_BYTES) -> PinnedBytes:
    """Read one caller-owned regular file without following a final symlink; check its pin."""
    try:
        _require(os.geteuid() != 0 and isinstance(path, Path) and _digest(sha256))
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        try:
            before = os.fstat(fd)
            _require(stat.S_ISREG(before.st_mode) and before.st_uid == os.geteuid()
                     and before.st_nlink == 1 and 0 < before.st_size <= limit)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(limit + 1)
            after = os.fstat(fd)
            _require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                     == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns))
        finally:
            os.close(fd)
        pinned = PinnedBytes(raw, sha256)
        _pinned(pinned, limit)
        return pinned
    except (OSError, PermissionError, ValueError, TypeError):
        pass
    del path, sha256
    raise PermissionError(ERROR) from None


def _same_inode(a: Path, b: Path) -> bool:
    try:
        first, second = os.stat(a), os.stat(b)
    except OSError:
        return False
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _refuse_protected(directory: Path) -> None:
    """Refuse the repository and the approval root, by name and by inode (any spelling)."""
    for protected in (_REPO_ROOT, _APPROVAL_ROOT):
        _require(directory != protected and protected not in directory.parents)
        _require(not any(_same_inode(candidate, protected)
                         for candidate in (directory, *directory.parents)))


def write_inventory_draft(directory: Path, inputs: BuilderInputs, *,
                          now: datetime) -> tuple[dict[str, str], dict[str, int]]:
    """Write both files (0600, exclusive create) into the owner's own 0700 directory.

    Returns ``({file name: sha256}, {status: count})``. Refuses root, the repository,
    the approval root and any existing file; on failure removes only what it created.
    """
    _require(os.geteuid() != 0)
    records = build_inventory_draft(inputs, now=now)
    counts = json.loads(records[1])["counts"]
    with ExitStack() as stack:
        try:
            _require(isinstance(directory, Path) and directory.is_absolute()
                     and ".." not in directory.parts)
            _refuse_protected(directory)
            dfd = standing_envelope_draft._draft_directory(directory, stack)
            return standing_envelope_draft._write_draft_files(dfd, records, FILES), counts
        except (OSError, PermissionError, ValueError, TypeError):
            raise PermissionError(ERROR) from None
