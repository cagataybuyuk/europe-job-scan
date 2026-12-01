"""DEC-08 (AIW-123): offline owner-review report of per-target employer, vacancy and country evidence.

From the owner's pinned envelope draft, inventory and, per target, ``handoff.json``,
``eligibility.json`` and ``country-attestation.json``, this writes one report. It runs
the same checks as ``inventory_eligibility`` field by field, but instead of one opaque
refusal it records every failed check as a stable exception code. It verifies and
reports only: it never approves, never sets a verification flag, never fetches, and
never infers, paraphrases or resolves anything. A target with any exception is
``not_reviewable`` and is left out of the proposed pool; labels and hashes are never
"fixed". Mandatory-line results are recomputed with ``inventory_eligibility.recompute``;
the package's own claims are shown only to be compared.

Origin labels and sha256 links prove byte integrity of the files the owner pinned, not
that the evidence came from the employer. The owner still compares each ``handoff.json``
with the employer page and checks each country attestation by hand
(docs/STANDING_ENVELOPE_RUNBOOK.md, section 3). Errors never echo fact text, paths or
digests.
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

from ejs.services.current_fact_approval import MAX_REGISTRY_BYTES
from ejs.services.detail_verification import CANDIDATE_FOR_REVIEW_REASONS, LIVE_ORIGIN, SCHEMA_HANDOFF
from ejs.services.execution_manifest import (
    _HEX_64, _TARGET_KEYS, _exact_object, _reject_constant, _unique_pairs, _utc, _validate_target,
)
from ejs.services.f05_qualification_source import (
    DETAIL_FILENAME, MAX_DETAIL_BYTES, QualificationSource, read_trusted_qualification_record,
    verify_qualification_source,
)
from ejs.services.inventory_builder import PinnedBytes, _refuse_protected, read_pinned
from ejs.services.private_source_files import _read_private_sources
from ejs.services.inventory_eligibility import (
    ATTESTATION_SCHEMA, MATCHING_RULE, MAX_EMPLOYER_EVIDENCE_AGE, PACKAGE_SCHEMA,
    _ATTESTATION_KEYS, _DESIGNATED_LINES, _NO_DESIGNATION, _PACKAGE_KEYS, _PACKAGE_OPTIONAL,
    _ROW_KEYS, _inventory, _line, _load_f05_handoff, _mandatory_lines, recompute,
)
from ejs.services import standing_envelope_draft
from ejs.services.standing_envelope import (
    _ENVELOPE_KEYS, ENVELOPE_SCHEMA, MAX_STANDING_TARGETS, _record, canonical_posting_identity,
)
from ejs.services.standing_pilot_pool import RankedEligibleTarget, select_pilot_pool
from ejs.services.suitability import _COUNTRY_NAMES

ERROR = "EVIDENCE_REVIEW_REQUIRED"
REPORT_SCHEMA = "EJS-EVIDENCE-REVIEW-REPORT-1"
FILES = ("evidence-review-report.json",)
MAX_JSON_BYTES = MAX_REGISTRY_BYTES

# Stable reason codes. The builder reports them; it never resolves one.
TARGET_EXCEPTIONS = (
    "attestation_execution_id_mismatch", "attestation_malformed", "attestation_missing",
    "attestation_not_fresh", "attestation_source_ref_mismatch", "attestation_target_mismatch",
    "attestation_unbound", "country_mismatch", "designated_mandatory_lines_invalid",
    "duplicate_execution_id", "duplicate_handoff_rank",
    "duplicate_target", "evidence_future", "evidence_stale", "evidence_text_overlap",
    "evidence_time_invalid", "handoff_malformed", "handoff_not_bound",
    "mandatory_line_contradictory", "mandatory_line_duplicate", "mandatory_line_unknown",
    "mandatory_line_unmet", "mandatory_lines_malformed", "mandatory_lines_missing",
    "origin_not_live", "package_envelope_mismatch", "qualification_evidence_incomplete", "qualification_evidence_truncated",
    "target_invalid", "target_not_in_envelope",
    "vacancy_identity_mismatch", "vacancy_not_found", "wildcard_target",
)
REPORT_EXCEPTIONS = ("envelope_target_invalid", "envelope_target_without_package",
                     "pool_country_differs_from_envelope")

_ATS = "smartrecruiters"
_NOTE = ("Report only. This checks qualification evidence against the owner's independently "
         "published F05 observation. Check each listed file and country attestation before any authorization.")

@dataclass(frozen=True, repr=False)
class ReviewTarget:
    """One package directory: the F05 handoff, the eligibility package, the attestation."""
    handoff: PinnedBytes | None
    package: PinnedBytes
    attestation: PinnedBytes | None = None
    qualification_source: QualificationSource | None = None


@dataclass(frozen=True, repr=False)
class ReviewInputs:
    envelope: PinnedBytes
    inventory: PinnedBytes
    targets: tuple[ReviewTarget, ...]


def _require(condition: object) -> None:
    if not condition:
        raise PermissionError(ERROR)


def _digest(value: object) -> bool:
    return type(value) is str and bool(_HEX_64.fullmatch(value))


def _pinned(item: object) -> bytes:
    _require(type(item) is PinnedBytes and type(item.raw) is bytes
             and 0 < len(item.raw) <= MAX_JSON_BYTES and _digest(item.sha256))
    _require(hmac.compare_digest(hashlib.sha256(item.raw).hexdigest(), item.sha256))
    return item.raw


def _load(raw: bytes) -> object:
    # None of these schemas has a floating-point field.
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                      parse_constant=_reject_constant, parse_float=_reject_constant)


def _encode(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
            + "\n").encode("utf-8")


def _moment(value: object) -> datetime | None:
    try:
        return _utc(value)
    except (PermissionError, ValueError, TypeError, OverflowError):
        return None


def _wildcard(target: object) -> bool:
    if type(target) is not dict:
        return False
    return any(type(value) is str and ("*" in value or not value.strip())
               for value in target.values())


def _valid_target(target: object) -> bool:
    try:
        _validate_target(target)
    except (PermissionError, ValueError, TypeError, KeyError, AttributeError):
        return False
    return target["ats_family"] == _ATS


def _tenant_bound(target: object) -> bool:
    """The URL tenant is the target company, exactly as ``_employer_vacancy`` requires.

    A candidate row whose ``canonical_url`` repeats a forged ``apply_url`` proves nothing,
    so the binding is checked on the target itself (case-sensitive, no normalization).
    ``validate_apply_url`` has already fixed the form ``https://<host>/<tenant>/<posting>``
    (no userinfo, port, query or fragment), so the fourth "/" field is ``urlsplit``'s first
    path segment; this module imports no URL or network library.
    """
    return (_valid_target(target)
            and target["apply_url"].split("/")[3] == target["company"])


def _vacancy_row(handoff: object, target: dict) -> dict | None:
    candidates = handoff.get("candidates") if type(handoff) is dict else None
    if type(candidates) is not list:
        return None
    matches = [c for c in candidates if type(c) is dict and c.get("ats") == _ATS
               and c.get("posting_id") == target.get("posting_id")
               and (c.get("tenant") == target.get("company")
                    or c.get("canonical_url") == target.get("apply_url"))]
    return matches[0] if len(matches) == 1 else None


def _lines(row: dict, by_text: dict, package: dict, found: set, qualifications: list[str]) -> list[dict]:
    lines, errors = _mandatory_lines(row, package.get(_DESIGNATED_LINES, _NO_DESIGNATION), qualifications)
    found.update(errors)
    if not lines:
        return []
    package_rows = package["requirements"]
    claims = package_rows if type(package_rows) is list else []
    if len(claims) != len(lines):
        found.add("mandatory_line_contradictory")
    out = []
    for index, line in enumerate(lines):
        result, key = recompute(line, by_text)  # the package's claim never decides
        claim = claims[index] if index < len(claims) else None
        shown = None
        if type(claim) is dict and set(claim) == _ROW_KEYS:
            shown = dict(text=claim["text"], result=claim["result"],
                         inventory_key=claim["inventory_key"])
        if shown is None or shown != dict(text=line, result=result, inventory_key=key):
            found.add("mandatory_line_contradictory")
        if result == "unknown":
            found.add("mandatory_line_unknown")
        elif result == "unmet":
            found.add("mandatory_line_unmet")
        out.append(dict(text=line, recomputed_result=result, inventory_key=key,
                        package_claim=shown))
    return out


def _attestation(item: ReviewTarget, package: dict, envelope_country: str,
                 observed: datetime | None, now: datetime, found: set) -> dict | None:
    if item.attestation is None:
        found.add("attestation_missing")
        return None
    raw = _pinned(item.attestation)
    if package["country_attestation_sha256"] != item.attestation.sha256:
        found.add("attestation_unbound")
    try:
        doc = _exact_object(_load(raw), _ATTESTATION_KEYS)
        _require(doc["schema_version"] == ATTESTATION_SCHEMA)
    except (PermissionError, ValueError, TypeError, KeyError, RecursionError):
        found.add("attestation_malformed")
        return dict(sha256=item.attestation.sha256, fields=None)
    country = doc["country"]
    if type(country) is not str or country not in _COUNTRY_NAMES:
        found.add("attestation_malformed")
    if doc["execution_id"] != package["execution_id"]:
        found.add("attestation_execution_id_mismatch")
    target_match = doc["target"] == package["target"]
    # The evidence reference must be the hash of that exact handoff.json, never free text.
    handoff_pin = item.handoff.sha256 if item.handoff is not None else package["handoff_sha256"]
    source_ref_match = doc["source_ref"] == f"sha256:{handoff_pin}"
    country_match = country == package["country"] == envelope_country
    if not target_match:
        found.add("attestation_target_mismatch")
    if not source_ref_match:
        found.add("attestation_source_ref_mismatch")
    if not country_match:
        found.add("country_mismatch")
    attested = _moment(doc["attested_at"])
    # Not before the evidence it reviews, not future, and as fresh as that evidence.
    if (attested is None or attested > now or now - attested > MAX_EMPLOYER_EVIDENCE_AGE
            or (observed is not None and attested < observed)):
        found.add("attestation_not_fresh")
    return dict(sha256=item.attestation.sha256,
                fields=dict(execution_id=doc["execution_id"], target=doc["target"],
                            country=country, source_ref=doc["source_ref"],
                            attested_at=doc["attested_at"]),
                target_match=target_match, country_match=country_match,
                source_ref_match=source_ref_match)


def _review_package(item: PinnedBytes) -> dict:
    package = _exact_object(_load(_pinned(item)), _PACKAGE_KEYS, _PACKAGE_OPTIONAL)
    _require(package["schema_version"] == PACKAGE_SCHEMA)
    return package


def read_review_target(values: list[str], envelope: PinnedBytes) -> ReviewTarget:
    """Read private inputs. A broken handoff/source pin is diagnosed for its own target."""
    _require(_digest(values[1]))
    package = read_pinned(Path(values[2]), values[3])
    parsed = _review_package(package)
    handoff = None
    if values[1] == parsed["handoff_sha256"]:
        try:
            handoff = read_pinned(Path(values[0]), values[1])
        except PermissionError:
            pass
    attestation = read_pinned(Path(values[4]), values[5]) if len(values) == 6 else None
    scope = _record(_pinned(envelope), ENVELOPE_SCHEMA, _ENVELOPE_KEYS)
    target = parsed["target"]
    source = None
    if handoff is not None and _tenant_bound(target) and target in scope["targets"]:
        try:
            record = read_trusted_qualification_record(target)
            path = Path(values[2]).absolute().parent / DETAIL_FILENAME
            detail, = _read_private_sources(((path, MAX_DETAIL_BYTES),))
            source = QualificationSource(record, detail)
        except (OSError, ValueError, TypeError, NotImplementedError):
            pass
    return ReviewTarget(handoff, package, attestation, source)


def _review_target(item: ReviewTarget, envelope: dict, inventory_sha256: str, by_text: dict,
                   now: datetime) -> tuple[dict, dict]:
    _require(type(item) is ReviewTarget)
    package = _review_package(item.package)
    handoff_raw = None
    if item.handoff is not None and item.handoff.sha256 == package["handoff_sha256"]:
        try:
            handoff_raw = _pinned(item.handoff)
        except PermissionError:
            pass
    handoff = _load_f05_handoff(handoff_raw) if handoff_raw is not None else None
    found: set[str] = set()
    target = package["target"]
    valid_target = _valid_target(target)
    if _wildcard(target):
        found.add("wildcard_target")
    elif not valid_target:
        found.add("target_invalid")
    if target not in envelope["targets"]:
        found.add("target_not_in_envelope")
    if not (package["envelope_id"] == envelope["envelope_id"]
            and package["generation"] == envelope["generation"]
            and package["candidate_profile_version"] == envelope["candidate_profile_version"]
            and package["matching_rule_version"] == MATCHING_RULE
            and package["inventory_sha256"] == inventory_sha256):
        found.add("package_envelope_mismatch")
    if package["country"] != envelope["country"]:
        found.add("country_mismatch")
    if handoff_raw is None:
        found.add("handoff_not_bound")
    elif not (type(handoff) is dict and handoff.get("schema") == SCHEMA_HANDOFF
            and handoff.get("function06_eligible") is True and handoff.get("executable") is False
            and handoff.get("submit_authorized") is False):
        found.add("handoff_malformed")
    top_origin = handoff.get("evidence_origin") if type(handoff) is dict else None
    real = handoff.get("real_evidence") if type(handoff) is dict else None

    row = _vacancy_row(handoff, target) if type(target) is dict else None
    vacancy, observed, lines, rank, detail, verified = None, None, [], None, None, None
    if row is None:
        if handoff_raw is not None:
            found.add("vacancy_not_found")
    else:
        rank, detail = row.get("handoff_rank"), row.get("detail_sha256")
        if not (_tenant_bound(target)
                and row.get("region") == "global" and row.get("tenant") == target.get("company")
                and row.get("requisition_id") == target.get("requisition_id")
                and row.get("canonical_url") == target.get("apply_url")
                and _line(row.get("company")) and type(rank) is int and rank > 0
                and row.get("status") == "candidate_for_review"
                and row.get("status_reasons") == list(CANDIDATE_FOR_REVIEW_REASONS) and _digest(detail)):
            found.add("vacancy_identity_mismatch")
        if row.get("evidence_origin") != LIVE_ORIGIN:
            found.add("origin_not_live")
        observed = _moment(row.get("observed_at"))
        if observed is None:
            found.add("evidence_time_invalid")
        elif observed > now:
            found.add("evidence_future")
        elif now - observed > MAX_EMPLOYER_EVIDENCE_AGE:
            found.add("evidence_stale")
        verified, error = verify_qualification_source(item.qualification_source, target, row, now)
        if error is not None:
            found.add(error)
        else:
            lines = _lines(row, by_text, package, found, verified.lines)
        # Copied verbatim from the handoff row; nothing is normalized or inferred.
        vacancy = dict(
            employer=row.get("company"), ats_tenant=row.get("tenant"),
            posting_id=row.get("posting_id"), requisition_id=row.get("requisition_id"),
            canonical_url=row.get("canonical_url"), role=row.get("role"),
            location_text=row.get("location"), handoff_rank=rank, detail_sha256=detail,
            evidence_origin=row.get("evidence_origin"), observed_at=row.get("observed_at"),
            evidence_age_seconds=(int((now - observed).total_seconds())
                                  if observed is not None else None))
    if handoff_raw is not None and (top_origin != LIVE_ORIGIN or real is not True):
        found.add("origin_not_live")
    attestation = _attestation(item, package, envelope["country"], observed, now, found)

    files = [dict(file="eligibility.json", sha256=item.package.sha256)]
    if handoff_raw is not None:
        files.insert(0, dict(file="handoff.json", sha256=item.handoff.sha256))
    if row is not None and verified is not None:
        files.append(dict(file=DETAIL_FILENAME, sha256=detail))
    if item.attestation is not None:
        files.append(dict(file="country-attestation.json", sha256=item.attestation.sha256))
    entry = dict(execution_id=package["execution_id"], target=target,
                 package_country=package["country"], handoff_origin=top_origin,
                 handoff_real_evidence=real, vacancy=vacancy, mandatory_lines=lines,
                 country_attestation=attestation, files_to_open=files, exceptions=found)
    fields = attestation["fields"] if attestation is not None else None
    meta = dict(rank=rank, detail=detail, valid_target=valid_target,
                country=fields["country"] if fields is not None else None)
    return entry, meta


def _cross_check(entries: list[dict], metas: list[dict]) -> None:
    """Duplicates are ambiguous, so every target involved gets the exception."""
    def mark(values: list, code: str) -> None:
        counts = Counter(value for value in values if value is not None)
        for entry, value in zip(entries, values):
            if value is not None and counts[value] > 1:
                entry["exceptions"].add(code)

    mark([json.dumps(entry["execution_id"], sort_keys=True) for entry in entries],
         "duplicate_execution_id")
    mark([canonical_posting_identity(entry["target"]) if meta["valid_target"] else None
          for entry, meta in zip(entries, metas)], "duplicate_target")
    mark([meta["detail"] if _digest(meta["detail"]) else None for meta in metas],
         "evidence_text_overlap")
    mark([meta["rank"] if type(meta["rank"]) is int else None for meta in metas],
         "duplicate_handoff_rank")


def _build(inputs: ReviewInputs, now: datetime) -> bytes:
    _require(isinstance(now, datetime) and now.utcoffset() == timedelta(0))
    _require(type(inputs) is ReviewInputs and type(inputs.targets) is tuple
             and 0 < len(inputs.targets) <= MAX_STANDING_TARGETS)
    envelope = _record(_pinned(inputs.envelope), ENVELOPE_SCHEMA, _ENVELOPE_KEYS)
    targets = envelope["targets"]
    _require(type(targets) is list and 0 < len(targets) <= MAX_STANDING_TARGETS
             and type(envelope["country"]) is str and envelope["country"] in _COUNTRY_NAMES
             and type(envelope["candidate_profile_version"]) is str
             and envelope["matching_rule_version"] == MATCHING_RULE
             and type(envelope["inventory_sha256"]) is str
             and hmac.compare_digest(envelope["inventory_sha256"], inputs.inventory.sha256))
    by_text, _refs = _inventory(_pinned(inputs.inventory), envelope["candidate_profile_version"],
                                now)

    entries, metas = [], []
    for item in inputs.targets:
        entry, meta = _review_target(item, envelope, inputs.inventory.sha256, by_text, now)
        entries.append(entry)
        metas.append(meta)
    _cross_check(entries, metas)

    report_exceptions = set()
    if any(_wildcard(target) or not _tenant_bound(target) for target in targets):
        report_exceptions.add("envelope_target_invalid")
    if any(target not in [entry["target"] for entry in entries] for target in targets):
        report_exceptions.add("envelope_target_without_package")
    ranked = []
    for entry, meta in zip(entries, metas):
        entry["exceptions"] = sorted(entry["exceptions"])
        entry["status"] = "not_reviewable" if entry["exceptions"] else "reviewable"
        if entry["status"] == "reviewable":
            ranked.append(RankedEligibleTarget(meta["rank"], meta["country"], dict(entry["target"])))
    pool = select_pilot_pool(tuple(ranked))
    proposed = dict(country=None, targets=[])
    if pool is not None and pool.country != envelope["country"]:
        report_exceptions.add("pool_country_differs_from_envelope")
    # Uncertainty at the envelope level is never resolved here: nothing is proposed.
    if pool is not None and not report_exceptions:
        proposed = dict(country=pool.country, targets=[dict(target) for target in pool.targets])

    counts = {status: sum(entry["status"] == status for entry in entries)
              for status in ("reviewable", "not_reviewable")}
    must_open = [dict(file="inventory.json", sha256=inputs.inventory.sha256),
                 dict(file="envelope draft", sha256=inputs.envelope.sha256)]
    must_open += [dict(execution_id=entry["execution_id"], **item)
                  for entry in entries for item in entry["files_to_open"]]
    report = dict(
        schema_version=REPORT_SCHEMA, generated_at=now.isoformat(), approved=False,
        note=_NOTE,
        envelope=dict(envelope_id=envelope["envelope_id"], generation=envelope["generation"],
                      country=envelope["country"], targets=targets),
        inputs=dict(envelope_sha256=inputs.envelope.sha256,
                    inventory_sha256=inputs.inventory.sha256),
        limits=dict(max_evidence_age_seconds=int(MAX_EMPLOYER_EVIDENCE_AGE.total_seconds()),
                    max_targets=MAX_STANDING_TARGETS, matching_rule_version=MATCHING_RULE),
        targets=entries, exceptions=sorted(report_exceptions), counts=counts,
        owner_action_required=True, proposed_pool=proposed, owner_must_open=must_open)
    raw = _encode(report)
    _require(len(raw) <= MAX_JSON_BYTES)
    return raw


def build_evidence_review(inputs: ReviewInputs, *, now: datetime) -> bytes:
    """Return the owner-review report bytes, without I/O.

    The caller supplies every sha256 independently (the owner's own record). Same
    inputs and ``now`` give identical bytes. The report is a proposal for the owner's
    manual review; it authorizes nothing.
    """
    try:
        return _build(inputs, now)
    except (PermissionError, ValueError, TypeError, KeyError, AttributeError,
            OverflowError, RecursionError):
        pass
    # JSON errors can retain the private input; keep it out of the public frame.
    del inputs, now
    raise PermissionError(ERROR) from None


def write_evidence_review(directory: Path, inputs: ReviewInputs, *,
                          now: datetime) -> tuple[dict[str, str], dict[str, int]]:
    """Write the report (0600, exclusive create) into the owner's own 0700 directory.

    Returns ``({file name: sha256}, {status: count})``. Refuses root, the repository,
    the approval root and any existing file.
    """
    _require(os.geteuid() != 0)
    raw = build_evidence_review(inputs, now=now)
    counts = json.loads(raw)["counts"]
    with ExitStack() as stack:
        try:
            _require(isinstance(directory, Path) and directory.is_absolute()
                     and ".." not in directory.parts)
            _refuse_protected(directory)
            dfd = standing_envelope_draft._draft_directory(directory, stack)
            return standing_envelope_draft._write_draft_files(dfd, (raw,), FILES), counts
        except (OSError, PermissionError, ValueError, TypeError):
            raise PermissionError(ERROR) from None
