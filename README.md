# AI Dev Orchestrator

Une couche mince de gouvernance/quota/sélection au-dessus de Ralph
Orchestrator (le CLI `ralph`) qui fait travailler plusieurs agents IA
développeurs (Claude Code, Codex CLI, Mistral Vibe, Gravity, OpenCode) sur un vrai
dépôt Git, sous revue indépendante et QA déterministe obligatoire —
jamais sur la seule parole d'un LLM.

## Ce que ça fait

- décompose un projet en `WorkItems` gouvernés (dépendances, statut,
  reprise durable après interruption) ;
- sélectionne les workers réels (`WorkerSelector`) selon capability →
  gouvernance (DEV B ≠ DEV A) → disponibilité provider (quota réel) →
  priorité — jamais un provider forcé ;
- fait développer un WorkItem par un premier agent (DEV A), le fait
  relire et corriger par un second agent réellement indépendant (DEV
  B), puis exige un verdict QA déterministe (tests réels exécutés,
  jamais un LLM qui affirme que "ça marche") avant tout merge ;
- gouverne Git lui-même : branche dédiée par WorkItem, merge
  fast-forward-only, tag, jamais de réécriture d'historique, jamais de
  `--force`.

## Fonctionnement

Le chemin nominal est DEV A → DEV B distinct → QA déterministe sur le SHA
revu → merge fast-forward et tag. Le moteur sélectionne les workers selon
leurs capacités, la politique de revue et l'état des fournisseurs. Consultez
le [WorkItem Flow](ROADMAP.md#4-workitem-flow) pour les reprises et la QA.

[AIDO Code](https://github.com/yannickameur/aido-code) installe la commande
`aido` et fournit au moteur un plan typé et un registre de workers.
`OrchestratorEngine` porte la gouvernance et l'état d'exécution.

## Providers intégrés

| Provider | CLI/Backend | Statut |
|---|---|---|
| Anthropic | Claude Code | ✅ VALIDATED |
| OpenAI | Codex CLI | ✅ VALIDATED |
| Mistral | Vibe | ✅ VALIDATED. Son signal de disponibilité reste `EXECUTION_PROBE_ONLY` (pas de fenêtre de quota observable), jamais fabriqué en pourcentage |
| Gravity | agy | ✅ VALIDATED — voir `ROADMAP.md`. Son état de quota provient du probe read-only `agy -p "/usage" --output-format json` (aucun tour modèle consommé). Workers : Arthur et Nora |
| NVIDIA | OpenCode | Workers opt-in, à déclarer dans le registre global (exemple désactivé dans `config/workers.yaml`). Ni quota ni prix observables : le modèle doit répondre à un ping avant chaque sélection ([détails](docs/PROJECT_CONFIG.md#nvidia-workers-through-opencode)) |

Ollama est disponible via Codex/Ralph avec un registre global opt-in.
La [recette BMAX](docs/BMAX_OLLAMA.md) documente la configuration, les
limites observées et le repli cloud.

## Démarrage rapide

Prérequis :
- Python 3.14 ;
- Ralph CLI 2.12.0 (`ralph`) installé et sur le `PATH` ;
- Claude Code CLI et/ou Codex CLI et/ou Mistral Vibe CLI et/ou Gravity
  (`agy`), authentifiés pour les providers que vous comptez utiliser
  réellement ;
- `git`.

Les bridges Gravity et Vibe sont lancés via le Python de l'application
AIDO : aucun droit d'exécution n'est requis sur leurs fichiers `.py`
installés. Les CLI `agy` et `vibe` doivent rester exécutables et sur le `PATH`.

Installation depuis la release publiée (GitHub Release, pas de PyPI) :

```bash
python3.14 -m venv .venv
source .venv/bin/activate
pip install https://github.com/yannickameur/ai-dev-orchestrator/releases/download/v0.2.22/ai_dev_orchestrator-0.2.22-py3-none-any.whl
```

Installation pour le développement :

```bash
git clone https://github.com/yannickameur/ai-dev-orchestrator.git
cd ai-dev-orchestrator
python3.14 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Tests offline (aucun appel provider réel, aucun quota consommé) :

```bash
pytest
```

Configuration locale Ollama sur BMAX, limites de contexte et retour arrière :
[`docs/BMAX_OLLAMA.md`](docs/BMAX_OLLAMA.md).

Pour lancer un projet gouverné, utilisez la commande `aido` fournie par
[AIDO Code](https://github.com/yannickameur/aido-code).

### CLI interne

Le module `orchestrator.cli` reste utilisable pour les projets historiques
du moteur, par exemple `python -m orchestrator.cli validate`. La
[configuration du moteur](docs/PROJECT_CONFIG.md) détaille l'initialisation,
le registre, les permissions et la reprise.

## État de projet

La configuration versionnée définit le travail à réaliser. Le moteur conserve
l'exécution, les handoffs, la QA et l'audit Git sous le répertoire d'état du
projet. Pour reprendre après un redémarrage, utilisez un
[répertoire persistant](docs/PROJECT_CONFIG.md#persistent-state) hors de `/tmp`.

## Soutenir le projet

AI Dev Orchestrator est développé en open source. Le sponsoring via
[GitHub Sponsors](https://github.com/sponsors/yannickameur) aide à financer les
abonnements IA, les appels API, les tests multi-modèles et le temps consacré au
développement, à la maintenance et à la documentation.

Les paliers donnent un repère simple de ce que votre soutien rend possible :

| Palier | Idée |
|---|---|
| ☕ **5 €/mois — Keep it running** | Contribuer aux petits coûts récurrents : API, tests ponctuels et outils annexes. |
| 🛠️ **10 €/mois — Build supporter** | Permettre davantage d'expérimentations multi-agents et de tests avec plusieurs providers. |
| 🤖 **25 €/mois — AI Junior Developer** | Aider à financer chaque mois l'équivalent d'un agent IA "junior" pour coder, tester, documenter et corriger. |
| 🚀 **100 €/mois — AI Senior Developer** | Aider à financer l'usage régulier des modèles de dernière génération pour les tâches complexes : architecture, refactoring, investigation et revue indépendante. |

Le sponsoring soutient le projet sans donner de contrôle particulier sur sa
roadmap ou ses décisions techniques.

## Development

Voir [`CONTRIBUTING.md`](CONTRIBUTING.md) : configuration de
l'environnement, tests, principes d'architecture (REUSE FIRST,
KISS/YAGNI, `LLM IS NOT ORACLE`, ...), règles Git.

## Security

Voir [`SECURITY.md`](SECURITY.md) pour signaler une vulnérabilité
(jamais via une issue publique).

## License

[Apache License 2.0](LICENSE).

## Documentation

- [ROADMAP.md](ROADMAP.md) — vision, architecture, WorkItem Flow, propositions à voter — source de vérité fonctionnelle
- [docs/PROJECT_CONFIG.md](docs/PROJECT_CONFIG.md) — format de configuration public `aido.yaml` (P12) et mode de permission d'exécution des workers
- [docs/GIT_GOVERNANCE.md](docs/GIT_GOVERNANCE.md) — contrat de gouvernance Git
- [docs/QA_GOVERNANCE.md](docs/QA_GOVERNANCE.md) — contrat de QA gouvernée
  (QA par WorkItem, campagnes après fusion et de release)
- [Contrats d'événements et de Ralph](docs/ENGINE_EVENTS.md)
- [docs/UPDATES_CYCLE.md](docs/UPDATES_CYCLE.md) — signalement des mises à jour
  (`check_updates()`, cache 24 h, désactivation ; rien n'est installé)
- [docs/ADAPTIVE_EXECUTION.md](docs/ADAPTIVE_EXECUTION.md) — sélection adaptative worker/profil
