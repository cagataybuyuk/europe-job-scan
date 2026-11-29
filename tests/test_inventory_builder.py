"""DEC-07 (AIW-118): the offline inventory builder drafts and approves nothing.

Synthetic placeholders only. The registry, approved inventory, CV and evidence bytes
come from the existing S2 admission fixtures or are clearly synthetic. No real
candidate data is used and nothing is written outside pytest's temporary directory.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path

import pytest

from ejs.apps.inventory_builder import __main__ as builder_cli
from ejs.services import inventory_builder, inventory_eligibility
from ejs.services.inventory_builder import (
    ERROR, FILES, BuilderInputs, PinnedBytes, build_inventory_draft, read_pinned,
    write_inventory_draft,
)
from tests.test_execution_manifest import NOW, encode
from tests.test_standing_admission import (
    CV, LINES, World, _draft_inputs, compiler_documents, inventory_document,
)

PROFILE = "profile-2026-11-16"
EVIDENCE = b"Synthetic evidence file: synthetic certificate scan placeholder."
NEW_TEXT = "Synthetic requirement C: synthetic driving permit"
SECRET_TEXTS = (LINES[0], LINES[1], NEW_TEXT, "synthetic.permit.c", "synthetic.language.a")


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def pinned(raw: bytes) -> PinnedBytes:
    return PinnedBytes(raw, digest(raw))


def proposal_entry(key, texts, *, held=True, source="candidate_verified:synthetic-cv",
                   evidence=(digest(CV),)):
    return dict(key=key, held=held, requirement_texts=list(texts), source_ref=source,
                evidence_sha256s=list(evidence))


def approved_as_proposed(entry, evidence=(digest(CV),)):
    """A proposal row that repeats an approved entry exactly, with pinned evidence."""
    return dict(key=entry["key"], held=entry["held"],
                requirement_texts=list(entry["requirement_texts"]),
                source_ref=entry["source_ref"], evidence_sha256s=list(evidence))


class Case:
    """Synthetic builder inputs. Edit documents, then call inputs()."""

    def __init__(self):
        _, self.registry, _ = compiler_documents()
        self.approved = inventory_document()
        self.proposal = dict(
            schema_version="EJS-INVENTORY-PROPOSAL-1", candidate_profile_version=PROFILE,
            cv_sha256=digest(CV),
            entries=[*map(approved_as_proposed, self.approved["entries"]),
                     proposal_entry("synthetic.permit.c", [NEW_TEXT],
                                    evidence=(digest(EVIDENCE),))])
        self.evidence = [EVIDENCE]
        self.with_approved = True

    def inputs(self, **pins) -> BuilderInputs:
        def item(name, raw):
            return PinnedBytes(raw, pins.get(name, digest(raw)))

        return BuilderInputs(
            registry=item("registry", encode(self.registry)),
            proposal=item("proposal", encode(self.proposal)), cv=item("cv", CV),
            evidence=tuple(item("evidence", raw) for raw in self.evidence),
            approved_inventory=(item("approved", encode(self.approved))
                                if self.with_approved else None))

    def build(self, now=NOW):
        draft, report = build_inventory_draft(self.inputs(), now=now)
        return json.loads(draft), json.loads(report), draft, report


def statuses(report) -> dict:
    return {(row["key"], row["origin"]): (row["status"], row["reason"]) for row in report["entries"]}


def rejected(inputs, now=NOW):
    with pytest.raises(PermissionError, match=f"^{ERROR}$") as error:
        build_inventory_draft(inputs, now=now)
    assert error.value.__cause__ is error.value.__context__ is None
    text = str(error.value) + repr(error.value.args)
    assert not any(secret in text for secret in SECRET_TEXTS)


@pytest.fixture
def out(tmp_path) -> Path:
    folder = tmp_path.resolve() / "inventory-draft"
    folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    return folder


# --- happy path --------------------------------------------------------------------------------

def test_already_verified_entries_pass_through_and_new_entries_stay_unverified():
    case = Case()
    draft, report, draft_raw, _ = case.build()
    approved = {entry["key"]: entry for entry in case.approved["entries"]}
    assert statuses(report) == {
        ("synthetic.language.a", "proposal"): ("already_verified", "exact_approved_entry"),
        ("synthetic.certificate.b", "proposal"): ("already_verified", "exact_approved_entry"),
        ("synthetic.licence.z", "proposal"): ("already_verified", "exact_approved_entry"),
        ("synthetic.permit.c", "proposal"): ("needs_owner_approval", "new_entry"),
    }
    by_key = {entry["key"]: entry for entry in draft["entries"]}
    for key in ("synthetic.language.a", "synthetic.certificate.b", "synthetic.licence.z"):
        assert by_key[key] == approved[key]  # the owner's exact entry, verified_at kept
    assert by_key["synthetic.permit.c"] == dict(
        key="synthetic.permit.c", held=True, requirement_texts=[NEW_TEXT],
        source_ref="candidate_verified:synthetic-cv", verified=False, verified_at=None)
    assert [entry["key"] for entry in draft["entries"]] == sorted(by_key)
    assert draft["schema_version"] == "EJS-QUALIFICATION-INVENTORY-1"
    assert draft["candidate_profile_version"] == PROFILE
    assert draft["matching_rule_version"] == inventory_eligibility.MATCHING_RULE
    assert draft["evidence_texts"] == case.approved["evidence_texts"]
    assert report["draft_inventory_sha256"] == digest(draft_raw)
    assert report["owner_action_required"] is True
    assert report["counts"] == dict(already_verified=3, needs_owner_approval=1, contradictory=0,
                                    outdated=0, missing_evidence=0)
    new = next(row for row in report["entries"] if row["key"] == "synthetic.permit.c")
    assert new["requirement_texts"] == [NEW_TEXT]  # exact text, for the owner's review
    assert new["evidence_sha256s"] == [digest(EVIDENCE)]
    assert report["inputs"] == dict(
        registry_sha256=digest(encode(case.registry)), proposal_sha256=digest(encode(case.proposal)),
        cv_sha256=digest(CV), approved_inventory_sha256=digest(encode(case.approved)),
        evidence_sha256s=[digest(EVIDENCE)])


def test_without_an_approved_inventory_nothing_is_verified():
    case = Case()
    case.with_approved = False
    draft, report, _, _ = case.build()
    assert all(entry["verified"] is False and entry["verified_at"] is None
               for entry in draft["entries"])
    assert {row["status"] for row in report["entries"]} == {"needs_owner_approval"}
    assert draft["evidence_texts"] == [] and report["inputs"]["approved_inventory_sha256"] is None


def test_builder_never_marks_a_new_entry_verified_even_with_full_evidence():
    case = Case()
    case.with_approved = False
    case.proposal["entries"] = [proposal_entry(f"synthetic.k{n}", [f"Synthetic text {n}"],
                                               evidence=(digest(CV), digest(EVIDENCE)))
                                for n in range(5)]
    draft, _, _, _ = case.build()
    assert {(entry["verified"], entry["verified_at"]) for entry in draft["entries"]} == {(False, None)}


def test_an_unchanged_fully_verified_draft_is_accepted_by_eligibility():
    """Positive control: the draft has the consumer's exact shape."""
    case = Case()
    case.proposal["entries"] = [approved_as_proposed(entry) for entry in case.approved["entries"]]
    draft, report, _, _ = case.build()
    assert report["owner_action_required"] is False
    world = World()
    world.inventory = draft
    assert inventory_eligibility.draft_eligibility_package(**_draft_inputs(world))


def test_a_draft_with_an_unverified_entry_makes_eligibility_fail_closed():
    draft, _, draft_raw, _ = Case().build()
    with pytest.raises(PermissionError, match=f"^{inventory_eligibility.ERROR}$"):
        inventory_eligibility._inventory(draft_raw, PROFILE, NOW)
    world = World()
    world.inventory = draft  # the mandatory lines' own entries are verified; one is not
    with pytest.raises(PermissionError, match=f"^{inventory_eligibility.ERROR}$"):
        inventory_eligibility.draft_eligibility_package(**_draft_inputs(world))
    sources, inputs, evidence = world.build()
    from ejs.services.standing_admission import ERROR as ADMISSION_ERROR, admit_standing_batch
    with pytest.raises(PermissionError, match=f"^{ADMISSION_ERROR}$"):
        admit_standing_batch(sources, inputs, evidence, now=NOW)


# --- per-entry statuses ------------------------------------------------------------------------

@pytest.mark.parametrize("change", (
    lambda e: e.update(requirement_texts=[LINES[0] + " (edited)"]),
    lambda e: e.update(source_ref="candidate_verified:other-source"),
    lambda e: e.update(held=False),
    lambda e: e.update(requirement_texts=[LINES[0], "Synthetic extra wording"]),
))
def test_same_key_with_different_text_source_or_held_is_contradictory(change):
    case = Case()
    change(case.proposal["entries"][0])
    draft, report, _, _ = case.build()
    assert statuses(report)[("synthetic.language.a", "proposal")] == (
        "contradictory", "differs_from_approved")
    assert "synthetic.language.a" not in {entry["key"] for entry in draft["entries"]}


def test_duplicate_proposal_keys_are_contradictory_and_excluded():
    case = Case()
    new = case.proposal["entries"][-1]
    case.proposal["entries"].append(deepcopy(new))  # identical duplicate
    _, report, _, _ = case.build()
    rows = [row for row in report["entries"] if row["key"] == "synthetic.permit.c"]
    assert [(row["status"], row["reason"]) for row in rows] == [("contradictory", "duplicate_key")] * 2
    case.proposal["entries"][-1]["requirement_texts"] = ["Synthetic different text"]
    draft, report, _, _ = case.build()
    assert "synthetic.permit.c" not in {entry["key"] for entry in draft["entries"]}
    assert report["counts"]["contradictory"] == 2


def test_one_text_claimed_by_two_keys_is_contradictory():
    case = Case()
    case.proposal["entries"][-1]["requirement_texts"] = [LINES[1]]  # also approved under key b
    draft, report, _, _ = case.build()
    found = statuses(report)
    assert found[("synthetic.permit.c", "proposal")] == ("contradictory", "text_overlap")
    assert found[("synthetic.certificate.b", "proposal")] == ("contradictory", "text_overlap")
    assert {entry["key"] for entry in draft["entries"]} == {"synthetic.language.a",
                                                           "synthetic.licence.z"}
    assert all(row["entry_key"] != "synthetic.certificate.b" for row in draft["evidence_texts"])


def test_texts_equal_after_canonicalisation_within_one_entry_are_contradictory():
    case = Case()
    case.proposal["entries"][-1]["requirement_texts"] = [NEW_TEXT, NEW_TEXT.replace(" ", "  ")]
    _, report, _, _ = case.build()
    assert statuses(report)[("synthetic.permit.c", "proposal")] == ("contradictory", "duplicate_text")


@pytest.mark.parametrize("stamp", (NOW - timedelta(days=30, seconds=1), NOW + timedelta(seconds=1)))
def test_stale_or_future_approvals_are_outdated_and_drafted_unverified(stamp):
    case = Case()
    for entry in case.approved["entries"]:
        entry["verified_at"] = stamp.isoformat()
    draft, report, _, _ = case.build()
    approved_keys = {entry["key"] for entry in case.approved["entries"]}
    assert {row["status"] for row in report["entries"] if row["key"] in approved_keys} == {"outdated"}
    assert all(entry["verified"] is False and entry["verified_at"] is None
               for entry in draft["entries"] if entry["key"] in approved_keys)
    assert draft["evidence_texts"] == []  # evidence rows only for verified held entries


def test_an_approval_exactly_thirty_days_old_is_still_fresh():
    case = Case()
    case.approved["entries"][0]["verified_at"] = (NOW - timedelta(days=30)).isoformat()
    _, report, _, _ = case.build()
    assert statuses(report)[("synthetic.language.a", "proposal")][0] == "already_verified"


@pytest.mark.parametrize("evidence, reason", (
    ((), "no_evidence"),
    (("e" * 64,), "evidence_not_pinned"),
    ((digest(CV), "e" * 64), "evidence_not_pinned"),
))
def test_missing_or_unpinned_evidence_is_reported_and_excluded(evidence, reason):
    case = Case()
    case.proposal["entries"][-1]["evidence_sha256s"] = list(evidence)
    draft, report, _, _ = case.build()
    assert statuses(report)[("synthetic.permit.c", "proposal")] == ("missing_evidence", reason)
    assert "synthetic.permit.c" not in {entry["key"] for entry in draft["entries"]}


@pytest.mark.parametrize("evidence, reason", (
    ((), "no_evidence"),
    (("0" * 64,), "evidence_not_pinned"),  # QA input: an unpinned all-zero digest
    ((digest(CV), "0" * 64), "evidence_not_pinned"),
))
def test_an_exact_fresh_approved_match_without_pinned_evidence_is_not_verified(evidence, reason):
    case = Case()
    case.proposal["entries"][0]["evidence_sha256s"] = list(evidence)
    if reason == "evidence_not_pinned" and len(evidence) == 1:
        case.evidence = []  # no pins beyond the CV
    draft, report, _, _ = case.build()
    assert statuses(report)[("synthetic.language.a", "proposal")] == ("missing_evidence", reason)
    assert "synthetic.language.a" not in {entry["key"] for entry in draft["entries"]}
    assert all(row["entry_key"] != "synthetic.language.a" for row in draft["evidence_texts"])
    assert report["counts"]["already_verified"] == 2


def test_an_approved_entry_not_repeated_in_the_proposal_is_missing_evidence():
    case = Case()
    case.proposal["entries"] = case.proposal["entries"][1:]  # language.a not re-proposed
    draft, report, _, _ = case.build()
    assert statuses(report)[("synthetic.language.a", "approved_inventory")] == (
        "missing_evidence", "approved_entry_not_in_proposal")
    assert "synthetic.language.a" not in {entry["key"] for entry in draft["entries"]}
    assert all(row["entry_key"] != "synthetic.language.a" for row in draft["evidence_texts"])


def test_evidence_supplied_but_not_referenced_does_not_help():
    case = Case()
    case.evidence = [EVIDENCE, b"Synthetic unrelated evidence."]
    case.proposal["entries"][-1]["evidence_sha256s"] = [digest(b"Synthetic unrelated evidence!")]
    _, report, _, _ = case.build()
    assert statuses(report)[("synthetic.permit.c", "proposal")][0] == "missing_evidence"


# --- whole-input refusals ----------------------------------------------------------------------

@pytest.mark.parametrize("name", ("registry", "proposal", "cv", "evidence", "approved"))
def test_any_hash_pin_mismatch_rejects(name):
    rejected(Case().inputs(**{name: "0" * 64}))


@pytest.mark.parametrize("pin", ("", "A" * 64, "0" * 63, None, 7))
def test_malformed_pins_reject(pin):
    rejected(Case().inputs(proposal=pin))


def test_profile_cv_and_registry_bindings_reject():
    case = Case()
    case.proposal["candidate_profile_version"] = "profile-other"
    rejected(case.inputs())
    case = Case()
    case.approved["candidate_profile_version"] = "profile-other"
    rejected(case.inputs())
    case = Case()
    case.proposal["cv_sha256"] = digest(b"another synthetic cv")
    rejected(case.inputs())
    case = Case()
    case.registry["facts"][0]["verified_at"] = (NOW - timedelta(days=31)).isoformat()
    rejected(case.inputs())  # the registry is not current
    case = Case()
    case.registry["facts"][0]["verified"] = False
    rejected(case.inputs())
    case = Case()
    case.registry["schema_version"] = "EJS-VERIFIED-FACTS-0"
    rejected(case.inputs())


@pytest.mark.parametrize("edit", (
    lambda c: c.approved["entries"][0].update(verified=False),
    lambda c: c.approved["entries"].append(deepcopy(c.approved["entries"][0])),
    lambda c: c.approved["entries"][0].update(verified_at="yesterday"),
    lambda c: c.approved.update(matching_rule_version="other-rule"),
    lambda c: c.approved["evidence_texts"][0].update(entry_key="synthetic.licence.z"),
    lambda c: c.approved["evidence_texts"].append(deepcopy(c.approved["evidence_texts"][0])),
    lambda c: c.proposal.update(entries=[]),
    lambda c: c.proposal.update(extra=1),
    lambda c: c.proposal["entries"][0].update(verified=True),
    lambda c: c.proposal["entries"][0].update(key="bad key"),
    lambda c: c.proposal["entries"][0].update(held="yes"),
    lambda c: c.proposal["entries"][0].update(source_ref="cv page 2"),
    lambda c: c.proposal["entries"][0].update(requirement_texts=[]),
    lambda c: c.proposal["entries"][0].update(requirement_texts=[" padded "]),
    lambda c: c.proposal["entries"][-1].update(evidence_sha256s=[digest(CV), digest(CV)]),
    lambda c: c.proposal["entries"][-1].update(evidence_sha256s="*"),
))
def test_malformed_or_unapproved_records_reject(edit):
    case = Case()
    edit(case)
    rejected(case.inputs())


def test_strict_json_rejects_duplicate_keys_floats_and_bad_bytes():
    case = Case()
    raw = encode(case.proposal)
    for bad in (raw.replace(b'"cv_sha256"', b'"cv_sha256": "x", "cv_sha256"', 1),
                raw.replace(b'"held": true', b'"held": 1.0', 1), b"\xff", b"[]", b"NaN"):
        inputs = case.inputs()
        rejected(BuilderInputs(inputs.registry, pinned(bad), inputs.cv, inputs.evidence,
                               inputs.approved_inventory))
    rejected("not inputs")
    rejected(Case().inputs(), now=NOW.replace(tzinfo=None))


def test_determinism_same_inputs_give_identical_bytes(tmp_path):
    first = build_inventory_draft(Case().inputs(), now=NOW)
    second = build_inventory_draft(Case().inputs(), now=NOW)
    assert first == second
    case = Case()
    case.evidence = [EVIDENCE, b"Synthetic second evidence."]
    reordered = Case()
    reordered.evidence = [b"Synthetic second evidence.", EVIDENCE]
    assert build_inventory_draft(case.inputs(), now=NOW) == build_inventory_draft(
        reordered.inputs(), now=NOW)
    folders = []
    for name in ("a", "b"):
        folder = tmp_path.resolve() / name
        folder.mkdir(mode=0o700)
        os.chmod(folder, 0o700)
        write_inventory_draft(folder, Case().inputs(), now=NOW)
        folders.append({file: (folder / file).read_bytes() for file in FILES})
    assert folders[0] == folders[1] == dict(zip(FILES, first))


def test_errors_never_echo_fact_text_and_drop_private_frames():
    case = Case()
    case.proposal["entries"][0]["key"] = LINES[0]  # private text in an invalid position
    rejected(case.inputs())


# --- writing -----------------------------------------------------------------------------------

def test_writes_two_owner_only_files_and_never_overwrites(out):
    digests, counts = write_inventory_draft(out, Case().inputs(), now=NOW)
    assert sorted(digests) == sorted(FILES) and counts["needs_owner_approval"] == 1
    for name in FILES:
        info = (out / name).lstat()
        assert oct(info.st_mode & 0o777) == "0o600" and info.st_uid == os.geteuid()
        assert digests[name] == digest((out / name).read_bytes())
    before = {name: (out / name).read_bytes() for name in FILES}
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(out, Case().inputs(), now=NOW + timedelta(seconds=1))
    assert {name: (out / name).read_bytes() for name in FILES} == before


def test_partial_failure_keeps_the_owner_file_and_removes_only_its_own(out):
    (out / FILES[1]).write_bytes(b"owner's own file")
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(out, Case().inputs(), now=NOW)
    assert sorted(p.name for p in out.iterdir()) == [FILES[1]]
    assert (out / FILES[1]).read_bytes() == b"owner's own file"


def test_a_rejected_build_writes_nothing(out):
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(out, Case().inputs(cv="0" * 64), now=NOW)
    assert not list(out.iterdir())


def test_refuses_to_run_as_root(out, monkeypatch):
    monkeypatch.setattr(inventory_builder.os, "geteuid", lambda: 0)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(out, Case().inputs(), now=NOW)
    monkeypatch.undo()
    assert not list(out.iterdir())


def test_refuses_the_repository_and_any_folder_inside_it(out, monkeypatch):
    assert inventory_builder._REPO_ROOT == Path(__file__).resolve().parents[1]
    monkeypatch.setattr(inventory_builder, "_REPO_ROOT", out)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(out, Case().inputs(), now=NOW)
    inner = out / "inner"
    inner.mkdir(mode=0o700)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(inner, Case().inputs(), now=NOW)
    assert sorted(p.name for p in out.iterdir()) == ["inner"] and not list(inner.iterdir())


def test_refuses_a_case_variant_spelling_of_a_protected_folder(out, monkeypatch):
    variant = out.parent / out.name.upper()
    if not variant.exists():
        pytest.skip("case-sensitive file system: no alternative spelling exists")
    monkeypatch.setattr(inventory_builder, "_REPO_ROOT", out)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(variant, Case().inputs(), now=NOW)
    assert not list(out.iterdir())


def test_refuses_the_approval_root_and_its_neighbourhood(out, monkeypatch):
    assert inventory_builder._APPROVAL_ROOT == Path("/Library/Application Support/EJS/approval")
    monkeypatch.setattr(inventory_builder, "_APPROVAL_ROOT", out)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(out, Case().inputs(), now=NOW)
    inner = out / "inner"
    inner.mkdir(mode=0o700)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(inner, Case().inputs(), now=NOW)
    assert not list(inner.iterdir())


@pytest.mark.parametrize("damage", ("shared-mode", "symlink", "relative", "missing", "dotdot",
                                    "not-a-path"))
def test_refuses_unsafe_output_directories(out, damage):
    target = out
    if damage == "shared-mode":
        os.chmod(out, 0o755)
    elif damage == "symlink":
        target = out.parent / "linked"
        target.symlink_to(out)
    elif damage == "relative":
        target = Path("inventory-draft")
    elif damage == "missing":
        target = out / "absent"
    elif damage == "dotdot":
        target = out / ".." / out.name
    else:
        target = str(out)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_inventory_draft(target, Case().inputs(), now=NOW)
    os.chmod(out, 0o700)
    assert not list(out.iterdir())


# --- reading pinned files ----------------------------------------------------------------------

def test_read_pinned_checks_the_digest_and_file_kind(tmp_path):
    path = tmp_path / "evidence.bin"
    path.write_bytes(EVIDENCE)
    assert read_pinned(path, digest(EVIDENCE)) == PinnedBytes(EVIDENCE, digest(EVIDENCE))
    link = tmp_path / "link.bin"
    link.symlink_to(path)
    (tmp_path / "plain.bin").write_bytes(EVIDENCE)
    cases = [(path, "0" * 64, 10**6), (link, digest(EVIDENCE), 10**6),
             (tmp_path, digest(b""), 10**6), (tmp_path / "absent", digest(EVIDENCE), 10**6),
             (tmp_path / "plain.bin", digest(EVIDENCE), 10)]
    os.link(path, tmp_path / "second-name.bin")  # path now has two links
    cases.append((path, digest(EVIDENCE), 10**6))
    for bad_path, pin, limit in cases:
        with pytest.raises(PermissionError, match=f"^{ERROR}$") as error:
            read_pinned(bad_path, pin, limit=limit)
        assert error.value.__context__ is None


# --- CLI ---------------------------------------------------------------------------------------

def _cli_files(tmp_path, case):
    folder = tmp_path / "inputs"
    folder.mkdir()
    files = dict(registry=encode(case.registry), proposal=encode(case.proposal), cv=CV,
                 approved=encode(case.approved), evidence=EVIDENCE)
    args = []
    for name, raw in files.items():
        (folder / name).write_bytes(raw)
        flag = "--approved-inventory" if name == "approved" else f"--{name}"
        args += [flag, str(folder / name), digest(raw)]
    return args


def test_cli_prints_digests_and_counts_only(out, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(builder_cli, "datetime", _FrozenClock)
    args = _cli_files(tmp_path, Case()) + ["--out", str(out)]
    assert builder_cli.main(args) == 0
    text = capsys.readouterr().out
    printed = json.loads(text)
    assert printed["status"] == "DRAFTED" and printed["approved"] is False
    assert printed["sha256"] == {name: digest((out / name).read_bytes()) for name in FILES}
    assert printed["counts"]["needs_owner_approval"] == 1
    assert not any(secret in text for secret in SECRET_TEXTS) and str(tmp_path) not in text
    assert builder_cli.main(args) == 2  # never overwrites
    text = capsys.readouterr().out
    assert json.loads(text) == {"status": "REJECTED"}


def test_cli_rejects_a_wrong_pin_without_echo(out, tmp_path, capsys):
    args = _cli_files(tmp_path, Case())
    args[args.index("--proposal") + 2] = "0" * 64
    assert builder_cli.main(args + ["--out", str(out)]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "REJECTED"}
    assert not list(out.iterdir())


PRIVATE_ARG = "SYNTHETIC_PRIVATE_FACT_118"


@pytest.mark.parametrize("edit", (
    lambda args: args + [PRIVATE_ARG],  # unknown positional value
    lambda args: args + ["--" + PRIVATE_ARG, PRIVATE_ARG],  # unknown option
    lambda args: args + ["--evidence", PRIVATE_ARG],  # a pin with one value only
    lambda args: args[3:],  # missing --registry
    lambda args: args + ["--help"],
    lambda args: args + ["-h"],
    lambda args: args + ["--approved", PRIVATE_ARG, "0" * 64],  # abbreviation
    lambda args: [PRIVATE_ARG],
    lambda args: [],
))
def test_cli_argument_errors_print_only_rejected_and_echo_nothing(out, tmp_path, capsys, edit):
    args = edit(_cli_files(tmp_path, Case()) + ["--out", str(out)])
    assert builder_cli.main(args) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"status": "REJECTED"}
    assert captured.err == ""
    assert PRIVATE_ARG not in captured.out and str(tmp_path) not in captured.out
    assert not list(out.iterdir())


def test_cli_bad_pin_value_prints_only_rejected(out, tmp_path, capsys):
    args = _cli_files(tmp_path, Case())
    args[args.index("--cv") + 2] = PRIVATE_ARG  # not a sha256
    assert builder_cli.main(args + ["--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"status": "REJECTED"} and captured.err == ""
    assert PRIVATE_ARG not in captured.out


class _FrozenClock:
    @staticmethod
    def now(tz):
        return NOW.astimezone(tz)
