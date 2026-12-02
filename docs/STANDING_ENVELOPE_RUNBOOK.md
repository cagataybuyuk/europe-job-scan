# Standing envelope: owner runbook (W36-02 S4)

**Status: owner procedure.** This document describes the controls and publication steps.
Verify the current state locally before using them. Every command that needs `sudo`
is for the owner to type in their own Terminal after reading the exact bytes. No helper
in this repository runs `sudo`, writes as root, publishes, or changes `STOP`,
`runtime.json`, the tracker or a budget. Publishing an envelope does not remove `STOP`
and does not enable the runtime.

The engine (`docs/ENGINE_QUEUE.md`) submits an item only when **all** of these hold. The
runtime and standing approval checks re-read their inputs at admission and at every guard
point. The shared ledger separately checks duplicate and cap state during reservation and
checks the cap again before recording a start:

`STOP` absent **AND** `runtime.json` enables final submit **AND** the root-owned envelope is
valid **AND** the manifest is valid and recompiles byte-exactly **AND** inventory eligibility
recomputes as all-met **AND** the shared ledger allows it (no duplicate, cap not reached).

## 1. Approved pilot decisions (design constraints, not active settings)

The owner approved DEC-01–09 (AIW-96 `owner-envelope-decision`, revision a9755bfc).
They replace the plan-v2 "proposed defaults". Where the code already enforces a limit, the
envelope cannot widen it. "Procedure" means the owner applies it by review. "Gap" means it
is not yet implemented (see the S4 gap analysis).

| Decision | Requirement | Where it holds today |
|---|---|---|
| DEC-01 | Envelope valid at most 24 h | Code: `standing_envelope.py` rejects `expires_at - issued_at > 24 h`. |
| DEC-02 | Cap 1 per day, shared ledger, Europe/Istanbul day; renewal never resets it | Code: `daily_cap` must be exactly 1 and `daily_timezone` must be `Europe/Istanbul`. The ledger counts started, reserved and awaiting rows per Istanbul day, across every generation. |
| DEC-03 | SmartRecruiters only | Code: envelope, targets and manifest must be `smartrecruiters`. |
| DEC-04 | Deterministic eligibility from the verified inventory; missing, unknown, unmet or contradictory facts fail closed | Code: `inventory_eligibility.py` recomputes every mandatory line and ignores the package's own claims. |
| DEC-05 | Country = the country of the highest-ranked verified eligible vacancy, pinned before authorization | The offline preparer proposes the country from reviewed inputs. Admission checks that the attestation, package and envelope agree. |
| DEC-06 | Explicit pool of up to 5 verified vacancies in that country; no wildcard | The preparer, draft helper and trusted admission use the same ceiling. Admission also requires exact targets and rejects wildcard URLs and ids. |
| DEC-07 | Inventory built from the Fact Registry, CV and authorized local evidence; owner approves any new verified fact | Code drafts, owner approves: `inventory_builder.py` (CLI `ejs.apps.inventory_builder`) writes a draft inventory and a review report. Only entries already verified in the owner's last approved inventory stay `verified: true`. Approval is the manual procedure "Inventory draft and approval" in section 3. |
| DEC-08 | Automated evidence checks with exceptions; owner reviews the actual evidence and country attestations before authorization | Code reports, owner reviews: `evidence_review.py` (CLI `ejs.apps.evidence_review`) checks each target's handoff, eligibility package and country attestation and lists every failed check as an exception; it approves and resolves nothing. Admission still enforces live-origin, freshness and hash links. Reviewing the evidence and attestations is the manual procedure "Evidence review report (DEC-08)" in section 3. |
| DEC-09 | Narrow, time-limited first pilot; expansion only after success evidence, independent QA and explicit owner approval | Procedure. Only a new owner publication can widen scope. |

The pilot country and target list come from the ranked, verified pool (DEC-05/06).
`prepare_pilot_draft` can assemble a proposal from independently pinned F05, form,
attestation and inventory inputs. Review the proposed country and each exact target
before publication. Use at most five targets and leave unused slots empty.

## 2. Fixed limits (enforced by code, not settable in the envelope)

- **Schema:** `EJS-STANDING-ENVELOPE-1` with exactly these keys: `schema_version`,
  `envelope_id`, `generation`, `status`, `issued_at`, `expires_at`, `policy_version`,
  `candidate_profile_version`, `ats_family`, `country`, `targets`, `rollout_stages`,
  `daily_cap`, `daily_timezone`, `matching_rule_version`, `template_sha256s`,
  `policy_sha256`, `profile_sha256`, `cv_sha256`, `registry_sha256` and `inventory_sha256`.
  Unknown, missing or duplicate keys, floats and NaN are rejected.
- **Values:**
  - `status` is `active`.
  - `policy_version` is `SUBMIT-1.0`.
  - `ats_family` is `smartrecruiters`.
  - `daily_cap` is `1` (an integer, not `true`).
  - `daily_timezone` is `Europe/Istanbul`.
  - `matching_rule_version` is the code's `MATCHING_RULE`.
  - `rollout_stages` are bounded stages only.
  - `country` is one exact ISO code from the code's country table.
- **Pins:** every pin is a lowercase sha256 of exact bytes. The manifest's template must be
  in `template_sha256s`, and its target must be one of `targets`. Its daily cap and expiry
  cannot exceed the envelope's. The CV, registry and inventory must match the pins.
- **Index:** `EJS-BATCH-ELIGIBILITY-INDEX-1` maps `execution_id` to the sha256 of that
  execution's package `eligibility.json`. An execution that is not in the index is never
  admitted.
- **Pointer:** `EJS-STANDING-ENVELOPE-POINTER-1` (`current.json`) pins the envelope and
  index hashes and repeats `envelope_id` and `generation`. All three records must agree.
- **Files:**
  - **Approval root:** fixed at `/Library/Application Support/EJS/approval/`. There is no
    environment, argument or uid override.
  - **Directories:** every directory from `/` down to the root is owned by uid 0, is not
    group- or other-writable, and is not a symlink.
  - **Files:** owned by uid 0, mode `0440`, `0444`, `0640` or `0644`, one hard link, a
    regular file, no allow ACL, and within the size limit.
  - **Reads:** descriptor-based and re-verified after reading.
- **Per run:** the engine can launch Chromium before checking the queue. The item must
  pass admission before its browser context or page is created. Admission pins `envelope_id`,
  `generation` and the record hashes for that item. Every later guard point and the network
  boundary re-reads and re-admits. A newer generation never continues a pinned run.

## 3. What the owner reviews before publishing (DEC-07, DEC-08)

For every proposed execution, review the local package under
`~/Local/Projeler/EJS/engine-queue/packages/<execution id with ':' replaced by '~'>/`.
Use only the owner's own files; never paste them into tasks, logs or GitHub.

1. **`handoff.json`:** the F05 handoff. Read the actual employer evidence: company, posting,
   requisition, mandatory qualification lines, observation time. Its `evidence_origin`
   label and hash do **not** prove that it came from the employer. Compare it with the
   employer page yourself.
2. **`country-attestation.json`:**
   - Confirm `country` is the vacancy's real country, from the evidence, not from free-text
     location parsing.
   - Confirm `target` is the exact target.
   - Confirm `source_ref` is `sha256:` followed by the hash of that exact `handoff.json`.
     Check with `shasum -a 256 handoff.json`.
3. **`inventory.json`:** every entry used as `met` must be a fact you have verified. New
   facts are approved by you before `verified: true` is set (DEC-07). Nothing may be
   inferred or paraphrased. Build and approve it as described in "Inventory draft and
   approval" below.
4. **`eligibility.json`:** each mandatory line is listed exactly once, with `met` only where
   the inventory holds the exact text. The engine recomputes this and ignores the claims,
   but an honest `unknown` or `unmet` line means the vacancy is not eligible. Drop it from
   the pool.
   - If F05 produced an explicitly empty `mandatory_qualification_lines` list, the owner can
     supply `designated_mandatory_lines` in `EJS-BATCH-ELIGIBILITY-1`. Select a nonempty list of
     unique lines from that same row's `qualification_lines`, then list them in `requirements`
     in the same order. The input text must match the handoff text exactly, including Unicode
     and whitespace. The inventory recomputation still uses `EJS-INVENTORY-EXACT-1`.
   - The local `draft_eligibility_package` helper accepts an explicit owner selection. The
     package can be reviewed through DEC-08 and remains bound by the existing eligibility index
     and handoff hashes. A missing or truncated qualification source, a nonempty extracted
     mandatory list, or a row lacking the exact F05 `candidate_for_review` verdict blocks this
     path. Keep existing handoff evidence at its original bytes.
   - Admission needs an independently published F05 observation and the original private
     `qualification-detail.json` bytes. Both consumers re-extract the complete qualification section
     and its mandatory lines from those bytes. Missing or inconsistent proof reports
     `qualification_evidence_incomplete`. Known clipping reports `qualification_evidence_truncated`.
     Preserve the original bytes of unsupported or legacy evidence.
5. **Choosing the pool:**
   - The country is the country of the highest-ranked verified eligible vacancy (DEC-05).
   - The pool is at most 5 targets in that country (DEC-06).
   - An execution whose evidence you cannot confirm is left out. It is never "fixed" by
     editing labels or hashes.

### Independent F05 capture

The owner must run the reviewed F05 collector in a trusted session where the package preparer cannot
modify the code, inputs, journal, or original response. Use the existing authorized allowlist digest and
the same canonical single-use budget. Same-UID file modes alone do not provide independence. Before
sharing copies, retain the allowlist pin and `capture_receipt_sha256(journal_bytes, sequence=..., api_url=...)`
from the protected, completed original journal. The receipt binds the run header, exact start/finish pair
and run completion. Treat an archive and pins made together after sharing as unproven.

The offline `build_qualification_source_record` helper compares the protected pins against the original
allowlist, journal, evidence manifest and exact raw detail. Supply the exact manifest target and UTC
review time. Use only the independently retained pins. The helper, standing admission and evidence review
validate the exact capture fields for V1 Content-Length or V2 HTTP/1.1 chunked framing. The protected receipt
binds the collector's completed measurement. For V2, the measured count and digest come from the same
decoded body stored in the raw detail file. The helper returns bytes for review and writes
nothing. Preserve the original capture files. The owner uses the existing stopped-engine publication
procedure to publish those exact bytes below the fixed approval root at `qualification_record_name(target)`.
Stage and compare bytes before atomic rename. The observation and its ancestors must be root-owned and
pass the existing safe-mode, ACL and single-link checks. This observation is separate from standing and
runtime authorization. Keep the shared raw copy at `qualification-detail.json` alongside `eligibility.json`
with the package's existing private file policy (0700 directory, 0600 file).

### Evidence review report (DEC-08)

The report builder checks mechanically and reports. It never approves, never sets a
verification flag, never fetches anything, and never infers, paraphrases or resolves a
fact. It checks the qualification source against the protected owner observation and reports
its findings. The owner still establishes the original live capture and separately reviews the country
attestation for each target.

1. **Inputs (your own local files, each pinned by its sha256):**
   - `--envelope`: the envelope draft (`EJS-STANDING-ENVELOPE-1`). Its `inventory_sha256`
     must equal the inventory pin.
   - `--inventory`: your approved `inventory.json`. It must pass the eligibility check as a
     whole.
   - `--target HANDOFF SHA256 PACKAGE SHA256 [ATTESTATION SHA256]` (one per package
     directory, at most 5): `handoff.json`, `eligibility.json` and, if present,
     `country-attestation.json`. The reader also opens the fixed root observation and the private
     `qualification-detail.json` next to that package. Neither has a CLI override.
2. **Run (offline, as yourself, never as root):**

   ```sh
   OUT="$HOME/ejs-evidence-review-1"  # Example; use a new, empty folder each time.
   mkdir -m 700 "$OUT"
   P=~/Local/Projeler/EJS/engine-queue/packages/<execution id with ':' replaced by '~'>
   python -m ejs.apps.evidence_review \
     --envelope ~/ejs-draft/envelope.json <sha256> \
     --inventory ~/ejs-facts/inventory.json <sha256> \
     --target "$P/handoff.json" <sha256> "$P/eligibility.json" <sha256> \
              "$P/country-attestation.json" <sha256> \
     --out "$OUT"
   ```

   It writes `evidence-review-report.json` (`0600`, never overwriting) and prints only
   `REPORTED`, its sha256 and the `reviewable` / `not_reviewable` counts, or only
   `REJECTED` (exit 2 for argument or general input errors, including malformed bound handoff JSON,
   without printing private inputs). An unbound handoff or missing qualification proof for a valid
   package target is reported for that target and leaves other targets available for review. It
   refuses the same output folders as the inventory builder.
3. **Review the report.** Per target it shows, copied verbatim: employer, ATS tenant,
   posting and requisition identifiers, URL, origin labels, `observed_at` and its age
   against the fixed limit, each mandatory line with the result recomputed from your
   inventory next to the package's own claim, the attestation fields and whether its
   `target`, `country` and `source_ref` match. `files_to_open` and `owner_must_open` list
   the exact files (with sha256) you must open. Any entry in `exceptions` makes the target
   `not_reviewable` and leaves it out of `proposed_pool`. Codes:
   - Evidence: `evidence_stale`, `evidence_future`, `evidence_time_invalid`,
     `origin_not_live`, `handoff_malformed`, `handoff_not_bound`, `vacancy_not_found`,
     `vacancy_identity_mismatch`.
   - Attestation and country: `attestation_missing`, `attestation_unbound`,
     `attestation_malformed`, `attestation_target_mismatch`,
     `attestation_source_ref_mismatch`, `attestation_execution_id_mismatch`,
     `attestation_not_fresh`, `country_mismatch` (attestation, package and envelope differ).
   - Mandatory lines: `mandatory_lines_missing`, `mandatory_lines_malformed`,
     `mandatory_line_duplicate`, `mandatory_line_unknown`, `mandatory_line_unmet`,
     `mandatory_line_contradictory` (the package's claim differs from the recomputation),
     `designated_mandatory_lines_invalid` (designation conflicts with the row's extraction
     state or its exact qualification source), `qualification_evidence_incomplete` (qualification source
     or extraction cannot establish completeness), and `qualification_evidence_truncated` (known clipping).
   - Targets: `duplicate_target`, `duplicate_execution_id`, `duplicate_handoff_rank`,
     `evidence_text_overlap` (two targets share one `detail_sha256`), `wildcard_target`,
     `target_invalid`, `target_not_in_envelope`, `package_envelope_mismatch`.
   - Report level (nothing is proposed): `envelope_target_without_package`,
     `envelope_target_invalid`, `pool_country_differs_from_envelope`.
4. **Decide yourself.** An exception is material uncertainty: leave the target out, or fix
   the evidence at its source and rebuild the package. Never edit a label, hash or claim to
   clear it. `proposed_pool` and `reviewable` are proposals only; they authorize nothing.
   Keep the report in the private folder only; never paste it into tasks, logs or GitHub.

### Inventory draft and approval (DEC-07)

The builder only drafts. It never sets `verified: true` on a new entry, never edits or
paraphrases a text, and has no approval step. Approval is this manual procedure.

1. **Inputs (your own local files, each pinned by its sha256):**
   - `--registry`: the current Fact Registry (`EJS-VERIFIED-FACTS-1`). It must pass the
     registry check as a whole (all facts verified, fresh within 30 days).
   - `--proposal`: the CV-derived proposal (`EJS-INVENTORY-PROPOSAL-1`:
     `schema_version`, `candidate_profile_version`, `cv_sha256`, `entries[]` with `key`,
     `held`, `requirement_texts`, `source_ref`, `evidence_sha256s`). You write it from the
     CV yourself; the builder extracts nothing.
   - `--cv`: the CV file. Its sha256 must equal the proposal's `cv_sha256`.
   - `--approved-inventory` (optional): your last approved `inventory.json`. To keep an
     approved entry, repeat it exactly in the proposal with its `evidence_sha256s`; the
     approved inventory has no evidence digests, so an entry that is not repeated is
     reported `missing_evidence` and left out.
   - `--evidence` (repeatable): authorized local evidence files.
2. **Run (offline, as yourself, never as root):**

   ```sh
   OUT="$HOME/ejs-inventory-draft-1"  # Example; use a new, empty folder each time.
   mkdir -m 700 "$OUT"
   python -m ejs.apps.inventory_builder \
     --registry ~/ejs-facts/registry.json <sha256> \
     --proposal ~/ejs-facts/proposal.json <sha256> \
     --cv ~/ejs-facts/cv.pdf <sha256> \
     --approved-inventory ~/ejs-facts/inventory.json <sha256> \
     --evidence ~/ejs-facts/evidence-1.pdf <sha256> \
     --out "$OUT"
   ```

   Take each `<sha256>` from `shasum -a 256 <file>` after you have checked the file. The
   builder writes `inventory-draft.json` and `owner-review-report.json` (`0600`, never
   overwriting) and prints only `DRAFTED`, the two sha256 digests and per-status counts,
   or only `REJECTED` (exit 2; also for any argument error, with nothing on stderr and no
   `--help`). It refuses an output folder that is not yours with mode `0700`,
   that is inside, equal to or a parent of the approval root, or that is inside the
   repository.
3. **Review `owner-review-report.json`.** Each row has `key`, `held`, the exact
   `requirement_texts`, `source_ref`, `evidence_sha256s`, `origin`, `status` and `reason`:
   - `already_verified` (owner decision Q1, 2026-11-29, `owner_approved_inventory`): the
     exact entry (`key`, `held`, `requirement_texts`, `source_ref`) is in your
     sha256-pinned approved inventory with `verified: true` and a `verified_at` at most
     30 days old, and the proposal repeats it with non-empty evidence pinned in this run.
     The draft keeps your entry unchanged.
   - `needs_owner_approval`: a new entry with pinned evidence. Drafted `verified: false`.
   - `outdated`: approved more than 30 days ago, or dated in the future. Drafted
     `verified: false`, `verified_at: null`. Check it again like a new entry.
   - `contradictory`: a duplicate key, a text that differs from your approved entry, or
     one text claimed twice. Left out of the draft. Fix the proposal and rebuild.
   - `missing_evidence`: no evidence, evidence not supplied with `--evidence`/`--cv`, or
     an approved entry the proposal does not repeat. Checked before the approval match,
     so it applies to approved entries too: an entry is never `already_verified` with an
     empty or unpinned `evidence_sha256s`. Left out of the draft. Supply the evidence and
     rebuild, or drop the entry.
4. **Approve (manually, in your own editor, on a copy of `inventory-draft.json`):** for
   each `needs_owner_approval` or `outdated` entry that you have checked against the
   actual evidence, set `verified: true` and set `verified_at` to the current UTC time.
   Change nothing else: no text, key, `held` or `source_ref`. For each newly approved
   `held: true` entry that a package cites, add its `evidence_texts` row (`ref`,
   `text_sha256`, `entry_key`). Delete any entry you do not approve. The eligibility check
   rejects an inventory as a whole if any entry is `verified: false`, so an unapproved
   draft never yields `met`.
5. **Record:** save the result as your new approved `inventory.json` and note its
   `shasum -a 256`. Keep the report and the draft in the private folder only; never paste
   them into tasks, logs or GitHub. Approve each entry again before its `verified_at` is
   30 days old.

## 4. Drafting (offline, as yourself)

Write `envelope.json` and `eligibility-index.json` by hand in a private folder. Then derive
the pointer with the draft helper, which publishes nothing:

```sh
DRAFT="$HOME/ejs-envelope-draft-3"  # Example for generation 3; set to your draft path.
mkdir -m 700 "$DRAFT"
python -m ejs.apps.standing_envelope_draft \
  --envelope ~/ejs-drafts/envelope.json \
  --index ~/ejs-drafts/eligibility-index.json \
  --out "$DRAFT"
```

- **What it writes:** `envelope.json`, `eligibility-index.json` (your exact bytes, never
  reformatted) and `current.json`, all `0600`. It never overwrites a file.
- **What it refuses:**
  - running as root;
  - an output directory that is not yours with mode `0700`, or that is inside, equal to or
    a parent of the approval root. Use a physical path without symlinked directories. An
    access ACL that grants other access causes rejection;
  - malformed records or draftable envelope/index values outside the limits in section 2;
  - more than 5 targets, or a status other than `active`.
- **Output:** file names and sha256 digests only.

The helper lints the two input records. The engine checks the active time window, packages
and pins against the published files. Read the exact bytes with `cat` and compare
`shasum -a 256` with the printed digests before publishing.

## 5. Publishing (owner only, in Terminal; documentation, not automation)

Publish only while the engine is not running, with `STOP` present. Never at 08:30, when
launchd starts the engine. Check with `pgrep -fl ejs.apps.policy_engine`.

```sh
D="/Library/Application Support/EJS/approval"
S="$HOME/ejs-envelope-draft-3"  # Set to the reviewed draft path.
# Once: the root-owned directories (not group/other-writable).
sudo install -d -o root -g wheel -m 0755 "/Library/Application Support/EJS" "$D"
# Stage under temporary names in the same directory (same file system).
sudo install -o root -g wheel -m 0644 "$S/envelope.json"          "$D/.envelope.json.new"
sudo install -o root -g wheel -m 0644 "$S/eligibility-index.json" "$D/.eligibility-index.json.new"
sudo install -o root -g wheel -m 0644 "$S/current.json"           "$D/.current.json.new"
shasum -a 256 "$S/envelope.json" "$D/.envelope.json.new" \
  "$S/eligibility-index.json" "$D/.eligibility-index.json.new" \
  "$S/current.json" "$D/.current.json.new"
```

Confirm each pair has the same digest before running the rename commands. Keep `D` set
to the approval directory in the same Terminal.

```sh
# Publish with rename(2); the pointer goes last.
sudo mv -f "$D/.envelope.json.new"          "$D/envelope.json"
sudo mv -f "$D/.eligibility-index.json.new" "$D/eligibility-index.json"
sudo mv -f "$D/.current.json.new"           "$D/current.json"
# Verify: root:wheel, 644, one link, no ACL entries.
stat -f '%Su:%Sg %Lp %l %N' "$D" "$D"/*.json; ls -le "$D"
```

Each rename is atomic. In the standing approval triplet the pointer pins the other two
files by hash. The independent F05 observation is read separately. Between renames, any admission sees a pointer that does not match and **denies**.
It never admits a mixed set. This is why the pointer is renamed last, and why publication
happens with `STOP` present and the engine idle: a denial after `mark_started` leaves
`SUBMITTED_UNCONFIRMED`.

Enabling the runtime (`runtime.json`) and removing `STOP` are separate owner decisions,
outside this runbook's scope.

## 6. Revoke

```sh
touch ~/Local/Projeler/EJS/engine-queue/control/STOP   # immediate, local
sudo rm -f "/Library/Application Support/EJS/approval/current.json"   # durable, root-owned
```

- **Effect:** without the pointer, every admission and every later guard point denies.
- **The two commands differ:**
  - `STOP` is immediate, but the same uid as the agent can remove it.
  - The root-side removal is the durable revocation.
- **Not a revocation method:** publishing a `revoked` status. The validator rejects any
  non-active status, so it denies too, but the draft helper refuses to draft it.
- **What revocation cannot do:**
  - undo a completed network effect;
  - close the race between the last guard check and the employer's server;
  - resolve an item already past `mark_started`, which stays `SUBMITTED_UNCONFIRMED` and is
    never retried. Check the employer by hand.

## 7. Renew or change

Renewal means a new publication with a **new, larger `generation`**, new `issued_at` and
`expires_at` (at most 24 h apart), and packages re-issued with that generation. Each
package `eligibility.json` names its generation, and the index pins it.

- **In-flight items:** an item pinned to the old generation is denied at its next guard
  point. The next engine run admits items afresh.
- **The cap:** the shared ledger keeps counting across generations. Renewal never resets the
  daily cap, and a used `submit_key` stays a duplicate.
- **Rollback:** the generation alone is not anti-rollback against a root operator who
  restores old records. That is outside the threat model.
- **Narrowing:** a narrower scope (fewer targets, earlier expiry) is a new publication.
  Local narrowing (`STOP`, removing a package) only restricts. It can be undone by the same
  uid, so a durable narrowing is a root publication.
- **Expansion:** a wider pilot needs success evidence, independent QA and explicit owner
  approval under DEC-09. A new publication can change the country or selected targets
  within the supported limits. Another ATS, a higher cap or a window over 24 hours also
  requires changes to the enforced limits and review of those changes.

## 8. Residual same-uid risk (accepted by the owner)

The owner accepted that no root-owned copy of the engine is required. Under the agent's uid,
the agent can write all of the following:

- the engine code;
- the queue and `control/` (including `STOP` and `runtime.json`);
- the packages;
- the ledger;
- the CV folder.

The root-owned envelope bounds what an **honest** engine will admit: country, targets,
templates, pins, cap and expiry. It is not a sandbox against modified engine code running as
the same uid. Hash pins and `evidence_origin` labels prove byte integrity, not genuine
employer provenance or owner attestation. The owner's review in section 3 is what provides
those.

## 9. Tests (synthetic, offline)

- **S3 and E2E-01:** `tests/test_standing_guard.py` and `tests/test_standing_e2e.py` run the
  real engine queue, admission and trusted reader against a temporary approval tree. They
  present only that tree as root, through a test-only view of the reader module. They use a
  fake browser with a network fence.
- **Production arm:** the same synthetic bytes are **rejected** under the production
  trusted-source requirement (caller-owned files, or the real root path).
- **What an `EMPLOYER_CONFIRMED` in those tests means:** a fake acknowledgement inside a
  temporary ledger, never an employer-confirmed application.
- **Draft helper:** `tests/test_standing_envelope_draft.py`.
- **Inventory builder (DEC-07):** `tests/test_inventory_builder.py`.
- **Evidence review report (DEC-08):** `tests/test_evidence_review.py`.
