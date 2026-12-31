# ROADMAP — AI Dev Orchestrator

Seule la section `## Current milestone` est un contrat exécutable. Toutes les
autres sections sont du plan : elles ne créent aucun WorkItem. Git et les tags
conservent l'historique.

## État des versions

| Moteur | AIDO Code associé | Contenu | État |
|---|---|---|---|
| 0.2.22 | 0.2.13 | `reconcile` (0.2.21), `cancel` (0.2.22) | Publié (release GitHub) |
| 0.2.23 | 0.2.14 | Budget DEV paramétrable : 900 s, puis au plus 2 × 300 s sur progression nouvelle | Sur `main` local, ni poussé ni publié |
| 0.2.24 | 0.2.15 | QA par étape `workitem`, `post_merge`, `release` ([contrat](docs/QA_GOVERNANCE.md#delivery-stages-and-campaigns)) | Publié (release GitHub) |
| 0.2.25 | 0.2.16 | Cause d'un contrôle non passé, repli sur refus de quota Codex, `TMPDIR` privé, verdict par maquette, `check_updates()` | Publié (release GitHub) |
| 0.2.26 | 0.2.16 | Codex n'est plus relancé par Ralph après 300 s sans affichage, TDD solo dans chaque phase de développement, lanceur `scripts/run_recipe.py`, sources d'icônes dans les guides UI/UX | Publié (release GitHub) |
| 0.2.27 | 0.2.17 | Entrée standard des workers et des contrôles toujours fermée : Codex ne reste plus bloqué au démarrage selon la façon de lancer AIDO | Publié (release GitHub) |
| 0.2.28 | 0.2.18 | Toute reprise (revue, attente de quota, QA seule) se place d'abord sur la branche du WorkItem ; `reopen` accepte un lot resté en cours après une exécution refusée ; approbation d'un changement exact de test protégé ; ping du modèle NVIDIA avant de lui confier un travail | Publié (release GitHub) |

La paire 0.2.25 / 0.2.16 contient les trois lignes précédentes.

Acquis du moteur : exécution et reprise gouvernées, sélection des workers par
capacité et disponibilité, attente durable d'un quota dont le reset est annoncé
par la sonde, revue DEV B indépendante jugée sur le modèle réellement exécuté, QA
déterministe liée au SHA, intégration Git confirmée avant clôture, contexte du
jalon transmis à chaque phase, guides de rôle chargés par `Instruction scope:`,
admission des modèles locaux par profil qualifié, échéance d'inactivité bornée.
Depuis 0.2.25 : [cause d'un contrôle non passé](docs/QA_GOVERNANCE.md#cause-of-a-check-that-did-not-pass)
conservée et transmise au DEV FIX, repli après un
[refus de quota](docs/ENGINE_EVENTS.md#quota-refusal-during-an-execution),
[`TMPDIR` privé](docs/PROJECT_CONFIG.md#private-tmpdir) par exécution et
[signalement des mises à jour](docs/UPDATES_CYCLE.md).

- [Releases](https://github.com/yannickameur/ai-dev-orchestrator/releases)
  · [Preuves P2](docs/P2_ACCEPTANCE.json)

## Règles et état persistant

- REUSE FIRST, KISS, YAGNI. Le moteur décide et AIDO Code affiche les résultats
  via le contrat existant. Une seule couche d'orchestration. HA-AI reste hors
  périmètre.
- Un changement du moteur part d'un défaut constaté, reproductible et non
  résoluble dans le projet cible.
- Le déblocage manuel (Git, livraison) reste une voie de secours autorisée ;
  `reconcile_delivery` et `cancel_work_item` rétablissent ensuite un état
  cohérent.
- Aucun gate requis n'est contourné ; un contrôle encore valide n'est pas refait
  sans motif.
- SQLite conserve ce qu'il faut pour reprendre au bon point et prouver les
  décisions : états, attentes, exécutions, passations, revue, QA et SHA. Les
  états des jalons antérieurs sont inertes et ne sont pas réécrits.

## Lots proposés

Aucun lot n'est activé. L'activation demande la validation du PO, le passage du
lot en `## Current milestone`, puis `Status: APPROVED`.

| Priorité | Lot | Nature | Dépôts | Dépend de |
|---|---|---|---|---|
| P2 | `phase-metrics` — durée et consommation par phase | code | moteur, puis AIDO Code | aucune |

`qa-evidence`, `quota-failover`, `exec-tmp-isolation`, `ui-acceptance` et
`updates-engine` sont livrés en 0.2.25, réalisés hors cycle AIDO. Restent à
confirmer ou à traiter sur besoin constaté :

- `ui-acceptance` : la règle n'a été vérifiée que hors ligne (le guide de revue
  et les critères parviennent à DEV B). Le prochain lot d'écran réel doit
  confirmer que chaque référence est ouverte, que le verdict par écran figure au
  compte rendu et qu'un écart bloquant est refusé. Reprendre le moteur seulement
  si cela ne suffit pas.
- `quota-failover` : seul le refus Codex est reconnu. Un autre backend demande
  d'abord une fixture réelle anonymisée.
- `exec-tmp-isolation` : un processus passé dans une autre session (`setsid`)
  n'est pas terminé, et les fichiers temporaires antérieurs ne sont pas nettoyés.
- Updates : la comparaison d'empreintes des modèles Ollama repose sur un
  comportement non documenté du registre.

## Current milestone

Status: DRAFT

### ID

phase-metrics

### Objective

Lot P2, reste de P14. `execution_times()` donne le temps d'exécution IA par fournisseur ; l'opérateur doit voir par WorkItem le temps écoulé en DEV A, DEV B, DEV FIX, QA et attente, pour régler budgets et découpage sur des mesures.

### Acceptance criteria

- Un instantané public typé donne la durée par WorkItem et par phase ; une métrique non fournie reste `UNKNOWN`.
- Aucune influence sur la sélection des workers ni sur le verdict QA.
- Tests hors ligne avec et sans tokens. Les événements et stores existants sont réutilisés.

### WorkItems

#### WI-PHASE-01 — Instantané des durées par phase

Dependencies: none
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Tests avec des exécutions DEV A, DEV B, DEV FIX, des runs QA et une attente : chaque durée est attribuée à sa phase, une donnée absente reste `UNKNOWN`.
- Lecture seule : aucun schéma nouveau sans nécessité démontrée, aucune écriture pendant `status`.

### QA

#### QA-ENGINE — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- Affichage dans AIDO Code (lot frontend ultérieur), coûts monétaires et optimisation automatique.

## Prochain lot proposé — M6 Doctor

Status: DRAFT (non exécutable).

Objectif : établir la santé de l'installation, des workers et du projet, en lecture seule, sans lancer de modèle ni réparer automatiquement. Les sondes des fournisseurs sont facultatives et explicitement demandées ; les résultats non observés restent `UNKNOWN`.

Spécification et critères testables : [docs/DOCTOR_SPEC.md](docs/DOCTOR_SPEC.md).

- WI-DOC-01 : rapport typé et diagnostics locaux, moteur.
- WI-DOC-02 : sondes facultatives et projet courant, moteur.
- WI-DOC-03 : commande et rendu, AIDO Code, après publication de l'API moteur.

Ce lot n'est pas activé et ne remplace pas `phase-metrics` dans le `## Current milestone`. Il nécessite une validation explicite avant développement.

## Backlog différé

Ces sujets gardent leurs exigences ; aucun n'est prêt à être activé.

### Supervision et budget DEV

Le budget DEV (0.2.23) remplace la proposition de supervision par progression Git
([#128](https://github.com/yannickameur/ai-dev-orchestrator/issues/128), fermée).
Aucun changement de délai sans mesure ni recette ; un battement de cœur ne vaut
pas progression. Des phases longues et actives atteignent le plafond de 1500 s :
ajuster d'abord `execution.dev_budget` dans le projet ou découper le WorkItem.
Le budget de reprise d'un WorkItem est commun à DEV A, DEV FIX et DEV B ; le
revoir seulement si le cas se reproduit depuis que les refus de quota ne le
consomment plus (0.2.25).

### QA

- Distinguer une régression du WorkItem, un diagnostic préexistant et une preuve
  de recette manquante ; préférer une règle dans le projet cible. Ne jamais
  ignorer une nouvelle erreur.
- Un échec d'environnement va aujourd'hui au DEV FIX et compte dans les cycles
  QA. Réévaluer sur usage, maintenant que la cause est transmise (0.2.25).
- Suites possibles, sur usage réel : consigner une recette manuelle ciblée liée
  au SHA, transmettre à DEV B un compte rendu de DEV A, inclure une identité
  d'environnement dans la réutilisation des résultats.

### Contexte et coût des workers

Base mesurée : [INSTRUCTIONS_CYCLE](docs/INSTRUCTIONS_CYCLE.md).

- Hypothèse à mesurer : désactiver `memories`, `tasks` et `skills` de Ralph sur
  la route NVIDIA/OpenCode réduirait l'entrée relue d'environ 10 %.
- Factorisation des guides, isolation des environnements de workers et bancs de
  comportement (WI-INSTR-03 à 05) restent différés.
- Évaluer séparément Ponytail, Token Skill / compression de contexte et
  Graphify, contre les fonctions natives de Codex, Ralph et des fournisseurs, sur
  les mêmes tâches, modèles et critères de QA, avec tokens d'entrée et de sortie
  mesurés. Aucune installation globale ni injection permanente.

### Modèles locaux : qualification et budget mémoire dynamique

L'admission par profil qualifié est livrée (v0.2.5) ; sans profil qualifié, un
worker local n'est jamais admis et ne sert pas de repli. Le remplacement du
garde-fou fixe de 6 Gio par un budget dynamique n'est pas qualifié sur Jarvis.
Exigences conservées :

- Calculer le budget sur l'hôte qui exécute Ollama : plus petite marge entre
  `MemAvailable` et les limites cgroup applicables, moins une réserve système
  adaptative justifiée, avec plancher validé ; sans double déduction, borne basse
  zéro, le swap n'augmentant jamais le budget.
- Estimer le besoin complet avant chargement (poids et quantification, contexte
  et cache KV, buffers du runner, modèles auxiliaires, outils). Dépassement :
  INELIGIBLE ; donnée manquante ou périmée : UNKNOWN. Endpoint distant : sa
  propre télémétrie. Aucun plafond fixe en Gio ni seuil fondé sur la taille.
- En pression dangereuse (swap, pression mémoire, cgroup), arrêter proprement,
  enregistrer un échec et reprendre par le repli cloud autorisé. Gros modèles
  séquentiels. Après un refus, ne pas répéter à conditions inchangées.
- Qualification : processus Ollama jetable, une inférence, un modèle, contexte
  4096, batch 128, seuils d'arrêt préparés avant ; comparer besoin estimé et pic
  observé, vérifier refus, arrêt et repli. HA-AI, service Ollama partagé, GPU
  global et protections OOM restent intacts.

### Autres sujets approuvés

- **P15 — Optimisation de prompts** (approuvée pour étude) : dépend de
  `phase-metrics` ; MESURER → IDENTIFIER → DATASET → OPTIMISER → QA → COMPARER →
  DÉCISION HUMAINE ; jamais de modification automatique en production.
- **P16 — Revue de simplification** (approuvée pour revue) :
  `Project.current_mvp_id` (compatibilité SQLite et API à analyser) ; empreinte
  d'environnement QA non Python rejetée sans besoin réel.

### Diagnostic de santé (`aido doctor`)

Commande non implémentée, à voter. Le moteur fournit les faits de santé
réutilisables par l'interface : versions et compatibilité, registre et
éligibilité des workers, états des fournisseurs et quotas observables, état du
projet et de Git, prérequis QA et permissions. Les valeurs non vérifiées restent
`UNKNOWN`. Les sondes réseau doivent être explicitement demandées, bornées et
ne déclencher aucun appel modèle payant implicitement. Aucun correctif, test QA,
changement Git ou changement d'état n'est exécuté par `doctor`.

AIDO Code affiche ces faits via les API publiques du moteur, sans dupliquer
les sondes ; `check_updates()` reste la source unique des mises à jour.
Le contrat proposé est dans la référence CLI du dépôt AIDO Code.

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

Aucun WorkItem n'est créé pour une proposition `À VOTER` sans vote explicite.
