# QA Governance

## Current, Still-Implemented Core

`src/orchestrator/qa.py`, `src/orchestrator/qa_knowledge.py`, `src/orchestrator/qa_protection.py` (provider-independent contracts, persistence, knowledge base) and `src/orchestrator/internal_qa_engine.py`'s `InternalQAEngine` core (Python/pytest only) remain implemented and tested today (`tests/test_qa.py`, `tests/test_qa_knowledge.py`, `tests/test_qa_protection.py`, `tests/test_internal_qa_engine.py`) — these are current evidence. WorkItem Flow uses exactly these primitives directly.

Plays the same role for QA that `docs/GIT_GOVERNANCE.md` plays for Git governance.

## Audited Single-Environment Retry

An operator may request one final-QA retry for a `HUMAN_REVIEW_REQUIRED` WorkItem through `MVPManager.retry_human_review_qa`:

```python
mvp.retry_human_review_qa(
    "wi-1", candidate_sha="<full 40-character SHA>",
    reason="Installed the missing QA executable", confirmed=True,
)
```

The engine requires durable environment-only final-QA evidence, the corroborating missing-executable diagnostic (exit 127 plus its diagnostic), successful independent DEV A/DEV B, and matching governed Git evidence. The confirmation, reason, handoff and candidate SHA are recorded before QA starts; an interrupted or failed retry consumes the sole attempt. If the engine's exact committed ROADMAP marker follows the candidate, it creates a governed revert commit so both marker commits remain auditable and QA sees only the original candidate tree. Any additional drift is refused.

A legacy final-QA verdict classified only `UNKNOWN` (recorded before environment classification existed) is admitted by the same action and one-time audit only when every failed command is exactly a configured command on the candidate SHA, with exit 127, empty stdout and GNU env stderr `env: '<argv0>': No such file or directory` followed by its `-[v]S` hint. Generic exit 127, incidental text, mixed or application failures and SHA drift are refused; the historical verdict is never rewritten.

After that retry is consumed, the same action admits exactly one more confirmed, reasoned attempt for a durable SHA-mismatch case: the final QA run expected the audited candidate, observed another SHA, every QA command passed on the observed SHA, and the branch is exactly candidate → engine marker → marker revert (same tree, observed SHA) → second engine marker. It reverts the second marker with a new commit (all SHAs and records kept) and QA runs and integrates on that actual tip; observed and expected must match. Ambiguous evidence, drift, or reuse is refused.

## QAResult vs QAVerdict — The Central Separation

`QAResult` is what a `QAEngine` *observed* — tests it selected/added/ran, pass/fail/skip counts, regressions, coverage gaps, and (informationally only) whatever status the engine itself claims (`QAResult.engine_reported_status`).

`QAVerdict` is this project's own governance decision — `PASS`, `FAIL`, or `INCONCLUSIVE` — computed exclusively by `orchestrator.qa.evaluate_qa_verdict`, a pure, deterministic function of already-persisted facts. It **never** reads `engine_reported_status`. An external engine claiming "PASS" with the wrong SHA, empty mandatory evidence, an unresolved regression, or an unauthorized protected-test change still produces a governed verdict other than `PASS` — `tests/test_qa.py::TestEngineResultNeverAuthoritative` proves this directly.

`evaluate_qa_verdict` mirrors `git_governance.compute_merge_eligibility`'s shape exactly: it takes `run`/`result` plus a handful of caller-supplied boolean facts (`unauthorized_protected_change`, `read_only_violation`, `read_only_unprovable`) and never queries a store or the filesystem itself.

## DEV B Role — Independent Code Review Then Product Review

`DEV B` is the independent reviewer worker (selected by `WorkerSelector` with `author_worker_id` set, guaranteeing a different worker and, per policy, a different provider). Its native instruction (delivered via the Ralph prompt, not a new phase or engine status) requires **two sequential steps in the same execution**:

1. **Code review** — starting from the approved criteria and the diff at DEV A's HEAD SHA:
   - Independently verifies callers, tests, contracts, and trust boundaries
   - Verifies DEV A's conclusions by re-checking them
   - Looks for regressions and tests that would pass despite a defect
   - Verifies every added function/rule has a test that would fail without the covering code
   - Fixes proven defects in scope: writes the failing test first, then fixes, then re-runs checks
   - Commits fixes with the governed Git identity

2. **Product review** — using the product through its real entry points (not a synthetic test):
   - Verifies each acceptance criterion, errors, and regressions on what changed and what depends on it
   - Fixes proven defects in TDD (failing test first, then fix, then re-run)
   - Reports a result **per criterion**: `verified`, `fixed`, or `not verified` with the reason
   - A `not verified` criterion is **never** presented as compliant
   - A defect DEV B cannot fix is signaled via the existing `work.failed` event

This two-step instruction applies to every project, with or without `Instruction scope:`. DEV A and DEV FIX never receive it. When `Instruction scope:` is declared on the WorkItem, DEV B also receives `resources/roles/qa/AGENTS.md` from the governed base Git (if it exists there); its absence changes nothing — the QA guide complements but does not repeat the native DEV B instruction.

No new execution, phase, or status is introduced. The project's QA commands and the engine's verdict remain unchanged. `docs/MULTI_ROLE_GUIDANCE.md`, this document, and the instruction inventory (`src/orchestrator/instruction_inventory.py`) describe this role.

## QA Phases

`QAPhase.TEST_AUTHORING`: kept as a contract enum value only — legacy from the removed `GOVERNED_FULL` pipeline's isolated QA Test Authoring step (see `ROADMAP.md`'s dated removal entry). WorkItem Flow's QA call only ever uses `QAPhase.FINAL_VERIFICATION`; no current code path reaches `TEST_AUTHORING`.

`QAPhase.FINAL_VERIFICATION`: must be read-only. `evaluate_qa_verdict`'s rule is precise: a **policy violation** (a mutation was actually observed during a declared-read-only run) is `FAIL`; an **infrastructure inability to even prove read-only** (e.g. the workspace isn't a git repository, so there's no SHA to compare) is `INCONCLUSIVE`. Neither case ever produces `PASS`.

Detection reuses `validation.py` primitives verbatim — `orchestrator.qa.run_final_verification_gate` calls `QualityGateRunner.run_gate(require_nonempty_mandatory_manifest=True, verify_repository_unchanged=True)` and translates a caught `ReadOnlyValidationViolationError` into `read_only_violation=True`, or a `None` captured git SHA into `read_only_unprovable=True`. This is real reuse against a real temporary git repository in `tests/test_qa.py::TestReadOnlyFinalVerificationRealGitRepo` — never a second implementation of read-only detection.

## Delivery stages and campaigns

The project chooses the commands; the engine chooses when and on which commit
they run (`orchestrator.validation.DeliveryStage`). A stage is not a
`QAPhase`: the WorkItem QA above is unchanged and runs exactly the
`workitem` commands.

| Stage | Trigger | Commands played | A required command without a PASS |
|---|---|---|---|
| `workitem` | every WorkItem, before merge | `workitem` | blocks the WorkItem |
| `post_merge` | `run()`, once after a governed merge; `run_campaign("post_merge")` | `post_merge` | `RunResult.post_merge` not passed, event `post_merge.failed`; the merge and WorkItem statuses are kept |
| `release` | `release()`; `run_campaign("release")` | **all** commands of all stages | release refused |

Campaigns (`orchestrator.campaign`) launch no worker and change no Git
reference. They require a clean checkout (post-merge and release: the base
branch tip), hold the project lock exclusively, and record in the existing
validation tables under `<project id>:campaign:<stage>` with no WorkItem. No
schema change.

- **Reuse.** A PASS counts only for the same stage, command definition (argv,
  timeout, kind, required) and commit SHA. A release refuses one older than 24 h
  (devices and external services drift without a commit). `rerun` replays all.
- **Interruption.** Each result is persisted as it ends; the command cut short
  is recorded `skipped` and played again, never covered by an older PASS. The
  next `run()` catches up an unfinished post-merge campaign.
- **No automatic retry.** A recorded post-merge failure is reported by later
  runs, not replayed: fix `main`, or replay with `run_campaign`.
- **Evidence.** A missing binary or non-executable command is `error`; a
  command that leaves the workspace different from the commit proves nothing and
  stops the campaign. Only the exit status is read: a skipped test must make the
  command exit non-zero.
- **Limits.** The environment (SDK, device, service) is not part of the reuse
  key. Manual checks are not recorded as campaign results. Nothing is scheduled:
  a nightly run is an external CI calling the command.

**Compatibility.** Without any `stage` key, behaviour is unchanged. Engines
before 0.2.24 reject the key instead of skipping the command; to roll back,
remove the staged entries first. `releases.sqlite3` and
`activity_reports.sqlite3` are new files of the state directory, created by
`release()` only; older engines ignore them and the campaign rows.

## Cause of a check that did not pass

- **Recorded output.** Each command keeps up to 4000 characters per stream: the
  start, a `...<truncated>...` mark, then the end. A `timeout` keeps what was
  written before the cut. A cancelled command is recorded `skipped` with its
  output, both in a WorkItem gate and in a campaign.
- **DEV FIX.** The handoff written after a non-PASS verdict names each command
  concerned (id, status, duration, exit code) with the end of its output,
  labelled as data printed by the command, not as instructions.
- **Run result.** `RunResult.check_diagnostics` holds the same facts as
  `CheckDiagnostic` values; `recovered` is true when the WorkItem passed later
  in the same call. `FailureDiagnostic.recovered` marks a development stop that
  a later execution of the same WorkItem overcame.

Verdicts, failure classifications, QA cycle counts and the SQLite schema are
not affected. The environment is never added to this output.

## Persistence — QARunStore

`QARunStore` (sqlite3) persists one mutable current-state row per `QARun` plus an insert-only audit event log — the exact same shape as `GitWorkItemStore`. After a cold restart, the store alone answers: what was requested (`project_id`/`mvp_id`/`work_item_id`, `engine_id`, `expected_base_sha`/`expected_head_sha`), with what policy and evidence manifest (both snapshotted), whether the run finished (`QARunStatus`), and what verdict was produced (`QAVerdict`, recorded at most once).

`QARunStatus` (`CREATED`/`RUNNING`/`COMPLETED`/`FAILED`/`INTERRUPTED`) is strictly the *execution* status — distinct from `QAVerdictStatus` (`PASS`/`FAIL`/`INCONCLUSIVE`), the *governance* decision. A technically `FAILED` or `INTERRUPTED` run can lead to an `INCONCLUSIVE` verdict, but never an automatic `PASS`.

Both `QARunStore.record_result` and `QARunStore.record_verdict` are insert-only for a given run: a second call raises `ResultAlreadyRecordedError`/`VerdictAlreadyRecordedError` — a run's own historical facts are never silently replaced.

## Policy/Manifest Snapshot

`QARun.policy` (`QAPolicy`) and `QARun.manifest` (`QAEvidenceManifest`) are captured at run-creation time and stored as part of the run's own row — never recomputed from a possibly-since-changed *live* policy on replay. A policy change made after a run completed can never retroactively flip what that run's own verdict meant.

## Evidence Manifest — The Empty-Mandatory-Evidence Invariant

`QAEvidenceManifest` describes what MUST be verified for a run (required test ids, required invariant ids, required engines, required test levels). `QAPolicy.require_nonempty_evidence` (default `True`) is the same invariant established for `QualityGateRunner` (`require_nonempty_mandatory_manifest`): a manifest with nothing mandatory in it can never produce `PASS` when this flag is set — "no mandatory checks were even configured" must never be indistinguishable from "all mandatory checks passed".

## Wrong SHA

`QAPolicy.require_exact_sha` (default `True`): `evaluate_qa_verdict` rejects a `QAResult.observed_head_sha` that doesn't exactly match `QARun.expected_head_sha` — `PASS` on SHA A never authorizes anything for SHA B, the same discipline `compute_merge_eligibility` already applies to quality-gate/review evidence.

## Protected Test Baseline

`orchestrator.qa_protection` answers one question: "did a protected file's content change since a captured baseline?" — via deterministic SHA-256 hashing (`hash_file`), never guessing semantics. The protected path set is always caller-supplied (from a manifest, policy, or the knowledge base's regression map) — this module never hardcodes a `"tests/"` convention.

`ProtectedTestChange.is_unauthorized` is `True` only when a change was detected **and** no `TestChangeAuthorization` was supplied for that path. A brand-new file outside the captured baseline is never inspected at all — "new unprotected test" is not a violation by construction.

`TestChangeAuthorization` requires an `ExpectedChangeSource` (`ACCEPTANCE_CRITERIA`/`SPECIFICATION`/`ROADMAP_DECISION`/`ARCHITECTURE_DECISION`/`HUMAN_APPROVAL`) and a non-empty justification — this module implements only the contract. `has_unauthorized_change(...)` is the direct input to `evaluate_qa_verdict`'s `unauthorized_protected_change` kwarg — an unauthorized protected-test mutation always produces `FAIL`, never `PASS`, regardless of what any engine reports.

### Approving one exact change

When a product rule changes, an operator can approve one change of one protected test for one WorkItem (CLI: `aido approve-test-change`):

```python
engine.approve_test_change("wi-1", path="test/rights_test.py", commit_sha="<40-character SHA>", dry_run=True)
engine.approve_test_change("wi-1", path="test/rights_test.py", commit_sha="<40-character SHA>", reason="rule X changed")
```

- The preflight returns the whole diff covered, from the WorkItem's `base_sha` to `commit_sha`, and writes nothing.
- The commit must be on the WorkItem's work branch, whose tip still holds the approved content. The path must be declared as a protected test. Patterns, additions and deletions are refused.
- Final QA accepts the change only for the same WorkItem and file, with the same SHA-256 before and after, and with the approved commit in the candidate's history. Any later edit of the file needs a new approval.
- Approvals are append-only, in `qa_runs.sqlite3`; the latest one for a WorkItem and file is in force. The QA run that used one logs `protected_test_change_approved`. A verdict already recorded never changes.
- Recording needs the exclusive project lock, so it is refused while a run is active: a worker cannot approve its own change through the engine.

`engine.reopen_work_item("wi-1", reason="...")` (CLI: `aido reopen`) then lets the next run resume a `failed` WorkItem. If only the DEV B review is owed, the run resumes there, on the WorkItem's branch, with an independent worker, then QA. A WorkItem left `running` by an execution the engine refused (commit identity audit) is accepted too, unless its branch holds a refused commit.

## Regression Knowledge Base — Git vs SQLite Boundary

`orchestrator.qa_knowledge` reads/writes **only** `.qa/*.yaml` in the *target* repository — durable product knowledge that travels with the project. It has no `sqlite3` import at all. `orchestrator.qa`'s `QARunStore` is the opposite: orchestrator runtime/audit state, never product knowledge. The two are never mixed.

Four files, each optional — a project with no `.qa/` directory (or a missing individual file) remains fully valid, yielding an empty section, never an error, and nothing here ever auto-creates a file on read:

- `.qa/invariants.yaml` — `invariant_id`/`description`/`criticality`/`source`/`introduced_by_work_item`/`related_tests`/`active`. No id prefix (e.g. `ORCH-*`, `AIDO-*`) is required by the loader — any prefix a project uses is its own convention.
- `.qa/regression-map.yaml` — `id`/`paths`/`related_tests`/`invariant_ids`. Links functional/technical paths to what must be re-run when they change.
- `.qa/critical-paths.yaml` — `id`/`paths`/`required_tests`/`required_invariant_ids`. Paths considered critical enough to impose specific required coverage whenever touched.
- `.qa/known-flaky.yaml` — `test_id`/`evidence`/`suspected_cause`/`first_seen_at`/`status`/`retry_policy`. **Never** a skip list: no field on `KnownFlakyEntry` can be read as "skip this" or "treat as passed", and nothing anywhere in this project converts a `FAIL` into a `PASS` because a test is listed here. A critical flaky test stays fully visible.

All I/O is `yaml.safe_load`/`yaml.safe_dump`, UTF-8, atomic (`tempfile.mkstemp` + `os.replace`, the same pattern used by `RoadmapApplicationService`/`RealizationReportService` elsewhere in this project — never a partially-written file observable on disk).

This repository seeds its own small, real `.qa/invariants.yaml` (`AIDO-QA-001..004`) — but only for invariants already demonstrated by existing tests (SHA-bound evidence, author≠reviewer, no silent quality downgrade, the merge-head-drift fix).

## Test Impact Analysis — Deterministic Only

`TestImpactRequest`/`TestImpactResult` are a provider-independent contract: pluggable from a future internal engine, external engine, or (what this project actually implements) `orchestrator.qa_knowledge.analyze_test_impact_deterministic` — changed file path prefix-matched against `regression-map`/`critical-paths` entries, nothing more. No AST parsing, no multi-language dependency graph, no semantic analysis — an unrelated change (no path prefix matches) invents nothing: an empty result, never a guess. Deeper impact analysis is explicitly future work.

## Engine Independence — Proven, Not Just Asserted

`QAEngine` is a bare `Protocol` (`def run(self, request: QARequest) -> QAResult`). `QAEngineCapabilities` describes what an engine can do (test levels, stacks, `can_author_tests`, `can_execute_existing_tests`, `supports_read_only`, `supports_resume`, `supports_external_artifacts`) — never who it is; no vendor name appears in any contract field anywhere in this module (`tests/test_qa.py::TestNoProviderSpecificSchema`).

`tests/test_qa.py::TestEngineIndependence` runs two structurally different fake engines (one shaped like a future `InternalQAEngine`, one shaped like a future external adapter) through the exact same `evaluate_qa_verdict` and gets the same governed conclusion for equivalent evidence — concrete proof that `QARun`/`QAVerdict`/`QAPolicy`/the knowledge base never need to change to add a new engine.

## InternalQAEngine (Python/pytest MVP)

`src/orchestrator/internal_qa_engine.py` is the first real `QAEngine` implementation (Slice 22's `Protocol`, satisfied by a synchronous `run()` that internally wraps its own async pipeline). Honestly scoped: Python/pytest only — a project with none of `pyproject.toml`/`pytest.ini`/`setup.cfg`/`tox.ini` is an unsupported stack, and the engine never attempts a command for it (the run resolves to `INCONCLUSIVE`, never `PASS`). No JavaScript/Java/mobile/browser/Playwright/BrowserStack/TestSprite/Momentic claim anywhere.

### Composition, Never Reimplementation

| Piece | Reused from | Never |
|---|---|---|
| Test execution | `validation.QualityGateRunner` — a targeted pytest command is just one more `ValidationCommand`, run under a synthetic, per-run `project_id` so it never mutates a project's durable config | A second subprocess test runner |
| Deterministic test selection | `qa_knowledge.analyze_test_impact_deterministic` | A new impact analyzer |
| Read-only Final Verification | `qa.run_final_verification_gate` (`verify_repository_unchanged`) | A second read-only detector |
| Protected-test enforcement | `qa_protection` | A second baseline mechanism |
| Governed verdict | `qa.evaluate_qa_verdict` | The engine computing PASS/FAIL/INCONCLUSIVE itself |

### `InternalQAPlan` and Test Selection

`build_plan()` loads `.qa/` (via `load_qa_knowledge_base`), runs the deterministic Test Impact analyzer, and produces an `InternalQAPlan` (impacted areas, selected tests, required invariants, targeted/regression `ValidationCommand`s, rationale) — included in evidence, not a hidden intermediate.

Known-flaky selected tests (`.qa/known-flaky.yaml`, with a `retry_policy`) get their **own** `ValidationCommand`, never bundled into the main targeted-pytest invocation — a bundled failure can't be attributed to one specific test without parsing pytest's own output, which this MVP deliberately does not do. `_run_with_flaky_retry` then re-runs just that command, bounded by the retry budget parsed from `retry_policy` (never infinite); every attempt — pass or fail — is a real, separately persisted `QualityGateRunner` run, and the full attempt history is recorded in `QAResult.risks`, never silently dropped. A test that fails every attempt stays a real failure despite being listed in `known-flaky.yaml` — that file is never a skip list.

Two-phase strategy: `TEST_AUTHORING` runs the targeted command only (fast feedback); `FINAL_VERIFICATION` runs the targeted command **and** the project's full configured regression suite (regression confidence). If nothing is selected and no regression command is configured, the engine raises `NoEvidenceAvailableError` — the caller (`run_qa_cycle`) turns this into a `FAILED` run, which `evaluate_qa_verdict` already maps to `INCONCLUSIVE` — never a `COMPLETED` run with an empty manifest that would otherwise be forced to `FAIL`.

### Failure Classification

Deterministic-first (`classify_validation_status`): `TIMEOUT`/`ERROR` → `ENVIRONMENT_FAILURE`; a plain pytest failure stays `UNKNOWN` without more context — never guessed into `REGRESSION`/`TEST_DEFECT`/`EXPECTED_CHANGE` from a bare exit code. Conservative, and explicitly acceptable.

### `RealizationReport` Extension (Opt-in)

`RealizationReportService` gained an optional `qa_run_store` parameter (same pattern as `git_work_item_store`). When supplied, the latest `QARun` for a WorkItem surfaces its engine/phase/verdict/expected-vs-observed SHA/counts/regressions in the report summary, and its events (`qa_run_created`, `qa_verdict_recorded`, …) appear in the timeline. Omitted entirely (`qa_run_id is None`) when no store is configured — fully backward compatible. HTML stays a pure, deterministic projection — never re-parsed as a source of truth anywhere in this codebase.

## QA Integrated into the Delivery Workflow

QA is now a sixth/seventh opt-in `MVPManager` capability, composed exactly like quality gates, review, wait, recovery, adaptive execution, and git governance: supplying `qa_engine`+`qa_policy`+`qa_run_store` enables it; omitting any one preserves pre-integration behavior byte-for-byte (confirmed by the full pre-existing test suite passing unmodified). `qa_engine` is used exclusively through the `QAEngine` Protocol (`.run(request) -> QAResult`) — `mvp_manager.py` never imports or isinstance-checks `InternalQAEngine`; `tests/test_mvp_manager_workitem_flow.py` drives QA through scriptable `QAEngine` fakes only (`TestWorkItemNominalFlow`, `TestQAPhaseInterruption`, `TestQAOnlyResumeAfterInterruption`), with no LLM/Ralph execution in QA at all.

### Target Workflow, As Actually Implemented

```
Development (DEV A)
    -> Independent corrective review (DEV B) (unchanged adaptive review; quality gates run on the current exact head)
        -> REJECTED -> existing REWORK -> Development again (HEAD changed, old review stale by construction)
        -> APPROVED -> Final QA Verification
    -> Final QA Verification (single deterministic QA phase, read-only, QAPhase.FINAL_VERIFICATION)
        -> PASS on exact current head -> mark COMPLETED -> Merge Eligibility
        -> FAIL -> DEV FIX -> QA rework (bounded: `QAPolicy.max_qa_cycles`, default 3, counted per `QAPhase.FINAL_VERIFICATION` run recorded in `QARunStore`)
            -> exhausted -> HUMAN_REVIEW_REQUIRED / BLOCKED (deterministic ROADMAP.md TODO) — never a 4th automatic QA attempt
        -> INCONCLUSIVE -> BLOCKED
-> Merge Eligibility: gates PASS + review APPROVED + QA PASS, all on the *exact same* current head SHA -> mergeable
-> Merge (ff-only, `auto_merge` still False by default)
```

### Bounded Cycles — Two Independent Counters

`QAPolicy.max_qa_cycles` counts `QAPhase.FINAL_VERIFICATION` runs recorded in `QARunStore` for the WorkItem (durable — a restart doesn't reset the count); `ReviewPolicy.max_review_cycles` remains entirely separate. Exceeding either -> `BLOCKED`, explicit reason, never an infinite loop.

### SHA-Binding, Extended Never Re-Implemented

`GitGovernanceService.compute_merge_eligibility` gained four additive kwargs (`qa_required`/`qa_passed`/`qa_git_sha`/`qa_run_terminal`, all default `False`/`None` — a caller that never passes them gets byte-identical pre-integration behavior). They are deliberately plain primitives, never a `QAVerdict`/`QAVerdictStatus` import — this module still never imports `orchestrator.qa` and never calls a QA engine itself, exactly the same purity `gate_passed`/`review_approved` already had. `qa_passed on SHA A` never authorizes SHA B — merge eligibility merges QA evidence with the same SHA-binding discipline `gate_passed`/`review_approved` already had. The merge-TOCTOU hardening in `merge()` is untouched and still runs on every QA-required merge.

### Protected-Test Baseline — SHA-Scoped, Never the Working Tree

`MVPManager._capture_protected_baseline` reads each configured `qa_protected_paths` entry's content *at* `base_sha` via `GitGovernanceService.read_file_at` (new: `LocalGitWorkspace.read_blob`, `git show <ref>:<path>` with raw bytes, never `text=True` — must hash identically to `qa_protection.hash_file`'s `path.read_bytes()`) — never the current working tree, which may already reflect a later commit by the time this runs. `mvp_manager.py` still never calls `subprocess` directly — every git operation goes through `GitGovernanceService`, protected-baseline capture included.

### QA Interruption Recovery

`WaitPhase.QA_AUTHORING` exists only as a decode-only enum value (the same applies to `QAPhase.TEST_AUTHORING`): no current code path records a QA Test Authoring wait, and there is no `QA_TESTING_ROLE` — QA runs through `MVPManager`'s `qa_engine` directly, never through a QA worker.

Recovery of an interrupted QA attempt is `MVPManager._resume_qa_only` (P18-03): `RecoveryCoordinator.reconcile_work_item` first confirms DEV A/DEV B already durably succeeded (family B vs family A developer execution), then `_resume_qa_only` launches a brand-new QA attempt on that same code — never a replayed development execution. It reads `expected_base_sha`/`expected_head_sha` from the interrupted `QARun` itself, reconciles/validates the governed HEAD exactly like the DEV_B_REVIEW resume, and any drift since the interruption fails closed (`GitHeadDriftError`/`DirtyWorkingTreeError`, existing invariants — never a new one). `QARunStatus.RUNNING`/`INTERRUPTED` runs are reconciled to `INTERRUPTED`; a technically unfinished QA run can only yield an `INCONCLUSIVE` verdict, never `PASS`.

### ReleaseManager

Reached through `OrchestratorEngine.release()` (`aido release`). `qa-verdict-pass` (opt-in via `qa_run_store`, mirrors `governed-work-items-merged`'s exact shape): every COMPLETED WorkItem this project actually tracked a QA run for must have a passing Final Verification `QAVerdict` on record; a WorkItem QA was never used for is never penalized. `release-campaign-passed` (opt-in via `release_commands`): every required command of the release campaign has a fresh PASS on the released commit, and the campaign was not cut short. CANCELLED WorkItems do not count as incomplete.

A passed attempt marks the MVP `RELEASED` (new WorkItems go in a new milestone); it may be evaluated again. A refused attempt leaves a running MVP running. No tag, push or publication happens here.

### RealizationReport / ActivityReport

`RealizationReport`'s `qa_run_store` extension already surfaces the *latest* QA run/verdict per WorkItem — sufficient for richer QA/rework cycles without further change (verified against the existing test suite, still green). `ActivityReport` was not touched — no current release/planning decision depends on QA-specific counters there.