# ROADMAP — AI Dev Orchestrator

## Livré

- v0.2.3 sur `d7092c4`, Python 3.14 et Ralph 2.12.0.
- Exécution et reprise gouvernées, sélection des workers par capacité et
  disponibilité, revue indépendante selon la politique, QA déterministe liée
  au SHA et confirmation de l’intégration Git avant clôture.
- Supervision des workers et échéance d’inactivité bornée, accès Ollama
  configurable avec repli cloud, sondes de disponibilité des fournisseurs.
- [Release et CI](https://github.com/yannickameur/ai-dev-orchestrator/releases/tag/v0.2.3)
  · [Preuves P2](docs/P2_ACCEPTANCE.json)
  · [Roadmap historique](https://github.com/yannickameur/ai-dev-orchestrator/blob/d7092c4/ROADMAP.md).

## Règles et état persistant

REUSE FIRST, KISS, YAGNI. Le moteur décide et AIDO Code affiche les résultats
via le contrat existant. Une seule couche d’orchestration. HA-AI reste hors
périmètre.

SQLite conserve les données nécessaires pour reprendre au bon point et prouver
les décisions de gouvernance : états et attentes, exécutions et passations,
résultats de revue et de QA, et SHA soumis aux contrôles et à l’intégration.
Les récits et synthèses d’audit restent consultables dans Git et les releases.
Cette mise à jour documentaire laisse les bases intactes.

## Ordre des travaux approuvés

Les cycles ci-dessous sont approuvés pour la roadmap. Leur exécution attend la
validation de cette roadmap et une activation explicite compatible avec l’état
persisté. Le bloc `Current milestone` demeure le contrat actif. La mise à jour
documentaire ne déclenche ni développement, ni fusion, ni déploiement.

### Cycle 1 — Modèles locaux et configuration — APPROUVÉ

| WorkItem proposé | Dépendances | Critères d’acceptation |
|---|---|---|
| WI-C1-ENG — Finaliser la sélection et la configuration locales ([PR #77](https://github.com/yannickameur/ai-dev-orchestrator/pull/77)) | Baseline v0.2.3 et inventaire vérifié sur l’instance Ollama dédiée | Sélectionner uniquement un modèle installé, disponible et éligible au rôle selon le registre et les contraintes de gouvernance. Préférer Gemma, puis Qwen3.6 parmi les candidats éligibles. Si aucun candidat local ne convient, conserver le fallback cloud. Vérifier le profil Codex allégé et la configuration active effective, sans remplacer les modèles locaux par des exemples. Tester les cas de priorité, d’inéligibilité, d’indisponibilité et de repli, ainsi que l’indépendance de la revue. |

### Cycle 2 — Supervision des modèles lents — APPROUVÉ

| WorkItem proposé | Dépendances | Critères d’acceptation |
|---|---|---|
| WI-C2-ENG — Finaliser la supervision sur progression ([PR #78](https://github.com/yannickameur/ai-dev-orchestrator/pull/78)) | Cycle 1 clôturé. La branche de #78 repose sur celle de #77. | Prolonger l’échéance glissante uniquement sur progression vérifiée. Le silence, le bruit et les répétitions ne repoussent pas l’échéance. Le plafond absolu s’applique même avec progression. Tester hors ligne progression lente, stagnation, plafond et interruption. Vérifier que les gates d’exécution, de revue, de QA et de Git ainsi que les règles de reprise restent applicables. |

## Backlog approuvé

- Fournir via le moteur des données de vérification au démarrage pour les
  releases AIDO Code et moteur, l’inventaire réel des modèles locaux et les
  mises à jour effectivement vérifiables. Utiliser les sources officielles et
  distinguer une mise à jour confirmée d’une source indisponible ou d’une
  version inconnue. Aucun mécanisme de mise à jour automatique.
- Évaluer séparément Ponytail, Token Skill / compression de contexte et
  Graphify après les encours. Comparer à une référence utilisant les fonctions
  natives de Codex, Ralph et des fournisseurs, sur les mêmes tâches, modèles
  et critères de QA. Mesurer les tokens d’entrée et de sortie et vérifier la
  qualité des résultats avant toute intégration. Aucune installation globale
  par défaut ni injection permanente dans les prompts.

## Current milestone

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
