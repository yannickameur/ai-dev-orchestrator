# Git / PR / Merge Governance (Slice 20)

Source of truth for the behavior implemented in
`src/orchestrator/git_governance.py`. This document is descriptive, not
aspirational — everything below is implemented and tested
(`tests/test_git_governance.py`, `tests/test_mvp_manager_git_governance.py`).

## Why this exists

Before Slice 20, Ralph/a worker could commit anywhere the workspace
happened to be checked out, and nothing in this codebase knew whether a
WorkItem's code had ever actually reached `main`. Slice 20 makes the
orchestrator — not Ralph, not the worker — the owner of: which branch a
WorkItem's code lives on, its base/current SHA, whether it is safe to
merge, and whether it has actually been merged. Ralph remains the
execution engine; workers still work in Git (and may still auto-commit —
that mechanism is untouched) — they just never decide branch creation,
protection, merge timing, or mergeability themselves.

## Protected branch and the work-branch lifecycle

`GitGovernancePolicy.base_branch` (default `"main"`) is always a member of
`protected_branches`. A governed WorkItem's worker is never launched
directly on a protected branch.

`GitGovernanceService.prepare_work_item(...)`, called by `MVPManager`
right before the first DEVELOPMENT execution (and again, idempotently, on
every REWORK attempt and every WAIT/RECOVERY resume — always through the
same shared `_execute_work_item` call site):

1. Verifies the repository exists and the current branch is
   `base_branch`.
2. Verifies the working tree is clean of **tracked** changes
   (`require_clean_worktree`, default `True`) — fails closed
   (`DirtyWorkingTreeError`) rather than auto-stashing, resetting, or
   cleaning anything. Untracked files (build artifacts, not-yet-added new
   source) are reported but never block preparation and are never
   touched — blocking on them would make governance impractical against
   any real repository with a `.gitignore`.
3. Captures `base_sha` = the current tip of `base_branch`. This value is
   captured exactly once and never changes for the life of the
   `GitWorkItemRecord` — it answers "on what version did this work
   start?" for good.
4. Computes a deterministic branch name — `work/<sanitized-work-item-id>`
   (see `work_branch_name`/`sanitize_branch_component`) — creates it from
   `base_sha` if it does not already exist, and checks it out.

If a `GitWorkItemRecord` already exists for this WorkItem, `prepare_work_item`
never recreates the branch or re-captures `base_sha` — it reconciles the
existing record instead (see **Restart recovery** below) and just
re-checks-out the existing branch. This is what makes the branch stable
across rework, resumed waits, and resumed recoveries: same WorkItem, same
branch, always.

## SHA-bound evidence

Every quality-gate result (`ValidationStore`, already since Slice 8) and
every review verdict (`ReviewStore`, since Slice 9) already carries the
exact `git_sha` it was produced against. `compute_merge_eligibility` uses
that fact directly: a WorkItem's governed `current_head_sha` must match
**both** the latest gate's `git_sha` and the latest review's
`git_sha_reviewed` exactly. A new commit landing after either
(a rework cycle, for example) silently invalidates the old evidence —
there is no "it passed before, so it's probably still fine". Missing
evidence, evidence for the wrong SHA, a rejected review, or a required
gate that never passed are all `NOT_MERGEABLE`, explicitly, with a reason.

`compute_merge_eligibility` never queries a store itself — it takes
already-resolved facts as parameters. `MVPManager` supplies them from
whichever live objects it has in hand (the fresh path) or falls back to
`ValidationStore.latest_gate_result_for_work_item`/
`ReviewStore.latest_for_work_item` when it doesn't (a resumed-review
completion has no live `QualityGateResult` object, only durable state).
Either way the eligibility computation itself is a pure function of its
inputs — never an LLM call, never "probably fine".

**Slice 24 addition:** `compute_merge_eligibility` gained four additive,
optional keyword parameters — `qa_required`, `qa_passed`, `qa_git_sha`,
`qa_run_terminal` — following the exact same "pre-resolved facts only"
discipline as the gate/review parameters above. When a WorkItem has QA
enabled, `MVPManager` resolves the governed `QAVerdict` (never the raw
engine-reported `QAResult`) and passes its facts in; `qa_git_sha` must
equal `current_head_sha` exactly, or eligibility is `NOT_MERGEABLE` with
an explicit stale-evidence reason, mirroring how gate/review SHA binding
already works. `GitGovernanceService` still never imports the QA domain
and never calls a QA engine itself. Omitting all four keeps pre-Slice-24
behavior byte-for-byte. Full QA workflow detail:
`docs/QA_GOVERNANCE.md`.

## Merge strategy: fast-forward-only

The default (and, for this slice, only) merge strategy is fast-forward:

```
git switch <base_branch>
git merge --ff-only <work_branch>
```

This fits the current architecture directly: exactly one sequential
worker at a time produces a linear commit chain on its own branch, so a
clean fast-forward is always achievable *when nothing else touched
`base_branch` meanwhile*. Fast-forward-only, by construction:

- never creates an artificial merge commit,
- never rewrites history,
- preserves the exact commits a worker produced,
- is fully deterministic,
- and simply **refuses** when it can't be done cleanly — never auto-rebase,
  never force, never an automatic conflict resolution.

If `base_branch` has advanced in a way that is not a strict ancestor
relationship with the work branch's head (checked via
`git merge-base --is-ancestor`), `compute_merge_eligibility` marks the
governed WorkItem `CONFLICT` and returns `NOT_MERGEABLE` — resolving that
(rebase, re-planning, a manual merge) is a human/business decision this
slice deliberately leaves out of scope.

`auto_merge` defaults to `False`: a WorkItem that reaches eligibility
stops at `MERGE_READY` rather than automatically advancing a protected
branch, until governance itself has been trusted. The `True` path is
fully implemented and tested against real temporary repositories
(`TestAutoMergeTrueMergesInTempRepo`) — it is simply not the default.

### Head-drift hardening at merge time (Slice 21.5)

`merge_ff_only` merges by **branch name** — `git merge --ff-only
<work_branch>` always picks up whatever the branch's live tip is at the
moment it runs, not a pinned SHA. `compute_merge_eligibility` and
`merge()` are always two separate calls, so a window exists between them:
if the work branch advances again after eligibility was computed for SHA
H2 (a stray or concurrent execution lands a further commit at H3, still a
clean fast-forward child of H2), a naive `merge()` would silently fold in
H3 on the strength of gate/review evidence that only ever covered H2 —
`git` itself has no opinion here, since H3 is still perfectly
fast-forwardable from `base_branch`.

`GitGovernanceService.merge()` closes this window: before switching to
`base_branch` or merging anything, it re-reads the work branch's actual
current tip and requires it to equal `eligibility.head_sha` exactly. Any
mismatch raises `GitHeadDriftError` — fail-closed, no rebase, no reset, no
force, and `base_branch` is never touched. A `base_branch` that has
meanwhile diverged incompatibly is still caught separately, by
`merge_ff_only` itself re-validating ancestry at merge time (the existing
`MergeRefusedError`/`CONFLICT` path above) — no extra locking is
introduced, this is a minimal, fail-closed re-check, never a distributed
lock. See `tests/test_git_governance.py::TestMergeHeadDriftHardening`.

## Reconciling a delivery merged outside the engine

A candidate can pass final QA and still fail to fast-forward because
`base_branch` moved. The WorkItem stays `integration_pending` with a
`conflict` incident, and merging the branch by hand does not clear it: the
incident is checked before ancestry. `OrchestratorEngine.reconcile_delivery`
(CLI: `aido reconcile`) is the supported way to close it.

Two facts stay distinct. **QA PASS** says a given commit passed the checks.
**Integration** says that commit is part of `base_branch`. Reconciliation
records the second without moving the first to another commit.

```python
engine.reconcile_delivery("wi-1", dry_run=True)          # checks only, writes nothing
engine.reconcile_delivery("wi-1", reason="merged by hand after review")
```

It requires: no run holding the project lock and no execution or QA run
recorded as running; a clean checkout; a divergence incident; a terminal
final-QA `PASS` observed on the exact recorded candidate; a work branch still
at that candidate; the candidate an ancestor of `base_branch`; and no file
changed by the candidate left in its original state (`merge -s ours` or a
revert keep the ancestry but drop the work). A failed requirement is refused
without changing anything.

**When is a new QA run needed?** Whenever the base branch tip differs from the
candidate by anything other than the engine's non-executable records
(`.ralph/*.md|json|jsonl|txt`). `requalify_with_merged_checks=True` runs the
configured final QA, with no worker, on the checked-out base tip and records
that verdict next to the candidate's. Review the listed files first: the QA
commands, protected list and test scripts **of the merged commit** are the
authority, and a weakened check would pass. The new PASS proves only that
those commands pass on that commit, not that every behaviour of the candidate
survived the merge. A failing requalification keeps its QA run and results and
leaves the WorkItem blocked.

On success the engine records the reason, the incident, both commits and the
QA run in a `reconciled` event, tags the integrated commit and completes the
WorkItem. An interrupted call is finished by repeating it; a later call
reports `already_integrated`.

The run lock only exists from engine 0.2.21: stop older AIDO processes before
reconciling. Nothing rewrites Git history, and there is no command to undo the
record. To back out of the change itself, revert it on `base_branch` with a
normal commit. A copy of the project's state directory taken beforehand keeps
the previous records.

## Cancelling a WorkItem

A WorkItem delivered or dropped outside the engine stays open: the next run
recovers its orphaned execution and starts a new worker. Changing or drafting
the roadmap milestone does not close the record.
`OrchestratorEngine.cancel_work_item` (CLI: `aido cancel`) does.

```python
engine.cancel_work_item("wi-1", dry_run=True)          # checks only, writes nothing
engine.cancel_work_item("wi-1", reason="delivered outside the engine")
```

It requires: no run or reconciliation holding the project lock; a WorkItem that
is not completed; a Git record that is not merged; and no WorkItem still
depending on it (cancel dependents first). Records still marked running are
then orphaned by definition: executions and QA runs become `interrupted`,
pending waits are resolved, the Git record becomes `abandoned` and the
WorkItem `cancelled`, with the previous status and the reason kept on it.

`cancelled` is terminal: no run resumes it, it cannot be reopened, and a
release of its MVP still reports it as not completed. No branch, commit or
worktree is changed or deleted. An interrupted call is finished by repeating
it; a later call reports `already_cancelled`. A project state that holds a
cancelled WorkItem cannot be read by an engine older than 0.2.22; a copy of the
state directory taken beforehand keeps the previous records.

## Restart recovery

For a stranded DEV B identity failure after successful DEV A, callers may
use `OrchestratorEngine.recover_failed_dev_b(work_item_id, confirmed=True,
reason=..., approved_dev_a_sha=...)`. It accepts a terminal FAILED item, or the
audited crash window where the item is still RUNNING, DEV B is durably FAILED,
the governed SHA still equals DEV A, and the work branch is at DEV B's recorded
refused SHA. Earlier interrupted DEV B records may remain between A and the
failed attempt. It refuses any active execution, unproven lineage, dirty or
diverged repositories. It preserves the refused commit under
`refs/aido/recovery/<work-item-hash>/<execution-id>`, restores the exact
approved DEV A SHA, and serializes calls with a per-item state-directory lock.
The failed DEV B record remains FAILED; the ordinary recovery path runs only a
new independent DEV B and then QA. The failed verdict is never review evidence.

Run the public API from a separate Python 3.14 environment containing engine
0.2.7. This keeps AIDO Code's engine pin at 0.2.6. Both supported construction
paths below use the same `aido.yaml` and worker registry, so they produce the
same typed plan:

```python
# Legacy, file-backed ProjectConfig path
from orchestrator.engine import OrchestratorEngine

engine = OrchestratorEngine.open("/path/to/project/aido.yaml")
snapshot = engine.recover_failed_dev_b(
    "wi-42", confirmed=True, reason="audited DEV B identity mismatch",
    approved_dev_a_sha=dev_a_sha,
)
result = engine.run() if snapshot.status == "recovery_required" else None
```

```python
# Typed library bridge; loads the same plan and registry explicitly
from orchestrator.engine import OrchestratorEngine
from orchestrator.project_config import ProjectConfig
from orchestrator.worker_registry import WorkerRegistry

config = ProjectConfig.load("/path/to/project/aido.yaml")
registry = WorkerRegistry.load(config.workers_registry_path)
engine = OrchestratorEngine(config, worker_registry=registry)
snapshot = engine.recover_failed_dev_b(
    "wi-42", confirmed=True, reason="audited DEV B identity mismatch",
    approved_dev_a_sha=dev_a_sha,
)
result = engine.run() if snapshot.status == "recovery_required" else None
```

```python
snapshot = engine.recover_failed_dev_b(
    "wi-42", confirmed=True, reason="audited failed DEV B identity",
    approved_dev_a_sha=dev_a_sha,  # exact full SHA from the DEV A audit
)
```

`GitGovernanceService.reconcile(...)` reconstructs state from
`GitWorkItemStore` **plus the real repository** — never from "whichever
branch happens to be checked out right now" (that is explicitly not
trusted as a source of truth, since a restarted process attaches to
whatever state a shell/CI/earlier run left behind).

- A `GitWorkItemRecord` in a terminal state (`MERGED`/`ABANDONED`) is
  returned unchanged — nothing left to reconcile.
- A missing work branch while the store still expects a non-terminal
  state raises `GitBranchMissingError` — fails closed, never silently
  recreated (recreating it would risk the wrong base).
- A HEAD that no longer matches what the store expects is only
  reconciled — the stored `current_head_sha` is updated — when the actual
  HEAD exactly matches a caller-supplied set of known, persisted
  `ExecutionRecord.git_sha_after` values for that WorkItem. Otherwise it
  raises `GitHeadDriftError` — no broad heuristic, no "close enough".

## Pull requests are informational only

`PullRequestPublisher` (abstract) + `GitHubCliPullRequestPublisher`
(wraps `gh pr create` with an explicit argv list, no GitHub SDK, no token
handling in this module — `gh` manages its own auth) let a caller
optionally publish a PR for a governed branch, recorded in the same
`GitWorkItemRecord` (`pull_request_number`/`pull_request_url`). A PR
existing **never** implies merge authorization — `compute_merge_eligibility`
and `merge` never consult a PR's existence or state, and this is covered
by an explicit test. `remote_pr_enabled` defaults to `False`; this slice
never calls `publish_pull_request` automatically from `MVPManager` — it
is available for a caller to invoke explicitly, whenever that becomes a
real need. No real PR was created and no real network call was made while
building or testing this slice — every PR test injects a fake subprocess
runner and asserts the exact argv.

## Pre-existing untracked file protection

Ralph's landing auto-commits with `git add -A`, which stages every
untracked, non-ignored file in the working tree at that moment — including
an operator's local file that pre-existed the WorkItem (e.g.
``.claude/settings.local.json``). This contradicts the governance rule that
untracked files are never auto-added. Slice 20's governance does not change
Ralph's auto-commit mechanism; instead it adds a fail-closed check at
merge-eligibility time.

### How it works

When a WorkItem is freshly prepared (not on resume or reconcile),
`GitGovernanceService.prepare_work_item` captures a snapshot of untracked
paths from `working_tree_status().untracked` (which uses
``git status --porcelain=v1``) and logs it as a single
``untracked_snapshot_captured`` event in the insert-only
``git_governance_events`` audit log. The snapshot is captured once, at
fresh preparation; on resume/reconcile the existing snapshot is reused so
files created by earlier executions of the same WorkItem are never refused.

The snapshot respects git's own ignore rules (``.gitignore``,
``.git/info/exclude``) — ignored files are never included because git does
not report them as untracked. Untracked directories are collapsed by git
into a single entry with a trailing slash (e.g. ``local_config/``), which
matches by prefix; individual file entries match by exact path.

At merge-eligibility time (and via the standalone
``verify_no_pre_existing_untracked_files`` method), every file added or
modified on the work branch since ``base_sha`` is compared against the
snapshot read from the event log. Any match raises
``PreExistingUntrackedFileError`` and makes ``compute_merge_eligibility``
return ``NOT_MERGEABLE`` with an explicit reason naming the matching paths.
A WorkItem with no ``untracked_snapshot_captured`` event (e.g. prepared
before this feature) passes automatically.

### What the check cannot detect

- A sensitive file **created by the worker itself** during the WorkItem is
  not in the snapshot (it was created after preparation), so it is never
  refused. The check only covers files that existed before the WorkItem
  was freshly prepared.
- **Force-added ignored files**: if a worker uses ``git add -f`` to force-add
  an ignored file, that file was never in the snapshot (git doesn't report
  ignored files as untracked), so it is not detected. The check covers only
  files that git would stage with ``git add -A``.
- **File names are not a reliable test**: the decision rests on the
  snapshot of paths that existed before the WorkItem, not on name
  patterns or directory names. There is no filename filter and no special
  ``.claude/`` rule.

### What is not done

No ``.gitignore`` changes, no operator-file deletion or modification, no
history rewriting, and no broad ``git reset``/``clean``/``checkout``. The
existing governance service and event log are reused; no schema change and
no new store. The ``GitWorkItemRecord`` has no ``untracked_snapshot`` field;
the snapshot lives only in the event log.

## What was deliberately left out of this slice

- No remote push and no remote merge — the validated functional path is
  entirely local: a temporary repository, a governed branch, a local
  fast-forward merge.
- No generic multi-provider `Workspace` abstraction beyond
  `LocalGitWorkspace` — nothing here suggested one was needed yet.
- No second worktree manager — this slice operates on a single governed
  branch inside the same workspace `RalphExecutionEngine` already uses;
  Ralph's own parallel-loop worktrees (if ever used) are unrelated.
- No tags, GitHub Releases, changelog, or semantic versioning in
  `ReleaseManager` — it only gained one additional, opt-in check
  (`governed-work-items-merged`) so a release can't pass while governed
  code sits unmerged.
- No identity/author/committer hardcoding anywhere in this module — every
  git operation relies on the target repository's own configuration. The
  `yannickameur <yannick.ameur@gmail.com>` identity rule is this
  project's own contribution rule for commits to ai-dev-orchestrator
  itself; it has no bearing on what this module does to a governed
  target repository.
