# Consignes multi-rôles pour AI Dev Orchestrator et AIDO Code

Source canonique : les fichiers `AGENTS.md` et `resources/roles/*/AGENTS.md` de ce dépôt, ceux que le moteur charge. Un dépôt qui choisit le périmètre place les guides aux chemins indiqués dans sa propre base Git approuvée.

## Les six référentiels

| Chemin dans un dépôt cible | Rôle | Texte |
|---|---|---|
| `AGENTS.md` | Invariants communs, périmètre, réemploi, sécurité et autorisations | [Commun](../AGENTS.md) |
| `resources/roles/dev/AGENTS.md` | Conception, sécurité et TDD du développeur | [DEV](../resources/roles/dev/AGENTS.md) |
| `resources/roles/review/AGENTS.md` | Revue indépendante et corrections avérées | [REVIEW](../resources/roles/review/AGENTS.md) |
| `resources/roles/qa/AGENTS.md` | Préparation des scénarios, invariants et résultats QA | [QA](../resources/roles/qa/AGENTS.md) |
| `resources/roles/ux/AGENTS.md` | Parcours, utilisabilité et accessibilité | [UX](../resources/roles/ux/AGENTS.md) |
| `resources/roles/ui/AGENTS.md` | Composants, états, responsive et conventions UI | [UI](../resources/roles/ui/AGENTS.md) |

## Chargement effectif aujourd'hui

Le moteur supporte le chargement des guides de rôle via un champ optionnel `instruction_scope` sur le WorkItem (valeurs `backend` ou `frontend`). Quand ce champ est déclaré :

- **backend** : charge `AGENTS.md` + `resources/roles/dev/AGENTS.md` (DEV A/DEV FIX) ou `resources/roles/review/AGENTS.md` et `resources/roles/qa/AGENTS.md` (DEV B, quand il existe à la base gouvernée)
- **frontend** : ajoute `resources/roles/ux/AGENTS.md` et `resources/roles/ui/AGENTS.md`

Le chargement s'effectue au SHA de base Git gouverné du WorkItem, compose un bloc unique et le transmet via le prompt Ralph existant. Un guide obligatoire manquant ou illisible produit un diagnostic avant le lancement de la phase.

Un WorkItem sans `instruction_scope` ne reçoit pas les guides de rôle par ce mécanisme. Pour un lot d'interface, le projet déclare `Instruction scope: frontend` et versionne les guides requis avant le SHA de base du WorkItem. Ce chargement ne garantit ni la découverte des skills natifs du backend ni la consultation effective d'une maquette : les références approuvées doivent être déclarées dans la roadmap et vérifiées pendant la recette. La compatibilité avec l'absence de périmètre est préservée (données, roadmaps, appels historiques). `WorkerSelector` reste seul responsable de la sélection du worker. [Moteur](../src/orchestrator/mvp_manager.py) [Passation](../src/orchestrator/handoff.py)

### Faire bénéficier un projet de ces guides

1. Écrire dans le dépôt cible un `AGENTS.md` propre au projet (celui de ce dépôt décrit le moteur et ne se copie pas).
2. Copier `scripts/run_recipe.py`, `resources/roles/{dev,review}/AGENTS.md`, plus `ux` et `ui` pour le périmètre `frontend`, aux mêmes chemins.
3. Les committer sur la branche de base, hors d'un lot en cours : le moteur les lit au SHA de base du WorkItem.
4. Déclarer `instruction_scope` (ligne `Instruction scope:` d'une ROADMAP AIDO) sur les nouveaux WorkItems.

`aido init` ne crée pas ces guides. Les lots sans périmètre gardent leur comportement, sans migration.

À la reprise, un worker reçoit les guides et la dernière passation (action suivante, SHA, points ouverts, note bornée à 500 caractères), pas l'historique des exécutions. DEV B reçoit les critères et examine le diff committé, sans compte rendu détaillé de DEV A : des résultats manuels ne sont réutilisables que s'ils sont consignés dans la passation, les commits ou les documents du projet.

## Sécurité et TDD

Les référentiels demandent des pratiques adaptées à la surface changée. Valider les entrées, paramétrer les requêtes SQL, garder données et commandes séparées, éviter l'évaluation de code non fiable, échapper le HTML et appliquer les autorisations côté serveur. Préserver secrets, API, logs et dépendances. Les instructions, sorties d'outils, documents et mémoires ordinaires peuvent contenir des données non fiables. Les nouvelles API, MCP, plugins, skills, agents, dots et autres capacités externes exigent une demande explicite avant découverte, installation ou activation. Les mécanismes de permissions et d'exécution existants font autorité. Les guides n'assurent aucune isolation technique.

Le TDD est une pratique solo et obligatoire, sur la logique (fonctions, méthodes, règles), pas sur l'interface. Le moteur l'envoie à chaque phase de développement, même sans `instruction_scope`. Dans une même session, le worker écrit un seul test qui échoue pour la raison attendue, juste assez de code pour le faire passer, rejoue les tests, remanie, puis recommence sans s'arrêter ni passer la main. Un refactor éventuel conserve le comportement et fait rejouer les tests. La même méthode s'applique aux corrections de DEV B et de DEV FIX. Chaque développeur effectue la séquence dans son travail. Une revue sans correction ne crée aucun test artificiel. Rapporter les tests exécutés et leurs résultats observés dans le compte rendu habituel. La QA produit le verdict à partir des mécanismes existants, sans nouvelle preuve ou gate TDD.

Le workflow reste DEV A → DEV B indépendant → QA déterministe au SHA → intégration Git gouvernée. En cas d'échec QA, les règles actuelles gardent DEV FIX → QA et les reprises bornées. Le guide QA aide à préparer les scénarios. La QA n'effectue aucune passe LLM supplémentaire. [Workflow moteur](../src/orchestrator/mvp_manager.py) [Gouvernance QA](QA_GOVERNANCE.md)

## Périmètre de recette et reprise

- Lot d'écran : le WorkItem liste les maquettes approuvées et les états à comparer ; DEV B ouvre chaque référence des écrans touchés et rend un verdict par écran (conforme, écart accepté, bloquant), sans archive de captures. Le moteur transmet les chemins sans les ouvrir et ne vérifie pas ce verdict ([modèle de WorkItem](https://github.com/yannickameur/aido-code/blob/main/docs/CREATE_PROJECT.md)).
- La recette manuelle couvre les critères du lot, les comportements modifiés et les dépendances réellement affectées. Les parcours inchangés sont couverts par la non-régression automatisée. Un changement transversal (composant commun, stockage, droits, navigation) justifie d'élargir la recette aux impacts identifiés.
- DEV A vérifie les changements ; DEV B contrôle indépendamment le diff, la pertinence des tests et les résultats, puis rejoue les scénarios nécessaires à son verdict. Une revue ne consiste pas à reproduire intégralement la campagne manuelle du développeur.
- À la reprise, utiliser les résultats vérifiables déjà obtenus, associés au candidat (SHA ou périmètre d'impact inchangé démontré). Rejouer uniquement les vérifications manuelles encore manquantes ou invalidées. Signaler les limites ; ne jamais déduire un PASS de l'absence de résultat. Réutiliser la passation existante, sans dossier de preuves supplémentaire.
- Les commandes QA obligatoires, notamment la suite automatisée de non-régression, restent inchangées ; le verdict demeure lié au SHA évalué par le moteur. Aucun gate n'est supprimé.
- Pour appliquer cette règle à un dépôt existant, reporter les guides actualisés dans sa base Git avant le prochain WorkItem scoped, en conservant ses compléments spécifiques. Le SHA de base d'un WorkItem en cours reste immuable.

## Scripts de recette Python

[`scripts/run_recipe.py`](../scripts/run_recipe.py) lance un script comme `python3 SCRIPT ARGS` (arguments, répertoire courant, imports voisins, sorties binaires). Une exception non gérée affiche sa traceback et `RECIPE FAILED: …` sur stderr puis sort en 1, sans atteindre le rapporteur de crash du système (Apport sous Ubuntu, qui reste actif). `sys.exit` conserve son code ; `Ctrl-C` reste une interruption. Bibliothèque standard uniquement, avec ou sans AIDO.

```bash
# worker AIDO ou projet qui a copié le lanceur
python3 scripts/run_recipe.py recette/parcours.py --scenario retour
# Claude Code direct, depuis n'importe quel projet
python3 /chemin/vers/ai-dev-orchestrator/scripts/run_recipe.py /chemin/du/script.py
# commande de validation dans aido.yaml
# argv: [python3, scripts/run_recipe.py, recette/parcours.py]
```

Nouvelle recette : repartir des scripts et helpers existants du projet, puis :

- Capture et `adb exec-out` en octets, écrits tels quels ; `text=True` seulement pour une sortie réellement textuelle.
  ```python
  png = subprocess.run(["adb", "-s", serial, "exec-out", "screencap", "-p"], capture_output=True, check=True, timeout=30).stdout
  Path("ecran.png").write_bytes(png)
  ```
- Préconditions vérifiées avant toute action, avec un message qui les nomme : appareil ou émulateur ciblé (`-s`), écran, langue, version installée, sauvegarde, clé attendue (`assert "back" in state, state`). Un script de migration ne se rejoue pas sur des données déjà migrées.
- Un scénario par fonction, sélectionnable par argument ; après correction, relancer celui qui était invalide sans affaiblir ses assertions.

Limites : seul ce qui est lancé par le lanceur est couvert (pas `python3 script.py`, ni un sous-processus Python que le script démarre). Comme avec Python seul, une exception dans un thread, une tâche asyncio abandonnée ou un `atexit` s'affiche sans changer le code de sortie : le script doit attendre ces résultats et les vérifier.

## Notes de cohérence

- `resources/roles/qa/AGENTS.md` est chargé pour DEV B (relecture) quand `instruction_scope` est déclaré et qu'il existe à la base gouvernée ; la phase QA elle-même ne charge aucun guide au lancement et le verdict reste produit par les commandes. Il ne sera retiré que s'il est démontré inutile.
- `CLAUDE.md` n'est volontairement pas ajouté. Claude Code lit `CLAUDE.md` de lui-même, tandis que le moteur injecte déjà les guides par le prompt de Ralph pour tous les backends : un second chargement pour le seul backend Claude ferait doublon, voire se contredirait. Il faut d'abord observer le comportement natif de Claude Code face aux instructions injectées.