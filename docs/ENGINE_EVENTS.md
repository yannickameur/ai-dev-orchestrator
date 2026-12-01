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
| `execution.inactivity` | `reason: "no_subprocess_output"` | A legacy direct Ralph invocation timed out on stdout/stderr silence. |
| `execution.stagnation` | `reason: "no_verified_progress"` | The worker reached its sliding deadline without a new observed Git change. |

Both inactivity events are followed by the phase's `*.interrupted` event.
The run's `FailureDiagnostic.interruption_reason` is `"inactivity"`, `"stagnation"` or
`"timeout"` when observed, and `None` for older or non-interrupted results.
Its `last_output` is a bounded public excerpt; it is evidence of activity,
not proof of completed work. `RunResult.events` retains its historical
coarse work item events and does not accumulate live activity events.

Progress and delivery are separate. Attributed business events determine
execution success; audited Git, distinct Developer and Reviewer phases, and
deterministic QA on the audited SHA govern delivery. Output, heartbeat, and
exit code do not establish those milestones. The supervised WorkItem path
compares Git content and commits during execution. Ralph 2.12 quiet mode
does not consistently expose structured tool/test outcomes or provider
errors. A backend error code found in stderr is diagnostic evidence and
cannot replace the attributed business verdict.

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
