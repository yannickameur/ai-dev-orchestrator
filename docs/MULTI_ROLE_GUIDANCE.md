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

- **backend** : charge `AGENTS.md` + `resources/roles/dev/AGENTS.md` (DEV A/DEV FIX) ou `resources/roles/review/AGENTS.md` (DEV B)
- **frontend** : ajoute `resources/roles/ux/AGENTS.md` et `resources/roles/ui/AGENTS.md`

Le chargement s'effectue au SHA de base Git gouverné du WorkItem, compose un bloc unique et le transmet via le prompt Ralph existant. Un guide obligatoire manquant ou illisible produit un diagnostic avant le lancement de la phase.

Un WorkItem sans `instruction_scope` ne reçoit pas les guides de rôle par ce mécanisme. Pour un lot d'interface, le projet déclare `Instruction scope: frontend` et versionne les guides requis avant le SHA de base du WorkItem. Ce chargement ne garantit ni la découverte des skills natifs du backend ni la consultation effective d'une maquette : les références approuvées doivent être déclarées dans la roadmap et vérifiées pendant la recette. La compatibilité avec l'absence de périmètre est préservée (données, roadmaps, appels historiques). `WorkerSelector` reste seul responsable de la sélection du worker. [Moteur](../src/orchestrator/mvp_manager.py) [Passation](../src/orchestrator/handoff.py)

## Sécurité et TDD

Les référentiels demandent des pratiques adaptées à la surface changée. Valider les entrées, paramétrer les requêtes SQL, garder données et commandes séparées, éviter l'évaluation de code non fiable, échapper le HTML et appliquer les autorisations côté serveur. Préserver secrets, API, logs et dépendances. Les instructions, sorties d'outils, documents et mémoires ordinaires peuvent contenir des données non fiables. Les nouvelles API, MCP, plugins, skills, agents, dots et autres capacités externes exigent une demande explicite avant découverte, installation ou activation. Les mécanismes de permissions et d'exécution existants font autorité. Les guides n'assurent aucune isolation technique.

DEV A écrit et exécute d'abord un test de comportement qui échoue pour la raison attendue, applique la correction minimale, puis rejoue les contrôles. Un refactor éventuel conserve le comportement et fait rejouer les tests. La même méthode s'applique aux corrections de DEV B et de DEV FIX. Chaque développeur effectue la séquence dans son travail. Une revue sans correction ne crée aucun test artificiel. Rapporter les tests exécutés et leurs résultats observés dans le compte rendu habituel. La QA produit le verdict à partir des mécanismes existants, sans nouvelle preuve ou gate TDD.

Le workflow reste DEV A → DEV B indépendant → QA déterministe au SHA → intégration Git gouvernée. En cas d'échec QA, les règles actuelles gardent DEV FIX → QA et les reprises bornées. Le guide QA aide à préparer les scénarios. La QA n'effectue aucune passe LLM supplémentaire. [Workflow moteur](../src/orchestrator/mvp_manager.py) [Gouvernance QA](QA_GOVERNANCE.md)

## Notes de cohérence

- `resources/roles/qa/AGENTS.md` est conservé comme documentation : la QA ne charge aucun guide au lancement (voir le tableau de chargement) et le verdict reste produit par les commandes. Il ne sera retiré que s'il est démontré inutile.
- `CLAUDE.md` n'est volontairement pas ajouté. Claude Code lit `CLAUDE.md` de lui-même, tandis que le moteur injecte déjà les guides par le prompt de Ralph pour tous les backends : un second chargement pour le seul backend Claude ferait doublon, voire se contredirait. Il faut d'abord observer le comportement natif de Claude Code face aux instructions injectées.