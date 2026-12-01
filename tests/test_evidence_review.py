"""Synthetic offline coverage for the DEC-08 evidence review report builder (AIW-123).

Every value is a clearly synthetic placeholder reused from the S2 admission fixtures.
No candidate fact, employer, vacancy or owner country is used. A report is a
proposal for the owner's manual review and authorizes nothing.
"""
import ast
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess

import pytest

from ejs.apps.evidence_review import __main__ as review_cli
from ejs.services import evidence_review, inventory_builder
from ejs.services.evidence_review import (
    ERROR, FILES, REPORT_EXCEPTIONS, TARGET_EXCEPTIONS, ReviewInputs, ReviewTarget,
    build_evidence_review, write_evidence_review,
)
from ejs.services.inventory_builder import PinnedBytes
from ejs.services.inventory_eligibility import MAX_EMPLOYER_EVIDENCE_AGE
from tests.test_execution_manifest import NOW, OBSERVED, encode
from tests.test_standing_admission import (
    LINES, World, attestation_document, handoff_document, inventory_document, package_document, source_for,
)


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


SECRET = "SYNTHETIC_PRIVATE_MARKER_123"


def _template(base: dict, n: int) -> dict:
    template = deepcopy(base)
    posting = f"74400000000000{n}"
    template["execution_id"] = f"exec-20261117-example-{n}"
    template["target"].update(
        posting_id=posting, requisition_id=f"REF00{n}", opportunity_key=f"opp:example:sr:{posting}",
        apply_url=f"https://jobs.smartrecruiters.com/ExampleCo/{posting}-synthetic-analyst")
    return template


class Case:
    """A synthetic pool of package directories. Edit documents, then call inputs()."""

    def __init__(self, count: int = 2):
        world = World()
        self.snapshot = encode(world.snapshot)
        self.inventory = inventory_document()
        self.items = []
        for n in range(1, count + 1):
            template = _template(world.template, n)
            handoff = handoff_document(template)
            handoff["candidates"][0].update(handoff_rank=n)
            self.items.append(dict(template=template, handoff=handoff, attestation=None,
                                   package_edit=None, attest=True, source=source_for(template["target"])))
        self.envelope = json.loads(world.build()[0].envelope)
        self.envelope["targets"] = [deepcopy(item["template"]["target"]) for item in self.items]
        self.envelope_inventory_pin = None

    def raws(self):
        inventory = encode(self.inventory)
        targets = []
        for item in self.items:
            handoff = encode(item["handoff"])
            attestation = item["attestation"]
            if attestation is None:
                attestation = attestation_document(item["template"], handoff)
            attestation = attestation if isinstance(attestation, bytes) else encode(attestation)
            package = package_document(item["template"], inventory, handoff, self.snapshot,
                                       attestation)
            if item["package_edit"]:
                item["package_edit"](package)
            targets.append((handoff, encode(package), attestation if item["attest"] else None))
        envelope = dict(self.envelope)
        envelope["inventory_sha256"] = self.envelope_inventory_pin or digest(inventory)
        return encode(envelope), inventory, targets

    def inputs(self, pins: dict | None = None) -> ReviewInputs:
        pins = pins or {}
        envelope, inventory, targets = self.raws()

        def pinned(name, raw):
            return PinnedBytes(raw, pins.get(name, digest(raw)))

        return ReviewInputs(
            envelope=pinned("envelope", envelope), inventory=pinned("inventory", inventory),
            targets=tuple(ReviewTarget(
                handoff=pinned(f"handoff{i}", handoff), package=pinned(f"package{i}", package),
                attestation=pinned(f"attestation{i}", attestation) if attestation else None,
                qualification_source=self.items[i]["source"])
                for i, (handoff, package, attestation) in enumerate(targets)))


def report(case: Case, now=NOW) -> dict:
    return json.loads(build_evidence_review(case.inputs(), now=now))


def rejected(inputs, now=NOW):
    with pytest.raises(PermissionError, match=f"^{ERROR}$") as error:
        build_evidence_review(inputs, now=now)
    assert error.value.__cause__ is error.value.__context__ is None
    return error.value


def pool_ids(doc: dict) -> list[str]:
    return [target["posting_id"] for target in doc["proposed_pool"]["targets"]]


@pytest.fixture
def out(tmp_path) -> Path:
    folder = tmp_path.resolve() / "evidence-review"
    folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    return folder


# --- happy path --------------------------------------------------------------------------------

def test_exact_synthetic_pool_is_reviewable_and_proposed_in_rank_order():
    doc = report(Case())
    assert doc["approved"] is False and doc["owner_action_required"] is True
    assert doc["exceptions"] == [] and doc["counts"] == {"reviewable": 2, "not_reviewable": 0}
    assert doc["proposed_pool"]["country"] == "NL"
    assert pool_ids(doc) == ["744000000000001", "744000000000002"]
    first = doc["targets"][0]
    assert first["status"] == "reviewable" and first["exceptions"] == []
    assert first["vacancy"]["employer"] == "ExampleCo"
    assert first["vacancy"]["requisition_id"] == "REF001"
    assert first["vacancy"]["evidence_age_seconds"] == int((NOW - OBSERVED).total_seconds())
    assert doc["limits"]["max_evidence_age_seconds"] == int(MAX_EMPLOYER_EVIDENCE_AGE.total_seconds())
    # Lines exactly as recorded, with the recomputed result next to the package's claim.
    assert [row["text"] for row in first["mandatory_lines"]] == LINES
    assert all(row["recomputed_result"] == "met" for row in first["mandatory_lines"])
    attestation = first["country_attestation"]
    assert attestation["target_match"] and attestation["country_match"]
    assert attestation["source_ref_match"] and attestation["fields"]["country"] == "NL"
    assert [item["file"] for item in first["files_to_open"]] == [
        "handoff.json", "eligibility.json", "qualification-detail.json", "country-attestation.json"]
    assert {item["file"] for item in doc["owner_must_open"]} >= {
        "inventory.json", "handoff.json", "eligibility.json", "country-attestation.json"}
    assert "independently published F05 observation" in doc["note"]


def test_the_package_claim_never_decides_the_result():
    case = Case()
    # The package claims met for a line the inventory does not hold: recomputation says unknown.
    unknown = "Synthetic requirement C: required skill absent from the inventory"
    _set_qualifications(case, [unknown, LINES[1]])
    case.items[0]["package_edit"] = lambda p: p["requirements"].__setitem__(
        0, dict(text=unknown, result="met", inventory_key="synthetic.language.a"))
    row = report(case)["targets"][0]["mandatory_lines"][0]
    assert row["recomputed_result"] == "unknown" and row["inventory_key"] is None
    assert row["package_claim"]["result"] == "met"


# --- exception kinds ---------------------------------------------------------------------------

def _row(case, i=0):
    return case.items[i]["handoff"]["candidates"][0]


def _set_qualifications(case, lines):
    item = case.items[0]
    item["source"] = source_for(item["template"]["target"], lines)
    _row(case).update(qualification_lines=list(lines), mandatory_qualification_lines=list(lines),
                      detail_sha256=digest(item["source"].detail))


def _attest(case, i=0, **changes):
    item = case.items[i]
    handoff = encode(item["handoff"])
    item["attestation"] = dict(attestation_document(item["template"], handoff), **changes)


def _other_target(case):
    return deepcopy(case.items[1]["template"]["target"])


MUTATIONS = {
    "evidence_future": lambda c: _row(c).update(
        observed_at=(NOW + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")),
    "evidence_time_invalid": lambda c: _row(c).update(observed_at="not a time"),
    "origin_not_live": lambda c: _row(c).update(evidence_origin="synthetic_fixture"),
    "origin_not_live/top": lambda c: c.items[0]["handoff"].update(evidence_origin="synthetic_fixture"),
    "origin_not_live/real": lambda c: c.items[0]["handoff"].update(real_evidence=False),
    "handoff_malformed": lambda c: c.items[0]["handoff"].update(submit_authorized=True),
    "vacancy_not_found": lambda c: _row(c).update(posting_id="744000000000009"),
    "vacancy_identity_mismatch": lambda c: _row(c).update(requisition_id="REF999"),
    "handoff_not_bound": lambda c: c.items[0].update(
        package_edit=lambda p: p.update(handoff_sha256="0" * 64)),
    "attestation_missing": lambda c: c.items[0].update(attest=False),
    "attestation_unbound": lambda c: c.items[0].update(
        package_edit=lambda p: p.update(country_attestation_sha256="0" * 64)),
    "attestation_malformed": lambda c: c.items[0].update(attestation=b'{"schema_version": 1}'),
    "attestation_source_ref_mismatch": lambda c: _attest(c, source_ref="sha256:" + "0" * 64),
    "attestation_target_mismatch": lambda c: _attest(c, target=_other_target(c)),
    "attestation_execution_id_mismatch": lambda c: _attest(c, execution_id="exec-other"),
    "attestation_not_fresh": lambda c: _attest(
        c, attested_at=(OBSERVED - timedelta(minutes=1)).isoformat()),
    "country_mismatch/attestation": lambda c: _attest(c, country="DE"),
    "country_mismatch/package": lambda c: c.items[0].update(
        package_edit=lambda p: p.update(country="DE")),
    "mandatory_lines_missing": lambda c: _row(c).update(mandatory_qualification_lines=[]),
    "mandatory_lines_malformed": lambda c: _row(c).update(mandatory_qualification_lines=[" padded "]),
    "mandatory_line_duplicate": lambda c: _set_qualifications(c, [LINES[0], LINES[0]]),
    "mandatory_line_unknown": lambda c: _set_qualifications(
        c, [LINES[0], "Synthetic requirement C: required skill absent from the inventory"]),
    "mandatory_line_unmet": lambda c: _set_qualifications(
        c, [LINES[0], "Synthetic requirement Z: synthetic licence mandatory"]),
    "mandatory_line_contradictory": lambda c: c.items[0].update(
        package_edit=lambda p: p["requirements"][1].update(result="unknown")),
    "mandatory_line_contradictory/missing-row": lambda c: c.items[0].update(
        package_edit=lambda p: p["requirements"].pop()),
    "wildcard_target": lambda c: c.items[0].update(
        package_edit=lambda p: p["target"].update(posting_id="*")),
    "target_invalid": lambda c: c.items[0].update(
        package_edit=lambda p: p["target"].update(apply_url="https://example.invalid/x")),
    "target_not_in_envelope": lambda c: c.envelope.update(targets=c.envelope["targets"][1:]),
    "package_envelope_mismatch": lambda c: c.items[0].update(
        package_edit=lambda p: p.update(envelope_id="env-other")),
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_each_exception_kind_makes_the_target_not_reviewable_and_excluded(name):
    case = Case()
    MUTATIONS[name](case)
    doc = report(case)
    first, second = doc["targets"]
    assert name.split("/")[0] in first["exceptions"]
    assert first["status"] == "not_reviewable"
    assert set(first["exceptions"]) <= set(TARGET_EXCEPTIONS)
    assert "744000000000001" not in pool_ids(doc)
    assert second["status"] == "reviewable"
    if name in ("wildcard_target", "target_invalid", "target_not_in_envelope"):
        # The package target and the envelope disagree: an envelope-level uncertainty,
        # so nothing is proposed at all.
        assert doc["exceptions"] == ["envelope_target_without_package"] or (
            name == "target_not_in_envelope" and doc["exceptions"] == [])
    else:
        assert doc["exceptions"] == [] and pool_ids(doc) == ["744000000000002"]


def test_stale_evidence_is_an_exception():
    doc = report(Case(1), now=OBSERVED + MAX_EMPLOYER_EVIDENCE_AGE + timedelta(seconds=1))
    assert "evidence_stale" in doc["targets"][0]["exceptions"] and pool_ids(doc) == []


def test_evidence_exactly_at_the_limit_is_fresh():
    case = Case(1)
    _attest(case, attested_at=OBSERVED.isoformat())
    doc = report(case, now=OBSERVED + MAX_EMPLOYER_EVIDENCE_AGE)
    assert doc["targets"][0]["exceptions"] == []


def test_envelope_country_mismatch_flags_every_target():
    case = Case()
    case.envelope["country"] = "DE"
    doc = report(case)
    assert all("country_mismatch" in target["exceptions"] for target in doc["targets"])
    assert doc["proposed_pool"] == {"country": None, "targets": []}


@pytest.mark.parametrize("code, edit", (
    ("duplicate_target", lambda c: (
        c.items[1]["template"].__setitem__("target", deepcopy(c.items[0]["template"]["target"])),
        _row(c, 1).update(posting_id="744000000000001", requisition_id="REF001",
                          canonical_url=c.items[0]["template"]["target"]["apply_url"]))),
    ("duplicate_execution_id", lambda c: c.items[1]["template"].update(
        execution_id=c.items[0]["template"]["execution_id"])),
    ("evidence_text_overlap", lambda c: _row(c, 1).update(detail_sha256=_row(c)["detail_sha256"])),
    ("duplicate_handoff_rank", lambda c: _row(c, 1).update(handoff_rank=1)),
))
def test_duplicates_mark_every_target_involved(code, edit):
    case = Case()
    edit(case)
    doc = report(case)
    assert all(code in target["exceptions"] for target in doc["targets"])
    assert pool_ids(doc) == []


def test_envelope_target_without_package_is_a_report_exception_and_proposes_nothing():
    case = Case(3)
    case.items.pop()
    doc = report(case)
    assert doc["exceptions"] == ["envelope_target_without_package"]
    assert doc["counts"]["reviewable"] == 2 and pool_ids(doc) == []


def test_wildcard_envelope_target_is_a_report_exception():
    case = Case()
    case.envelope["targets"].append(dict(case.envelope["targets"][0], posting_id="*"))
    doc = report(case)
    assert "envelope_target_invalid" in doc["exceptions"] and pool_ids(doc) == []
    assert set(doc["exceptions"]) <= set(REPORT_EXCEPTIONS)


# --- mutation-style negative controls ----------------------------------------------------------
# Each disables one piece of the real logic and shows the exception then disappears, so the
# tests above depend on that logic rather than on a fixture accident.

def test_control_freshness_limit_drives_evidence_stale(monkeypatch):
    late = OBSERVED + MAX_EMPLOYER_EVIDENCE_AGE + timedelta(seconds=1)
    assert "evidence_stale" in report(Case(1), now=late)["targets"][0]["exceptions"]
    monkeypatch.setattr(evidence_review, "MAX_EMPLOYER_EVIDENCE_AGE", timedelta(days=365))
    assert "evidence_stale" not in report(Case(1), now=late)["targets"][0]["exceptions"]


def test_control_recomputation_drives_unknown_and_unmet(monkeypatch):
    case = Case(1)
    MUTATIONS["mandatory_line_unknown"](case)
    assert "mandatory_line_unknown" in report(case)["targets"][0]["exceptions"]
    monkeypatch.setattr(evidence_review, "recompute", lambda text, by_text: ("met", "k"))
    assert "mandatory_line_unknown" not in report(case)["targets"][0]["exceptions"]


def test_control_live_origin_label_drives_origin_not_live(monkeypatch):
    case = Case(1)
    MUTATIONS["origin_not_live"](case)
    assert "origin_not_live" in report(case)["targets"][0]["exceptions"]
    monkeypatch.setattr(evidence_review, "LIVE_ORIGIN", "synthetic_fixture")
    exceptions = report(case)["targets"][0]["exceptions"]
    assert "origin_not_live" in exceptions  # the top-level label is still live_employer_response
    case.items[0]["handoff"]["evidence_origin"] = "synthetic_fixture"
    assert "origin_not_live" not in report(case)["targets"][0]["exceptions"]


def test_control_duplicate_check_drives_duplicate_target(monkeypatch):
    case = Case()
    case.items[1]["template"]["execution_id"] = case.items[0]["template"]["execution_id"]
    assert "duplicate_execution_id" in report(case)["targets"][0]["exceptions"]
    monkeypatch.setattr(evidence_review, "_cross_check", lambda entries, metas: None)
    assert report(case)["targets"][0]["exceptions"] == []


def test_control_any_exception_excludes_from_pool(monkeypatch):
    case = Case(1)
    MUTATIONS["attestation_source_ref_mismatch"](case)
    assert pool_ids(report(case)) == []
    real = evidence_review._attestation

    def forgiving(item, package, country, observed, now, found):
        result = real(item, package, country, observed, now, found)
        found.discard("attestation_source_ref_mismatch")
        return result

    monkeypatch.setattr(evidence_review, "_attestation", forgiving)
    # With the exception suppressed the same target would be proposed: exclusion follows
    # the exception, and the builder itself never suppresses one.
    assert pool_ids(report(case)) == ["744000000000001"]


def test_control_missing_attestation_is_never_guessed(monkeypatch):
    case = Case(1)
    case.items[0]["attest"] = False
    real = evidence_review._attestation

    def forgiving(item, package, country, observed, now, found):
        result = real(item, package, country, observed, now, found)
        found.discard("attestation_missing")
        return result

    monkeypatch.setattr(evidence_review, "_attestation", forgiving)
    # Even with the exception suppressed there is no attested country to propose.
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        report(case)


# --- whole-run rejections ----------------------------------------------------------------------

@pytest.mark.parametrize("name", ("envelope", "inventory", "package0", "attestation0"))
def test_any_hash_pin_mismatch_rejects(name):
    rejected(Case().inputs({name: "0" * 64}))


@pytest.mark.parametrize("index", (0, 1))
def test_handoff_pin_mismatch_rejects_only_its_target(index):
    raw = build_evidence_review(Case().inputs({f"handoff{index}": "0" * 64}), now=NOW)
    targets = json.loads(raw)["targets"]
    assert targets[index]["status"] == "not_reviewable"
    assert "handoff_not_bound" in targets[index]["exceptions"]
    assert targets[1 - index]["status"] == "reviewable"


@pytest.mark.parametrize("pin", ("", "A" * 64, "0" * 63, None, SECRET))
def test_malformed_pins_reject(pin):
    rejected(Case().inputs({"envelope": pin}))


def test_inventory_not_pinned_by_the_envelope_rejects():
    case = Case()
    case.envelope_inventory_pin = "0" * 64
    rejected(case.inputs())


def test_more_than_five_targets_reject():
    case = Case(6)
    case.envelope["targets"] = case.envelope["targets"][:5]
    rejected(case.inputs())


def test_an_unverified_inventory_rejects_as_a_whole():
    case = Case()
    case.inventory["entries"][0]["verified"] = False
    rejected(case.inputs())


@pytest.mark.parametrize("edit", (
    lambda p: p.update(schema_version="OTHER"),
    lambda p: p.update(extra=SECRET),
    lambda p: p.pop("requirements"),
))
def test_malformed_package_rejects_without_echo(edit):
    case = Case()
    case.items[0]["package_edit"] = edit
    error = rejected(case.inputs())
    assert SECRET not in repr(error) and str(error) == ERROR


def test_empty_or_wrong_inputs_reject():
    case = Case()
    inputs = case.inputs()
    rejected(ReviewInputs(inputs.envelope, inputs.inventory, ()))
    rejected(ReviewInputs(inputs.envelope, inputs.inventory, list(inputs.targets)))
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        build_evidence_review(inputs, now=NOW.replace(tzinfo=None))


# --- determinism, purity, no approval ----------------------------------------------------------

def test_determinism_same_inputs_give_identical_bytes(tmp_path):
    first = build_evidence_review(Case().inputs(), now=NOW)
    assert first == build_evidence_review(Case().inputs(), now=NOW)
    written = []
    for name in ("a", "b"):
        folder = tmp_path.resolve() / name
        folder.mkdir(mode=0o700)
        os.chmod(folder, 0o700)
        write_evidence_review(folder, Case().inputs(), now=NOW)
        written.append((folder / FILES[0]).read_bytes())
    assert written[0] == written[1] == first


def test_build_does_no_io_network_or_subprocess(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("I/O during build")

    for module, name in ((socket, "socket"), (socket, "create_connection"),
                         (subprocess, "Popen"), (subprocess, "run"), (os, "open"),
                         (os, "system")):
        monkeypatch.setattr(module, name, forbidden)
    monkeypatch.setattr("builtins.open", forbidden)
    build_evidence_review(Case().inputs(), now=NOW)


def test_modules_import_no_network_or_subprocess():
    root = Path(evidence_review.__file__).resolve()
    for path in (root, Path(review_cli.__file__).resolve()):
        tree = ast.parse(path.read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert not imported & {"socket", "subprocess", "urllib", "http", "requests", "ssl",
                               "asyncio", "playwright", "httpx", "ftplib", "smtplib"}


def _keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def test_no_path_sets_verified_or_approves_anything():
    for case in (Case(), Case(1)):
        doc = report(case)
        keys = set(_keys(doc))
        assert not any("verif" in key for key in keys)
        assert doc["approved"] is False
        assert not any("approv" in key for key in keys - {"approved"})
    tree = ast.parse(Path(evidence_review.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword):
            assert node.arg not in ("verified", "approved") or (
                isinstance(node.value, ast.Constant) and node.value.value is False)
        if isinstance(node, ast.Dict):
            for key in node.keys:
                assert not (isinstance(key, ast.Constant) and key.value in ("verified", "approved"))


# --- writing -----------------------------------------------------------------------------------

def test_writes_one_owner_only_file_and_never_overwrites(out):
    digests, counts = write_evidence_review(out, Case().inputs(), now=NOW)
    assert list(digests) == list(FILES) and counts == {"reviewable": 2, "not_reviewable": 0}
    info = (out / FILES[0]).lstat()
    assert oct(info.st_mode & 0o777) == "0o600" and info.st_uid == os.geteuid()
    assert digests[FILES[0]] == digest((out / FILES[0]).read_bytes())
    before = (out / FILES[0]).read_bytes()
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_evidence_review(out, Case().inputs(), now=NOW + timedelta(seconds=1))
    assert (out / FILES[0]).read_bytes() == before


def test_a_rejected_build_writes_nothing(out):
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_evidence_review(out, Case().inputs({"envelope": "0" * 64}), now=NOW)
    assert not list(out.iterdir())


def test_refuses_to_run_as_root(out, monkeypatch):
    monkeypatch.setattr(evidence_review.os, "geteuid", lambda: 0)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_evidence_review(out, Case().inputs(), now=NOW)
    monkeypatch.undo()
    assert not list(out.iterdir())


@pytest.mark.parametrize("name", ("_REPO_ROOT", "_APPROVAL_ROOT"))
def test_refuses_the_repository_and_the_approval_root(out, monkeypatch, name):
    assert inventory_builder._REPO_ROOT == Path(__file__).resolve().parents[1]
    monkeypatch.setattr(inventory_builder, name, out)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_evidence_review(out, Case().inputs(), now=NOW)
    inner = out / "inner"
    inner.mkdir(mode=0o700)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_evidence_review(inner, Case().inputs(), now=NOW)
    assert sorted(p.name for p in out.iterdir()) == ["inner"] and not list(inner.iterdir())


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
        target = Path("evidence-review")
    elif damage == "missing":
        target = out / "absent"
    elif damage == "dotdot":
        target = out / ".." / out.name
    else:
        target = str(out)
    with pytest.raises(PermissionError, match=f"^{ERROR}$"):
        write_evidence_review(target, Case().inputs(), now=NOW)
    os.chmod(out, 0o700)
    assert not list(out.iterdir())


# --- CLI ---------------------------------------------------------------------------------------

class _FrozenClock:
    @staticmethod
    def now(tz=None):
        return NOW


def _cli_files(tmp_path, case, monkeypatch=None):
    folder = tmp_path / "inputs"
    folder.mkdir()
    envelope, inventory, targets = case.raws()

    def put(name, raw):
        (folder / name).write_bytes(raw)
        return [str(folder / name), digest(raw)]

    args = ["--envelope", *put("envelope.json", envelope),
            "--inventory", *put("inventory.json", inventory)]
    records = {}
    for i, (handoff, package, attestation) in enumerate(targets):
        target_folder = folder / str(i)
        target_folder.mkdir(mode=0o700)
        source = case.items[i]["source"]
        (target_folder / "qualification-detail.json").write_bytes(source.detail)
        (target_folder / "qualification-detail.json").chmod(0o600)
        records[case.items[i]["template"]["target"]["posting_id"]] = source.record
        values = put(f"{i}/handoff.json", handoff) + put(f"{i}/eligibility.json", package)
        if attestation:
            values += put(f"{i}/attestation.json", attestation)
        args += ["--target", *values]
    if monkeypatch is not None:
        monkeypatch.setattr(evidence_review, "read_trusted_qualification_record",
                            lambda target: records[target["posting_id"]])
    return args


def test_cli_prints_digest_and_counts_only(out, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(review_cli, "datetime", _FrozenClock)
    args = _cli_files(tmp_path.resolve(), Case(), monkeypatch) + ["--out", str(out)]
    assert review_cli.main(args) == 0
    captured = capsys.readouterr()
    printed = json.loads(captured.out)
    assert printed == {"status": "REPORTED", "approved": False,
                       "sha256": {FILES[0]: digest((out / FILES[0]).read_bytes())},
                       "counts": {"reviewable": 2, "not_reviewable": 0}}
    assert captured.err == "" and str(tmp_path) not in captured.out
    assert (out / FILES[0]).read_bytes() == build_evidence_review(Case().inputs(), now=NOW)
    assert review_cli.main(args) == 2  # never overwrites
    assert json.loads(capsys.readouterr().out) == {"status": "REJECTED"}


def test_cli_accepts_a_target_without_attestation_and_reports_it(out, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(review_cli, "datetime", _FrozenClock)
    case = Case(1)
    case.items[0]["attest"] = False
    assert review_cli.main(_cli_files(tmp_path.resolve(), case, monkeypatch) + ["--out", str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["counts"] == {"reviewable": 0, "not_reviewable": 1}
    doc = json.loads((out / FILES[0]).read_bytes())
    assert doc["targets"][0]["exceptions"] == ["attestation_missing"]


def test_cli_rejects_a_wrong_pin_without_echo(out, tmp_path, capsys):
    args = _cli_files(tmp_path, Case())
    args[args.index("--inventory") + 2] = "0" * 64
    assert review_cli.main(args + ["--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"status": "REJECTED"} and captured.err == ""
    assert not list(out.iterdir())


@pytest.mark.parametrize("edit", (
    lambda args: args + [SECRET],  # unknown positional value
    lambda args: args + ["--" + SECRET, SECRET],  # unknown option
    lambda args: args + ["--target", SECRET],  # a target with one value only
    lambda args: args + ["--target", SECRET, "0" * 64, SECRET, "0" * 64, SECRET],  # five values
    lambda args: args[3:],  # missing --envelope
    lambda args: [a for a in args if a != "--target"],
    lambda args: args + ["--help"],
    lambda args: args + ["-h"],
    lambda args: args + ["--env", SECRET, "0" * 64],  # abbreviation
    lambda args: [SECRET],
    lambda args: [],
))
def test_cli_argument_errors_print_only_rejected_and_echo_nothing(out, tmp_path, capsys, edit):
    args = edit(_cli_files(tmp_path, Case()) + ["--out", str(out)])
    assert review_cli.main(args) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"status": "REJECTED"}
    assert captured.err == ""
    assert SECRET not in captured.out and str(tmp_path) not in captured.out
    assert not list(out.iterdir())


def test_cli_bad_pin_value_prints_only_rejected(out, tmp_path, capsys):
    args = _cli_files(tmp_path, Case())
    args[args.index("--envelope") + 2] = SECRET  # not a sha256
    assert review_cli.main(args + ["--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"status": "REJECTED"} and SECRET not in captured.out
    assert captured.err == ""


# --- P1-01 (AIW-124): the SmartRecruiters URL tenant is bound to the target company --------------

from ejs.services import inventory_eligibility  # noqa: E402


def _retenant(case: Case, index: int, old: str, new: str, *, envelope: bool = True,
              candidate: bool = True) -> None:
    """Replace the URL tenant segment of one target; company and row tenant stay unchanged."""
    item = case.items[index]
    target = item["template"]["target"]
    target["apply_url"] = target["apply_url"].replace(f"/{old}/", f"/{new}/")
    if envelope:
        case.envelope["targets"][index]["apply_url"] = target["apply_url"]
    if candidate:
        item["handoff"]["candidates"][0]["canonical_url"] = target["apply_url"]


def _binder_accepts(case: Case, index: int) -> bool:
    item = case.items[index]
    try:
        inventory_eligibility._employer_vacancy(encode(item["handoff"]),
                                                deepcopy(item["template"]["target"]), NOW,
                                                qualification_source=item["source"])
    except PermissionError:
        return False
    return True


def test_qa_reproduction_forged_url_tenant_is_not_reviewable_and_not_proposed():
    case = Case(1)
    _retenant(case, 0, "ExampleCo", "OtherTenant")
    assert not _binder_accepts(case, 0)
    doc = report(case)
    entry = doc["targets"][0]
    assert entry["status"] == "not_reviewable"
    assert "vacancy_identity_mismatch" in entry["exceptions"]
    assert "envelope_target_invalid" in doc["exceptions"]
    assert doc["counts"] == {"reviewable": 0, "not_reviewable": 1}
    assert doc["proposed_pool"] == {"country": None, "targets": []}


def test_unmodified_baseline_stays_reviewable_and_binder_accepts_it():
    case = Case(1)
    assert _binder_accepts(case, 0)
    doc = report(case)
    assert doc["targets"][0]["status"] == "reviewable" and doc["targets"][0]["exceptions"] == []
    assert doc["exceptions"] == [] and pool_ids(doc) == ["744000000000001"]


@pytest.mark.parametrize("new", ("OtherTenant", "exampleco", "EXAMPLECO", "ExampleCo2",
                                 "Example.Co", "ExampleC"))
def test_tenant_variants_follow_the_existing_binder(new):
    case = Case(1)
    _retenant(case, 0, "ExampleCo", new)
    accepted = _binder_accepts(case, 0)
    doc = report(case)
    entry = doc["targets"][0]
    assert accepted is False  # every variant differs from the company exactly
    assert entry["status"] == "not_reviewable"
    assert "vacancy_identity_mismatch" in entry["exceptions"]
    assert pool_ids(doc) == []


def test_trailing_slash_url_is_accepted_like_the_binder():
    case = Case(1)
    target = case.items[0]["template"]["target"]
    target["apply_url"] += "/"
    case.items[0]["source"] = source_for(target)
    case.envelope["targets"][0]["apply_url"] = target["apply_url"]
    case.items[0]["handoff"]["candidates"][0]["canonical_url"] = target["apply_url"]
    accepted = _binder_accepts(case, 0)
    doc = report(case)
    assert (doc["targets"][0]["status"] == "reviewable") is accepted
    assert "vacancy_identity_mismatch" not in doc["targets"][0]["exceptions"] or not accepted


def test_forged_tenant_on_the_package_side_only_is_still_an_exception():
    case = Case(2)
    _retenant(case, 0, "ExampleCo", "OtherTenant", envelope=False)
    doc = report(case)
    first, second = doc["targets"]
    assert first["status"] == "not_reviewable"
    assert {"vacancy_identity_mismatch", "target_not_in_envelope"} <= set(first["exceptions"])
    assert second["status"] == "reviewable"


def test_forged_tenant_on_the_envelope_side_only_blocks_the_pool():
    case = Case(2)
    case.envelope["targets"][1]["apply_url"] = case.envelope["targets"][1]["apply_url"].replace(
        "/ExampleCo/", "/OtherTenant/")
    doc = report(case)
    assert "envelope_target_invalid" in doc["exceptions"]
    assert doc["proposed_pool"] == {"country": None, "targets": []}


def test_mutation_disabling_the_tenant_binding_hides_the_exception(monkeypatch):
    case = Case(1)
    _retenant(case, 0, "ExampleCo", "OtherTenant")
    monkeypatch.setattr(evidence_review, "_tenant_bound", evidence_review._valid_target)
    doc = report(case)
    assert doc["targets"][0]["exceptions"] == ["qualification_evidence_incomplete"]
    assert doc["exceptions"] == [] and pool_ids(doc) == []
