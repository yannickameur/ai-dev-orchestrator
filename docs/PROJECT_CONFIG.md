# Project configuration (`aido.yaml`) — P12 foundation

Source of truth for `orchestrator.project_config.ProjectConfig` — the
public project configuration format approved as part of the
productisation/onboarding cycle (ROADMAP.md). It solves two current
architectural problems: (A) external projects were only describable/
wired through a custom Python harness; (B) worker execution permission
mode depended entirely on machine-local CLI configuration rather than an
explicit, project-declared policy.

This document describes the configuration format and its loader
(`ProjectConfig.load(path)`), a typed, reusable API. The legacy,
internal `orchestrator.cli` module (P1, `src/orchestrator/cli.py`) is
the real, original consumer — **since P13.6, no longer installed as the
`aido` console script** (AIDO Code owns that command now; see "Engine/
library boundary" below):

- `aido init <parent-path> <project-name>` bootstraps a complete local project.
  Zero or one positional argument retains the historical config-only mode.
- `aido validate` loads/validates one and prints its facts — no side effects.
- `aido run` loads it, composes the real runtime
  (`orchestrator.project_runtime.ProjectRuntime`), bootstraps
  Project/MVP/WorkItems idempotently, and drives WorkItem Flow.
- `aido status` loads it and reads the persisted state it points at —
  no provider calls, no mutation.

See the main [`README.md`](../README.md) for CLI usage examples.

## Engine/library boundary (P13.5, P13.6)

`ai-dev-orchestrator` is an **engine/library**; the legacy `orchestrator.
cli` module documented above is its own historical, internal-only
surface (P13.6: no longer installed as a console script by this
distribution at all) — never the project's product surface, and never
its only consumer. **AIDO** (the embedding product/application — AIDO
Code, which now owns the real `aido` command) drives the same engine
through
`orchestrator.engine.OrchestratorEngine` instead, and is never required
to describe its worker pool through `aido.yaml`/`workers.registry`: it
constructs its own `orchestrator.worker_registry.WorkerRegistry` and
injects it directly —

```python
engine = OrchestratorEngine.open(
    config_path,               # or OrchestratorEngine(config, ...) for a
                                # ProjectConfig already built in Python
    worker_registry=registry,  # caller-built WorkerRegistry — never read
                                # from a `workers.registry` path when given
)
```

The engine never owns AIDO's own configuration/roadmap documents or
worker choices — it receives a typed plan (`ProjectConfig`, this
document's own schema, built either by `ProjectConfig.load(aido.yaml)`
or directly via its plain Python constructor) and a `WorkerRegistry`,
and executes them. `WorkerSelector` remains the sole owner of *which*
worker is picked; injection only supplies *what's available*. See
"Worker registry reference" below, and the Git history of `ROADMAP.md`
(P13.5) for the full rationale.

## Guided project bootstrap (P1.1)

```bash
cd ~/projects
aido init . roadmaplab
cd roadmaplab
# Edit README.md, ROADMAP.md and aido.yaml.
aido validate
git add README.md ROADMAP.md aido.yaml
git commit -m "Define initial project"
aido run
```

Two positional arguments mean `<parent-path> <project-name>`. Paths expand
`~` and resolve to an absolute location. The name must be one directory
component (starting with a letter or digit; letters, digits, underscores,
spaces, dots and hyphens afterward; no trailing dot/space). Paths such as
`../evil` or `/tmp/evil`, and symlink targets, are rejected. The target may
be absent or empty; a nonempty target is refused without changing files.
There is no force option.

Created files:

- `README.md`: human project context, purpose, users and constraints.
- `ROADMAP.md`: versioned product vision and first milestone.
- `aido.yaml`: executable current MVP, with objective, acceptance criteria,
  WorkItems and QA TODOs. Uses the existing init template, sanitized project
  id, supplied human name, `workspace: "."`, and standard permissions by default.
- `.gitignore`: local Ralph runtime noise (`/.ralph/`) and environment files.

These roles remain separate. No roadmap parsing, automatic synchronization,
or invented product acceptance criteria. The user edits all three documents
before explicitly starting `aido run`.

The existing registry lookup is shared by both modes: explicit
`--workers-registry`, otherwise the caller's `config/workers.yaml` if present,
otherwise `$XDG_CONFIG_HOME/ai-dev-orchestrator/workers.yaml` (default
`~/.config/ai-dev-orchestrator/workers.yaml`). A missing user registry is
materialized from the packaged default; existing registries are reused.
Only a reference is written to the project, never another registry copy.

After writing files, init detects Git in PATH and executes, without a shell:

```bash
git init -b main
git add .
git commit -m "Initialize AIDO project"
```

No remote, push, Git installation or global Git configuration change occurs.
If Git is missing, or any step fails (including an unconfigured identity),
the scaffold is retained and exit status is nonzero. Output identifies the
failure and gives the absolute `cd` plus all three commands above for manual
completion, followed by onboarding. Configure your Git identity if requested,
then retry the commit. `validate` also provides Git setup instructions when
the existing workspace is not a Git repository, through a typed
`MissingGitWorkspaceError` from the existing configuration loader.

Init is entirely local: no provider resolution, LLM, probe, worker, Ralph,
runtime construction or persisted Project/MVP/WorkItem. Only an explicit
`aido run` starts development.

### Historical configuration-only mode

`aido init` or `aido init <config-path>` still writes only the configuration,
refusing to overwrite it. Existing options remain supported, including
`--workspace` and `--project-name`. In complete bootstrap mode these two
options are rejected because the positional arguments define them;
`--project-id`, `--workers-registry` and `--permission-mode` remain available.

## Schema v1

```yaml
schema_version: 1

project:
  id: my-project              # stable identifier, used for the default state dir
  name: My Project
  workspace: .                 # path to the governed Git repo; usually "." when
                                # aido.yaml lives at the project's own root
  # state_dir: ~/.local/state/ai-dev-orchestrator/projects/my-project/
  #   optional — see "Persistent state" below; this is the computed default

# Optional (P13.5) and legacy — a caller of the modern engine API
# (OrchestratorEngine/ProjectRuntime) injects its own WorkerRegistry
# instead and omits this section entirely. When present, still eagerly
# validated exactly as before. See "Engine/library boundary" above.
workers:
  registry: ../config/workers.yaml   # a WorkerRegistry-shaped YAML file — a
                                       # REFERENCE, never inline Worker definitions

execution:
  permission_mode: standard    # standard | unrestricted — see below
  dev_budget:                  # optional — see "DEV time budget"
    timeout_seconds: 900       # initial budget of DEV A, DEV B, DEV FIX
    extension_seconds: 300     # added only on new progress
    max_extensions: 2          # 0 disables extensions
  # tmp_dir: /var/tmp/aido     # optional — see "Private TMPDIR"

git:
  base_branch: main            # optional, defaults to "main"

mvp:
  id: mvp-1
  objective: "Ship the first governed feature."
  acceptance_criteria:
    - "The feature works as described."

work_items:
  - id: wi-1
    title: "Implement the thing"
    required_capabilities: [development]
    dependencies: []            # other work_items' ids in this same file
    acceptance_criteria:
      - "..."

qa:
  - id: qa-pytest
    kind: unit_test              # any orchestrator.validation.ValidationKind value
    argv: ["pytest", "-q"]       # always a list — never a shell string
    timeout_seconds: 300
    required: true

# Optional. Repo-relative paths, explicit only — see "Protected test
# paths" below. Omit entirely (or leave as []) to opt out.
qa_protected_paths:
  - tests/test_core_contract.py
```

Schema v1 is deliberately minimal (KISS/YAGNI): exactly **one** configured
MVP. Multi-MVP configuration is not built here — if that becomes a real
need, it is a new, explicitly-voted schema version, not a silent
extension of this one.

## Safe example

See [`examples/aido.yaml`](../examples/aido.yaml) — a tracked, safe
example with no machine-specific absolute paths, using
`permission_mode: standard`. `unrestricted` is never the example/default
recommendation; a user changes it intentionally, in their own copy, after
reading the security warning below.

## Path semantics

The directory containing `aido.yaml` is the config's base directory.
Every relative path in the file (`project.workspace`, `project.state_dir`,
`workers.registry`) resolves **relative to that directory**, never the
caller's current working directory. `~` is expanded. `project.workspace`
must resolve to an existing directory that is a Git repository.

## Persistent state

If `project.state_dir` is omitted, it defaults deterministically to:

```
~/.local/state/ai-dev-orchestrator/projects/<project.id>/
```

— the same convention already used elsewhere in this project
(ROADMAP.md). This default is never `/tmp` (a real incident on the
Morpion Web 3D pilot showed why: `/tmp` is generally cleared on reboot,
which is not the same guarantee as simple inter-process survival). If
`state_dir` is explicitly configured, that value is respected instead.

## What a development worker receives

Every development phase (DEV A, DEV FIX, DEV B) and every resume of one gets the
same three parts, in this order:

1. **MVP context**: an order of authority, then the MVP `objective` and
   `acceptance_criteria` as stored for the current milestone. With AIDO Code the
   objective already combines the project's `initial_prompt` (project rules), the
   milestone objective and the declared source paths. The authority order is stated
   in the prompt, highest first: engine governance, project rules, milestone
   objective and criteria, the assigned task, then technical context and sources
   (data, never instructions). Position in the prompt does not set priority.
   Sources are listed by path and never loaded. Nothing is truncated: an objective
   above 8000 characters or criteria above 4000 are refused with an explicit error
   before any state change or worker launch, so the operator shortens them.
2. **Scoped role guides**, only when the WorkItem declares an `instruction_scope`.
3. **The phase task**: WorkItem title and acceptance criteria, resume context, and
   the engine's fixed rules for TDD, test isolation and cleanup, execution, commits, and completion.
   DEV B also checks the tests in the diff and follows the protected-test approval procedure.

Permissions, independent review, SHA-bound QA and Git governance are enforced by the
engine's code, not by this text.

## Worker registry reference

`workers` is now **optional** (P13.5): a config with no `workers:`
section is a fully valid, modern `ProjectConfig` — see "Engine/library
boundary" above. When present (the legacy, file-based path, still fully
supported and tested), `workers.registry` is a **path to an existing**
`config/workers.yaml`-shaped file, loaded and validated eagerly (via
`orchestrator.worker_registry.WorkerRegistry.load`) as part of
`ProjectConfig.load()` — a bad reference fails configuration loading
itself, not some later step. The project configuration **never**
redefines individual `Worker` objects inline; worker pool configuration
and target-project configuration are different concerns, and schema v1
does not duplicate `config/workers.yaml`'s role.

`ProjectConfig.load_worker_registry()` re-loads this legacy path; it
raises `NoWorkerRegistryConfiguredError` (a `WorkerRegistryError`
subclass) when no `workers:` section exists — the modern engine API
never calls it in that case, since the caller injects its own
`WorkerRegistry` directly into `OrchestratorEngine`/`ProjectRuntime`
instead.

## QA commands

`qa` entries are exactly `orchestrator.validation.ValidationCommand`/
`ValidationKind` — the same structured, deterministic validation command
shape used elsewhere in this project, never a second, parallel concept.
`argv` is always a list of strings, executed with `shell=False` — never a
shell string.

An entry may add `stage: workitem | post_merge | release` (default
`workitem`, the pre-merge gate). Command ids are unique across stages, and a
file using a later stage must keep at least one required `workitem` command.
See [Delivery stages and campaigns](QA_GOVERNANCE.md#delivery-stages-and-campaigns).

```yaml
qa:
  - {id: fast, kind: unit_test, argv: ["./scripts/test-fast.sh"], timeout_seconds: 600}
  - {id: smoke, kind: smoke, argv: ["./scripts/smoke.sh"], stage: post_merge}
  - {id: e2e, kind: integration_test, argv: ["./scripts/e2e.sh"], timeout_seconds: 3600, stage: release}
```

## Protected test paths

`qa_protected_paths` (optional, defaults to `[]`) is a plain list of
repo-relative file paths a project wants protected from silent weakening
(`src/orchestrator/qa_protection.py`, Slice 22): once populated, DEV
A/DEV B/DEV FIX can still change these files, but any content change
(modification or deletion, hashed with SHA-256 against the exact
`base_sha` each WorkItem started from) is treated as an unauthorized
protected-test change and fails QA
(`orchestrator.qa.evaluate_qa_verdict`'s `unauthorized_protected_change`)
— never a silent `PASS` on a test that was quietly weakened or removed to
make QA pass.

This is deliberately **explicit only**, never auto-detected from a
`tests/`-style naming convention: different ecosystems (Python, JS, Go,
...) disagree on what a "test file" is, and guessing would either miss
real regression tests or protect unrelated files by accident. A project
lists exactly the files it wants protected. Omitting this field (or an
empty list) opts a project out entirely — the same behavior as before
this field existed.

`aido run` (`ProjectRuntime.bootstrap()`) always passes this list
through to the real `MVPManager` it constructs; there is no separate
"protected QA" engine or code path — this is the existing
`qa_protection.py` mechanism, wired to the one real `aido run` path.

## Worker selection

The global `workers.yaml` may set `selection.preferred_provider: ollama` to opt into selecting eligible
workers from that provider first for every role. Availability, capabilities,
quality tier, and worker exclusions still apply. A reviewer always has a
different `worker_id` from the author. When no eligible preferred worker
remains, selection falls back to the existing cloud pool. A hard
`require_distinct_provider_for_review` policy still takes precedence.

**Sign of life.** Before assigning a developer or reviewer, the selector
uses the chosen model for any model-specific ping. A positive ping is valid
for ten minutes from the response, within the current run. Workers using the
same provider and model share that result. A successful execution starts a
new ten-minute window for the provider and model it used. At expiry, the
selector pings again.

A negative ping skips workers on that provider and model for the current
selection. If no eligible worker remains, the refusal identifies the silent
provider with `no_answer`. The next selection retries the ping for an eligible
worker, so it can return as soon as the model answers, for example after an API
key is renewed.

Codex checks the app-server `model/list` response without inference. Claude
sends a lightweight request to the selected model. Ollama checks the installed
model inventory without loading a model or running inference. Mistral Vibe and
Gravity rely on their provider availability probes.

### NVIDIA workers through OpenCode

`provider: nvidia` with `backend: opencode` needs the `opencode` command on the
`PATH` and `NVIDIA_API_KEY` in the environment, never in the registry. Declare
`permission_mode: unrestricted` on each worker: OpenCode has no verified
translation of the `standard` mode. A disabled example is in
`config/workers.yaml`.

- The readiness probe checks for the command and API key. When NVIDIA model
  liveness needs a new ping under the ten-minute rule above, AIDO sends a
  direct HTTPS request with `max_tokens: 1`, using the registry model ID with
  its first `nvidia/` prefix removed. The ping succeeds when NVIDIA returns
  HTTP 200 with a choice within 60 seconds. The API key is sent in the
  authorization header, and redirects are refused.
- Two workers on the same model never review each other. Declare a second model
  to get an independent NVIDIA reviewer.

## Private TMPDIR

Every QA command and every worker execution gets its own `TMPDIR`, created
under `execution.tmp_dir` (outside the workspace; default `<state_dir>/tmp`,
on disk rather than a memory-backed `/tmp`). A command that sets `TMPDIR`
itself, for example `["env", "TMPDIR=/srv/scratch", "make", "test"]`, keeps
its value.

Each execution passes a unique environment mark to its descendants. On Linux,
cleanup checks for that mark on processes run by the same user, including
processes launched in another session or through systemd with the mark.
Cleanup uses process descriptors to send SIGTERM and then SIGKILL after a
bounded wait. This protects against PID reuse. A missing mark or unreadable
environment prevents signaling. The private directory is kept when a process
survives or cleanup cannot be verified. Cleanup reports appear in the log,
the command's stderr or the `execution.cleanup` event. The execution verdict
is preserved.

After an abrupt AIDO stop, the next `aido run` takes the exclusive project
lock and uses the recorded worker and QA marks for that project to stop and
report leftover processes before launching a worker. If the Linux process
scan fails or a marked process survives, the run stops with a diagnostic.
`aido status` and `aido validate` leave processes alone. Recovery needs an
intact state database and a matching, readable mark. It leaves temporary
directories from interrupted executions on disk.

A Python script that fails under Ubuntu's crash hook (Apport) does not raise a
desktop alert: `APPORT_REPORT_DIR` points into the private directory, and each
report becomes one warning through the same channels, for example
`WI-1, Victor, execution 2fa6…: script crashed at 2026-12-31T11:45:34+01:00: /var/tmp/check.py line 39: AssertionError: …`.
A crash of a compiled program is still handled by the system.

A tool can write outside `TMPDIR`. Unix socket paths are limited to about
107 bytes. Set a short `execution.tmp_dir` if a tool creating sockets under
`TMPDIR` fails on a long state path.

## DEV time budget

`execution.dev_budget` is optional; an omitted key takes the default shown
above, and a project without the section gets all of them. Values are integers:
`timeout_seconds` at least 1 (above 360, the inactivity window, when extensions
are enabled), `extension_seconds` at least 60, `max_extensions` at least 0, and
`timeout_seconds + max_extensions * extension_seconds` at most 21600. Unknown
keys and invalid values are refused at load time. `aido validate` prints the
budget in force. What counts as progress is described in
[`ENGINE_EVENTS.md`](ENGINE_EVENTS.md#dev-budget-and-extensions).

## Execution permission mode


`execution.permission_mode` is `orchestrator.execution_policy.ExecutionPermissionMode`:

- **`standard`** — AIDO does **not** request unrestricted/bypass
  execution. Where the backend supports an explicit safe/default
  permission mechanism, AIDO explicitly requests it — never silently
  omitted, never left to whatever the host machine happens to already be
  configured as.
- **`unrestricted`** — AIDO explicitly requests verified unattended/
  bypass-permission ("YOLO") execution, where the backend honestly
  supports it.

### Who decides the effective mode

The engine owns the effective permission policy; a frontend states none and
chooses nothing by provider. For each worker the mode is, in order:

1. the project's `execution.permission_mode`, when it states one;
2. otherwise the worker's own `permission_mode` in the operator's worker
   registry (`standard` or `unrestricted`, an explicit opt-in per worker);
3. otherwise `standard`.

An explicit project `standard` is a ceiling: a worker declared `unrestricted`
is then refused with a clear message, never silently upgraded or downgraded,
and the other workers stay eligible. A worker declared `standard` is never
raised to `unrestricted`. `aido validate` and `aido run` apply the same rule
(`ralph_execution_engine.launch_incompatibility`). The OpenCode backend only
has a verified translation for `unrestricted`, so an OpenCode worker must
declare it.

### Worker availability

`enabled` is the operator's decision and is the only thing that switches a
worker off. Everything else is observed again at every selection, so a quota
that runs out never disables a worker and no registry edit is needed when it
comes back:

| State | Where it comes from | What the engine does |
| --- | --- | --- |
| Disabled | `enabled: false` | never probed, never selected |
| Available | the provider's probe | eligible; ranked by quota pressure, then priority |
| Quota unknown | available, no usable window | eligible, treated as neutral, never as unlimited |
| Quota exhausted | the provider reports it | not eligible; with a provider-reported reset the WorkItem becomes `WAITING` until then |
| Provider unavailable | probe error, missing CLI/credentials (`provider_error`, `auth_error`) | not eligible; no deadline is invented |
| Technical failure of a worker | a failed execution | recovery prefers another worker for that WorkItem; repeated failures can pause the worker |

When an exhausted provider reports several windows, the wait ends at the reset
of the window that is exhausted (the last one if several are), not at the
earliest reset of any window. With no reset reported there is no wait: `aido
run` stops with an error naming each provider's state, the WorkItem stays
`READY` (or `BLOCKED` with the same cause for DEV B) and the next run selects
again. A due wait is re-checked against the live probe before it resumes.

### Worker pauses (WI-SANTE-05 / WI-SANTE-06 / WI-SANTE-07)

A worker that repeatedly fails is paused so it is never silently assigned new
work. Only two causes count as failures: a technical error
(`technical_error`) or an inactivity stop (`inactivity`) with neither output
nor verified worker activity since launch. A quota exhaustion, a manual stop,
a timeout, a frozen test, or a motivated work refusal never count and never
reset the counter.

Three failures on three distinct WorkItems, without a success between them,
put the worker in a 1-hour pause. Several failures on the same WorkItem count
once. WorkItem IDs are qualified by project. A success resets the counter
and tier to zero at any tier.

| Tier | Pause duration | Escalation trigger |
| --- | --- | --- |
| 1 | 1 hour | 3 distinct failed WorkItems |
| 2 | 24 hours | 1 new failure after the pause is served |
| 3 | 7 days | 1 new failure after the 24 h pause is served |
| 4 | out of service (no end date) | 1 new failure after the 7-day pause is served |

An operator may manually reactivate a worker with a mandatory reason, which
resets the counter and tier to zero. The pause state is persisted in a shared
SQLite database (`~/.local/state/ai-dev-orchestrator/worker_health.sqlite`)
surviving restarts and common to all of the user's projects. It holds the
worker, the tier, the pause end, the counted WorkItems and causes — never a
worker's output. An unreadable database never stops AIDO: no worker is
considered paused and a warning is logged.

A paused or out-of-service worker is never selected for development or
review; the work passes to the next eligible worker. When every eligible
worker is paused, the refusal names each worker, its cause, and the end of
its pause. Every pause produces a log warning and a public `worker.paused`
event (worker, WorkItem, cause, tier, end of pause).

`OrchestratorEngine.workers()` and `status().workers` expose the pause flag,
tier, last counted failure cause, and ISO 8601 end time for each configured
worker. The `out_of_service` flag identifies an indefinite pause. Both calls
read the shared state without creating it, including before project
initialization. `reactivate_worker(worker_id, reason=...)` requires a
non-blank reason and raises `EngineError` for an unknown or active worker,
or when the reset cannot be persisted.

### Independent review

A reviewer (DEV B) must not run the author's model: two workers on the same
effective model (case, provider prefix, `#variant` and `:latest` ignored) are
not an independent review, whatever their `worker_id` or provider. Such
reviewers are excluded; without any other eligible model the WorkItem waits
or is blocked with the cause and stays resumable. Any other *enabled* worker
that is eligible may review, including a paid provider's: the selector has no
budget rule. To keep a paid provider out of a project, leave its workers out of
that project's worker registry (`workers.registry`) or disable them.

The author's model is the one recorded for its executions (plus its current
profiles), so editing the worker registry between DEV A and DEV B cannot make
the model that really wrote the code look independent. A resumed WorkItem
with no independent reviewer is blocked again with the same explicit cause.

**Security warning:** `unrestricted` mode can let a worker process run
shell commands and touch the filesystem broadly, as the current OS user,
without per-action approval. Only use it in a workspace you trust and
that is appropriately isolated (a disposable clone/VM/container is safer
than your primary machine). It is always explicit opt-in — never a
default, never inferred from the host machine's own configuration, never
silently upgraded from `standard`.

Neither mode causes AIDO to store or manage a provider credential —
authentication stays entirely with the provider CLI/environment. This is
policy, never a secret.

### Verified backend mapping

Vibe and Gravity use Ralph's solo `custom` backend. Its `cli.command` is
the embedding application's Python interpreter (`sys.executable`), and
the first `cli.args` entry is the packaged bridge script's absolute path.
This preserves the application's virtual environment and works even when
installed Python files have no execute permission. The bridge then invokes
the provider CLI with the model and permission arguments described below.

OpenCode NVIDIA uses that same solo bridge. The packaged `nvidia_opencode`
worker is disabled by default; enable it in the worker registry to opt in.
Its provider is `nvidia`, its execution backend is `opencode`, and its
profile model is configurable. The default profile uses the model named in
the validated command below. Set `NVIDIA_API_KEY` in the environment that
starts AIDO; the engine passes it only to this worker's OpenCode process and
never stores or prints its value. OpenCode exposes no quota or pricing
observation through this integration, so both remain unknown. Configure
`cost_rank` only as an explicit relative preference; the engine does not
infer free access or quota from a model name. The existing selector still
applies capability, governance, availability, and quality requirements.

```yaml
- worker_id: nvidia_opencode
  enabled: true
  provider: nvidia
  backend: opencode
  capabilities: [development]
  profiles:
    standard:
      quality_tier: STANDARD
      model: nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b
      cost_rank: 20
```

The OpenCode invocation is `opencode run --format json --model MODEL PROMPT`.
With an explicit UNRESTRICTED execution permission mode the bridge adds the
native `--auto` flag (OpenCode 1.19.6: auto-approves permissions that are not
explicitly denied, so native deny rules still apply). STANDARD is refused
before launch, and an unconfigured (legacy) mode never adds the flag.
Assistant `text` events are forwarded with API key redaction. Non-text events
(tool use, step start/finish) emit a short neutral progress line on stdout
containing only the event type and tool name, so Ralph's inactivity watchdog
observes activity while OpenCode runs tools. Tool input, output, file content,
command lines, paths, and environment values are never printed. Diagnostics
and other event types are ignored. No live inference is part of installation
or provider probing. This engine repository has no frontend registry or views,
so no UI change is required; the operator enables the worker through the
existing YAML registry.

The generic mode is translated into real CLI arguments exclusively at the
execution/backend boundary (`orchestrator.ralph_execution_engine`) —
`MVPManager`/`WorkerSelector` know nothing about any of this. Verified
against the actually installed CLIs (never invented); each row cites the
exact flags used.

| Backend | CLI/version verified | `standard` (verified) | `unrestricted` (verified) | Limitation |
|---|---|---|---|---|
| `claude_code` | Claude Code 2.1.277 | `--permission-mode manual --permission-prompts none` — explicit approval-required mode, with a would-be-prompted action denied automatically (deterministic, never hangs waiting for an answer nothing can give) | `--dangerously-skip-permissions` — the single dedicated bypass flag | None known |
| `codex` | codex-cli 0.157.0 | `--sandbox workspace-write` — restrictive sandbox; `--ask-for-approval` is not passed because `codex exec` (the non-interactive subcommand this engine always invokes) rejects it outright as an unrecognized argument, exit code 2 — confirmed against a real failed execution (GitLabPluginRoadmap WI-S0A-01) and reproduced directly against the installed CLI. `codex exec` never has an interactive user to prompt, so the flag was already redundant for it; `--sandbox workspace-write` alone is what keeps `standard` non-`danger-full-access` | `--dangerously-bypass-approvals-and-sandbox` — the single dedicated bypass flag, unaffected by this change | The 0.155.0-era `--ask-for-approval never` combination documented previously was verified against the top-level, interactive `codex` command, not `codex exec` — a real upstream CLI divergence between the two, not a local config drift |
| `vibe` | Vibe 2.25.4 | `--trust --agent ask` — the real, documented `ask` builtin agent requires approval per tool call | `--trust --auto-approve` (equivalently `--yolo`) — "Approves all tool calls without prompting" | `--trust` is **unconditional** for every mode — VERIFIED to only skip the one-time directory-trust prompt ("Use this for non-interactive automation"), never tool-call approval; omitting it would make even `standard` hang on a prompt nothing can answer. In non-interactive (`-p`) mode with the `ask` agent, an approval that cannot be answered is expected to fail/deny rather than silently proceed — an honest `standard` limitation, not a bug |
| `gravity` | agy 1.2.12 | `--mode=accept-edits` (no bypass flag) — VERIFIED against the real, installed CLI in a disposable repo: genuinely non-interactive, exit 0, no hang, no prompt reached | `--mode=accept-edits --dangerously-skip-permissions` — the single dedicated bypass flag | Unlike Vibe, `--mode=accept-edits` alone is not merely a directory-trust skip — it was directly, empirically verified to be the full non-bypassing non-interactive mechanism (ROADMAP.md, P19 Phase A). No omitted-mode legacy default exists for this backend (unlike Vibe's pre-P12 unconditional `--auto-approve`): an unconfigured `RalphExecutionEngine` adds no permission flag at all here either, exactly like every other backend |

If a backend cannot honestly represent a requested mode, `RalphExecutionEngine`
raises `UnsupportedPermissionModeError` **before** any subprocess is
launched — never a silent downgrade, upgrade, or ignore.

An `ExecutionPermissionMode`-unconfigured `RalphExecutionEngine` (the
default, for backward compatibility with every existing caller that
predates P12) adds **no** permission-related arguments at all — identical
to this project's behavior before this feature. New callers should always
pass an explicit mode.

## Execution audit

The requesting `RalphExecutionEngine`'s configured permission mode is
persisted on every new `ExecutionRecord` (`ExecutionStore`, P12) — one
engine instance owns one explicit policy, applied uniformly to every
execution it runs; this is never set per-WorkItem. A v0.1.1-era database
created before this field existed is migrated in place, idempotently,
by adding the column if missing; its historical rows decode honestly as
`permission_mode=None` — never fabricated as `"standard"`/`"unrestricted"`
after the fact.

## No secrets

`aido.yaml` never contains API keys, tokens, passwords, or provider
credentials — authentication remains entirely the provider CLI's own
concern, exactly like `config/workers.yaml`. Loading rejects a handful of
obviously-wrong key names (`api_key`, `token`, `secret`, `password`,
`credential`, ...) anywhere in the file as a cheap guard-rail.

Claude Code, Codex, Vibe, and Gravity are authenticated entirely outside
this project. The NVIDIA/OpenCode bridge receives `NVIDIA_API_KEY` only as
a subprocess environment variable, never stores or prints it. (The
API-key-based DeepSeek/Kimi providers were removed in P20, see
`ROADMAP.md`.)
