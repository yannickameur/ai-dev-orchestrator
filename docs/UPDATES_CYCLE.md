# Cycle Updates — spécification gouvernée

**Statut : DRAFT, spécifié, non activé.** Ce document décrit le cycle sans le
démarrer. Aucun WorkItem n'est créé, aucun `Current milestone` n'est modifié.
Les conditions d'activation figurent en fin de document.

Dépôts : moteur (`WI-UPD-01` à `04`) et AIDO Code (`WI-UPD-05`, décrit dans le
`ROADMAP.md` de ce dépôt et ici pour le contrat). Versions de référence :
moteur v0.2.16, AIDO Code v0.2.10.

## Décisions validées

- Vérification au démarrage interactif, **activée par défaut**.
- Cache de 24 heures. Opt-out explicite. Délai court, sans bloquer le terminal.
- Aucune mise à jour automatique, aucune inférence LLM, aucun téléchargement
  (ni modèle, ni wheel), aucun appel payant.
- Silence complet en mode non interactif (`aido -p`, entrée non TTY).
- `aido version` et `/version` gagnent `--check`.
- Le moteur est seul propriétaire des vérifications. AIDO Code présente ce
  que le moteur renvoie et n'ouvre aucune connexion réseau pour cela.
- Cloud différé, NVIDIA inclus. M6 (`aido doctor`) réutilisera `check_updates()`.
- Un digest Ollama différent n'est **jamais** présenté comme une version plus
  récente : c'est une modification détectée, pas une mise à jour confirmée.

## Existant à réutiliser (pas de doublon)

| Besoin | Existant |
|---|---|
| Versions installées | `aido_code.version_info.format_versions` (`importlib.metadata`, sans réseau) |
| Inventaire Ollama installé/chargé et digests | `OllamaAdapter.probe()` (`/api/tags`, `/api/ps`), `ProviderState.installed_digests` |
| GET HTTP borné par un délai, sans thread bloquant | `ollama_adapter._default_http_get` |
| Instantané public typé | `ProviderSnapshot` et la famille `*Snapshot` d'`engine.py` |
| Dossier d'état | `ProjectConfig.project.state_dir` et l'état XDG du moteur |

À ne pas créer : second client HTTP, second inventaire de modèles, stockage SQLite.

## Contrat de données (moteur → CLI)

Dataclasses `frozen=True, slots=True`, comme les snapshots existants.

```text
UpdateStatus   = UPDATE_AVAILABLE | UP_TO_DATE | UNKNOWN | INCOMPATIBLE
ChangeEvidence = NONE | DIGEST_DIFFERS
Subject        = aido_code | engine | ollama_runtime | local_model

UpdateItem
  subject        : Subject
  name           : str            # "aido-code", "ai-dev-orchestrator", "ollama", "qwen3.5:4b"
  installed      : str | None     # version ou digest court observé
  latest         : str | None     # None si inconnu
  status         : UpdateStatus
  change         : ChangeEvidence # DIGEST_DIFFERS seulement pour local_model
  source_url     : str | None     # provenance officielle consultée
  observed_at    : datetime       # horodatage de l'observation ou du cache
  from_cache     : bool
  detail         : str | None     # raison courte : "timeout", "http 403", "version non comparable"

UpdateReport
  items          : tuple[UpdateItem, ...]
  checked_at     : datetime
  enabled        : bool           # False si désactivé : items vide
```

### États

| État | Condition |
|---|---|
| `UPDATE_AVAILABLE` | Une version strictement supérieure est confirmée par une source officielle et est comparable à l'installée. |
| `UP_TO_DATE` | La version installée est égale à la dernière version confirmée (ou supérieure : préversion locale). |
| `UNKNOWN` | Source indisponible, délai dépassé, réponse invalide, limite de débit, version non analysable, ou **digest différent sans ordre vérifiable** (alors `change = DIGEST_DIFFERS`). |
| `INCOMPATIBLE` | La dernière version confirmée sort de la plage déclarée par l'autre paquet installé (ex. dernier moteur hors de `ai-dev-orchestrator>=0.2.13,<0.3` d'AIDO Code). Jamais déduit sans plage lisible. |

Règles : une erreur ne lève jamais d'exception vers l'appelant. Un élément en
échec est `UNKNOWN` avec `detail`. Pour un modèle local au digest différent,
le texte affiché dit « modification détectée », jamais « mise à jour disponible ».

## Sources officielles

| Sujet | Source | Remarques |
|---|---|---|
| AIDO Code | GitHub Releases `yannickameur/aido-code`, `releases/latest` | Publication par GitHub Releases, pas PyPI. API publique, 60 requêtes/h sans authentification : le cache de 24 h la rend sans risque. Exclut brouillons et préversions. |
| Moteur | GitHub Releases `yannickameur/ai-dev-orchestrator`, `releases/latest` | Idem. |
| Runtime Ollama | Version installée via `/api/version` de l'endpoint configuré, dernière via GitHub Releases `ollama/ollama` | Sonde locale gratuite. |
| Modèles Ollama | Digest installé (`/api/tags`) comparé au manifeste du registre Ollama (en-têtes/manifeste uniquement, aucune couche) | **Endpoint de registre non garanti stable : spike obligatoire (voir WI-UPD-03).** Sans conclusion fiable, le sujet reste `UNKNOWN`. |
| Cloud (Anthropic, OpenAI, NVIDIA…) | **Différé** | Les listes de modèles exigent des clés ou des CLI authentifiées ; une sonde Claude consomme un appel payant. |

`INCOMPATIBLE` suppose que le moteur connaisse la plage d'AIDO Code. Le
frontend la lui transmet : son propre nom, sa version et sa plage moteur lue
dans ses métadonnées installées (`importlib.metadata`). Le moteur n'importe
jamais AIDO Code.

## Cache, opt-out, délais

- Cache JSON dans le dossier d'état du moteur (hors projet, hors SQLite), durée
  de vie 24 h, validé à la lecture. Un cache absent, périmé, corrompu ou d'un
  schéma inconnu est ignoré sans erreur.
- Opt-out : clé de configuration globale **et** variable d'environnement. Désactivé,
  aucune connexion n'est ouverte et `UpdateReport.enabled` vaut `False`.
- Délai court par requête (2 à 3 s) et délai global borné. Un seul essai, pas de
  reprise automatique.
- Vie privée : la vérification expose l'adresse IP à GitHub (et au registre
  Ollama pour les modèles). C'est le motif de l'opt-out.

## Notification au démarrage (AIDO Code)

- Interactif seulement : TTY en entrée et en sortie, TUI ou REPL. Jamais en
  `aido -p`, en entrée redirigée, ni pour `validate`, `status`, `run`, `init`.
- La vérification tourne sur un thread démon. Le terminal n'attend jamais son
  résultat. Au-delà du délai, rien ne s'affiche.
- Une seule ligne, uniquement pour `UPDATE_AVAILABLE` et `INCOMPATIBLE`, au plus
  une fois par version et par durée du cache. `UP_TO_DATE` et `UNKNOWN` restent
  silencieux au démarrage.
- `aido version --check` et `/version --check` affichent tous les éléments, y
  compris `UNKNOWN` avec sa raison et la provenance. Sans `--check`, ces
  commandes restent hors ligne comme aujourd'hui.

## WorkItems

Chaque WorkItem suit le flux gouverné : DEV A, DEV B indépendant, QA
déterministe liée au SHA, intégration Git gouvernée. Tests hors ligne, transport
HTTP simulé, aucune écriture dans les workers, permissions ou routage.

### WI-UPD-01 — Types et comparaison de versions

Dépôt : moteur. Dépendances : aucune. Capacités : development.

Critères d'acceptation :
- Définir `UpdateStatus`, `ChangeEvidence`, `UpdateItem`, `UpdateReport` et leur
  validation (champs requis, `observed_at` avec fuseau, `latest=None` ⇒ pas
  de `UPDATE_AVAILABLE`).
- Comparaison de versions déterministe (PEP 440 via une dépendance déjà présente
  ou une implémentation minimale si aucune ne l'est) : égale, inférieure,
  supérieure, préversion, version non analysable ⇒ `UNKNOWN`.
- Décision d'état pure, sans E/S : `UPDATE_AVAILABLE`, `UP_TO_DATE`, `UNKNOWN`,
  `INCOMPATIBLE` (plage lue depuis un spécificateur fourni).
- Tests : les quatre états, préversions, plage absente ou invalide, jamais
  `UPDATE_AVAILABLE` sans version confirmée.

### WI-UPD-02 — Vérification des GitHub Releases

Dépôt : moteur. Dépendances : WI-UPD-01. Capacités : development.

Critères d'acceptation :
- Récupérer `releases/latest` pour AIDO Code et le moteur via le GET borné existant.
- Délai court, un seul essai, taille de réponse bornée.
- Dégradation en `UNKNOWN` avec `detail` pour : hors ligne, délai dépassé, HTTP 403
  ou 429, 404, JSON invalide, tag non analysable.
- Provenance (`source_url`) et `observed_at` renseignés pour chaque élément.
- Aucune authentification, aucun jeton, aucun téléchargement d'asset.
- Tests avec transport simulé pour chaque cas ci-dessus. Aucun réseau en test.

### WI-UPD-03 — Runtime et modèles Ollama

Dépôt : moteur. Dépendances : WI-UPD-01, WI-UPD-02. Capacités : development.

Critères d'acceptation :
- **Spike borné d'abord** : établir par un essai manuel documenté si le manifeste du
  registre Ollama fournit un digest comparable à celui de `/api/tags`, et
  consigner le résultat (ou l'échec) dans ce document. Sans conclusion fiable,
  limiter le WorkItem au runtime et laisser les modèles `UNKNOWN`.
- Runtime : version via `/api/version` de l'endpoint configuré, dernière via
  GitHub Releases `ollama/ollama`.
- Modèles : exposer les digests de `ProviderState.installed_digests` dans le
  snapshot public sans second inventaire. Digest différent ⇒ `status = UNKNOWN`,
  `change = DIGEST_DIFFERS`. Digest égal ⇒ `UP_TO_DATE`. Jamais `UPDATE_AVAILABLE`
  fondé sur un digest seul.
- Aucun `ollama pull`, aucun chargement de modèle, aucun appel d'inférence. Endpoint
  injoignable ou modèle absent ⇒ `UNKNOWN`.
- Tests : digest égal, digest différent, registre indisponible, modèle absent,
  endpoint hors ligne, aucun appel modèle.

### WI-UPD-04 — API publique `check_updates()`, cache et désactivation

Dépôt : moteur. Dépendances : WI-UPD-02, WI-UPD-03. Capacités : development.

Critères d'acceptation :
- `OrchestratorEngine.check_updates(frontend=None)` renvoie un `UpdateReport`
  typé, ne lève jamais pour une erreur réseau, et est documenté dans
  `ENGINE_CONTRACT.md` d'AIDO Code (mise à jour de ce contrat côté frontend
  après publication).
- Cache de 24 h : lecture, écriture atomique, expiration, corruption ignorée,
  schéma inconnu ignoré. Pas de SQLite, pas d'écriture dans le projet.
- Opt-out par configuration globale et variable d'environnement : aucune
  connexion, `enabled = False`.
- Délai global borné ; un élément lent n'empêche pas les autres.
- Tests : cache valide, périmé, corrompu ; opt-out ; délai global ; chaque sujet
  en erreur ; aucune dépendance au réseau ; réutilisabilité par M6.
- Publication d'une version du moteur contenant l'API **avant** WI-UPD-05.

### WI-UPD-05 — Notifications et commandes AIDO Code

Dépôt : AIDO Code. Dépendances : WI-UPD-04 **publié** et exigé dans
`ai-dev-orchestrator>=…` de `pyproject.toml`. Capacités : development.

Critères d'acceptation :
- Au démarrage interactif, un thread démon appelle `check_updates()`. Aucune
  attente, aucune notification parasite.
- Aucune sortie en `-p`, en entrée non TTY, ni pour les commandes non
  interactives. Aucun appel réseau côté AIDO Code.
- Une ligne par version, uniquement pour `UPDATE_AVAILABLE` et `INCOMPATIBLE` ;
  libellé « modification détectée » pour `DIGEST_DIFFERS`.
- `aido version --check` et `/version --check` détaillent tous les éléments avec
  provenance et raison pour `UNKNOWN`. Sans `--check`, comportement actuel inchangé.
- Transmission au moteur du nom, de la version et de la plage moteur du frontend
  lue dans les métadonnées installées.
- Tests : TTY et non TTY, `-p`, désactivation, erreurs du moteur, rendu des
  quatre états, `--check` avec et sans résultat.

## Ordre et dépendances

```text
WI-UPD-01 → WI-UPD-02 → WI-UPD-03 → WI-UPD-04 → [publication moteur] → WI-UPD-05
```

Les WorkItems moteur 01 à 04 sont séquentiels. Le frontend n'est lancé qu'après
publication d'un moteur qui contient `check_updates()`, car la CI d'AIDO Code
installe le wheel moteur publié.

## Interactions

- **M6 (`aido doctor`)** : réutilise `check_updates()` comme une ligne de son
  rapport. Pas de seconde vérification.
- **P14 (consommation)** : aucun recouvrement. Les mises à jour ne passent pas
  par le `ExecutionStore`.
- **M5 (sortie structurée)** : `UpdateReport` sera sérialisable ; aucun format n'est
  figé ici.
- **Routage dynamique** : l'exposition des digests réutilise l'inventaire de #77,
  sans second inventaire.

## Risques et limites

- La limite de débit de GitHub sans jeton (60 requêtes/h) ; le cache la neutralise.
- Le registre Ollama n'offre pas d'API documentée stable : le digest peut changer
  sans que le modèle soit plus récent (republication, retour arrière).
- La vérification expose l'adresse IP aux services interrogés.
- Le cloud n'est pas couvert : listes de modèles authentifiées, sonde Claude payante.

## Transition et activation (audit du 2026-12-09)

**La transition ne demande ni clôture de MVP ni release.** Constats vérifiés :

- `ProjectRuntime.bootstrap()` crée le MVP et les WorkItems d'un nouvel
  identifiant de jalon, puis appelle `set_current_mvp`. Il ne lit jamais l'état
  des MVP précédents et ne réécrit rien d'historique. Simulé sur une copie de la
  base d'AIDO Code : l'ancien MVP, ses 61 WorkItems et leurs statuts restent
  identiques, le nouveau MVP est `planned`, le WorkItem `ready`.
- Les 19 MVP du projet `aido-code` sont tous `running`, de M1 à M4. Aucun MVP n'a
  jamais atteint `released` : `ReleaseManager.attempt_release` n'est appelé que
  par les tests, et aucune base de release n'existe dans le dossier d'état. Le
  statut `running` de `m4` n'est donc pas un échec de clôture mais l'état normal
  du produit. Clore `m4` seul serait incohérent et inutile.
- Les notions sont distinctes dans le moteur : WorkItem `completed`, MVP
  `released` (la porte de release interne, jamais câblée), release publiée
  (GitHub, absente du moteur), jalon clos (ROADMAP) et jalon activé
  (`bootstrap` à la prochaine ouverture).

La transition est donc une modification de `ROADMAP.md` : l'ancien bloc devient
`## Archived milestone …` (preuve conservée) et le nouveau `Current milestone`
est écrit en `Status: DRAFT`. `aido validate` l'accepte et `aido run` le refuse
proprement (« Current milestone is DRAFT. Not executable. », aucun fichier créé).
**L'activation est le passage de cette ligne à `Status: APPROVED`**, après
validation par l'opérateur.

À la date du 2026-12-09, le jalon `instructions-engine` (voir
[INSTRUCTIONS_CYCLE](INSTRUCTIONS_CYCLE.md)) précède celui-ci : `updates-engine`
reste intact sous `## Next milestone` et devient `Current milestone` quand
`instructions-engine` est terminé.

## Conditions d'activation

1. L'opérateur valide cette spécification et le passage à `APPROVED`, moteur
   d'abord. AIDO Code ne s'active qu'après publication du moteur contenant
   `check_updates()` (WI-UPD-04).
2. **Autorisation de consommation des workers.** DEV A et DEV B doivent être
   indépendants (modèles distincts). Avec la configuration actuelle, Vivi et
   Vidia utilisent le même modèle Nemotron : le moteur ne les laisse pas se
   relire et retomberait sur Claude ou Codex, qui sont payants. Il faut soit
   autoriser cette consommation, soit configurer un second modèle distinct.
3. La PR #78 (supervision, cycle 2) n'est **pas** une condition : elle touche
   `mvp_manager`, `ralph_execution_engine`, `project_config`, `project_runtime`,
   `execution_policy`, `posix_subprocess` et `stop_cause`, aucun fichier des
   WorkItems Updates, et elle suit son propre cycle (elle conflit avec `main` en
   quatre fichiers et devra être rebasée).
