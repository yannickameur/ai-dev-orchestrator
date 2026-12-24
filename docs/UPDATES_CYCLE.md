# Cycle Updates — spécification gouvernée

**Statut : implémenté, réalisé hors cycle AIDO** (moteur 0.2.25, AIDO Code
0.2.16). Moteur : `src/orchestrator/updates.py`, exposé par
`OrchestratorEngine.check_updates()`. Présentation : dépôt AIDO Code.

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
| Modèles Ollama | Digest installé (`/api/tags`) comparé au SHA-256 du manifeste `registry.ollama.ai/v2/<espace>/<modèle>/manifests/<tag>` (manifeste seul, aucune couche) | Endpoint sans stabilité garantie (voir « Spike du registre »). Noms d'un autre hôte (`hf.co/…`) et modèles `cloud` : `UNKNOWN`, sans requête. |
| Cloud (Anthropic, OpenAI, NVIDIA…) | **Différé** | Les listes de modèles exigent des clés ou des CLI authentifiées ; une sonde Claude consomme un appel payant. |

`INCOMPATIBLE` suppose que le moteur connaisse la plage d'AIDO Code. Le
frontend la lui transmet : son propre nom, sa version et sa plage moteur lue
dans ses métadonnées installées (`importlib.metadata`). Le moteur n'importe
jamais AIDO Code.

## Cache, opt-out, délais

- Cache JSON dans le dossier d'état du moteur (hors projet, hors SQLite), durée
  de vie 24 h, validé à la lecture. Un cache absent, périmé, corrompu ou d'un
  schéma inconnu est ignoré sans erreur.
- Fichier : `~/.local/state/ai-dev-orchestrator/updates.json`. Il ne garde que
  les faits distants (dernière version, empreinte du registre, réponse 404) ; les
  versions installées sont relues à chaque fois, donc une mise à jour appliquée
  est vue aussitôt. Un échec n'est pas mis en cache.
- Opt-out : `AIDO_UPDATE_CHECK=0` **ou** `check_updates: false` dans
  `$XDG_CONFIG_HOME/ai-dev-orchestrator/config.yaml` (`~/.config` par défaut ;
  un fichier présent mais illisible désactive aussi). Désactivé, aucune connexion
  n'est ouverte et `UpdateReport.enabled` vaut `False`.
- Délai court par requête (2 à 3 s) et délai global borné. Un seul essai, pas de
  reprise automatique.
- Vie privée : la vérification expose l'adresse IP à GitHub, et l'adresse IP
  plus les noms des modèles installés au registre Ollama. C'est le motif de
  l'opt-out.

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

## Spike du registre Ollama (2026-12-24)

Essai en lecture seule, sans inférence, chargement ni `pull`, sur les quatre
modèles installés d'un Ollama 0.40.21 (`qwen3.5:4b`, `gemma4:26b-a4b`,
`lfm2.5:24b`, `lfm3:1.7b`) : pour chacun, le SHA-256 du corps du manifeste servi
par le registre, l'en-tête `ollama-content-digest` et le `digest` de `/api/tags`
sont identiques. La comparaison est donc utilisable. Elle ne donne aucun ordre
entre deux empreintes et repose sur un comportement non documenté : si elle
cessait d'être vraie, les modèles à jour apparaîtraient comme « modification
détectée », jamais comme « mise à jour disponible ».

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
