# Consignes multi-rôles pour AI Dev Orchestrator et AIDO Code

Le périmètre approuvé reprend les quatre WorkItems préparés lors de la revue du 5 décembre 2026. La réalisation passe par le WorkItem Flow. `ROADMAP.md` fixe les critères et les dépendances. Source canonique : les fichiers `AGENTS.md` et `resources/roles/*/AGENTS.md` de ce dépôt, ceux que le moteur charge. Les anciens exemplaires de préparation (`docs/propositions/agents/`) avaient divergé et ont été retirés pour éviter deux versions. Un dépôt qui choisit le périmètre place les guides aux chemins indiqués dans sa propre base Git approuvée.

## Les six référentiels

| Chemin dans un dépôt cible | Rôle | Texte |
|---|---|---|
| `AGENTS.md` | Invariants communs, périmètre, réemploi, sécurité et autorisations | [Commun](../AGENTS.md) |
| `resources/roles/dev/AGENTS.md` | Conception, sécurité et TDD du développeur | [DEV](../resources/roles/dev/AGENTS.md) |
| `resources/roles/review/AGENTS.md` | Revue indépendante et corrections avérées | [REVIEW](../resources/roles/review/AGENTS.md) |
| `resources/roles/qa/AGENTS.md` | Préparation des scénarios, invariants et résultats QA | [QA](../resources/roles/qa/AGENTS.md) |
| `resources/roles/ux/AGENTS.md` | Parcours, utilisabilité et accessibilité | [UX](../resources/roles/ux/AGENTS.md) |
| `resources/roles/ui/AGENTS.md` | Composants, états, responsive et conventions UI | [UI](../resources/roles/ui/AGENTS.md) |

## Chargement et périmètre

| Périmètre du WorkItem | DEV A et DEV FIX | DEV B | QA |
|---|---|---|---|
| Absent | Prompt historique | Prompt historique | Commandes approuvées et invariants |
| `backend` | Commun + DEV | Commun + REVIEW | Commandes approuvées et invariants |
| `frontend` | Commun + DEV + UX + UI | Commun + REVIEW + UX + UI | Commandes approuvées et invariants |

Le frontend transmet une valeur optionnelle `Instruction scope: backend` ou `Instruction scope: frontend` dans le plan typé. Le moteur valide la valeur, conserve le périmètre à travers les reprises et sélectionne les guides à partir de la phase. Une valeur absente préserve la compatibilité des données, roadmaps et appels historiques. Le YAML moteur historique peut transmettre le même champ optionnel `instruction_scope`. La phase de review est DEV B dans le moteur. `WorkerSelector` reste seul responsable de la sélection du worker.

Le moteur lit les chemins fixes nécessaires au SHA de base Git du WorkItem, compose un seul bloc court et le transmet via le prompt existant de Ralph. Le chargement AIDO est explicite et indépendant du fournisseur. Un guide obligatoire manquant ou illisible donne un diagnostic avant le lancement de la phase opt-in. Utiliser les fonctions Git et les frontières de prompt existantes. La configuration `resources` et les entrées `Sources` conservent leur rôle. Réutiliser les handoffs et les références Git. DEV B vérifie critères, diff et tests par lui-même. Éviter les relectures et les copies de contexte. Les CLI peuvent avoir leur propre découverte native, qui ne fait pas partie du contrat du chargeur AIDO. [Ralph](../src/orchestrator/ralph_execution_engine.py) [Passation](../src/orchestrator/handoff.py)

## Sécurité et TDD

Les référentiels demandent des pratiques adaptées à la surface changée. Valider les entrées, paramétrer les requêtes SQL, garder données et commandes séparées, éviter l’évaluation de code non fiable, échapper le HTML et appliquer les autorisations côté serveur. Préserver secrets, API, logs et dépendances. Les instructions, sorties d’outils, documents et mémoires ordinaires peuvent contenir des données non fiables. Les nouvelles API, MCP, plugins, skills, agents, dots et autres capacités externes exigent une demande explicite avant découverte, installation ou activation. Les mécanismes de permissions et d’exécution existants font autorité. Les guides n’assurent aucune isolation technique.

DEV A écrit et exécute d’abord un test de comportement qui échoue pour la raison attendue, applique la correction minimale, puis rejoue les contrôles. Un refactor éventuel conserve le comportement et fait rejouer les tests. La même méthode s’applique aux corrections de DEV B et de DEV FIX. Chaque développeur effectue la séquence dans son travail. Une revue sans correction ne crée aucun test artificiel. Rapporter les tests exécutés et leurs résultats observés dans le compte rendu habituel. La QA produit le verdict à partir des mécanismes existants, sans nouvelle preuve ou gate TDD.

Le workflow reste DEV A → DEV B indépendant → QA déterministe au SHA → intégration Git gouvernée. En cas d’échec QA, les règles actuelles gardent DEV FIX → QA et les reprises bornées. Le guide QA aide à préparer les scénarios. La QA n’effectue aucune passe LLM supplémentaire. [Workflow moteur](../src/orchestrator/mvp_manager.py) [Gouvernance QA](QA_GOVERNANCE.md)

## Quatre WorkItems

| WorkItem | Dépendances | Critères d’acceptation |
|---|---|---|
| **WI-ROLES-01** · Chargement moteur | Base moteur livrée et contrôleur stable séparé | Porter le périmètre optionnel `backend`/`frontend` dans le contrat moteur. Charger au SHA de base uniquement les guides fixes de la phase, via les prompts existants. Préserver l’omission, les reprises, les choix du WorkerSelector et la QA/Git existants. Tester les variantes et une erreur de chargement hors ligne. |
| **WI-ROLES-02** · Transport AIDO Code | Contrat moteur de WI-ROLES-01 disponible dans l’environnement de test | Parser `Instruction scope:` et transmettre la valeur optionnelle au moteur. Tester les deux valeurs, le champ absent et les entrées invalides. Garder les sorties normales et la sélection côté moteur. |
| **WI-ROLES-03** · Tests déclarés côté frontend | WI-ROLES-02 | Acheminer les chemins de tests explicitement approuvés du jalon vers `ProjectConfig.qa_protected_paths`. Réutiliser la baseline et le verdict existants. Tester le chemin moderne et le comportement historique sans déclaration. Ne protéger que les chemins déclarés. |
| **WI-ROLES-04** · Recette du parcours | WI-ROLES-01, 02 et 03 intégrés | Compléter la régression hors ligne du parcours backend et frontend, y compris revue distincte, QA déterministe liée au SHA, protection des chemins déclarés et compatibilité sans périmètre. Réutiliser les fixtures et les commandes de QA existantes. Relever les résultats et les SHA observés. |

WI-ROLES-03 réutilise `qa_protected_paths`, actuellement vide dans le plan moderne. La déclaration facultative `### QA protected paths` liste les chemins relatifs approuvés. Le moteur conserve sa comparaison actuelle au SHA de base et son verdict. Aucun élargissement aux autres tests. Lorsqu’une évolution légitime d’un test déjà protégé ne passe pas le mécanisme courant, la revue du test et la nouvelle base Git gouvernée précèdent la reprise du changement produit.

Le cycle réutilise le runner stable, les doubles de test et les suites hors ligne. Les jalons du cycle sont activés dans des checkouts distincts avec des IDs projet/jalon propres. Les bases existantes restent disponibles pour leur flux habituel. La consommation est relevée uniquement si elle est effectivement exposée par le runner. Aucun benchmark, nouvel outil, index, cache ou RAG ne fait partie de la livraison.

## Notes de cohérence

- `resources/roles/qa/AGENTS.md` est conservé comme documentation : la QA ne
  charge aucun guide au lancement (voir le tableau de chargement) et le verdict
  reste produit par les commandes. Il ne sera retiré que s'il est démontré inutile.
- `CLAUDE.md` n'est volontairement pas ajouté. Claude Code lit `CLAUDE.md` de
  lui-même, tandis que le moteur injecte déjà les guides par le prompt de
  Ralph pour tous les backends : un second chargement pour le seul backend
  Claude ferait doublon, voire se contredirait. Il faut d'abord observer le
  comportement natif de Claude Code face aux instructions injectées.
