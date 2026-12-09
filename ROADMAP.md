# ROADMAP — AI Dev Orchestrator

## Livré

- **v0.2.18** (2026-12-09) : version stable courante, publiée avec
  AIDO Code v0.2.10. Python 3.14 et Ralph 2.12.0.
- Depuis v0.2.3 (`d7092c4`) : v0.2.4 sélection des workers Ollama par modèle
  installé (#77) ; v0.2.5 estimation de complexité et admission par profil
  qualifié (WI-ROUTING-01/02) ; v0.2.7 reprise des WorkItems RUNNING après un
  DEV B en échec ; v0.2.8 worker OpenCode NVIDIA gouverné ; v0.2.9 mode
  `unrestricted` explicite ; v0.2.11 réconciliation de `main` (consignes
  multi-rôles, gouvernance Git, workers NVIDIA, sans Kiro, intégré brièvement
  en v0.2.6 puis retiré) ; v0.2.12 profils non lançables refusés à la
  validation ; v0.2.13 politique de permissions portée par le moteur et
  reviewers indépendants exigés ; v0.2.14 reprise sans jamais sauter un DEV B
  en attente ; v0.2.15 indépendance de DEV B jugée sur le modèle réellement
  exécuté ; v0.2.16 état de chaque fournisseur nommé quand aucun worker n'est
  éligible et attente du bon reset ; v0.2.17 contexte du MVP (règles du projet,
  objectif et critères du jalon, chemins des sources) transmis à chaque phase de
  développement, avec ordre d'autorité explicite et refus d'un contexte trop long
  au lieu d'une troncature ; v0.2.18 un worker OpenCode qui n'appelle que des
  outils n'est plus interrompu par l'échéance d'inactivité (le pont transmet une
  ligne neutre par appel d'outil) et refus d'un commit qui ajoute un fichier déjà
  présent, non suivi, avant le WorkItem.
- Exécution et reprise gouvernées, sélection des workers par capacité et
  disponibilité, revue indépendante selon la politique, QA déterministe liée
  au SHA et confirmation de l’intégration Git avant clôture.
- Supervision des workers et échéance d’inactivité bornée, accès Ollama
  configurable avec repli cloud, sondes de disponibilité des fournisseurs.
- [Releases](https://github.com/yannickameur/ai-dev-orchestrator/releases)
  · [v0.2.18](https://github.com/yannickameur/ai-dev-orchestrator/releases/tag/v0.2.18)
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

### Cycle 1 — Modèles locaux et configuration — LIVRÉ

Livré par la [PR #77](https://github.com/yannickameur/ai-dev-orchestrator/pull/77)
(fusionnée le 2026-12-01, v0.2.4). Le tableau est conservé comme contrat de
référence. Les quatre workers locaux (Quentin, Gemma, Léo, Lina) sont décrits
dans [BMAX_OLLAMA](docs/BMAX_OLLAMA.md#current-local-workers).

| WorkItem proposé | Dépendances | Critères d’acceptation |
|---|---|---|
| WI-C1-ENG — Finaliser la sélection et la configuration locales ([PR #77](https://github.com/yannickameur/ai-dev-orchestrator/pull/77)) | Baseline v0.2.3 et inventaire vérifié sur l’instance Ollama dédiée | Sélectionner uniquement un modèle installé, disponible et éligible au rôle selon le registre et les contraintes de gouvernance. Préférer Gemma, puis Qwen3.6 parmi les candidats éligibles. Si aucun candidat local ne convient, conserver le fallback cloud. Vérifier le profil Codex allégé et la configuration active effective, sans remplacer les modèles locaux par des exemples. Tester les cas de priorité, d’inéligibilité, d’indisponibilité et de repli, ainsi que l’indépendance de la revue. |

### Cycle 2 — Supervision des modèles lents — APPROUVÉ, PR #78 ouverte

La [PR #78](https://github.com/yannickameur/ai-dev-orchestrator/pull/78)
reste ouverte et conservée. Le cycle 1 est clos : sa dépendance est levée.

| WorkItem proposé | Dépendances | Critères d’acceptation |
|---|---|---|
| WI-C2-ENG — Finaliser la supervision sur progression ([PR #78](https://github.com/yannickameur/ai-dev-orchestrator/pull/78)) | Cycle 1 clôturé. La branche de #78 repose sur celle de #77. | Prolonger l’échéance glissante uniquement sur progression vérifiée. Le silence, le bruit et les répétitions ne repoussent pas l’échéance. Le plafond absolu s’applique même avec progression. Tester hors ligne progression lente, stagnation, plafond et interruption. Vérifier que les gates d’exécution, de revue, de QA et de Git ainsi que les règles de reprise restent applicables. |

## Backlog approuvé

- Vérification des mises à jour : spécifiée dans la section
  [Cycle Updates](#cycle-updates--spécifié-activation-conditionnelle) ci-dessous.
- Évaluer séparément Ponytail, Token Skill / compression de contexte et
  Graphify après les encours. Comparer à une référence utilisant les fonctions
  natives de Codex, Ralph et des fournisseurs, sur les mêmes tâches, modèles
  et critères de QA. Mesurer les tokens d’entrée et de sortie et vérifier la
  qualité des résultats avant toute intégration. Aucune installation globale
  par défaut ni injection permanente dans les prompts.

## Cycle Updates — spécifié, activation conditionnelle

Le moteur vérifie et signale les mises à jour disponibles (AIDO Code, moteur,
runtime et modèles Ollama) ; AIDO Code les affiche au démarrage interactif.
Spécification complète, contrat de données, états `UPDATE_AVAILABLE`,
`UP_TO_DATE`, `UNKNOWN`, `INCOMPATIBLE` et critères d'acceptation :
[docs/UPDATES_CYCLE.md](docs/UPDATES_CYCLE.md). Cloud différé, aucune mise à
jour automatique, aucune inférence, aucun téléchargement.

| WorkItem | Dépôt | Dépendances |
|---|---|---|
| WI-UPD-01 — Types et comparaison de versions | moteur | aucune |
| WI-UPD-02 — Vérification des GitHub Releases | moteur | WI-UPD-01 |
| WI-UPD-03 — Runtime et modèles Ollama (spike du registre d'abord) | moteur | WI-UPD-01, 02 |
| WI-UPD-04 — `check_updates()`, cache 24 h, désactivation | moteur | WI-UPD-02, 03 |
| WI-UPD-05 — Notifications et `--check` | AIDO Code | WI-UPD-04 publié |

WI-UPD-01 à 04 forment le milestone `updates-engine`, en `DRAFT` (non
exécutable), qui suit `instructions-engine` : à la fin de celui-ci, il devient le
`Current milestone`. Aucun WorkItem n'est créé tant que le jalon n'est pas
`APPROVED`. WI-UPD-05 relève du dépôt AIDO Code. M6 (`aido doctor`)
réutilisera `check_updates()`.

## Routage dynamique — WI-ROUTING-01/02 LIVRÉS (v0.2.5), budget dynamique à qualifier

WI-ROUTING-01 et WI-ROUTING-02 sont intégrés et publiés (voir
[§8](#8-travaux-futurs)). Les spécifications ci-dessous restent la référence
du **budget mémoire dynamique**, dont le remplacement du garde-fou de 6 Gio
n'est pas qualifié sur Jarvis. La PR #78 reste dans le cycle distinct de
supervision.

### WI-ROUTING-01 — Estimation déterministe (livré, v0.2.5)

- Réutiliser `complexity_estimation.py`, `adaptive_execution.py` et
  `MVPManager`. À partir des données existantes du WorkItem et du projet,
  produire SIMPLE, MEDIUM, COMPLEX ou UNKNOWN, avec des raisons et un budget
  prudent de contexte. Borner explicitement les entrées et le travail, sans
  scan intégral, appel LLM ni appel provider pour l’estimation.
- Évaluer séparément l’étendue et la criticité. Prendre en compte la logique,
  les dépendances, les risques de régression, la gouvernance, l’autonomie et
  les outils nécessaires. UNKNOWN impose un seuil de qualification prudent.
- Tester les quatre niveaux, une petite modification à fort risque, les
  bornes d’analyse et l’absence d’appel provider.

### WI-ROUTING-02 — Profils éligibles et budget mémoire dynamique (admission livrée ; budget dynamique à qualifier)

- Réutiliser `WorkerSelector`, `WorkerRegistry`, `QuotaManager` et les
  adaptateurs. Avant de choisir le worker, comparer les profils admissibles
  selon l’inventaire réel, la disponibilité, les capacités et outils
  qualifiés, le backend, le contexte effectif, la mémoire et la gouvernance.
  Classer par adéquation à la tâche, coût relatif, priorités et identifiants
  stables. Un modèle découvert reste non exécutable jusqu’à qualification.
  Le routage ne charge ni n’installe de modèle et n’encode aucun nom.
- Calculer le budget sur l’hôte qui exécute Ollama. Partir de la plus
  petite marge entre `MemAvailable` et la marge restante sous les limites
  cgroup applicables, puis déduire une réserve système adaptative.
  Justifier cette réserve par la variabilité de la charge des autres
  services et la pression observée, avec un plancher de sécurité validé.
  Tenir compte de la consommation déjà reflétée dans les mesures sans
  la déduire deux fois. Borne inférieure du budget : zéro. Le swap sert
  d’indicateur de pression et n’augmente jamais le budget.
- Estimer le besoin complet avant tout chargement : poids et quantification,
  contexte et cache KV, buffers et allocations du runner, modèles
  auxiliaires et surcharge des outils. Le besoin doit tenir dans le budget
  recalculé immédiatement avant le lancement. Un dépassement rend le
  profil INELIGIBLE et une donnée indispensable manquante ou périmée donne
  UNKNOWN. Pour un endpoint distant, utiliser la télémétrie de cet hôte.
  La mémoire du client ne remplace jamais une mesure distante. Aucun
  plafond fixe en Gio ni seuil d’admission fondé sur la taille du modèle.
- Réutiliser la mesure `MemAvailable` et l’arrêt contrôlé du harnais
  existant. Pendant l’exécution, surveiller aussi l’activité du swap,
  la pression mémoire et la marge sous les limites cgroup applicables.
  En cas de pression dangereuse, arrêter proprement le worker, enregistrer
  un échec et appliquer le repli cloud autorisé via la reprise existante.
  Les gros modèles s’exécutent séquentiellement. Garder la protection
  actuelle de 6 Gio jusqu’à qualification du budget dynamique dans le
  harnais isolé. Après qualification, le runtime pourra reprendre cette
  politique avec son plancher validé, sans réserve universelle.
- En l’absence de local éligible, utiliser le repli cloud existant. Après un
  refus mémoire ou contexte, écarter les répétitions à conditions inchangées.
  Préserver les preuves, commits, budgets de reprise, DEV B distinct, QA
  liée au SHA et Git gouverné. Porter les raisons et mesures observées dans
  les événements existants, sans nouveau stockage.
- Tester de façon déterministe plusieurs niveaux de mémoire disponible,
  de pression et d’activité de swap, les cgroups limités ou sans limite,
  les profils aux besoins différents, la télémétrie distante manquante ou
  périmée, le dépassement avant chargement et l’arrêt propre en cours
  d’exécution. Conserver les cas complexité, modèle absent ou non qualifié,
  contexte insuffisant, repli, départage stable et invariants DEV B, QA et
  Git. Réutiliser les fixtures. CI Python 3.14 et revue indépendante
  avant livraison.

### Qualification du budget dynamique sur Jarvis

Utiliser un processus Ollama jetable avec une seule inférence, un seul modèle
chargé, un contexte de 4096 et un batch de 128. Préparer les seuils d’arrêt
avant la recette. Relever `MemAvailable`, swap, pression et marge cgroup
avant, pendant et après le chargement. Comparer les besoins estimés au pic
observé et vérifier le refus avant chargement ainsi que l’arrêt contrôlé
et le repli sous pression.

Commencer en observant les décisions du budget dynamique sous le garde-fou
actuel. Le remplacement de ce garde-fou exige des mesures qui justifient le
plancher, les seuils et la marge restante, ainsi qu’une validation de l’arrêt.
La qualification laisse intacts HA-AI, le service Ollama partagé, les
paramètres GPU globaux et les protections OOM de Linux. Aucun essai mémoire
pendant la préparation.

## Consignes multi-rôles — APPROUVÉ POUR RÉALISATION

Le cycle est approuvé pour le WorkItem Flow. L’activation utilise des
checkouts de réalisation séparés, un contrôleur stable et des jalons propres.
Le jalon courant de ce checkout reste le contrat actif.

[Dossier et référentiels](docs/MULTI_ROLE_GUIDANCE.md).

| WorkItem proposé | Dépendances | Critères d’acceptation |
|---|---|---|
| WI-ROLES-01 — Sélection et chargement côté moteur | Base moteur livrée et contrôleur stable séparé | Porter le périmètre optionnel `backend`/`frontend` dans le contrat moteur. Charger au SHA de base uniquement les guides fixes de la phase, via les prompts existants. Préserver l’omission, les reprises, les choix du WorkerSelector et la QA/Git existants. Tester les variantes et une erreur de chargement hors ligne. |
| WI-ROLES-04 — Adoption pilote | WI-ROLES-01, 02 et 03 intégrés | Compléter la régression hors ligne du parcours backend et frontend, y compris revue distincte, QA déterministe liée au SHA, protection des chemins déclarés et compatibilité sans périmètre. Réutiliser les fixtures et les commandes de QA existantes. Relever les résultats et les SHA observés. |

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
- **Réconciliation du 2026-12-09.** Le jalon `opencode-unrestricted` (livré en
  v0.2.9, MVP jamais créé dans la base) est archivé tel quel ci-dessous, sans
  WorkItem de régularisation. Le `Current milestone` est `instructions-measure` en
  `Status: APPROVED` (`updates-engine`, en `DRAFT`, le suit intact). L'activation
  est le passage à `APPROVED` après validation de l'opérateur et autorisation de
  consommation des workers (voir [UPDATES_CYCLE](docs/UPDATES_CYCLE.md)). Aucun
  état historique n'est modifié : `bootstrap` ne fait qu'ajouter un MVP.

## Current milestone

Status: APPROVED

### ID

instructions-measure

### Objective

Describe the current engine in its documentation, then measure what each worker actually receives and where its time and tokens go, before optimizing anything. Inventory every instruction source reaching a worker (AIDO prompt blocks, Ralph injections such as memories, tasks, skills, scratchpad and handoff, and the backend's native discovery of AGENTS.md, CLAUDE.md and skills), attribute cost between injected context and the worker's own exploration, and fix only what the measurement shows is wrong and a test can prove. Critical controls (permissions, DEV B independence, QA, Git) stay in code. Baseline and protocol: docs/INSTRUCTIONS_CYCLE.md.

### Acceptance criteria

- Every instruction source reaching a worker, per backend and per phase, is listed with its path, size in characters and estimated tokens, and loading condition, without any secret.
- Cost is attributed between AIDO's prompt, Ralph's injections and the worker's own reads, from a bounded real run on non-paid workers; observed tokens, reads, iterations and inactivity kills are reported, or stated as unavailable.
- Each correction is justified by a measurement and covered by a test. No external compressor, no new framework, no change to workers, models, quotas or permissions.
- The outcome is a written decision, with figures, on whether the deferred work in docs/INSTRUCTIONS_CYCLE.md is worth doing.

### WorkItems

#### WI-BASE-GIT-01 — Never commit files that pre-existed the WorkItem

Dependencies: none
Capabilities: development

Acceptance criteria:

- Root cause to cover: Ralph's landing runs `git add -A` and commits ("auto-commit before merge"), staging every file that is untracked and not ignored at that moment, including an operator's local file that pre-existed the WorkItem. docs/GIT_GOVERNANCE.md says untracked files are never auto-added, which this contradicts. Reproduced in WI-DOCS-01, where `.claude/settings.local.json` entered a work branch.
- When a WorkItem is freshly prepared (not on resume or reconcile), record the untracked paths the working tree shows at that moment in the existing insert-only `git_governance_events` log, as one event with a JSON detail. No schema change and no new store. A directory entry ending in `/` matches by prefix.
- After each execution of the WorkItem, before QA or merge authorization, fail closed with a typed GitGovernanceError subclass naming the paths when a commit the work branch gained since its base SHA adds a path covered by that snapshot. Files created by the WorkItem's own earlier executions are not in the snapshot and are never refused, so resume works; a new legitimate file under `.claude/` is accepted. A WorkItem prepared before this change has no snapshot and passes.
- No filename filter and no `.claude/` rule: the decision rests on what existed before the WorkItem. Do not edit .gitignore, do not delete or modify any operator file, do not rewrite history. Reuse the existing governance service and event log.
- Tests with a real temporary Git repository, red before the fix: a pre-existing untracked file swept in by `git add -A` is refused; a file created by the worker is accepted; a resumed execution keeps its own earlier files; an ignored file is never staged. Update docs/GIT_GOVERNANCE.md with what the check covers and what it cannot detect: a sensitive file created by the worker itself is not detected, and names are not a reliable test.

#### WI-BASE-BRIDGE-01 — Keep the inactivity watchdog fed while an OpenCode worker only calls tools

Dependencies: none
Capabilities: development

Acceptance criteria:

- Root cause, measured in OpenCode's session database: `src/orchestrator/opencode_nvidia_ralph_bridge.py` forwards only assistant `text` events to Ralph. A worker that reads files, runs tests and edits emits tool events only, so Ralph sees no output for 300 seconds and sends SIGTERM to a worker that is actively working. Sessions killed at exactly 5.0 minutes showed 19 to 66 tool calls, message gaps of 0 to 2 seconds and activity in their last minute, so they were neither looping nor stuck. It stopped WI-DOC-01, WI-BASE-GIT-01 and WI-BASE-GIT-02 repeatedly.
- For each non-text event OpenCode emits during a run (tool use, step start or finish), print one short neutral progress line on stdout, made only of the event type and the tool name. Never print tool input, tool output, file content, command lines, paths or any environment value. Assistant `text` events are forwarded exactly as before, with the existing redaction of the API key.
- Tests with a simulated OpenCode process, red before the fix: a run made only of tool events for longer than the inactivity delay produces output lines at the pace of the events; no emitted line contains the tool input, the tool output or the key; text events are unchanged; malformed records are still ignored; the exit code handling is unchanged.
- Do not change the 300 second Ralph delay, the 900 second phase ceiling, the model, the permissions or any other bridge behavior. Update the docstring of the module and the relevant documentation so that they say what is forwarded and why.

#### WI-BASE-BRIDGE-02 — Harden the OpenCode bridge against the real event stream

Dependencies: none
Capabilities: development

Acceptance criteria:

- Follow-up of WI-BASE-BRIDGE-01, whose fix works on a real OpenCode stream (`tool_use` produces `tool_use read`) but whose tests use invented event shapes. Real `opencode run --format json` events observed: `step_start`, `tool_use` (with `part.type` equal to `tool` and `part.tool` holding the tool name), `step_finish` and `text`.
- Replace the invented event shapes in `tests/test_opencode_nvidia_bridge.py` by a fixture made only of the structural keys of a real stream (event `type`, `part.type`, `part.tool`, and a short `text`), with no session content. Keep the existing tests that still describe real behavior; remove those that only exercise shapes OpenCode does not emit.
- Forward `step_start` and `step_finish` as one neutral line each (`step_start`, `step_finish`), so that a long model turn without tool call or text also feeds the inactivity watchdog.
- Restrict a printed tool name to a conservative character set (letters, digits, `_`, `-`, `.`) and a maximum length; anything else prints the bare event type. Add a test where the tool name contains spaces, a path, a newline and the API key, and assert none of it is printed.
- Do not change the Ralph inactivity delay, the phase ceiling, the model, the permissions or the forwarding of `text` events. Keep the module docstring and the documentation accurate.

#### WI-BASE-GIT-02 — Make the pre-existing file check compatible with existing databases

Dependencies: none
Capabilities: development

Acceptance criteria:

- WI-BASE-GIT-01 shipped with two measured defects. First, it added an `untracked_snapshot` column to `git_work_items` inside `CREATE TABLE IF NOT EXISTS`, which does not alter an existing table: on a database created by v0.2.17, `prepare_work_item` fails with "table git_work_items has no column named untracked_snapshot". Second, its snapshot lists ignored files too (19331 paths, 1.9 MB on this repository) and stores it twice.
- Red tests first. A store created with the v0.2.17 schema (no `untracked_snapshot` column, 17 columns) must open, prepare a fresh WorkItem, persist it, reload it and still refuse a commit that adds a pre-existing untracked file. The snapshot of a repository with a large ignored directory must not contain any ignored path.
- Remove the column and the record field. No schema change anywhere: record the snapshot once, as a single event with a JSON detail in the existing insert-only `git_governance_events` log, at fresh preparation only, and read it back from that log for the check. A WorkItem with no such event passes.
- Take the snapshot from `working_tree_status().untracked`, which uses git's own ignore rules and collapses untracked directories to a trailing-slash entry that matches by prefix. Remove `all_untracked_files`. Document that a force-added ignored file is not covered.
- Keep the typed error, the refusal before merge authorization, the behavior for resumed executions and the existing tests, adapted. Update docs/GIT_GOVERNANCE.md accordingly. Do not edit .gitignore, do not delete or modify operator files, do not rewrite history.

#### WI-DOCS-01 — Adaptive execution: state the real status

Dependencies: none
Capabilities: development

Acceptance criteria:

- Replace docs/ADAPTIVE_EXECUTION.md by a short statement of the current state: AdaptiveExecutionSelector is implemented in src/orchestrator/adaptive_execution.py and is not wired into the execution flow (verify that no caller exists in src/). Keep the file's language and name. Delete no code.
- Every link to this file in the repository still resolves. Run the offline suite.

#### WI-DOCS-02 — Multi-role guidance: describe the current system

Dependencies: none
Capabilities: development

Acceptance criteria:

- Edit docs/MULTI_ROLE_GUIDANCE.md so it describes how role guides are loaded today (including that no active WorkItem declares an instruction scope) and keeps the evaluation notes that still apply, such as why no CLAUDE.md is added. Remove historical narrative only. Keep the file's language and name.
- Every link to this file still resolves. Run the offline suite.

#### WI-DOCS-03 — QA governance: describe the current system

Dependencies: none
Capabilities: development

Acceptance criteria:

- Edit docs/QA_GOVERNANCE.md to describe the current QA contract only. Remove slice-by-slice historical narrative and implementation diary; keep every rule, state, command contract, migration and rollback procedure and compatibility constraint that still applies. Keep the file's language and name.
- Every link and anchor into this file from the repository still resolves. Run the offline suite.

#### WI-DOCS-04 — ROADMAP.md: current milestone and future work only

Dependencies: none
Capabilities: development

Acceptance criteria:

- Remove every "Archived milestone" block and the sections that only narrate delivered work. Keep, in French, the delivered-versions summary, the persistent rules, Cycle 2 (PR #78), the approved backlog, the Updates cycle, the future work (P14, P15, P16, proposals to vote on), the Current milestone and the Next milestone (Updates, unchanged).
- Do not translate, do not move or delete any other file, keep the Current and Next milestone blocks byte for byte, and keep every link that points to an existing file. `aido validate` still reports the Current milestone as APPROVED. Run the offline suite.

#### WI-MEAS-01 — Measure what a worker receives

Dependencies: none
Capabilities: development

Acceptance criteria:

- Add a deterministic, offline inventory of the instruction sources a worker will receive, per backend and verified CLI version: the AIDO prompt blocks per phase, Ralph's injections (memories, tasks, skills, scratchpad, handoff), and the files the backend discovers natively (AGENTS.md, nested files, override files, CLAUDE.md, skills), with path, hash, size and loading condition. Distinguish available, discovered, injected and used; a trace is not proof of obedience. Record it with the execution.
- Report the cost of a real DEV A and DEV B phase on the non-paid NVIDIA workers: observed tokens when exposed, number and size of file reads, iterations, inactivity kills, duration. Attribute the cost to AIDO's prompt, Ralph's injections or the worker's exploration. Document the native compaction mechanisms of the backends and of Ralph, observe only.
- Fix only what this measurement proves, each with a test: bound Ralph's memory injection with its existing configuration keys; never inject AGENTS.md twice for a backend that discovers it. Other changes are listed, not made.
- Write the decision memo in docs/INSTRUCTIONS_CYCLE.md: figures, ranking of the cost sources, and whether the deferred work below is justified.

### QA

#### QA-MEAS-ENGINE — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- The deferred work: guide consolidation and factoring, worker environment isolation, behavioural benchmarks. They are decided from the memo, not scheduled.
- External context compressors, a ContextCompressionEngine, a SkillManager, RAG, any new framework.
- Starting Updates, M6, P14 or M5.

## Next milestone — Updates (updates-engine)

Status: DRAFT

### ID

updates-engine

### Objective

Let the engine verify and report available updates for AIDO Code, the engine, the Ollama runtime and installed Ollama models, with provenance, through one public `check_updates()`. Specification, data contract and decisions: docs/UPDATES_CYCLE.md. The engine produces the facts and AIDO Code only presents them. No automatic update, no LLM inference, no download, no paid call, cloud deferred. DRAFT until the operator approves the transition and the consumption of the workers; flipping this line to APPROVED is the activation.

### Acceptance criteria

- `OrchestratorEngine.check_updates()` returns a typed report with UPDATE_AVAILABLE, UP_TO_DATE, UNKNOWN or INCOMPATIBLE per subject, with source and observation time, and never raises for a network error.
- A changed Ollama digest is reported as a detected change, never as a confirmed newer version. Cache of 24 hours, explicit opt-out, short timeouts. Nothing is downloaded or installed.
- Existing independent DEV B, SHA-bound QA, governed Git, permissions and routing are unchanged. Historical state and delivery evidence are never rewritten.

### WorkItems

#### WI-UPD-01 — Types and version comparison

Dependencies: none
Capabilities: development

Acceptance criteria:

- Define UpdateStatus, ChangeEvidence, UpdateItem and UpdateReport as frozen dataclasses with validation: required fields, timezone-aware observed_at, and no UPDATE_AVAILABLE when the latest version is unknown.
- Pure deterministic version comparison (equal, lower, higher, pre-release, unparseable gives UNKNOWN) and pure state decision including INCOMPATIBLE from a supplied specifier. No I/O.
- Offline tests for the four states, pre-releases, missing or invalid specifier, and never UPDATE_AVAILABLE without a confirmed version.

#### WI-UPD-02 — GitHub Releases verification

Dependencies: WI-UPD-01
Capabilities: development

Acceptance criteria:

- Read releases/latest for AIDO Code and the engine with the existing bounded GET primitive, one attempt, short timeout, bounded response size. No token, no asset download.
- Degrade to UNKNOWN with a reason for offline, timeout, HTTP 403/429/404, invalid JSON and unparseable tag. Fill source_url and observed_at.
- Offline tests with a simulated transport for each case. No network in tests.

#### WI-UPD-03 — Ollama runtime and models

Dependencies: WI-UPD-01, WI-UPD-02
Capabilities: development

Acceptance criteria:

- First a bounded spike, without inference and without pulling any model, documents in docs/UPDATES_CYCLE.md whether the Ollama registry manifest gives a digest comparable to /api/tags. Without a reliable conclusion, limit the WorkItem to the runtime and keep models UNKNOWN.
- Runtime: installed version from /api/version of the configured endpoint, latest from the official Ollama releases. Models: reuse ProviderState.installed_digests, no second inventory. A different digest gives UNKNOWN with DIGEST_DIFFERS, an equal digest gives UP_TO_DATE, never UPDATE_AVAILABLE from a digest alone.
- No model pull, load or inference. Unreachable endpoint or absent model gives UNKNOWN. Offline tests for equal and different digest, registry unavailable, absent model and offline endpoint.

#### WI-UPD-04 — Public check_updates(), cache and opt-out

Dependencies: WI-UPD-02, WI-UPD-03
Capabilities: development

Acceptance criteria:

- Expose OrchestratorEngine.check_updates() returning an UpdateReport, never raising for network errors, and document it in the engine contract.
- Cache of 24 hours as an atomically written file in the engine state directory, no SQLite and no project write. An absent, stale, corrupt or unknown-schema cache is ignored without error.
- Opt-out through global configuration and an environment variable: no connection and enabled is False. Bounded global timeout, a slow subject never blocks the others.
- Offline tests for valid, stale and corrupt cache, opt-out, global timeout, each subject failing, and reuse by a future doctor command. Publish an engine release containing the API before the frontend work item starts.

### QA

#### QA-UPD-ENGINE — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- Cloud model and version checks, NVIDIA included.
- Any automatic update, installation or download.
- The AIDO Code notification and commands (WI-UPD-05, in the AIDO Code repository).

## Archived milestone OpenCode unrestricted

Delivered in engine v0.2.9 (PR #96) outside this project's governed flow: the persisted state never created this MVP, and no WorkItem was created afterwards to regularize it. Kept as the historical contract.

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
