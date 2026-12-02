"""Independent F05 capture binding and the shared, offline qualification-source check."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import json
from pathlib import Path

from ejs.services import standing_envelope
from ejs.services.detail_verification import (
    LIVE_ORIGIN, MAX_PILOT_REQUESTS, SCHEMA_ALLOWLIST, _posting_url_problem,
    allowlist_digest, detail_url, normalize_section_lines, section_is_truncated,
)
from ejs.services.execution_manifest import (
    _HEX_64, _exact_object, _finite_float, _reject_constant, _unique_pairs, _utc, _validate_target,
)
from ejs.services.f05_capture_transport import CAPTURE_SCHEMA, CHUNKED_CAPTURE_SCHEMA, HTTP_VERSIONS
from ejs.services.private_source_files import _read_sources
from ejs.services.suitability_evidence import MAX_DETAIL_BYTES

SOURCE_SCHEMA = "EJS-F05-QUALIFICATION-SOURCE-1"
DETAIL_FILENAME = "qualification-detail.json"
MAX_SOURCE_BYTES = 8_192
INCOMPLETE = "qualification_evidence_incomplete"
TRUNCATED = "qualification_evidence_truncated"

_IDENTITY = frozenset({"ats_family", "company", "posting_id", "requisition_id", "apply_url"})
_CAPTURE_KEYS = frozenset({"schema_version", "http_version", "framing"})
_RECORD_KEYS = _IDENTITY | {
    "schema_version", "evidence_origin", "detail_url", "capture_run_id", "allowlist_sha256",
    "sequence", "requested_at", "observed_at", "source_reviewed_at", "http_status",
    "http_capture", "body_bytes", "detail_sha256",
}
_INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)


@dataclass(frozen=True, repr=False)
class QualificationSource:
    """The protected observation record and its untrusted, private raw copy."""

    record: bytes
    detail: bytes


@dataclass(frozen=True, repr=False)
class VerifiedQualifications:
    lines: list[str]
    reviewed_at: datetime
    record_sha256: str


def _require(condition: object) -> None:
    if not condition:
        raise PermissionError(INCOMPLETE)


def _encode(doc: object) -> bytes:
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _json(raw: bytes, limit: int, *, finite_numbers: bool = False):
    _require(type(raw) is bytes and 0 < len(raw) <= limit)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                      parse_constant=_reject_constant,
                      parse_float=_finite_float if finite_numbers else _reject_constant)


def _digest(value: object) -> bool:
    return type(value) is str and bool(_HEX_64.fullmatch(value))


def _check_http(record: object, status: object, size: object) -> None:
    _require(type(status) is int and status == 200 and type(size) is int and 0 < size <= MAX_DETAIL_BYTES)
    _require(type(record) is dict)
    if record.get("schema_version") == CAPTURE_SCHEMA:
        doc = _exact_object(record, _CAPTURE_KEYS | {"declared_bytes"})
        _require(doc["http_version"] in HTTP_VERSIONS and doc["framing"] == "content-length")
        measured = doc["declared_bytes"]
    else:
        doc = _exact_object(record, _CAPTURE_KEYS | {"decoded_bytes"})
        _require(doc["schema_version"] == CHUNKED_CAPTURE_SCHEMA
                 and doc["http_version"] == "HTTP/1.1" and doc["framing"] == "chunked")
        measured = doc["decoded_bytes"]
    _require(type(measured) is int and measured == size)


def _check_capture_id(run_id: object, digest: object, sequence: object) -> None:
    _require(type(run_id) is str and len(run_id) == 32 and all(c in "0123456789abcdef" for c in run_id)
             and _digest(digest) and type(sequence) is int and 1 <= sequence <= MAX_PILOT_REQUESTS)


def _check_target(target: dict) -> dict:
    target = _validate_target(target)
    _require(target["ats_family"] == "smartrecruiters"
             and target["apply_url"].split("/")[3] == target["company"])
    return target


def qualification_record_name(target: dict) -> Path:
    identity = standing_envelope.canonical_posting_identity(_check_target(target))
    return Path("qualification-sources") / hashlib.sha256(_encode(identity)).hexdigest() / "observation.json"


def read_trusted_qualification_record(target: dict) -> bytes:
    path = standing_envelope._APPROVAL_ROOT / qualification_record_name(target)
    return _read_sources(((path, MAX_SOURCE_BYTES),), root_owned=True)[0]


def _employer_detail(raw: bytes, target: dict) -> dict:
    doc = _json(raw, MAX_DETAIL_BYTES, finite_numbers=True)
    tenant, posting = target["company"], target["posting_id"]
    _require(type(doc) is dict and doc["id"] == posting
             and doc["company"]["identifier"] == tenant
             and doc["refNumber"] == target["requisition_id"]
             and _posting_url_problem(doc, tenant, posting) is None)
    return doc


def verify_qualification_source(source: QualificationSource | None, target: dict, row: dict,
                                now: datetime) -> tuple[VerifiedQualifications | None, str | None]:
    """Verify protected capture, raw identity, and full normalized source, before C2."""
    try:
        target = _check_target(target)
        _require(type(source) is QualificationSource)
        record = _exact_object(_json(source.record, MAX_SOURCE_BYTES), _RECORD_KEYS)
        _require(record["schema_version"] == SOURCE_SCHEMA and record["evidence_origin"] == LIVE_ORIGIN
                 and all(record[key] == target[key] for key in _IDENTITY)
                 and record["detail_url"] == detail_url(target["company"], target["posting_id"]))
        _check_capture_id(record["capture_run_id"], record["allowlist_sha256"], record["sequence"])
        _check_http(record["http_capture"], record["http_status"], record["body_bytes"])
        observed, reviewed = _utc(record["observed_at"]), _utc(record["source_reviewed_at"])
        _require(observed == _utc(row.get("observed_at"))
                 and _utc(record["requested_at"]) <= observed <= reviewed <= now)
        digest = record["detail_sha256"]
        _require(type(source.detail) is bytes and len(source.detail) == record["body_bytes"]
                 and _digest(digest) and digest == row.get("detail_sha256")
                 and hmac.compare_digest(digest, hashlib.sha256(source.detail).hexdigest()))
        doc = _employer_detail(source.detail, target)
        text = doc["jobAd"]["sections"]["qualifications"]["text"]
        _require(type(text) is str)
        lines = normalize_section_lines(text)
        _require(lines)
        clipped, flag = section_is_truncated(lines), row.get("qualification_lines_truncated")
        if clipped and flag is True:
            return None, TRUNCATED
        _require(not clipped and flag is False and row.get("qualification_lines") == lines
                 and all(line.isprintable() for line in lines))
        return VerifiedQualifications(lines, reviewed, hashlib.sha256(source.record).hexdigest()), None
    except _INVALID:
        return None, INCOMPLETE


def _select_attempt(journal: bytes, sequence: int, url: str) -> tuple[dict, dict, dict, dict]:
    _require(type(journal) is bytes and 0 < len(journal) <= 128_000)
    events = [_json(line, MAX_SOURCE_BYTES) for line in journal.splitlines()]
    _require(len(events) >= 4 and all(type(event) is dict for event in events))
    header, *attempts, end = events
    _require(header["event"] == "run_started" and end["event"] == "run_finished"
             and all(entry.get("event") in ("attempt_started", "attempt_finished") for entry in attempts))
    matches = [entry for entry in attempts if entry.get("sequence") == sequence or entry.get("detail_url") == url]
    _require(len(matches) == 2)
    start, finish = matches
    _require(start["event"] == "attempt_started" and finish["event"] == "attempt_finished"
             and all(type(entry["sequence"]) is int and entry["sequence"] == sequence
                     and entry["detail_url"] == url for entry in matches)
             and start["requested_at"] == finish["requested_at"])
    return header, start, finish, end


def capture_receipt_sha256(journal: bytes, *, sequence: int, api_url: str) -> str:
    """Compute the attempt's pin while the owner's original capture is still protected."""
    return hashlib.sha256(_encode(_select_attempt(journal, sequence, api_url))).hexdigest()


def build_qualification_source_record(
    allowlist: bytes, journal: bytes, manifest: bytes, detail: bytes, target: dict, *,
    sequence: int, expected_allowlist_sha256: str, expected_capture_sha256: str,
    reviewed_at: datetime,
) -> bytes:
    """Build exact review bytes using the owner's independently retained receipt. No publication."""
    try:
        target = _check_target(target)
        url = detail_url(target["company"], target["posting_id"])
        approved = _json(allowlist, 128_000, finite_numbers=True)
        evidence = _json(manifest, 128_000)
        _require(approved["schema"] == SCHEMA_ALLOWLIST and _digest(expected_allowlist_sha256)
                 and hmac.compare_digest(allowlist_digest(approved), expected_allowlist_sha256))
        rows = approved["targets"]
        _require(type(rows) is list and 0 < len(rows) <= MAX_PILOT_REQUESTS)
        selected = [row for row in rows if row["sequence"] == sequence or row["detail_url"] == url]
        _require(len(selected) == 1)
        row = selected[0]
        _require(type(row["sequence"]) is int and row["sequence"] == sequence
                 and row["detail_url"] == url and row["ats"] == target["ats_family"]
                 and row["tenant"] == target["company"] and row["posting_id"] == target["posting_id"]
                 and row["canonical_url"] == target["apply_url"])

        receipt = _select_attempt(journal, sequence, url)
        header, start, finish, end = receipt
        _require(_digest(expected_capture_sha256) and hmac.compare_digest(
            hashlib.sha256(_encode(receipt)).hexdigest(), expected_capture_sha256))
        run_id = header["capture_run_id"]
        _check_capture_id(run_id, header["allowlist_sha256"], sequence)
        _require(header["mode"] == "live_allowlisted_get" and header["evidence_origin"] == LIVE_ORIGIN
                 and header["allowlist_sha256"] == expected_allowlist_sha256
                 and header["budget_reserved"] is True and type(header["requests_approved"]) is int
                 and header["requests_approved"] == len(rows)
                 and type(end["requests_attempted"]) is int and 1 <= end["requests_attempted"] <= len(rows)
                 and evidence["schema"] == "EJS-DETAIL-EVIDENCE-1" and evidence["evidence_origin"] == LIVE_ORIGIN
                 and evidence["capture_run_id"] == run_id)
        entries = [entry for entry in evidence["entries"] if entry.get("sequence") == sequence
                   or entry.get("detail_url") == url
                   or (entry.get("tenant"), entry.get("posting_id")) == (target["company"], target["posting_id"])]
        _require(len(entries) == 1 and len(evidence["entries"]) == len(rows))
        entry = entries[0]
        status, size, digest = finish["http_status"], finish["response_bytes"], finish["response_sha256"]
        _check_http(finish["http_capture"], status, size)
        stored = f"raw/{target['company']}__{target['posting_id']}.json"
        _require(type(entry["attempted"]) is int and type(entry["sequence"]) is int
                 and type(finish["duration_ms"]) is int and finish["duration_ms"] >= 0
                 and finish["outcome"] == "ok" and finish["stored_as"] == stored
                 and _digest(digest) and type(detail) is bytes and len(detail) == size
                 and hmac.compare_digest(digest, hashlib.sha256(detail).hexdigest())
                 and entry == dict(tenant=target["company"], posting_id=target["posting_id"],
                                   detail_url=url, outcome="ok", attempted=1, http_status=status,
                                   requested_at=start["requested_at"], observed_at=finish["completed_at"],
                                   duration_ms=finish["duration_ms"], bytes=size, sha256=digest,
                                   stored_as=stored, sequence=sequence, http_capture=finish["http_capture"]))
        _require(reviewed_at.utcoffset() == timedelta(0) and _utc(header["started_at"]) <=
                 _utc(start["requested_at"]) <= _utc(finish["completed_at"]) <= reviewed_at)
        _employer_detail(detail, target)
        return _encode(dict(
            {key: target[key] for key in _IDENTITY},
            schema_version=SOURCE_SCHEMA, evidence_origin=LIVE_ORIGIN, detail_url=url,
            capture_run_id=run_id, allowlist_sha256=expected_allowlist_sha256, sequence=sequence,
            requested_at=start["requested_at"], observed_at=finish["completed_at"],
            source_reviewed_at=reviewed_at.isoformat(), http_status=status,
            http_capture=finish["http_capture"], body_bytes=size, detail_sha256=digest,
        ))
    except _INVALID:
        pass
    del allowlist, journal, manifest, detail, target
    raise PermissionError(INCOMPLETE) from None
