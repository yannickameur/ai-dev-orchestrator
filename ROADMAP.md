# ROADMAP — AI Dev Orchestrator

Source de vérité fonctionnelle courante : ce que le produit est, ses
principes, l'état des jalons et les travaux futurs. L'historique détaillé
(slices, runs réels, incidents, rapports) vit dans Git
(`git log -p -- ROADMAP.md`), pas ici.

## 1. Vision

```
UN PROJET
  + UNE ROADMAP VERSIONNÉE
  + UN ÉTAT D'EXÉCUTION PERSISTANT
  + DES WORKERS IA INTERCHANGEABLES
  + UNE GOUVERNANCE GIT
  + UNE QA DÉTERMINISTE
```

AI Dev Orchestrator est une couche mince de gouvernance/quota/sélection
au-dessus de Ralph Orchestrator (le CLI `ralph`, qui fait l'exécution
fine — itérations, hats, TDD). Cette couche décide *qui* fait *quoi*,
*quand c'est vraiment terminé* et *comment c'est intégré à Git* — elle ne
réimplémente jamais l'exécution elle-même.

Le moteur est headless. AIDO Code (`~/projects/aido-code`) est l'unique
frontend produit et l'unique propriétaire de la commande `aido` ; il
consomme exclusivement la façade `orchestrator.engine.OrchestratorEngine`.

## 2. Principes structurants

- `LLM IS NOT ORACLE` — un développeur IA seul n'est jamais l'autorité
  finale ; un second développeur indépendant (DEV B) corrige, une QA
  déterministe non-LLM décide seule PASS/FAIL.
- `DEV_B.worker_id != DEV_A.worker_id` — requis, jamais désactivable ;
  provider distinct préféré, jamais requis.
- QA exécutable et déterministe requise pour `COMPLETED` ; preuve liée au
  SHA exact ; tests protégés ; absence de preuve ≠ succès.
- Un quota épuisé ne produit jamais `WAITING` tant qu'un autre worker
  éligible sur un provider disponible existe.
- Pas de retry aveugle : une exécution interrompue est reprise par une
  **nouvelle** exécution (`RECOVERY_REQUIRED`), jamais rejouée.
- Responsabilité unique par composant (voir §3) ; le moteur calcule, le
  frontend affiche.
- Sorties publiques sûres : seule l'observation publique (stdout/stderr
  filtrés, diagnostics typés) traverse la frontière moteur ; aucun bloc
  de raisonnement privé n'est exposé.
- **REUSE FIRST**, **KISS/YAGNI** : le plus petit changement qui
  satisfait un besoin prouvé. Ordre pour toute simplification : DELETE →
  STDLIB → primitive existante → dépendance existante → package mature →
  BUILD. Un audit externe est une entrée, jamais une autorité.

## 3. Architecture actuelle

```
OrchestratorEngine (façade publique, snapshots typés, on_event)
        ↓
ProjectRuntime (composition aido.yaml → stores → services)
        ↓
MVPManager ─ WorkerSelector ─ QuotaManager/ProviderAdapters
        ↓
RalphExecutionEngine (DEV A → DEV B → DEV FIX)
        ↓
QA déterministe (InternalQAEngine / evaluate_qa_verdict)
        ↓
GitGovernanceService (merge fast-forward, tag)
```

- **`MVPManager`** orchestre les WorkItems ; ne sélectionne jamais un
  worker, ne mute jamais Git, ne juge jamais la qualité.
- **`WorkerSelector`** possède la sélection : capacités/exclusions/
  qualité > disponibilité provider > indépendance de review > pression
  quota observée (bande 10 points) > priorité > `worker_id`.
- **`QuotaManager`/`ProviderAdapter`** possèdent la vérité provider (probe
  réel, jamais un reset simulé).
- **`RalphExecutionEngine`** lance le vrai `ralph` et applique
  `ExecutionPermissionMode` (`standard`/`unrestricted`) à la frontière.
- **`GitGovernanceService`** : branche `work/<work-item-id>` idempotente,
  fast-forward uniquement, jamais de rebase/reset/force automatisé.
- **QA déterministe** : verdict PASS/FAIL/INCONCLUSIVE lié au SHA et à
  l'environnement observé, en lecture seule.
- État runtime en SQLite dédiées (`ProjectStateStore`, `ExecutionStore`,
  `WaitStore`, `GitWorkItemStore`, `QARunStore`, …), hors `/tmp` pour
  toute reprise qui peut survivre à un redémarrage
  (`~/.local/state/ai-dev-orchestrator/projects/<project-id>/`). Jamais
  reconstruit ni modifié à la main.

[Schéma de l'architecture](docs/images/Architecture_orchestration_IA_multi-agents.png).

Contrats détaillés : [`docs/PROJECT_CONFIG.md`](docs/PROJECT_CONFIG.md)
(`aido.yaml`, permissions, frontière moteur/librairie),
[`docs/GIT_GOVERNANCE.md`](docs/GIT_GOVERNANCE.md),
[`docs/QA_GOVERNANCE.md`](docs/QA_GOVERNANCE.md),
[`docs/ADAPTIVE_EXECUTION.md`](docs/ADAPTIVE_EXECUTION.md).

## 4. WorkItem Flow

Seul cycle de vie de WorkItem supporté :

```
WorkItem → WorkerSelector → DEV A → DEV B (worker distinct, correctif)
  → QA déterministe → PASS → merge fast-forward gouverné → tag → DONE

QA FAIL → DEV FIX → QA … (3 tentatives QA au total)
  → BLOCKED (HUMAN_REVIEW_REQUIRED)
```

- Nominal : exactement deux exécutions LLM ; la QA ne consomme aucun
  worker IA.
- `WAITING` : aucun worker éligible et un provider candidat
  `quota_exhausted` avec `reset_at` connu ; reprise pull-based par
  re-probe réel.
- `RECOVERY_REQUIRED` : exécution jamais terminée de façon fiable ;
  ré-orchestrable via une nouvelle exécution.
- Arrêt d'une exécution DEV A/B/FIX classé sur preuves (`stop_cause.py`) :
  `max_iterations`, timeout, erreur technique et événements Ralph
  incohérents/périmés/contradictoires sont **récupérables** → commits et
  handoff conservés, `RECOVERY_REQUIRED`, nouvelle exécution (worker
  différent préféré via `WorkerSelector`, DEV B toujours indépendant de
  DEV A, jamais de rejeu de DEV A), bornée par `max_stop_recoveries`
  (2) et `recovery_budget_seconds` (6 h). Seul un `work.failed` attribué
  à l'exécution courante est un échec métier : `FAILED`, jamais converti.
  `exit_code=0` sans événement fiable ne produit jamais de succès.
- Diagnostic QA (DEV FIX) : méthode de triage générique et bornée injectée
  dans le prompt (erreurs explicites d'abord, ≤ 3 hypothèses
  falsifiables, correctif minimal, « inconclusif » si le comportement réel
  n'est pas observable) ; consigne d'environnement seulement si la QA a
  elle-même classé `environment_failure`, consigne applicative pour
  `regression`, aucune supposition sinon. Un diagnostic qui dépasse son
  budget est relayé (même mécanisme de reprise) à un autre worker avec les
  hypothèses déjà testées, la dernière sortie publique et les tentatives
  restantes ; la même QA est rejouée pour de vrai. Aucune règle propre à
  une technologie dans le moteur.
- Un `FAILED` terminal se reprend uniquement via
  `OrchestratorEngine.reopen_work_item(id, reason=...)` : handoff d'audit,
  budget de reprise neuf, dépendants bloqués par lui libérés ; `COMPLETED`
  exige toujours revue, QA et gouvernance Git réelles.
- Un WorkItem `BLOCKED`/`WAITING`/`FAILED` ne bloque jamais les
  WorkItems indépendants ; ses dépendants directs passent `BLOCKED`.
- Les workers implémentent, testent et corrigent avec une progression
  brève ; AIDO collecte les preuves et gère les transitions. Les
  rapports ne sont une tâche worker que si explicitement requis.
- Événements live publics (`on_event`) : phases DEV A/B/FIX/QA/Git,
  sorties worker progressives et bornées, heartbeat neutre, diagnostic
  d'échec typé ; interruption (Ctrl+C) propre avec arrêt de l'arbre de
  processus et recovery.

## 5. Providers et workers

Source de vérité : `config/workers.yaml`. 8 workers, 4 providers, tous
`VALIDATED`, 2 workers par provider.

| Workers | Provider | Backend | Capacités |
|---|---|---|---|
| Alice, Lydie | anthropic | claude_code | development, qa_testing, release_planning, roadmap_synthesis, complexity_estimation |
| Victor, Yannick | openai | codex | development, qa_testing, release_planning, roadmap_synthesis, complexity_estimation |
| Nathaniel, Juno | mistral | vibe | development uniquement |
| Arthur, Nora | gravity | agy | development uniquement |

Vibe expose une disponibilité `EXECUTION_PROBE_ONLY` (rapportée
`unknown`, jamais fabriquée). Gravity lit son quota via le probe
read-only `agy -p "/usage" --output-format json` ; un bucket épuisé rend
le provider indisponible. Les bridges Vibe/Gravity passent par le Python
de l'application (`sys.executable`), même sans droit d'exécution sur les
scripts installés ; régression vérifiée depuis une wheel avec des fichiers
en `644`. DeepSeek et Kimi ont été retirés faute de
preuve d'exécution réelle. Ollama est maintenant disponible via Codex/Ralph (P2), avec opt-in global. La recette et ses limites sont documentées dans `docs/BMAX_OLLAMA.md`.

## 6. Capacités optionnelles construites, non enchaînées

Disponibles mais jamais appelées automatiquement par le WorkItem Flow :
`PlanningCoordinator` (`planning.py`), `ApprovalCoordinator`
(`approval.py`, fenêtre optimiste de 20 minutes réservée aux
propositions de roadmap), `RoadmapApplicationService`
(`roadmap_application.py`), `ReleaseManager` (`release_manager.py`),
sélection adaptative / estimation de complexité (`adaptive_execution.py`,
`complexity_estimation.py`). Le CLI historique `orchestrator.cli` reste
importable (tests, développement dual-repo) mais n'est plus installé.

## 7. État des jalons

| Jalon | Statut |
|---|---|
| MVP 0.1, Phase 1, release v0.1.1 (open source) | `DONE` |
| Release v0.2.0 (GitHub Release : wheel et sdist, sans PyPI) | `DONE` (2026-10-10) |
| P1 CLI publique, P1.1 bootstrap guidé, P12 `aido.yaml` + permissions | `DONE` |
| P13 découplage moteur / AIDO Code, P13.1–P13.7 | `DONE` |
| P17 routing quota-aware | `DONE` |
| P18 événements live et interruption gracieuse | `DONE` |
| P19/P20 Gravity intégré, providers limités aux validés | `DONE` |
| P21 observabilité live des workers | `DONE` |
| P21.1 sorties publiques sûres | `DONE` (acceptance gouvernée 2026-10-10) |
| P3 DeepSeek + Kimi, P4 étude Mammouth | `RETIRÉ` |
| Hotfix #58 : arrêts récupérables et reprise gouvernée | `DONE` (PR #59) |
| Hotfix #57 : diagnostic borné et relais IA | `DONE` (PR #60) |
| P14 simplifié : temps d'exécution IA par fournisseur | `DONE` (2026-10-10, `execution_times()`) |
| P14 complet : tokens, coûts, tentatives | `APPROUVÉ`, non implémenté |
| P15 prompt optimization externe | `APPROUVÉ POUR ÉTUDE`, pas d'intégration |
| P16 revue YAGNI/REUSE FIRST | `APPROUVÉ POUR REVUE`, pas de refactor global |
| P2 Ollama / deux workers Qwen prioritaires | `VALIDÉ` (2026-11-01) — WI-P2-01/02/03/04 terminés, QA et recette réelle PASS ; release v0.2.2 publiée |

P21.1 : `wi-acc-01` `COMPLETED`, QA gouvernée `PASS` sur `f1e28f8d`,
1 441 tests moteur et 311 tests AIDO Code `PASS`, merge et tag gouvernés,
Ctrl+C et reprise réelle `PASS` sur `p211-live7`. Aucun texte `thinking`
réel non vide n'a été observé ; la suppression est prouvée par tests
synthétiques déterministes. Les statuts historiques WI-P21.1-04
`BLOCKED` et WI-P21.1-05 `FAILED` restent inchangés dans le runtime.

## 8. Travaux futurs

### WI-ROUTING-01 — Estimation locale de complexité (intégrée sur `4b45019`)

Le flux standard transmet au sélecteur une estimation calculée à partir du
titre, des critères, des dépendances, des capacités et du contexte de reprise.
Les niveaux sont SIMPLE, MEDIUM, COMPLEX et UNKNOWN. Une indication de
criticité peut surclasser un changement de faible étendue. L’analyse se limite
à 32 critères, 32 capacités et 8 192 caractères. Elle utilise des règles
explicites, sans lire le dépôt, appeler un fournisseur ou stocker une décision.

Le flux adaptatif injecté utilise aussi cette estimation. Ses décisions
existantes enregistrent une provenance locale et le seuil choisi.
Le budget de contexte est indicatif. UNKNOWN porte un seuil conseillé CRITICAL
et un budget inconnu. La sélection standard conserve le routage déployé.
L’utilisation de ces données pour l’admission des workers relève de WI-ROUTING-02.
La supervision de la PR #78 reste dans son cycle distinct.

### WI-ROUTING-02 — Admission par profil qualifié (intégrée sur `f4e39df`)

Le sélecteur vérifie le rôle, le digest installé, les capacités et outils,
le niveau, le contexte et le budget mesuré sur l’hôte d’inférence. Les
profils admis sont départagés par coût relatif, niveau requis, priorité et
identité. Le repli cloud et la séparation DEV A / DEV B restent applicables.
La QA déterministe liée au SHA reste le contrôle de livraison.

L’activation locale exige un lancement supervisé. Ollama, son runner, Ralph
et Codex s’exécutent dans le même cgroup éphémère, avec plafond dur, délai
maximal et nettoyage du groupe. Les endpoints distants restent en repli. Qwen 3.5 4B reste qualifié pour la tâche LOCAL_DEV
courte éprouvée. La preuve Gemma s’applique au digest et à la configuration
CPU isolée testés. Le digest actif de Gemma reste candidat sur GPU.
Les autres responsabilités locales attendent leur recette.

- [PR #82](https://github.com/yannickameur/ai-dev-orchestrator/pull/82) : DEV B
  a approuvé `10ce68e9ab980918d4c62b49bf51859a8d457dd6`. L’arbre intégré
  correspond exactement à l’arbre approuvé.
- [CI du SHA revu](https://github.com/yannickameur/ai-dev-orchestrator/actions/runs/46743727090)
  et [CI après fusion](https://github.com/yannickameur/ai-dev-orchestrator/actions/runs/46744549437).
  QA Python 3.14 : 1 623 tests moteur et 25 tests frontend ciblés.
- Recette Qwen supervisée : commit `a9373ea`, verdict Ralph accepté,
  contexte effectif de 16 384 tokens et plafond cgroup de 10 Gio.
  Le timeout avec descendant détaché et le repli cloud ont été vérifiés.
  L’installation stable reste en service. La PR #78 reste dans son cycle distinct.

### Validation sur Jarvis

- Paire active validée via les deux lanceurs : moteur v0.2.5, AIDO Code
  v0.2.5, Python 3.14.4. Import, `pip check`, `validate`, `status`, sonde et
  les deux modes `-p status` passent. La wheel publiée a été vérifiée par SHA256.
- Pilote `WI-PILOT-01` PASS sur dépôt jetable : base `6ed213db33ede9dc9a4c55e1e70b76e260cd4747`,
  classe SIMPLE, Qwen 3.5 4B supervisé en DEV A et Victor (OpenAI/Codex)
  distinct en DEV B. QA déterministe PASS sur `fe28078b1ddead12c2640b1a8f8be8e76fcb0159`,
  également SHA intégré et cible de `feature/WI-PILOT-01/done`. État COMPLETED.
- Preuves opérateur Jarvis : `_recovery/aido-engine-v0.2.5.1I5h5Y/` (recette CLI,
  journaux du pilote, QA liée au SHA et nettoyage du cgroup).

### Next

- Proposer un premier correctif de libellé ou de documentation dans AIDO Code,
  sur branche isolée, avec une QA ciblée. Étendre progressivement Qwen 3.5 4B
  au seul LOCAL_DEV court éprouvé, avec DEV B cloud.
- Garder Gemma 26B GPU candidat. La PR #78 reste dans son cycle distinct.

### P14 — Observabilité de consommation (`APPROUVÉ`, version simplifiée livrée)

Enregistrer par exécution, quand réellement disponible : projet/MVP/
WorkItem, phase (DEV A/B/FIX, QA), worker, provider, backend, modèle/
profil, début/fin/durée, statut, tokens d'entrée/sortie/cache/
raisonnement, appels provider, tentatives, reprises, `permission_mode`,
coût observé ou estimé. Capacité exclusivement moteur ; AIDO Code
affiche sans recalculer.

Livré (P14 simplifié) : `OrchestratorEngine.execution_times()`, temps
d'exécution IA par fournisseur du MVP courant (DEV A/B/FIX, toutes
tentatives), lu en lecture seule depuis l'`ExecutionStore` ; affiché par
AIDO Code M3.4 avec les forfaits issus de `probe_workers()`.

Critères d'acceptation restants :
- une métrique non fournie par un backend reste `None`/`UNKNOWN`, jamais
  fabriquée ;
- aucune influence sur la sélection de worker ni sur le verdict QA ;
- exposée via un snapshot public typé de `OrchestratorEngine` ;
- tests offline couvrant au moins un backend avec et un sans tokens.

### P15 — Prompt optimization (`APPROUVÉ POUR ÉTUDE`)

Dépend de P14 (seule source de télémétrie). Séquence obligatoire :
MESURER → IDENTIFIER → DATASET → OPTIMISER → QA → COMPARER → DÉCISION
HUMAINE. Jamais de modification automatique d'un prompt en production ;
outil optionnel, externe, hors du WorkItem Flow.

### P16 — Revue de simplification (`APPROUVÉ POUR REVUE`)

Candidats connus, à traiter un par un avec preuve de gain net
(avant/après LOC, fichiers, dépendances) :
- `Project.current_mvp_id` — candidat DELETE (écrit, jamais lu),
  analyse de compatibilité SQLite/API requise ;
- fingerprint d'environnement QA non-Python — rejeté tant qu'aucun MVP
  non-Python réel n'en établit le besoin.

### Propositions `À VOTER`

| ID | Question |
|---|---|
| P5 | Continuer la validation sur des projets externes plus complexes ? |
| P6 | Étendre la gouvernance Git locale à push/PR/statut CI distants ? |
| P7 | Une instance gérant plusieurs projets isolés ? |
| P8 | Exécution parallèle de WorkItems/projets/workers ? |
| P9 | QA avancée/externe, seulement quand une stack réelle l'exige ? |
| P10 | Isolation de la QA lecture seule (worktree/copie vs solution Ralph) ? |
| P11 | Productiser le cycle planning → approbation → application de roadmap ? |

Aucun WorkItem n'est créé pour une proposition `À VOTER` sans vote
explicite de l'utilisateur.

## 9. Jalon actif et preuves

- [Moteur v0.2.5](https://github.com/yannickameur/ai-dev-orchestrator/releases/tag/v0.2.5)
  publié sur `5f77880970898e7f282217b67839e0a5186a7528` pour WI-ROUTING-01/02.
  [CI Python 3.14](https://github.com/yannickameur/ai-dev-orchestrator/actions/runs/46826653035), wheel et sdist vérifiées par SHA256 après téléchargement.
  Recette CLI avec AIDO Code v0.2.5 sous Python 3.14.4.
  La recette réelle Ralph/Codex/Qwen sur le même arbre a validé LOCAL_DEV
  court supervisé (commit jetable `0d1873b4`). Le cycle réel avec DEV B
  cloud et merge gouverné reste à qualifier.
- P2 est livré dans [v0.2.2](https://github.com/yannickameur/ai-dev-orchestrator/releases/tag/v0.2.2). Le [jalon P2 archivé](#archived-milestone-p2) conserve ses critères. La [recette BMAX](docs/P2_ACCEPTANCE.json) conserve les SHA et résultats de QA et de merge.
- [La PR #73](https://github.com/yannickameur/ai-dev-orchestrator/pull/73) a livré le contrat Ralph 2.12 et la supervision calibrée à 360 secondes sur `fbdfa67`. Les [contrats d'exécution](docs/ENGINE_EVENTS.md) décrivent les preuves retenues.
- WI-R212-02 reste historiquement bloqué après les modifications non commitées sur `614e70c`. Les PR [#69](https://github.com/yannickameur/ai-dev-orchestrator/pull/69) et [#71](https://github.com/yannickameur/ai-dev-orchestrator/pull/71) conservent les essais précédents, dont les trois arrêts à 120 secondes.
- [La PR #74](https://github.com/yannickameur/ai-dev-orchestrator/pull/74) prépare Python 3.14 et la prochaine version. [L'issue #67](https://github.com/yannickameur/ai-dev-orchestrator/issues/67) suit la migration.

## Contrat Kiro CLI V3

[Observations de Jarvis](docs/KIRO_CLI_CONTRACT.md). La cadence mensuelle WI-KIRO-05
suit la livraison du contrat d’éligibilité WI-KIRO-02. Voir issue #87.

## Current milestone

Status: APPROVED

### ID

opencode-unrestricted

### Objective

Run the existing OpenCode NVIDIA backend when a project explicitly requests unrestricted execution.

### WorkItems

#### WI-OPENCODE-YOLO-01 — Support explicit unrestricted OpenCode runs

Dependencies: none
Capabilities: development

Acceptance criteria:

- TDD offline before implementation. Installed OpenCode 1.19.6 `run --help` confirms `--auto` auto-approves permissions that are not explicitly denied. Map UNRESTRICTED to that native flag via the existing custom bridge; keep STANDARD refused, preserve legacy None without the flag, and preserve native deny rules, workspace, Git identity, shutdown and NVIDIA key routing. Quality tier STANDARD stays unchanged.
- Verify unit and wheel tests for argument propagation and explicit refusal. Update the existing docs and prepare engine 0.2.9 packaging. No provider inference, global config change, release or deployments by workers. User's operator acceptance is one narrow governed synthetic WorkItem against the existing local OpenCode configuration.

### QA

#### QA-OPENCODE-YOLO — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone technical SHA retry

Status: APPROVED

### ID

qa-technical-commit-retry

### Objective

Recover once from the exact technical SHA mismatch incurred by the audited QA retry.

### WorkItems

#### WI-QA-TECHNICAL-SHA-01 — Bind authorized final QA to the actual verified commit

Dependencies: none
Capabilities: development

Acceptance criteria:

- TDD first: reproduce original b1658c9, exact engine human-review roadmap marker, engine marker revert f38f154 whose tree equals the original, observed f38f154 vs expected b1658c9 mismatch, and second exact engine marker. Prior operator retry is consumed and original evidence remains. Inspect only read-only evidence if necessary.
- Extend the existing audited action to permit one explicitly confirmed and reasoned additional attempt only for that durable SHA-mismatch/QA-PASS-on-commands technical case. Verify exact Git lineage and marker contents, old audit claim and final QA/validation evidence binding. Keep both SHAs and all historical records; fail closed on ambiguous evidence or concurrent/repeated use. No reset of history or manual state edits.
- QA must execute completely on the actual final candidate SHA, with exact observed/expected match and governed integration on that SHA after PASS. Tree equality only proves the restricted marker/revert changed no candidate content. Reuse existing Git recovery/preservation and QA mechanisms; don't normalize a different observed HEAD. Test real Git and production runtime including rejection of SHA drift. Only this narrow scope, no provider inference or production changes by workers. Keep unreleased 0.2.8.

### QA

#### QA-TECHNICAL-SHA — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone OpenCode NVIDIA

Status: APPROVED

Governed QA: 1,712 tests passed on final SHA `a36b83d`.

### ID

opencode-nvidia

### Objective

Integrate the installed OpenCode 1.19.6 CLI for configured NVIDIA models.

### WorkItems

#### WI-OPENCODE-01 — Route and execute OpenCode NVIDIA tasks

Dependencies: none
Capabilities: development

Acceptance criteria:

- Distinguish provider NVIDIA from backend OpenCode and keep one opt-in worker with configurable existing profiles. Use the validated command `opencode run --format json --model nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b PROMPT`, existing secured NVIDIA_API_KEY handling, and capability and quality gates. Prefer eligible free configured models without inferring pricing or quotas. Never fetch, log or echo credentials.
- Reuse the provider, Ralph, selector, fallback, cooldown, timeout, cancellation and public-output contracts. Verify native terminal evidence as well as Ralph business evidence. Treat unknown limits as unknown and preserve independent DEV B and deterministic SHA-bound QA. No live OpenCode inference, reinstall, new paid route or new service.
- Add focused offline regressions and minimal documented configuration. Verify if the frontend registry or views need a targeted change and document it for the operator. Prepare engine 0.2.7 package metadata consistently.

### QA

#### QA-OPENCODE — Offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone legacy QA production wiring

Status: APPROVED

### ID

qa-legacy-runtime-store

### Objective

Let the production operator action read the same durable evidence as QA.

### WorkItems

#### WI-QA-LEGACY-LAUNCH-03 — Wire the existing validation store to the operator action

Dependencies: none
Capabilities: development

Acceptance criteria:

- TDD first: via ProjectRuntime.open and the public operator action, the real production composition must expose the same existing ValidationStore to the manager and InternalQAEngine. The current call rejects with "durable validation evidence is missing" even though QAResult.engine_run_id points to the exact persisted manifest and run. Reuse an existing narrow injection seam. Preserve legacy manager behavior: prior QA flow intentionally omitted the legacy quality-gate store, so avoid enabling duplicate QA or changing unrelated callers.
- Cover the production-composed, one-attempt missing-executable recovery end-to-end including Git and final QA. Live state is untouched by workers. No infrastructure or direct SQLite edits; keep unreleased 0.2.8.

### QA

#### QA-LEGACY-RUNTIME — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone legacy GNU env wrapper

Status: APPROVED

### ID

qa-legacy-env-wrapper

### Objective

Match the exact persisted GNU env wrapper evidence before the one-time OpenCode retry.

### WorkItems

#### WI-QA-LEGACY-LAUNCH-02 — Recognize the original GNU env diagnostic

Dependencies: none
Capabilities: development

Acceptance criteria:

- TDD first: persisted argv is ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"], exit 127, stdout empty, stderr exactly "env: '.venv/bin/python': No such file or directory\nenv: use -[v]S to pass options in shebang lines\n". Match inner executable using only a narrow env-wrapper grammar, and accept exact recognized GNU hint variants. Reject mismatched executable, ambiguous env options and arbitrary text. Retain the same evidence/manifest and audit checks.
- Review historical run manifest and ensure the test exercises the real work-item flow with the marker, exact SHA and actual deterministic QA/merge path. No production state changes, provider inference or SQLite edits. Keep 0.2.8 and focused scope.

### QA

#### QA-LEGACY-ENV-WRAPPER — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone legacy QA launch evidence

Status: APPROVED

### ID

qa-legacy-launch-evidence

### Objective

Recover a historically unclassified QA launch failure from exact original evidence.

### WorkItems

#### WI-QA-LEGACY-LAUNCH-01 — Admit proven legacy missing-executable QA incidents

Dependencies: none
Capabilities: development

Acceptance criteria:

- TDD first: admit a legacy UNKNOWN-only final QA verdict only with complete original evidence, same candidate SHA, and exact matching commands whose failed executions all stopped before test execution because their executable was absent. The observed legacy GNU env stderr is "env: '.venv/bin/python': No such file or directory" followed by its -S hint, exit 127, empty stdout. Verify actual stored outputs and command identity read-only if needed. Reject generic exit 127, incidental text, partial or ambiguous evidence, mixed/application failures, and SHA drift.
- Preserve historical verdicts verbatim. Record the precise legacy exception in the existing one-time operator retry audit. Reuse the current action and requirements. Verify that QA's restored exact candidate SHA and governed integration work with the existing roadmap marker; do not broaden Git trust or add a new mechanism. No live OpenCode, provider calls, or SQLite edits.
- Preserve normal environment retry and tests; prepare engine 0.2.8 using existing packaging. Run focused tests and governed QA.

### QA

#### QA-LEGACY-LAUNCH — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone RUNNING failed DEV B recovery

Status: APPROVED

### ID

failed-review-running-fix

### Objective

Extend the existing recovery action to a stranded running item.

### WorkItems

#### WI-ENGINE-FAILED-EXECUTION-RECOVERY-02 — Recover RUNNING with audited failed DEV B

Dependencies: none
Capabilities: development

Acceptance criteria:

- Begin with a failing test that models WI-QA-ENV-RECOVERY-01: WorkItem RUNNING after DEV A success and DEV B persisted FAILED for identity mismatch, governed current SHA still the DEV A SHA and work branch ahead at the refused SHA stored on the failed execution. Historical prior DEV B interruptions may intervene. Inspect only read-only evidence if necessary. Accept the exact proven case, preserve refused commit, enforce no active worker, restore the approved SHA and resume only independent DEV B without accepting the failed verdict.
- Reuse the PR #89 transaction and audit, preserve concurrency/idempotence, existing FAILED recovery and schema compatibility. No direct state edits or modifications to the real candidates. Write and execute refusal tests first and keep changes minimal. Document standalone public API invocation with a separate supported engine environment, leaving AIDO Code 0.2.6 pinned; legacy ProjectConfig and typed bridge must produce equivalent plan. Keep existing unreleased engine version 0.2.7.

### QA

#### QA-RUNNING-RECOVERY — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone failed DEV B recovery

Status: APPROVED

### ID

failed-execution-recovery

### Objective

Recover a stranded review from its last governed SHA.

### WorkItems

#### WI-ENGINE-FAILED-EXECUTION-RECOVERY-01 — Audited recovery of a failed DEV B execution

Dependencies: none
Capabilities: development

Acceptance criteria:

- An explicit public engine action with operator confirmation, reason and exact SHA admits RUNNING with durable successful DEV A and last failed DEV B from the Git identity audit. Preserve all records, reject insufficient evidence and never count the failed execution as reviewed. Verify this historical failure shape, including missing git_sha_after if applicable.
- Preserve the refused branch head by an auditable Git ref before returning to the exact approved DEV A SHA. Verify branch, lineage, clean state and last known governed SHA. No history rewriting or deleting commits. Reuse existing DEV B recovery path and deterministic QA, never replay DEV A. Refuse ambiguous states.
- Make the action idempotent and safe under concurrent or interrupted invocation. Reuse current stores, transactions and repo locking and preserve compatibility with existing SQLite data. Add focused RED/GREEN tests for real Git, refusal, interruption and concurrency. Keep the scope on stranded DEV B. Prepare engine version 0.2.7 and document invocation. No production changes or real provider calls by workers.

### QA

#### QA-FAILED-RECOVERY — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone QA environment recovery

Status: APPROVED

Governed QA: 1,707 tests passed on `8b6423c` after independent DEV B.

### ID

qa-environment-recovery

### Objective

Resume one governed final QA attempt after a documented environment failure.

### WorkItems

#### WI-QA-ENV-RECOVERY-01 — Audited single QA retry after an environment incident

Dependencies: none
Capabilities: development

Acceptance criteria:

- Add one public engine operator action with explicit confirmation, nonblank reason and full matching candidate SHA. Admit only HUMAN_REVIEW_REQUIRED with existing durable proof of an environment-only final QA failure, successful DEV A and independent DEV B, and governed Git evidence. Use existing classifications and recognize the evidenced missing QA executable case (exit 127 plus corroborating diagnostic), not generic regressions or exit code alone.
- Preserve all historical evidence. Reuse an existing audited handoff and supported transition, admitting at most one operator retry, including concurrent or interrupted invocation. Resume only deterministic final QA on the original SHA and integrate through existing Git governance only after PASS. Refuse drift and insufficient evidence. The real blocked flow appends a committed human-review ROADMAP marker after the QA SHA. Account for only that provably engine-generated, roadmap-only marker using existing governed Git operations, preserve its audit trail and never validate or merge an unreviewed tree. If safe exact-SHA recovery is impossible, refuse explicitly.
- TDD offline for the valid flow and refusals for wrong SHA, blank reason, missing confirmation, wrong state, used attempt and missing or mixed evidence. Test the actual marker and preserve the ordinary recovery path. Document the public invocation and prepare engine 0.2.7 packaging. Do not touch the live OpenCode checkout, live runtime state, services or production deployment.

### QA

#### QA-ENV-RECOVERY — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone Kiro native negotiation

Status: APPROVED

### ID

kiro-native-model-transition

### Objective

Accept the native Kiro CLI 3.8.2 model negotiation observed in four local ACP captures.

### WorkItems

#### WI-KIRO-04C — Accept the native initial auto model announcement

Dependencies: none
Capabilities: development

Acceptance criteria:

- An ACP session initially advertises `auto` and then publishes the selected concrete model before its first text or tool activity. Make the smallest parser correction in `kiro_ralph_bridge.py`. Preserve the exact requested model check and reject conflicting concrete models, a switch after activity, and absent or invalid terminal evidence.
- Add a small offline regression using the observed two `config_option_update` events followed by the normal terminal outcome. Preserve valid metadata metering. No provider calls, broad refactors, configuration changes or deployment. Run the existing focused bridge tests.

### QA

#### QA-KIRO-NATIVE — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

## Archived milestone Kiro qualification

Status: APPROVED

### ID

kiro-acceptance

### Objective

Complete the engine and frontend Kiro contracts at the existing integration points and qualify the combined result. The integrated engine WorkItems 01/02/05 are prerequisites. Combined release qualification additionally requires AIDO Code WI-KIRO-03.

### Acceptance criteria

- QA exercises the actual Kiro worker invocation and routing contracts with offline doubles and preserves Git, existing workers and deterministic QA.
- The operator separately verifies real execution against the existing Kiro Free session in a disposable workspace before publishing or deploying.

### WorkItems

#### WI-KIRO-04 — Qualify and complete the end-to-end Kiro contract offline

Dependencies: none
Capabilities: development

Acceptance criteria:

- Correct the existing Kiro registry profiles against the observed CLI 3.8.2 inventory: one worker, Qwen3 Coder Next default and all eight model IDs in issue #87. The observed complex-capable Sonnet profile is `claude-sonnet-4.5`, not the unavailable `claude-sonnet-4-6`. Keep live inventory authoritative and preserve complex-only and budget guards. Verify the actual model override through the existing typed mission or task path and use a focused extension only if that behavior is missing.
- Use existing mocked WorkItem Flow fixtures to demonstrate a Kiro developer or reviewer, an independent counterpart, deterministic QA and Git only after positive business evidence. Exercise standard policy refusal, missing CLI, model retirement, authentication/quota errors and approved fallback without adding a parallel execution path or synthetic provider calls.
- Fix the real pilot failure: on Ralph 2.12 and Kiro CLI 3.8.2, Kiro DEV A (Qwen3 Coder Next) committed `1a63ee85d50e7fc2504121c66d0b65396dedf5f2` and Ralph emitted both an attributed `work.completed` and `loop.terminate` completed with exit code 0, yet AIDO returned RECOVERY_REQUIRED because Ralph does not relay the custom backend’s standalone stdout marker to AIDO. Preserve both mandatory positive ACP and Ralph business evidence. Use the existing per-execution private runtime directory to convey an allowlisted ACP result from the actual bridge before cleanup. Scope it to the request, require fresh evidence, reject missing, stale, malformed, contradictory or failure evidence, prevent a failed later backend iteration inheriting earlier success, and keep public diagnostics free of raw prompts, provider output or auth. Capture bounded, verifiable usage when the native event exposes it and preserve explicit unknown. Exercise a realistic runner stream that omits raw backend stdout, plus negative cases. Do not waive Git, QA, outcome or account gates.
- Verify exact model and permission flags, `runFinished` success, nonzero process failure even with optimistic output, `runError`, pending interaction, unknown observations, and no inferred credit or euro cost. A real verification against the existing Free session is an operator release gate, not a QA command.
- Prepare the engine release candidate version 0.2.6 using the existing packaging contract, updating package version, packaging assertions and the README wheel reference consistently. No release publication from a worker.
- Run focused tests with `env PYTHONPATH=src .venv/bin/python -m pytest`, then rely on the governed full offline QA suite. Do not invoke live Kiro, change the roadmap, publish, push, install, or modify services or runtime configuration.

### QA

#### QA-KIRO-PILOT — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- Paid spending, fake billing attestations, automatic installations, alternate routing, direct SQLite modifications and deployed runtime changes by workers.

## Archived milestone Kiro credit pacing

Status: APPROVED

### ID

kiro-credit-pacing

### Objective

Use Kiro's verified remaining monthly credits and reset deadline in the existing AIDO routing policy. This milestone follows WI-KIRO-02 and precedes frontend and release qualification.

### Acceptance criteria

- Prefer predictable daily consumption and preserve a safe fallback when Kiro lacks enough verified credit, its daily allowance is exhausted, or plan information is unavailable. The full monthly quota stays authoritative.

### WorkItems

#### WI-KIRO-05 — Pace Kiro's monthly credits before reset

Dependencies: none
Capabilities: development

Acceptance criteria:

- Extend the existing normalized usage/routing contracts with a Kiro monthly-credit view, carrying a verified remaining balance and provider reset. Use a trusted account-bound snapshot of the native usage display if no stable read-only machine interface is available, with an observation time and an explicit expiry. Do not send /usage as a headless model prompt. If the account changes or the source cannot be verified, treat the pacing inputs as unknown. Using the existing injected clock, derive days left and the initial daily allowance as remaining credits divided by remaining calendar days, at least one while the current window is active. For 6 Dec 2026 to 1 Jan 2027 the day difference is 26. Document calendar boundary and handling of partial days. Subtract observed daily Kiro consumption and any existing admission reservation from the day's remaining allowance. Recalculate on a new day or provider window. Avoid resetting a day's spending based on stale or repeated observations.
- Preserve the existing WorkerSelector and eligibility flow. Keep Qwen3 Coder Next as Kiro's default and reserve the 1.30-credit-multiplier Sonnet profile for complex items under the existing complexity classification and a verified budget. Other models remain subject to normal qualification, overriding and quota. A multiplier is a relative weighting, never a concrete credit quote, token price or EUR amount. Reuse observable cost estimates/history where available, and state explicitly when estimates or balances are unknown. Refuse or use an explicitly configured conservative credit bound where supported, with zero paid overage. Exhaustion stays unavailable until a genuine refresh shows a valid allocation, even if the date has passed.
- Preserve the provider-observed `rate_multiplier` per model in the normalized catalogue, with the configured catalogue as metadata fallback. Expose days remaining, daily credit allowance/remaining or unknown, and the reason a candidate was deferred through the existing diagnostics. Keep Codex's five-hour/weekly windows and the other providers unchanged. Use offline time fixtures and test calendar boundaries, late refresh, zero, unknown, stale data, usage accumulation, complex gating, fallback and restart behavior. Do not query Kiro live, install anything, edit runtime state, run nested AIDO or push.

### QA

#### QA-KIRO-PACING — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- A second selector or budget service, changing other providers' renewal logic, paid credits, paid fallback and production deployment by workers.

## Archived milestone Kiro engine

Status: APPROVED

### ID

kiro-engine

### Objective

Integrate one opt-in AWS Kiro CLI V3 worker through the existing governed engine. See issue #87. Keep the stable controller, the existing worker set and the live deployment separate from this checkout.

### Acceptance criteria

- Kiro uses the configured local Google session and Free-only credentials policy, with explicitly requested local headless tool autonomy. Zero extra spending, no purchases or paid API fallback.
- Reuse provider adapters, WorkerSelector, configured profiles, Ralph execution, events and existing deterministic QA and Git gates. Keep unknown data explicit. Offline tests never invoke a live provider.

### WorkItems

#### WI-KIRO-01 — Add the configurable Kiro V3 execution and ACP contract

Dependencies: none
Capabilities: development

Acceptance criteria:

- Reuse the Ralph custom backend boundary demonstrated by Gravity and Vibe. Add an opt-in Kiro backend with a configured CLI, `v3`, non-interactive, `stream-json`, default model, 600-second timeout and configuration validated at the existing boundary. Build explicit argv for `kiro-cli chat --v3 --no-interactive --trust-all-tools --model <selected model> --output-format stream-json <prompt>` when the project authorizes unrestricted execution and Kiro explicitly opts into trust-all-tools. A standard project cannot silently become unrestricted. No cloud flag, paid API key or authentication flow. Honour selected model overrides and use existing process groups and cancellation.
- Interpret documented and observed ACP JSONL safely. Separate stdout and stderr. Reconstruct message fragments, session/model, bounded public tool status, usage and errors when exposed. Tolerate unknown events. Preserve the existing AIDO terminal business event requirement and reject zero exits with incomplete/failed ACP, runError, unattended interactions, or contradictory evidence. Avoid logging prompt, private reasoning, secrets, or raw tool inputs. Keep the worker disabled until the availability and free-tier guard in WI-KIRO-02.
- Use offline JSONL and process doubles. Cover command and permission modes, model override, split fragments and errors, terminal signal, explicit interaction, malformed output, timeout and cancellation. Run focused tests before committing. Do not fetch models, use Kiro live, modify external config, change roadmap, run nested AIDO or push. Use `env PYTHONPATH=src .venv/bin/python -m pytest` for tests. The full suite remains a governed QA gate.

#### WI-KIRO-02 — Register Kiro and integrate free-only availability and routing

Dependencies: WI-KIRO-01
Capabilities: development

Acceptance criteria:

- Reuse ProviderAdapter, WorkerRegistry, QuotaManager and the existing adaptive routing; register a single opt-in `kiro` worker with role capabilities supported by the current vocabulary and multiple profiles. Default `qwen3-coder-next`. Keep capabilities separate from measured evidence. Use Kiro 3.8.2 native `chat --v3 --list-models --format json`, fields `model_id`, `context_window_tokens`, `rate_multiplier`, and explicit `whoami`; use a configurable fallback catalogue with the values from issue evidence or the configuration reference. Never treat a numeric credit multiplier as EUR or token cost. Guard model retirement and exact override. Rely on existing ranking and fallback, with no free-only priority hack. Use existing performance, load and privacy inputs where wired, and document unmeasured signals.
- Confirm Free account and billing constraints before launch, fail closed when safety cannot be established, surface unknown credits/reset/consumption explicitly, classify exhaustion, auth, rate-limit, network and model errors. No retries on exhaustion, one retry at most for transient failure through existing machinery, single Kiro run at a time using existing admission where feasible. Preserve regular production runtime configuration and all existing providers.
- Add offline tests for eligibility, unknown and absent CLI, catalogue drift, override, budget, concurrency, retry, fallback and non-regression. Update the engine configuration reference and example. No live Kiro, installations, new dependencies or external changes. Use focused tests before committing, deterministic full-suite QA via AIDO and normal Git identity and business outcome.

### QA

#### QA-KIRO-ENGINE — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- New permission framework, app-specific alternate selection path, replacing deterministic QA, new paid accounts, changes to original checkouts, production deployment by workers.

## Archived milestone Ralph 2.12

Status: APPROVED

### ID

ralph-212

### Objective

Integrate the separately installed Ralph 2.12.0 and expose bounded, factual worker supervision. Follow issue #67 and use the existing execution, review, QA and Git gates. Workers work only on their assigned item, run offline tests, and leave release, deployment and real-provider acceptance to the operator. Keep P2 history and the installed Ralph 2.10.1 available for rollback.

### Acceptance criteria

- The engine uses the documented Ralph CLI and attributes real terminal events to the current execution. Process liveness, public output and attested work are distinguishable. Missing or contradictory verdicts cannot complete a WorkItem.
- Track an inactivity deadline and an independent monotonic absolute deadline. Preserve interruption cleanup, bounded recovery, independent DEV B, SHA-bound QA and governed Git merge.
- Release requires offline QA, Python 3.14 CI, and an operator-run acceptance with the verified isolated Ralph 2.12.0, Codex and Qwen on a disposable project.

### WorkItems

#### WI-R212-01 — Verify and adapt the Ralph CLI contract

Dependencies: none
Capabilities: development

Acceptance criteria:

- Cover the observed 2.12.0 contract with focused offline fixtures for the existing CLI arguments, generated core and hat config, JSONL business events and loop termination. Cover completion on the final iteration, missing/conflicting events, and the difference between a stdout quotation and an actual event.
- Preserve the existing flags and Ollama routing where verified. Change code only for a demonstrated incompatibility. Keep 2.10.1-compatible behavior needed by rollback. Preserve commit identity, subprocess permissions, and safe output filtering.
- Document verified version behavior and the distinction between published Ralph fixes and causes actually established for prior runs. Preserve all existing delivery tests.

#### WI-R212-02 — Supervise activity, evidence and deadlines

Dependencies: WI-R212-01
Capabilities: development

Acceptance criteria:

- Extend the current subprocess supervision and public EngineEvent path. Treat stdout/stderr and heartbeat as technical signals. Use only verified existing milestones such as attributed business events, audited Git, and deterministic QA for attested progression. Keep progress and delivery verdict separate. Do not parse free-text claims as proof or expose private reasoning.
- Use a bounded inactivity policy on missing subprocess activity, with a conservative default calibrated below the existing absolute deadline. Use monotonic time. No heartbeat may reset inactivity, no output may reset the absolute deadline, and routine log output remains distinct from attested work. Emit a typed inactivity diagnostic, distinct from the absolute timeout and external cancellation. Keep diagnostic evidence without a SQLite change.
- Test silent and noisy processes, output just before inactivity, the absolute limit despite continuous output, Ctrl+C and child cleanup, prior event/diagnostic compatibility, bounded retry, distinct review, QA on the audited SHA and refusal to merge without passing QA. Document public event fields for AIDO Code.

#### WI-R212-02R — Recover supervision and validate Ralph timestamps on Python 3.10

Dependencies: WI-R212-01
Capabilities: development

Acceptance criteria:

- Implement the same three supervision criteria as WI-R212-02. Reuse the locally archived work only after inspecting it, including the uncommitted review changes. Keep the original WorkItem and its commits intact. Commit the actual reviewed files with the assigned identity and leave the workspace clean before emitting completion.
- Accept a trailing `Z` in Ralph timestamps. Preserve numeric offsets and fractional-second handling. Keep the original contract fixtures and check the full offline suite on Python 3.14.

#### WI-R212-03 — Calibrate bounded inactivity for quiet Ralph workers

Dependencies: WI-R212-02R
Capabilities: development

Acceptance criteria:

- Calibrate the existing default subprocess inactivity deadline against the measured quiet intervals in the BMAX Qwen reference run, with a documented margin. Keep Ralph quiet mode and the existing 900-second absolute deadline. Keep the timeout bounded and independent of the absolute deadline. Neither heartbeat nor model uptime is attested progress. Do not add configuration, an alternate supervisor or a retry exception.
- Reuse one default for both the watchdog and its diagnostic text. Update tests for the calibrated default, short absolute deadlines and unchanged distinction between inactivity, absolute deadline and cancellation. Keep the public API and all QA/Git checks.
- Keep the failed 120-second acceptance evidence. Actual Qwen acceptance against the newly governed SHA remains an operator gate.

#### WI-R212-04 — Standardize the engine on Python 3.14

Dependencies: none
Capabilities: development

Acceptance criteria:

- Restrict package metadata, development environments and CI to Python 3.14. Verify dependency installation, wheel metadata and the full offline suite.
- Update setup and CI documentation. Retain all functional and governance coverage, stable installations and persisted state.

### QA

#### QA-R212-01 — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: [".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- Direct SQLite edits, HA-AI changes, concurrent worker execution, dependence on private Ralph output, and changes to the approved AIDO Code M4 behavior.

## Archived milestone P2

Status: APPROVED

### ID

p2

### Objective

Implement the approved P2 Ollama integration. Reuse the existing governed flow and contracts. Work only in this checkout. Do not publish releases, push, change services, modify virtualenvs, or start nested AIDO runs. Real acceptance is explicitly manual and opt-in, never part of offline QA. Keep the Git identity configured by the engine.

### Acceptance criteria

- Explicit Ollama routing, distinct sequential local workers, opt-in priority and cloud fallback, with offline regression tests.
- Real BMAX acceptance evidence is required before release; never invent it.

### WorkItems

#### WI-P2-01 — Probe Ollama local, sans quota fictif

Dependencies: none
Capabilities: development

Acceptance criteria:

- Ajouter l'adaptateur minimal de fournisseur `ollama` en réutilisant les contrats `ProviderAdapter` et `ProviderState`, enregistré dans `project_runtime.py`; pas de réinterprétation des quotas OpenAI.
- Sonde HTTP avec timeout borné, lecture de `/api/tags` et, seulement si utile, `/api/ps` ; vérifier les modèles réellement requis par le registre sans coder le nom de modèle en dur ; modèle non chargé n'implique pas modèle absent.
- Sur indisponibilité du service, modèle absent, réponse invalide ou timeout : jamais de sélection sur observation périmée ni de succès inventé. Provider state normalisé et `quota_windows=()` si rien de mesurable.
- Tests offline via fakes HTTP/horloge ; état Ollama indisponible sans bloquer les workers cloud.

#### WI-P2-02 — Exécution Qwen via Codex/Ralph

Dependencies: WI-P2-01
Capabilities: development

Acceptance criteria:

- Vérifier localement sur BMAX la version effective de Codex et de Ralph, le profil `bmax`, le modèle réellement servi et l'exécution **non interactive avec appels d'outils** dans un dépôt jetable, avant de déclarer ce backend validé.
- Réutiliser le backend `codex` et les mécanismes Ralph existants ; ajouter le minimum nécessaire pour sélectionner le fournisseur Ollama explicitement, sans repli silencieux vers OpenAI ou une configuration machine codée en dur.
- Préserver les permissions, l'identité Git par worker, les événements Ralph, le fail-closed, la reprise après erreur, l'arrêt de l'arbre de processus et la QA existante.
- Tests offline sur génération des arguments, absence de chute vers OpenAI, défaillances, interruptions et traces du modèle/provider.

#### WI-P2-03 — Sélection locale prioritaire avec relecteur distinct

Dependencies: WI-P2-01, WI-P2-02
Capabilities: development

Acceptance criteria:

- Tester le cas réel où Qwen Developer et Qwen Reviewer sont disponibles **en même temps que les workers cloud** : DEV A = `qwen_developer`, DEV B = `qwen_reviewer`, identités/sessions différentes.
- Examiner `WorkerSelectionPolicy.prefer_distinct_provider_for_review` : une simple priorité YAML ne suffit pas nécessairement. Offrir une préférence locale explicite **globale et opt-in**, à l'endroit architectural approprié ; préserver le comportement par défaut et la sélection cloud.
- `DEV_B.worker_id != DEV_A.worker_id` reste absolu ; faire un vrai fallback cloud si Qwen est indisponible ou non éligible, sans quota fictif, `WAITING` fictif ou contournement de QA.
- Tests offline : 2 Qwen choisis malgré cloud disponible, serveur en panne, modèle manquant, 1 worker seulement, politique non opt-in inchangée.

#### WI-P2-04 — Recette BMAX et préparation release moteur

Dependencies: WI-P2-03
Capabilities: development

Acceptance criteria:

- Tests CI offline Python 3.10 et 3.12, puis **recette réelle et explicite sur BMAX** sur un Git test jetable avec deux sessions Qwen successives via AIDO + Ralph ; commits audités et QA liée au SHA avant merge.
- Vérifier les pannes Ollama et événements Ralph manquants (aucun faux PASS), les quotas inconnus et le fonctionnement conservé des providers cloud ; éviter toute coupure d'Ollama impactant HA-AI.
- Documenter la configuration BMAX, la limitation mémoire/contexte et la procédure de retour arrière ; publier la release moteur seulement après QA gouvernée, tests et recette PASS.
- Version cible indicative `v0.2.2` (à confirmer au moment de tagger) : wheel, sdist, SHA256SUMS ; pas de PyPI ; mettre à jour la roadmap avec des preuves, pas des statuts supposés.

### QA

#### QA-P2-01 — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: [".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- HA-AI, service changes, parallel model execution and PyPI.
