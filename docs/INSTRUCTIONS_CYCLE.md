# Cycle Instructions — maîtrise du contexte des workers

**Statut : `instructions-measure` est le `Current milestone` du moteur, `APPROVED`.**
Il documente l'état actuel (WI-DOCS-01 à 04) puis mesure ce que reçoit un worker
(WI-MEAS-01). Le reste du cycle est **différé** : il se décide d'après la note de
décision de WI-MEAS-01. Le contrat des WorkItems est dans `ROADMAP.md`.
WI-INSTR-01 est livré en v0.2.17 (contexte du MVP transmis à chaque phase, ordre
d'autorité, refus d'un contexte trop long) ; voir
[PROJECT_CONFIG](PROJECT_CONFIG.md#what-a-development-worker-receives).

Le premier MVP `instructions-engine` est abandonné : WI-DOC-01 s'est arrêté en
`recovery_required` (deux itérations tuées par 300 s d'inactivité, tâche trop
grosse pour une phase), WI-INSTR-02 à 05 n'ont pas démarré. L'état persisté
n'est pas modifié ; le moteur ne relit pas les critères d'un WorkItem déjà
créé, d'où un nouveau MVP avec de nouveaux identifiants.

## Principe

Factoriser les instructions comme du code : DRY, KISS, YAGNI, REUSE FIRST,
responsabilité unique, composition, divulgation progressive. Deux niveaux, sans
appel LLM supplémentaire, sans compresseur externe, sans nouveau framework :

1. **À la source** (conception et maintenance des guides) : une source
   canonique par règle générique ; les guides spécialisés ne gardent que leurs
   compléments.
2. **À l'exécution** : les constructeurs de prompts existants composent les
   seuls blocs utiles à la phase et à la tâche. Dédupliquer seulement des blocs
   strictement identiques, de même portée et de même autorité. Deux phrases
   proches mais de portée ou de responsabilité différente restent toutes deux.
   Dédupliquer n'est pas supprimer une contrainte.

Les contrôles critiques (permissions, indépendance de DEV B, QA liée au SHA,
gouvernance Git) restent appliqués par le code, jamais par un texte.

## Mesures de départ (2026-12-09, estimation caractères / 4)

| Bloc | Caractères | Tokens |
|---|---|---|
| En-tête du contexte MVP (ordre d'autorité) | 729 | 182 |
| Règles d'exécution, commit, clôture (constantes) | 741 | 185 |
| `AGENTS.md` du moteur | 1872 | 468 |
| Guide DEV | 1014 | 254 |
| Guide REVIEW | 746 | 186 |
| Guides UX, UI, QA | 645, 619, 626 | 161, 155, 156 |
| Ligne `REUSE CONTEXT FIRST` (copiée dans 6 fichiers) | 149 | 37 par copie |

Un prompt DEV A avec guides chargés pèse environ 1,5 k tokens, dont l'objectif
et les critères du jalon (environ 400 tokens sur AIDO Code). Constats :

- **Le gain en tokens d'une factorisation des guides est faible** : environ 40
  à 100 tokens par phase, soit quelques pour cent du prompt statique, et moins
  encore d'une exécution entière dominée par les lectures et les appels d'outils.
  Son intérêt est la cohérence et la maintenance d'une source unique.
- **Les guides de rôle n'atteignent aujourd'hui aucun worker** : le chargement
  est conditionné par `Instruction scope:`, qu'aucun WorkItem actif ne déclare.
  Optimiser leur chargement d'exécution avant la décision sur `instruction_scope`
  serait optimiser du code qui ne tourne pas.
- **La redondance la plus coûteuse est à vérifier ailleurs** : un backend qui
  découvre `AGENTS.md` lui-même (Codex, OpenCode, à confirmer par version dans
  WI-MEAS-01) le recevrait deux fois si le moteur l'injectait aussi, soit 468
  tokens en double. S'y ajoutent `initial_prompt` de `aido.yaml`, qui répète
  REUSE FIRST, KISS, YAGNI déjà présents dans `AGENTS.md`.

Ordre de travail qui en découle : mesurer d'abord ce qui est chargé, découvert
et injecté, ainsi que le coût réel d'une phase (WI-MEAS-01), puis décider si la
factorisation, l'isolation des environnements et les benchmarks (travail différé)
valent leur coût.

## Résultats de la mesure — WI-MEAS-01 (note de décision)

### Méthode

Inventaire déterministe et hors ligne (`src/orchestrator/instruction_inventory.py`,
aucun worker lancé, aucune inférence) : pour chaque backend et chaque phase
(`dev_a`, `dev_b`), les blocs du prompt AIDO, les injections Ralph (mémoires,
tâches, skills, scratchpad, handoff) et les fichiers découverts nativement
(`AGENTS.md`, fichiers imbriqués, `CLAUDE.md`, skills) avec chemin, hachage
SHA-256, taille en caractères, tokens estimés (≈ 4 caractères/token), condition
de chargement et statut (`available` / `discovered` / `injected` / `used`).
Un trace n'est pas une preuve d'obéissance. L'inventaire est enregistré avec
l'exécution (`scripts/measure_instruction_cost.py`, export JSON conjoint aux
résultats de run). Les versions CLI sont enregistrées avec l'inventaire.

### Figures mesurées (dépôt actuel, 2026-12-09)

| Backend | Phase | Sources | Caracts | Tokens | Injecté (ch/tok) | Découvert (ch/tok) | Disponible |
|---|---|---|---|---|---|---|---|
| codex | dev_a | 10 | 3 722 | 931 | 1 850 / 463 | 1 872 / 468 | 2 |
| codex | dev_b | 10 | 3 935 | 984 | 2 063 / 516 | 1 872 / 468 | 2 |
| opencode | dev_a | 8 | 3 722 | 931 | 1 850 / 463 | 1 872 / 468 | 0 |
| opencode | dev_b | 8 | 3 935 | 984 | 2 063 / 516 | 1 872 / 468 | 0 |
| claude_code | dev_a | 9 | 3 722 | 931 | 1 850 / 463 | 1 872 / 468 | 1 |
| claude_code | dev_b | 9 | 3 935 | 984 | 2 063 / 516 | 1 872 / 468 | 1 |
| ollama | dev_a | 8 | 3 722 | 931 | 1 850 / 463 | 1 872 / 468 | 0 |
| ollama | dev_b | 8 | 3 935 | 984 | 2 063 / 516 | 1 872 / 468 | 0 |
| vibe | dev_a | 8 | 3 722 | 931 | 1 850 / 463 | 1 872 / 468 | 0 |
| vibe | dev_b | 8 | 3 935 | 984 | 2 063 / 516 | 1 872 / 468 | 0 |
| gravity | dev_a | 8 | 3 722 | 931 | 1 850 / 463 | 1 872 / 468 | 0 |
| gravity | dev_b | 8 | 3 935 | 984 | 2 063 / 516 | 1 872 / 468 | 0 |

Les injections Ralph ont une taille dynamique (dépendent du magasin de mémoires
et du budget de prime ; rapportées à vide ici). Références sur disque :
`.ralph/agent/memories.md` 16 337 octets, `tasks.jsonl` 28 519 octets,
`handoff.md` 4 830 octets, `scratchpad.md` 0 octet.

### Coût réel observé (workers NVIDIA non payés, base de sessions OpenCode)

Mesures réelles, lues en lecture seule dans la base de sessions d'OpenCode
(`~/.local/share/opencode/opencode.db`, tables `session_v2` et
`session_message`), pour les exécutions du 9 décembre 2026 avec Vidia
(Nemotron 3 Ultra) et Vivi (Nemotron 3.5 Super). La première version de cette
note déclarait le coût « indisponible » ; c'était faux, ces données existent.

| Mesure | Valeur |
|---|---|
| Sessions de travail analysées (≥ 15 tours) | 32 |
| Tours d'appels d'outils | 880 |
| Entrée totale relue (cache + non cache) | 66,2 M tokens |
| Coût facturé cumulé (champ `cost`) | 0 |
| Contexte au premier tour (médiane, 42 sessions) | 20,6 k tokens |
| Contexte en fin de session | 85 k à 130 k tokens |
| Durée d'un tour | quelques secondes ; jusqu'à 2 min pour une longue génération |

Tokens uniques et lectures répétées sont deux choses distinctes. Sur un premier
jeu de 19 sessions : 3,5 M de tokens d'entrée non cachée et 0,11 M de sortie,
contre 33,0 M lus dans le cache. Chaque tour relit tout l'historique : le coût
vient du nombre de tours multiplié par un contexte qui grossit, pas de la taille
d'un prompt isolé.

### Composition du contexte initial (mesurée, médiane de 42 sessions)

Le premier message utilisateur est lisible dans `session_message`. Médiane :
48 571 caractères, soit environ 12 100 tokens (estimation à 4 caractères par
token).

| Part du premier tour (~20,6 k tokens) | Tokens | Nature |
|---|---|---|
| Injections de Ralph avant le contexte du projet | ≈ 7 200 | mémoires (`.ralph/agent/memories.md`, ≈ 16 Ko), guides de commandes `ralph memory` et `ralph task` ; le bloc « Memory Commands » apparaît **deux fois** dans le prompt |
| Reste du prompt (consignes AIDO, objectif, événements, workflow) | ≈ 4 900 | prompt de phase de ce moteur et échafaudage de Ralph |
| Système et outils d'OpenCode | ≈ 8 500 | obtenu par soustraction, **estimation** : non lisible directement |

Part du coût imputable : le contexte initial est relu à chaque tour et représente
27 % de l'entrée totale relue sur les 32 sessions (880 tours). Les injections de
Ralph seules en représentent environ 10 %, les mémoires seules environ 5 %
(calcul sur la médiane de 7,2 k et 4,1 k tokens).

Un fichier `tasks.jsonl` de 28 Ko persiste dans `.ralph/agent/` d'un WorkItem à
l'autre. Le prompt n'en embarque pas la liste (il cite seulement la commande) :
l'effet éventuel est indirect, par exploration du worker. Mesuré : le prompt
cite un identifiant de WorkItem dans 11 sessions sur 42 ; je n'ai pas vérifié
s'il s'agit d'un autre WorkItem que celui exécuté (non établi).

**Correction appliquée :** À la préparation fraîche d'un WorkItem
uniquement (`GitGovernanceService.prepare_work_item` quand aucun enregistrement
n'existe), le fichier `.ralph/agent/tasks.jsonl` existant est déplacé vers
`.ralph/agent/archive/<work_item_id>-<UTC timestamp>.jsonl`. L'archive n'est
jamais supprimée. Les reprises et récupérations du même WorkItem (via
`reconcile`) conservent leur liste de tâches, assurant la continuité entre
itérations à contexte frais. Si le déplacement échoue, la préparation refuse de
démarrer avec un message clair (`GitGovernanceError`). Les mémoires, le
scratchpad, les skills et tous les timeouts restent inchangés.

### Ce que cet inventaire statique ne voit pas

L'inventaire de ce module ne compte que les blocs AIDO et les fichiers
découverts nativement (≈ 1 000 tokens par phase). Il rapporte les injections
Ralph « à vide » (0 caractère) alors qu'elles pèsent environ 7 200 tokens dans
les exécutions réelles, et il ne peut pas voir le prompt système ni les
définitions d'outils du backend. Il ne suffit donc pas à ordonner les sources
de coût.

### Attribution du coût

1. Nombre de tours et résultats d'outils accumulés : le contexte passe de 21 k
   à 85–130 k tokens (mesuré).
2. Contexte initial relu à chaque tour : 27 % de l'entrée (mesuré), dont
   Ralph ≈ 10 % (mesuré sur la médiane), système et outils OpenCode ≈ 40 % du
   premier tour (estimation).
3. Prompt AIDO de phase : environ un quart du premier tour (estimation).

### Corrections vérifiées (chacune couverte par un test)

- L'injection mémoire de Ralph est bornée par ses clés de configuration
  existantes sur la route Ollama via Codex uniquement (`skills`, `tasks`,
  `memories` désactivés ; test
  `test_ollama_codex_route_is_explicit_in_both_ralph_configs`). **Pas de
  correction sur la route NVIDIA/OpenCode** : voir la décision.
- Le moteur n'injecte pas `AGENTS.md` : un backend qui le découvre le reçoit
  une fois, statut `discovered` (test `TestNoDoubleAgentsMdInjection`).
  Conséquence de l'étude de contexte : le bloc « Memory Commands » de Ralph est
  en revanche présent deux fois (mesuré, cause non encore établie : prompt de
  Ralph ou configuration).

### Décision

La première version concluait que le travail différé n'était pas justifié, sur
la seule base de ≈ 1 000 tokens de contexte statique. Cette conclusion est
retirée : elle ignorait les injections de Ralph, le système et les outils du
backend. Avec les mesures réelles :

- WI-INSTR-03 (factorisation des guides) reste peu justifiée : `AGENTS.md`
  pèse environ 470 tokens par phase (mesuré par l'inventaire).
- Le levier mesurable est ailleurs : l'injection mémoire et les guides de
  commandes de Ralph (≈ 7 200 tokens par tour, relus à chaque tour, ≈ 10 % de
  l'entrée), puis le nombre de tours. Une route NVIDIA/OpenCode avec
  `memories`, `tasks` et `skills` désactivés dans la configuration Ralph, avec
  les clés existantes, supprimerait environ 10 % de l'entrée relue
  (**hypothèse** : le gain réel n'a pas été mesuré en exécution).
- WI-INSTR-04 et WI-INSTR-05 restent différés. Aucun compresseur, SkillManager
  ni gestionnaire de contexte n'est justifié par ces mesures.

## Prompt composé par Ralph 2.12.0 (mesuré hors ligne)

Mesures faites avec Ralph 2.12.0 et un backend qui capture le prompt sans appeler de modèle
(`src/orchestrator/capture_prompt_bridge.py`, `tests/test_prompt_composition.py`, ignoré
automatiquement si le binaire n'est pas en 2.12.x). Pour un prompt AIDO de 5 177 caractères, la
configuration de référence compose 52 647 caractères :

| Section | Caractères |
|---|---|
| Mémoires (34 entrées) | 16 500 |
| Prompt AIDO, présent trois fois (objectif, événement, rappel final) | 15 500 |
| Skill commun `ralph-tools` | 5 500 |
| Skill `ralph-tools-memories` (en grande partie une répétition du skill commun) | 4 900 |
| Orientation et gestion d'état | 4 400 |
| Skill `ralph-tools-tasks` | 2 600 |
| Reste | environ 3 200 |

Leviers de configuration vérifiés : `memories.enabled`, `tasks.enabled`, `skills.enabled`,
`skills.overrides.<nom>.enabled: false` (retire un seul skill ; `auto_inject: false` est sans effet)
et `memories.budget`, exprimé en tokens, qui garde les entrées dans l'ordre de Ralph et non les plus
récentes d'abord. Aucune clé ne retire les copies supplémentaires du prompt AIDO.

Aucun tokenizer hors ligne n'existe pour les modèles NVIDIA. Le ratio d'environ 3,58 caractères par
token vient de deux premiers tours mesurés (18 205 tokens pour 52 647 caractères, 11 810 pour
29 723) : tout chiffre en tokens déduit de ce ratio est une estimation.

## Dépendances

WI-DOCS-01 à 04 et WI-MEAS-01 sont indépendants. Un WorkItem du moteur ne
modifie pas le dépôt AIDO Code, dont WI-DOC-02 (documentation) relève du jalon
`instructions-frontend`.

## Travail différé (à décider d'après la note de WI-MEAS-01)

Critères conservés tels que validés. Ordre si la note les justifie :
WI-INSTR-03 puis WI-INSTR-04 (indépendants), puis WI-INSTR-05. Ils s'écriraient
alors dans un nouveau jalon, avec de nouveaux identifiants. La décision sur
`instruction_scope` et la double découverte d'`AGENTS.md` sont déjà couvertes par
la mesure de WI-MEAS-01.

### WI-INSTR-03 — Guide consolidation and deterministic factoring

Dépendance : mesure de WI-MEAS-01

Acceptance criteria:

- Review the relevance of each guide, not only its location. Define a common base, specific instructions for DEV A, DEV B and DEV FIX, and specialized guides (UX, UI) loaded only when the task needs them. Each generic rule (REUSE CONTEXT FIRST, KISS, YAGNI, TDD, security) has one canonical source, shipped with the engine; specialized guides keep only their role-specific complements.
- Deterministic deduplication only: remove strictly identical blocks of the same scope and authority, load each block once, read a resource once per SHA. Similar sentences with different responsibility or scope are kept. Deduplication never removes a negation, an operator constraint, a provenance or an acceptance criterion.
- Measure the context of each phase before and after, with the real prompt builders. Tests prove full conservation of the protected constraints.
- Packaging test outside the checkout: the wheel carries the guides and injects no development instruction of this repository into a third-party project.
- Reasoned decision on instruction_scope: keep it only where a use is demonstrated, otherwise remove it while keeping historical WorkItems readable. Document the limits of the WI-INSTR-01 guards (characters rather than tokens, model windows, several responsibilities assembled in mvp.objective) without changing them before measurement.

### WI-INSTR-04 — Progressive control of worker environments

Dépendance : mesure de WI-MEAS-01

Acceptance criteria:

- Inventory the skills, MCP servers, plugins and instructions reachable by each backend. Opt-in, testable and reversible isolation using each backend's native mechanism; keep authentication, subscriptions and authorized capabilities. A different HOME is not a security boundary.
- A mandatory skill that is absent is refused before launch, an optional one is not blocking, and a skill is never reported as used because it is present. Bounded trial per backend before any decision.

### WI-INSTR-05 — Measure the real effect

Dépendance : WI-INSTR-03 et WI-INSTR-04

Acceptance criteria:

- Comparative protocol over three configurations: reference, optimized guides, optimized guides with specialized skills. Measures: functional success, defects detected, observable tokens, duration, tool calls, failures and resumes.
- Discriminating tasks whose result cannot be obtained by reading another copy of the instruction in the workspace. Decision on skills.enabled taken on measurements. Fix the Ralph 2.10.1 comment.
- The consumption budget is approved by the operator before any real call that needs authorization.

## Limites connues des garde-fous de WI-INSTR-01

Conservés tels quels jusqu'à mesure, sans troncature destructive :

- les tailles (8000 et 4000 caractères) sont en caractères, pas en tokens ;
- les fenêtres de contexte diffèrent selon les modèles ;
- `mvp.objective` assemble des responsabilités différentes (règles du projet,
  objectif du jalon, chemins des sources) que le moteur ne distingue pas.

Ne pas multiplier les abstractions pour un problème encore rare : un contexte
au-delà de la limite est refusé avec un message explicite. Les projets réels
mesurent environ 1000 caractères (objectif) et 700 (critères).

## Protocole de mesure de la factorisation (WI-INSTR-03)

Déterministe, hors ligne, sans appel de worker :

1. **Avant** : construire, avec les constructeurs réels, le prompt de chaque
   phase (DEV A, DEV B, DEV FIX) pour un WorkItem de référence de chaque projet
   (moteur, AIDO Code), avec et sans guides chargés. Enregistrer caractères et
   tokens par bloc et par phase.
2. **Factoriser** les guides et le chargement.
3. **Après** : rejouer la même construction, comparer bloc à bloc.
4. **Conservation** : un fichier de données liste les règles protégées
   (négations, contraintes opérateur, provenance, critères, règles de sécurité
   et de gouvernance). Un test vérifie que chaque règle protégée figure dans
   chaque prompt composé où elle s'appliquait avant. Une règle absente fait
   échouer le test, quelle que soit l'économie de tokens.
5. **Packaging** : installer la wheel hors du dépôt, vérifier que les guides
   sont trouvés et qu'aucune instruction de développement du dépôt n'est
   injectée dans un projet tiers.

Critère de décision : garder la factorisation si la conservation est totale et
si la source canonique est unique. Le gain en tokens est rapporté, pas exigé.

## Protocole de mesure du comportement (WI-INSTR-05)

Trois configurations sur les mêmes tâches, modèles et critères de QA :
référence, guides optimisés, guides optimisés avec skills spécialisés.

- **Tâches discriminantes** : le résultat ne s'obtient pas en lisant une autre
  copie de la consigne dans le workspace (la recette de WI-INSTR-01 n'était pas
  discriminante pour cette raison). Exemples : une règle absente du workspace
  et fournie seulement par le contexte transmis ; un défaut introduit dans un
  diff que DEV B doit trouver ; une contrainte négative à ne pas violer.
- **Mesures** : réussite fonctionnelle, défauts détectés, tokens observables
  (entrée et sortie, si le backend les expose), durée, appels d'outils, échecs
  et reprises. Plusieurs répétitions par cellule : un seul essai ne conclut pas.
- **Isolation** : registre de workers dédié à l'essai, sans modifier le
  registre de l'opérateur ; aucun skill ni guide personnel ajouté à l'insu de
  l'essai.

### Budget de consommation (à valider avant tout appel autorisé)

Formule : `runs = tâches × configurations × répétitions × backends`. Proposition
de départ : 3 tâches × 3 configurations × 3 répétitions = 27 runs par backend.

| Étape | Backend | Coût | Autorisation |
|---|---|---|---|
| A | OpenCode NVIDIA (Vivi), Ollama local | quota NVIDIA, électricité locale | non payant, à confirmer |
| B | Claude Code | quota d'abonnement, à estimer à partir de A | requise |
| C | Codex | quota d'abonnement, à estimer à partir de A | requise |

Faire A d'abord. Les étapes B et C ne sont lancées qu'avec un plafond de runs
et de tokens approuvé par l'opérateur et selon ce que A a montré.

## Compaction native

Les backends et Ralph ont chacun leurs mécanismes de compaction de contexte.
WI-MEAS-01 les documente. Ni modification ni activation systématique dans ce
cycle. Toute intégration future d'un outil externe de compression exige un
audit de sécurité préalable.

## Conditions d'exécution

L'approbation du plan (`Status: APPROVED`) n'exige aucun worker. L'exécution
d'un WorkItem exige une paire indépendante : DEV A et DEV B ont des modèles
distincts, jugés sur le modèle réellement exécuté.

- **Paire utilisée :** Vidia sur `nvidia/nvidia/nemotron-3-ultra-550b-a55b` et
  Vivi sur `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, fournisseur NVIDIA,
  backend OpenCode, non payants.
- **Registre :** un `workers.yaml` isolé dans un `XDG_CONFIG_HOME` temporaire,
  qui ne contient que ces deux workers. Le registre global de l'opérateur n'est
  jamais modifié, et `aido.yaml` ne déclare aucun worker (contrat du frontend).
  Les workers Claude et Codex, payants, restent hors de l'exécution.
- **Un WorkItem à la fois** : le pilotage appelle l'API publique avec
  `max_cycles=1`, pour contrôler chaque WorkItem avant le suivant.
- **Intégration Git :** la fusion gouvernée avance `main` en local. Chaque
  incrément est poussé sur une branche dédiée, passe par une PR et la CI, puis
  est fusionné en squash ; `main` local est ensuite réaligné sur `origin/main`
  après vérification que les arbres sont identiques. Les commits gouvernés
  restent atteignables par leur branche et leur tag `feature/<wi>/done`.
- Les WorkItems du moteur s'exécutent dans le moteur, WI-DOC-02 dans AIDO Code.
