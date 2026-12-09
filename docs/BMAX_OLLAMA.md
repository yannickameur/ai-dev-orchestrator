# BMAX Ollama operator notes (P2)

> **Historical record (engine v0.2.2, 2026-11-01).** The `qwen_developer` /
> `qwen_reviewer` workers and the `qwen3.5:9b` model below describe that
> acceptance run only. They are no longer the registry: `qwen3.5:9b` is not
> installed on the reference host. See
> [Current local workers](#current-local-workers) for the present state.

These notes describe the BMAX setup and governed acceptance verified on
2026-11-01 with Ollama 0.40.13, Codex 0.166.0 and Ralph 2.10.1.
Engine [v0.2.2](https://github.com/yannickameur/ai-dev-orchestrator/releases/tag/v0.2.2)
is published with wheel, sdist and verified SHA256SUMS after PR #65 and green
Python 3.10/3.12 CI. The successful two-session evidence is in
[P2_ACCEPTANCE.json](P2_ACCEPTANCE.json). Earlier attempts below explain the
configuration decisions; they are not additional successful acceptance runs.
The shared HA-AI Ollama service was not changed.

## Configure the local route

1. Use an Ollama endpoint reachable from BMAX. Set `CODEX_OSS_BASE_URL` in
   the environment that launches AIDO/Ralph to that endpoint's `/v1` URL,
   for example `http://<ollama-host>:11434/v1`. Do not put a machine address
   in `aido.yaml` or the shared worker registry. `OLLAMA_BASE_URL` did not
   route Codex in the observed smoke test. The engine probes `/api/tags`
   and `/api/ps` on the same host after removing `/v1`.
2. In the **global** `workers.yaml`, declare two enabled workers with distinct
   `worker_id` values (`qwen_developer`, `qwen_reviewer`), `provider: ollama`,
   `backend: codex`, the `development` capability, and profiles using a model
   that `/api/tags` actually lists. The observed model was `qwen3.5:9b`.
   Keep cloud workers in the registry for fallback. Add the following global
   opt-in only when local-first selection is wanted:

   ```yaml
   selection:
     preferred_provider: ollama
   ```

   This preference belongs to the global registry, not a project manifest.
   It does not override availability, capability, or author/reviewer
   separation. See [worker selection](PROJECT_CONFIG.md#worker-selection).
   Ollama profiles are eligible only if their exact model tag appears in
   `/api/tags`. A missing default profile can be replaced by an eligible
   profile on the same worker. The selector uses the lowest configured
   `cost_rank` and then the profile ID to resolve ties. With no eligible
   local profile, selection continues with the remaining providers.
3. The engine passes `--oss --local-provider ollama`,
   `-c model_provider="ollama"`, `--disable goals`, `--disable apps`, and
   `-c web_search="disabled"` to Codex for Ollama workers. The provider setting
   was needed by Codex 0.166.0: `--oss` alone caused `providerMismatch` in
   the local smoke test. A machine-local Codex profile named `bmax` was also
   created with `model_provider = "ollama"`, `model = "qwen3.5:9b"`, disabled
   web search, goals, and apps. The engine's explicit arguments are the
   route used by AIDO; the profile is a local diagnostic convenience.

## Context and acceptance limits

The smoke test's `/api/ps` reported an actual context of **4096**. Warming
the model at 16384 did not keep that context for later Codex requests. Plan
small work items and inspect `/api/ps` during the real run; do not claim 16K
capacity from a warmup alone. Avoid running two model sessions concurrently
on this 32 GB machine. A pulled model need not already be loaded in RAM for
the availability probe to pass.

`OrchestratorEngine.probe_workers()` reports `installed_models` from
`/api/tags` and `loaded_models` from `/api/ps`. An empty inventory is a
successful observation. `None` means the inventory could not be observed
or the provider does not report it. The probe does not run inference.
Check compatibility and effective inference limits in the governed
Ralph/Codex acceptance.

The first governed attempt stalled while Ralph injected its built-in skill
reference into that 4096-token context. For Ollama Codex workers, AIDO now
sets `skills.enabled: false` in the temporary Ralph config for each execution.
The next governed attempt still spent its 4096-token context on Ralph task
orientation without making a Git edit. The temporary config now also sets
`tasks.enabled: false` and `memories.enabled: false` for Ollama Codex workers;
Ralph 2.10.1 keys that orientation to the memory setting. Cloud workers retain
Ralph's defaults. This does not suppress business completion events.
The task prompt still carries the required `work.completed` and `work.failed`
protocol. The successful two-session run below validates this configuration.
Ralph 2.10.1 treats `event_loop.completion_promise` as an emitted event topic.
The temporary Ollama config now uses the request's success topic and its
failure topic as `cancellation_promise` when each verdict has one topic. The
engine still requires an actual business event; final text alone cannot pass.
The first 16K isolated-endpoint attempt produced a developer commit and
`work.completed`, but the earlier `LOOP_COMPLETE` promise kept Ralph running.
That interrupted attempt is diagnostic evidence, not a two-session PASS.

To reproduce acceptance, run the explicit BMAX recipe from
[WI-P2-04](../ROADMAP.md)
in a disposable Git repository. Capture two successive Qwen worker sessions
through AIDO + Ralph, their distinct identities and audited commits, Ralph
completion events, and deterministic QA tied to the exact commit SHA before
merge. Exercise an unavailable Ollama endpoint and a missing Ralph completion
event; neither may produce PASS. Confirm unknown local quota stays unknown
and cloud workers remain selectable. A single Codex smoke test cannot satisfy
these gates.

## Codex profile for 4096-token local runs

For Ollama workers using Codex, set `AIDO_OLLAMA_CODEX_HOME` to the absolute
path of a separate Codex home when launching AIDO. Only those worker
subprocesses receive this home. Keep the regular Codex home for cloud workers.
Point `CODEX_OSS_BASE_URL` at the dedicated Ollama endpoint. Keep the registry
model configurable and use Ralph's existing local settings for tasks, skills
and memories.

Create the local home's `config.toml` with:

```toml
model_instructions_file = "/absolute/path/to/instructions.txt"

[features]
multi_agent = false
unified_exec = false
image_generation = false
view_image = false
skill_search = false
```

Use the following short instruction in `instructions.txt`:

> Complete the assigned coding task using the available tools. If Ralph points
> to a temporary task file, immediately read that exact file with cat. Work in
> the repository, respect sandbox permissions, verify changes, and follow
> Ralph's event instructions. Keep shell output and tool calls small.

The ordinary shell tool remains enabled. Run small tasks and
verify the actual prompt size in Ollama's runner log. The context budget
includes the prompt, tool schemas, tool results, and subsequent conversation.
Keep at least 6 GiB available before starting. On the dedicated instance,
verify a 4096-token context, a batch of 128, and limits of one concurrent
request and one loaded model before qualification.

For an isolated CPU qualification with Ollama 0.40.19, set
`LLAMA_ARG_CACHE_RAM=0` and `LLAMA_ARG_CTX_CHECKPOINTS=0` in the temporary
Ollama process environment. Its bundled llama-server otherwise allows an
8 GiB prompt cache and 32 context checkpoints per slot. Disabling them can
add prompt processing time. Confirm the settings and the RAM margin in the
next short recipe before relying on them. Keep the 6 GiB guard on Linux
`MemAvailable` (an estimate of RAM available without swapping).

## Rollback

Remove `selection.preferred_provider: ollama` from the global registry to
restore the previous routing order. To exclude local workers entirely, set
their `enabled` fields to `false` in that registry. Start a new AIDO run or
resume the affected work item through its normal recovery path, then verify
the selected worker and QA state. Leave Ollama running for HA-AI; rollback
does not require stopping or reconfiguring its service. Preserve the previous
installation when deploying the validated release;
restore its launcher and compatible global registry together for rollback.

## Verified BMAX acceptance (2026-11-01)

`LIVE-QWEN-06` completed against frozen engine `d7f08b1`: Qwen Developer
committed `f745eab`, then distinct Qwen Reviewer corrected Unicode behavior
in `d66b5bd`. The operator clarified the existing Unicode criterion during
review. Deterministic `python3 -m unittest -q` passed on `d66b5bd`; AIDO
merged that exact SHA and tagged `feature/LIVE-QWEN-06/done`. Six additional
read-only contract cases passed. No protected recipe test was changed.
Structured, reasoning-free evidence: [P2_ACCEPTANCE.json](P2_ACCEPTANCE.json).

The original service truncated 5033/5371-token inputs to 2050 tokens.
Successful acceptance used a separate temporary Ollama process on a loopback
endpoint, the same installed model/digest, `OLLAMA_CONTEXT_LENGTH=16384`,
`OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_VULKAN=1` and
`OLLAMA_IGPU_ENABLE=1`. `/api/ps` confirmed 16K and the Radeon 780M. The
HA-AI system service and model tags were unchanged. Use an explicit, local
endpoint configuration and existing model storage; do not change a shared
service to reproduce this setup. Stop the dedicated process/unit to undo it.

Both Ollama and OpenAI were observed available during acceptance. A separate
failed-endpoint probe reported Ollama `provider_error`, no quota windows,
and available cloud providers. Offline tests cover missing models, local
priority with cloud available, author exclusion, cloud fallback, missing
business events and interruption. The preceding failed/interrupted recipes
remain in local persisted state; they are not counted as acceptance PASS.

BMAX's operator override disables the two Mistral workers after both stalled
on noninteractive approval requests in standard mode. Other cloud workers
remain configured; removing that user override restores packaged defaults.

## Admission de WorkItems par profil qualifié

Le registre global peut porter une qualification sur chaque profil Ollama.
Tous les champs ci-dessous sont requis. Les valeurs d’exemple sont des
placeholders pour une recette hors ligne.

```yaml
local_qualification:
  evidence: reference-to-reviewed-recipe
  digest: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  runtime_id: qualified-runtime-config
  responsibilities: [DEV]
  capabilities: [development]
  tools: [tests, git]
  context_window: 16384
  memory_bytes: 1073741824
  timeout_seconds: 120
```

Associer `quality_tier` à la difficulté effectivement éprouvée dans ce
rôle. Les responsabilités reconnues sont DEV, REVIEW, QA, ANALYST, ARCHITECT
et UX/UI. DEV B exige REVIEW et une identité différente de DEV A. Les
capacités et outils forment deux exigences distinctes. La QA obligatoire
du WorkItem continue d’exécuter ses commandes déterministes. L’estimateur
ne fait aucune requête réseau. Le sélecteur vérifie la disponibilité
auprès des adaptateurs après l’estimation.

### Supervision locale

`AIDO_LOCAL_INFERENCE_CONFIG` désigne un fichier JSON opérateur en chemin
absolu. Son SHA256 est le `runtime_id` de la qualification. Il contient
`model_store`, `ollama`, `codex` et `codex_home` en chemins absolus,
`ollama_sha256`, `codex_sha256`, `codex_config_sha256`,
`codex_instructions_sha256`, `ralph_sha256`, `context_window`, `gpu`
(booléen) et `reserve_bytes` (marge hôte justifiée par une mesure).
Le magasin doit livrer le manifeste exact dans `blobs/sha256-<digest>`
avec ses blobs référencés. Préparer ce fichier hors du dépôt de travail et
le maintenir sous contrôle opérateur. Les recettes restent en mode
`standard` avec le foyer Codex allégé dédié. Une URL Ollama distante ou
une configuration absente entraîne le repli.

Le sélecteur vérifie la présence du digest sur l’endpoint d’inventaire et
l’admissibilité locale. Il transmet en mémoire un droit de lancement lié
au WorkItem, à la responsabilité, au superviseur et au profil exact.
Le lancement réel de Ralph exige ce droit. Les anciennes commandes de
diagnostic peuvent lire l’inventaire, mais ne confèrent aucun droit de
lancement.

Le superviseur reprend la recette Jarvis `systemd-run --user`. Chaque
exécution crée un service éphémère avec plafond mémoire, swap désactivé
pour le groupe, arrêt du groupe complet, délai maximal et réseau privé.
Le bootstrap revérifie la marge dans le cgroup réel, vérifie les blobs
et démarre un démon Ollama privé avec un seul modèle, un seul slot et
les caches de la recette désactivés. Il vérifie le digest et le contexte
effectif après chargement, ainsi que l’offload complet en mode GPU.
Ralph, Codex, Ollama et son runner héritent du même cgroup. Les services
Ollama permanents servent au plus à la lecture de leur inventaire.

La marge est le minimum entre `MemAvailable` corrigé de la réserve
opérateur et la mémoire restante sous les limites cgroup applicables.
Aucun swap ne l’augmente. Pendant Ralph, un arrêt anticipé exige à la fois
une disponibilité sous la réserve mesurée, des stalls et des écritures
swap soutenues. Le rapport sépare le pic cgroup de la baisse de mémoire
disponible sur l’hôte et de l’allocation GPU rapportée par Ollama.
Le plafond cgroup porte sur les charges comptabilisées par Linux.
Les services permanents, les paramètres GPU globaux et les profils
non qualifiés restent hors activation. Une mesure CPU ne doit jamais
servir à admettre le profil GPU de Gemma.

## Current local workers

The global registry on the reference host declares four local workers, all
`provider: ollama`, `backend: codex` and `development` capability only:

| Worker ID | Name | Model |
|---|---|---|
| `quentin` | Quentin | `qwen3.5:4b` |
| `gemma` | Gemma | `gemma4:26b-a4b` |
| `leo` | Léo | `lfm2.5:24b` |
| `lina` | Lina | `lfm3:1.7b` |

- None carries a `local_qualification`, so none is admitted for a governed
  run yet. A profile also needs the supervised launch
  (`AIDO_LOCAL_INFERENCE_CONFIG`) described in `ROADMAP.md`. Until a worker is
  qualified, selection falls back to the remaining providers.
- Local workers are not qualified for REVIEW. The independence rule applies to
  them as to any other worker: two workers on the same model do not review
  each other.
- A model that `/api/tags` does not list is never eligible. An absent model
  must be removed from the registry rather than left to fail at selection.
- Large models are subject to the memory admission described in
  `ROADMAP.md` (WI-ROUTING-02). Gemma and Léo do not fit the current 6 GiB
  reserve on a host with 18 GiB available.
- Benchmark outcomes are measurements on one host and are not a
  qualification; the benchmark repository holds the evidence.
