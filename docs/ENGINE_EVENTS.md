# Engine activity and progress events

`OrchestratorEngine.run(on_event=...)` delivers live `EngineEvent` values. The
historical import is `orchestrator.engine.EngineEvent`. Each event includes
`kind`, ISO `timestamp`, `project_id`, `mvp_id`, `work_item_id`, and `payload`.
Optional fields are `execution_id`, `phase`, `status`, `worker_id`,
`worker_display_name`, `provider`, `backend`, `profile_id`, `model`,
`quality_tier`, `reasoning_effort`, and `commit_sha`. Unknown values are
`None`.

| Kind | Payload | Meaning |
| --- | --- | --- |
| `execution.output` | `stream` (`stdout` or `stderr`), `text` | Bounded public subprocess output. Activity only. |
| `execution.output_truncated` | `reason`, `delivered_events`, `delivered_chars` | Live output display limit reached; subprocess draining continues. |
| `execution.heartbeat` | `elapsed_seconds` | Subprocess is still running during output silence. Activity only. |
| `execution.inactivity` | `reason: "no_subprocess_output"` | No Ralph output or attributable Codex progress (when enabled) arrived for 360 seconds, and the process session was terminated. |

`execution.inactivity` is followed by the phase's `*.interrupted` event.
The run's `FailureDiagnostic.interruption_reason` is `"inactivity"` or
`"timeout"` when observed, and `None` for older or non-interrupted results.
Its `last_output` is a bounded public excerpt; it is evidence of activity,
not proof of completed work. `RunResult.events` retains its historical
coarse work item events and does not accumulate live activity events.

Progress and delivery are separate. Attributed business events determine
execution success; audited Git, distinct Developer and Reviewer phases, and
deterministic QA on the audited SHA govern delivery. Output, heartbeat, and
exit code do not establish those milestones. The 360 second inactivity
limit leaves 83.1 seconds beyond the observed 276.9 second quiet BMAX
iteration and applies to Ralph executions with an absolute deadline above 360
seconds; shorter executions keep their absolute deadline. Heartbeats do
not reset inactivity, and output does not extend the absolute deadline.

### OpenAI/Codex activity bridge

Four notions stay separate: the display heartbeat ("still running", proves
nothing), proof of worker output, the silence window and the absolute limit.

Only an execution of a worker with provider `openai` and backend `codex`, whose
absolute limit exceeds 360 seconds, runs `codex` through a per-execution
bridge (`orchestrator/codex_ralph_bridge.py`). AIDO resolves the real `codex`
first, then puts a private launcher named `codex` first on the PATH of that one
Ralph process. The bridge changes nothing but `codex exec ...`: it adds
`--json` once, keeps the other arguments, working directory, stdin, stderr,
environment, session/process group and exit status (a signal death is
reproduced; termination signals are forwarded), prints on stdout only the last
agent message of a completed turn, as native `codex exec` does, and appends
one byte to a private per-execution marker for every valid Codex event
(`thread.started`, `turn.*` except failure, `item.started|updated|completed`).
The bridge does not relay commands, tool output, reasoning or files from
the JSON stdout stream. It keeps Codex stderr intact, reads no session
history, and persists only the event counter.

AIDO reads the marker at most every 60 seconds, only while Ralph runs. Each
strict advance renews the existing 360 second silence window, as does
Ralph output. A failing, late, cancelled or non-advancing probe renews
nothing. The absolute request limit (900 seconds by default) and Ralph's
`max_runtime_seconds` are unchanged. Ollama, other providers, shorter
executions and hosts without `codex` keep their existing behavior.

## Ralph 2.12.0 CLI contract

Verified locally with `ralph --version` (2.12.0), `ralph run --help`,
`ralph emit --help`, and `ralph hats validate` against both generated Claude
and Ollama configurations. The existing `run -a -q -c ... -H ... -P ...`
arguments are accepted. Generated core YAML and hats YAML validate; terminal
business topics have no hat subscribers by design because AIDO reads their
JSONL events after the run. The offline contract cases are in
`tests/test_ralph_execution_engine.py` and `tests/fixtures/ralph_212_contract.yml`.

Ralph [2.12.0](https://github.com/mikeyobrien/ralph-orchestrator/releases/tag/v2.12.0)
publishes a fix for text backends being stopped when output *quotes*
`Event emitted:`. Ralph [2.11.0](https://github.com/mikeyobrien/ralph-orchestrator/releases/tag/v2.11.0)
publishes a fix for completion on the final allowed iteration. Those release
notes establish the upstream fixes, not that either bug caused an earlier AIDO
run to fail. The earlier BMAX attempt documented in [BMAX_OLLAMA.md](BMAX_OLLAMA.md)
actually emitted `work.completed` while its configured completion topic was
`LOOP_COMPLETE`; that mismatch explains its continued loop. No prior AIDO
failure has been attributed to the quoted-output or final-iteration bugs.

AIDO keeps the proven Ollama Codex arguments. Both cloud and Ollama requests
with one success and one failure topic now use those business topics as
request-scoped completion and cancellation promises. The observed cloud run
`primary-20261122-153357` committed `00100f8` and emitted `work.completed`
on iteration three, but continued through iterations four and five because
its generated completion promise was `LOOP_COMPLETE`. Requests with multiple
terminal topics retain the legacy promise because Ralph accepts only one
completion and one cancellation topic. AIDO's verdict still requires a current
run's JSONL business event: stdout text, Ralph exit status, and a bare
`LOOP_COMPLETE` cannot supply one. Missing or conflicting terminal events
fail closed. A success event on iteration five remains a success even if an
older Ralph returns exit 2 at the iteration boundary; this retains the
2.10.1 rollback behavior. The fixtures are synthetic contract cases: their
`loop.terminate` payloads exercise AIDO's parser, not a claimed exact 2.12.0
trace. They are not evidence of a live provider acceptance run.
