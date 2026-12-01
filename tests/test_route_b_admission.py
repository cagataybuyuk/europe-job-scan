"""F05-to-standing-admission contract with synthetic data and an in-memory transport."""

from dataclasses import replace
from html import escape
import json
from pathlib import Path

import pytest

from ejs.services import detail_verification as dv, inventory_eligibility
from ejs.services.evidence_review import (
    ERROR as REVIEW_ERROR, ReviewInputs, ReviewTarget, build_evidence_review,
)
from ejs.services.inventory_builder import PinnedBytes
from tests import test_function05_detail_verification as f05
from tests.test_standing_admission import (
    NOW, OBSERVED, LINES, World, admit, digest, encode, package_document, reject, source_for,
)

deny_network = f05.deny_network


DESIGNATED_LINES = ["Café systems experience.", "Two full-cycle implementations."]
EXTRACTED_LINES = LINES
EXPECTED_REASONS = [
    "f04_verified_apply_candidate_with_bound_active_requisition",
    "mandatory_qualifications_not_checked_against_verified_candidate_facts",
]


def route_world(monkeypatch, qualifications, *, live_origin=True, description=f05.EN_DESCRIPTION):
    world = World()
    target = world.template["target"]
    tenant, posting = target["company"], target["posting_id"]
    target["apply_url"] = f"https://jobs.smartrecruiters.com/{tenant}/{posting}"
    world.snapshot["target"]["apply_url"] = target["apply_url"]
    listing = f05.row(1, tenant=tenant, url=target["apply_url"])
    listing.update(company=tenant, posting_id=posting)
    shortlist = f05.f04_report([listing])
    allowlist = dv.build_allowlist(shortlist, f04_report_sha256=f05.F04_SHA,
                                   lineage=f05.lineage_of(shortlist))
    html = "<ul>" + "".join(f"<li>{escape(line)}</li>" for line in qualifications) + "</ul>"
    body = f05.sr(1, ref=target["requisition_id"], tenant=tenant, posting=posting,
                  qualifications=html, description=description)
    monkeypatch.setattr(f05, "NOW", OBSERVED)
    mode = "live_allowlisted_get" if live_origin else "offline_replay"
    _, carrier, _, verified, _ = f05.run(
        shortlist, allowlist, {dv.detail_url(tenant, posting): f05.ok(body)}, real=live_origin,
    )
    report = dv.build_report(allowlist, verified, carrier, criteria_sha256=f05.SHA,
                             allowlist_sha256=dv.allowlist_digest(allowlist), mode=mode,
                             started_at=OBSERVED.isoformat())
    world.handoff = dv.build_handoff(report)
    world.qualification_source = source_for(target, detail=body)
    row = world.handoff["candidates"][0]
    assert row["status"] == "candidate_for_review"
    assert row["status_reasons"] == EXPECTED_REASONS
    assert row["detail_sha256"] == digest(body)
    assert type(row["score"]) is float
    return world


def set_package(world, lines):
    for entry, text in zip(world.inventory["entries"], lines):
        entry["requirement_texts"] = [text]
    _, _, snapshot, inventory, handoff, _ = world.raw()
    world.package = package_document(world.template, inventory, handoff, snapshot)
    for claim, text in zip(world.package["requirements"], lines):
        claim["text"] = text


def evidence_report(world):
    sources, inputs, evidence = world.build()

    def pinned(raw):
        return PinnedBytes(raw, digest(raw))

    review = ReviewInputs(pinned(sources.envelope), pinned(inputs.inventory), (
        ReviewTarget(pinned(evidence.handoff), pinned(inputs.eligibility),
                     pinned(evidence.country_attestation), evidence.qualification_source),
    ))
    return json.loads(build_evidence_review(review, now=NOW))["targets"][0]


def test_f05_output_with_extracted_requirements_admits_and_is_reviewable(monkeypatch):
    world = route_world(monkeypatch, EXTRACTED_LINES)
    assert world.handoff["candidates"][0]["mandatory_qualification_lines"] == EXTRACTED_LINES
    set_package(world, EXTRACTED_LINES)
    assert evidence_report(world)["status"] == "reviewable"
    assert admit(world).execution_id == world.template["execution_id"]


def test_f05_empty_extraction_requires_verbatim_designation_and_inventory_match(monkeypatch):
    world = route_world(monkeypatch, DESIGNATED_LINES)
    assert world.handoff["candidates"][0]["mandatory_qualification_lines"] == []
    set_package(world, DESIGNATED_LINES)
    reject(world)
    assert evidence_report(world)["exceptions"] == ["mandatory_lines_missing"]
    assert world.handoff["candidates"][0]["qualification_lines"] == DESIGNATED_LINES
    world.package["designated_mandatory_lines"] = list(DESIGNATED_LINES)
    reviewed = evidence_report(world)
    assert reviewed["status"] == "reviewable"
    assert [line["text"] for line in reviewed["mandatory_lines"]] == DESIGNATED_LINES
    assert all(line["recomputed_result"] == "met" for line in reviewed["mandatory_lines"])
    assert admit(world).execution_id == world.template["execution_id"]


@pytest.fixture
def designated_world(monkeypatch):
    world = route_world(monkeypatch, DESIGNATED_LINES)
    set_package(world, DESIGNATED_LINES)
    world.package["designated_mandatory_lines"] = list(DESIGNATED_LINES)
    return world


def refresh_handoff_pin(world):
    # Give the verifier valid outer pins so the changed synthetic row reaches its intended gate.
    handoff = encode(world.handoff)
    world.package.update(handoff_sha256=digest(handoff),
                         country_attestation_sha256=digest(world.attestation_raw(handoff)))


def assert_denied(world, reason):
    reject(world)
    reviewed = evidence_report(world)
    assert reviewed["status"] == "not_reviewable"
    assert reason in reviewed["exceptions"]


@pytest.mark.parametrize("status,reasons", [
    ("candidate_for_review", EXPECTED_REASONS + ["synthetic_extra"]),
    ("candidate_for_review", EXPECTED_REASONS[:1]),
    ("candidate_for_review", EXPECTED_REASONS[::-1]),
    ("candidate_for_review", [*EXPECTED_REASONS[:1], "synthetic_replacement"]),
    ("candidate_for_review", []),
    ("incomplete_evidence", EXPECTED_REASONS),
    ("incomplete_evidence", ["f04_verified_incomplete"]),
], ids=["extra", "missing", "reordered", "different", "empty", "wrong-status", "C3-still-denied"])
def test_f05_status_and_reasons_are_exact(monkeypatch, status, reasons):
    world = route_world(monkeypatch, EXTRACTED_LINES)
    world.handoff["candidates"][0].update(status=status, status_reasons=reasons)
    set_package(world, EXTRACTED_LINES)
    assert_denied(world, "vacancy_identity_mismatch")


def test_replay_origin_still_denied(monkeypatch):
    world = route_world(monkeypatch, EXTRACTED_LINES, live_origin=False)
    set_package(world, EXTRACTED_LINES)
    assert_denied(world, "origin_not_live")


@pytest.mark.parametrize("lines,reason", [
    (["Synthetic replacement line.", DESIGNATED_LINES[1]], "designated_mandatory_lines_invalid"),
    (["Cafe\u0301 systems experience.", DESIGNATED_LINES[1]], "designated_mandatory_lines_invalid"),
    (["Café  systems experience.", DESIGNATED_LINES[1]], "designated_mandatory_lines_invalid"),
    ([DESIGNATED_LINES[0], DESIGNATED_LINES[0]], "mandatory_line_duplicate"),
    ([DESIGNATED_LINES[0]] * (inventory_eligibility.MAX_LINES + 1), "mandatory_lines_malformed"),
    ([], "mandatory_lines_missing"),
    (None, "mandatory_lines_missing"),
], ids=["invented", "NFD", "whitespace", "duplicate", "above-limit", "empty-list", "null"])
def test_designation_requires_bounded_verbatim_lines(designated_world, lines, reason):
    designated_world.package["designated_mandatory_lines"] = lines
    assert_denied(designated_world, reason)


@pytest.mark.parametrize("scenario", ["override", "missing-source", "missing-extraction", "wrong-row"])
def test_designation_requires_empty_extraction_and_source_on_same_row(designated_world, scenario):
    world = designated_world
    row = world.handoff["candidates"][0]
    if scenario == "override":
        row["mandatory_qualification_lines"] = DESIGNATED_LINES[:1]
    elif scenario == "missing-source":
        del row["qualification_lines"]
    elif scenario == "missing-extraction":
        del row["mandatory_qualification_lines"]
    else:
        other_id = "744000000000002"
        world.handoff["candidates"].append(dict(row, posting_id=other_id, handoff_rank=2,
                                               canonical_url=f"https://jobs.smartrecruiters.com/ExampleCo/{other_id}"))
        row["qualification_lines"] = DESIGNATED_LINES[:1]
    refresh_handoff_pin(world)
    assert_denied(world, "qualification_evidence_incomplete" if scenario in ("missing-source", "wrong-row")
                  else "designated_mandatory_lines_invalid")


def test_truncated_qualifications_are_unavailable_for_designation(monkeypatch):
    world = route_world(monkeypatch, [*DESIGNATED_LINES, "X" * (dv.MAX_LINE + 1)])
    assert world.handoff["candidates"][0]["qualification_lines"] == []
    set_package(world, DESIGNATED_LINES)
    world.package["designated_mandatory_lines"] = list(DESIGNATED_LINES)
    assert_denied(world, "qualification_evidence_truncated")


@pytest.mark.parametrize("clipping", ("line-count", "line-width"))
def test_extracted_mandatory_lines_reject_truncated_evidence_even_when_retained_lines_match(monkeypatch, clipping):
    if clipping == "line-count":
        qualifications = [*EXTRACTED_LINES,
                          *(f"Synthetic optional item {n}." for n in range(dv.MAX_SECTION_LINES - 2)),
                          "An additional synthetic certificate is mandatory."]
    else:
        qualifications = [EXTRACTED_LINES[0], "A synthetic certificate is mandatory. " + "X" * dv.MAX_LINE]
    world = route_world(monkeypatch, qualifications)
    row = world.handoff["candidates"][0]
    assert row["qualification_lines_truncated"] is True
    assert len(row["mandatory_qualification_lines"]) == 2
    assert qualifications[-1] not in row["mandatory_qualification_lines"]
    set_package(world, row["mandatory_qualification_lines"])
    assert_denied(world, "qualification_evidence_truncated")


@pytest.mark.parametrize("description_clipped", (False, True))
def test_complete_extracted_qualifications_remain_eligible(monkeypatch, description_clipped):
    qualifications = [*EXTRACTED_LINES,
                      *(f"Synthetic optional item {n}." for n in range(dv.MAX_SECTION_LINES - 2))]
    description = f05.EN_DESCRIPTION
    if description_clipped:
        description += "<p>" + "X" * (dv.MAX_LINE + 1) + "</p>"
    world = route_world(monkeypatch, qualifications, description=description)
    row = world.handoff["candidates"][0]
    assert row["qualification_lines_truncated"] is False
    assert row["qualification_lines"] == qualifications
    set_package(world, EXTRACTED_LINES)
    assert evidence_report(world)["exceptions"] == []
    assert admit(world).execution_id == world.template["execution_id"]


@pytest.mark.parametrize("scenario", ("missing-source", "empty-source", "malformed-source",
                                      "missing-marker", "legacy-empty-source", "null-marker", "numeric-marker"))
def test_extracted_lines_require_complete_bound_source(monkeypatch, scenario):
    world = route_world(monkeypatch, EXTRACTED_LINES)
    row = world.handoff["candidates"][0]
    if scenario == "missing-source":
        del row["qualification_lines"]
    elif scenario == "empty-source":
        row["qualification_lines"] = []
    elif scenario == "malformed-source":
        row["qualification_lines"] = EXTRACTED_LINES[0]
    elif scenario == "missing-marker":
        del row["qualification_lines_truncated"]
    elif scenario == "legacy-empty-source":
        del row["qualification_lines_truncated"]
        row["qualification_lines"] = []
    else:
        row["qualification_lines_truncated"] = None if scenario == "null-marker" else 0
    set_package(world, EXTRACTED_LINES)
    assert_denied(world, "qualification_evidence_incomplete")


def test_handoff_cannot_supply_completeness_for_an_unmarked_section(monkeypatch):
    extract_sections = dv.extract_sections

    def unmarked_sections(data):
        sections = extract_sections(data)
        del sections["qualification_lines_truncated"]
        return sections

    monkeypatch.setattr(dv, "extract_sections", unmarked_sections)
    world = route_world(monkeypatch, EXTRACTED_LINES)
    row = world.handoff["candidates"][0]
    assert row["qualification_lines_truncated"] is None and row["qualification_lines"] == []
    set_package(world, EXTRACTED_LINES)
    assert_denied(world, "qualification_evidence_incomplete")


@pytest.mark.parametrize("edit", ("omitted-line", "shortened-line"))
def test_pinned_extraction_must_cover_every_mandatory_source_line(monkeypatch, edit):
    world = route_world(monkeypatch, EXTRACTED_LINES)
    retained = world.handoff["candidates"][0]["mandatory_qualification_lines"]
    if edit == "omitted-line":
        retained.pop()
    else:
        retained[-1] = retained[-1].removesuffix(" required")
    set_package(world, retained)
    if edit == "omitted-line":
        world.package["requirements"].pop()
    assert_denied(world, "qualification_evidence_incomplete")


def test_owner_designation_cannot_replace_missing_mandatory_extraction(monkeypatch):
    world = route_world(monkeypatch, [*EXTRACTED_LINES, *DESIGNATED_LINES])
    world.handoff["candidates"][0]["mandatory_qualification_lines"] = []
    set_package(world, DESIGNATED_LINES)
    world.package["designated_mandatory_lines"] = list(DESIGNATED_LINES)
    assert_denied(world, "qualification_evidence_incomplete")


@pytest.mark.parametrize("change,reason", (
    ({"requisition_id": "OTHER-SYNTHETIC-REQ"}, "vacancy_identity_mismatch"),
    ({"evidence_origin": dv.DERIVED_ORIGIN}, "origin_not_live"),
))
def test_complete_source_does_not_override_identity_or_provenance(monkeypatch, change, reason):
    world = route_world(monkeypatch, EXTRACTED_LINES)
    world.handoff["candidates"][0].update(change)
    set_package(world, EXTRACTED_LINES)
    assert_denied(world, reason)


@pytest.mark.parametrize("scenario,sha256", (
    ("complete", "c28319bd0b48808cd06ecad0256187d7b0e3cf609db8a8e5b2a429e55ab0f863"),
    ("line-count", "51217b6b12f3768771f3e82d420edd953d149b547b431d3d4f51eea53a0d87f1"),
    ("line-width", "421e80b335f7acfc8a011d3cda718b3eae3bfc88d001434f9016e29570418229"),
))
def test_byte_exact_base_handoff_without_source_is_incomplete(monkeypatch, scenario, sha256):
    path = Path(__file__).parent / "fixtures" / "function05" / "legacy" / f"{scenario}.json"
    raw = path.read_bytes()
    assert digest(raw) == sha256
    world = route_world(monkeypatch, EXTRACTED_LINES)
    world.handoff = json.loads(raw)
    row = world.handoff["candidates"][0]
    assert "qualification_lines" not in row and "qualification_lines_truncated" not in row
    original_raw = world.raw

    def unchanged_handoff():
        template, registry, snapshot, inventory, _, package = original_raw()
        return template, registry, snapshot, inventory, raw, package

    monkeypatch.setattr(world, "raw", unchanged_handoff)
    set_package(world, row["mandatory_qualification_lines"])
    sources, inputs, evidence = world.build()
    assert evidence.handoff == raw and json.loads(inputs.eligibility)["handoff_sha256"] == sha256
    assert json.loads(evidence.country_attestation)["source_ref"] == f"sha256:{sha256}"
    assert json.loads(sources.eligibility_index)["entries"][world.template["execution_id"]] == digest(inputs.eligibility)
    assert_denied(world, "qualification_evidence_incomplete")


@pytest.mark.parametrize("held,reason", [(False, "mandatory_line_unmet"), (None, "mandatory_line_unknown")])
def test_designation_does_not_override_the_inventory(designated_world, held, reason):
    world = designated_world
    entry = world.inventory["entries"][1]
    if held is None:
        entry["requirement_texts"] = ["Unrelated synthetic requirement."]
    else:
        entry["held"] = held
    world.package["inventory_sha256"] = digest(encode(world.inventory))
    assert_denied(world, reason)


def test_designation_does_not_override_the_handoff_pin(designated_world):
    designated_world.package["handoff_sha256"] = "f" * 64
    assert_denied(designated_world, "handoff_not_bound")


def test_designation_does_not_override_the_trusted_package_pin(designated_world):
    sources, inputs, evidence = designated_world.build()
    wrong = replace(inputs, eligibility=inputs.eligibility + b"\n")
    reject(built=(sources, wrong, evidence))


def test_owner_can_draft_designation_without_changing_handoff_bytes(designated_world):
    world = designated_world
    _, inputs, evidence = world.build()
    draft = inventory_eligibility.draft_eligibility_package(
        inputs.inventory, evidence.handoff, evidence.country_attestation, inputs.manifest,
        evidence.snapshot, expected_inventory_sha256=digest(inputs.inventory),
        envelope_id="env-synthetic-1", generation=3, now=NOW, designated_mandatory_lines=DESIGNATED_LINES,
        qualification_source=world.qualification_source,
    )
    assert json.loads(draft) == world.package
    world.package = draft
    assert admit(world).execution_id == world.template["execution_id"]


@pytest.mark.parametrize("payload", ["float-elsewhere", "nonfinite-score", "duplicate-score"])
def test_f05_score_compatibility_keeps_strict_json(designated_world, payload):
    world = designated_world
    sources, inputs, evidence = world.build()
    if payload == "float-elsewhere":
        world.handoff["source"]["synthetic_unknown"] = 1.5
    else:
        row = world.handoff["candidates"][0]
        row["score"] = float("inf") if payload == "nonfinite-score" else 12.5
    raw = encode(world.handoff)
    if payload == "duplicate-score":
        raw = raw.replace(b'"score": 12.5', b'"score": 12.5, "score": 12.5', 1)
    with pytest.raises(PermissionError, match=inventory_eligibility.ERROR):
        inventory_eligibility.bind_f05_vacancy(
            raw, world.template["target"], expected_handoff_sha256=digest(raw), now=NOW,
            designated_mandatory_lines=DESIGNATED_LINES,
        )
    package = encode(dict(json.loads(inputs.eligibility), handoff_sha256=digest(raw)))
    review = ReviewInputs(PinnedBytes(sources.envelope, digest(sources.envelope)),
                          PinnedBytes(inputs.inventory, digest(inputs.inventory)), (
        ReviewTarget(PinnedBytes(raw, digest(raw)),
                     PinnedBytes(package, digest(package)),
                     PinnedBytes(evidence.country_attestation, digest(evidence.country_attestation)),
                     evidence.qualification_source),
    ))
    with pytest.raises(PermissionError, match=REVIEW_ERROR):
        build_evidence_review(review, now=NOW)
