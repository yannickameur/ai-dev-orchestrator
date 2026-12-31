# M6 — Diagnostic de santé AIDO

Status: DRAFT. Aucun développement ni lancement de WorkItem n'est autorisé par cette spécification.

## Objectif

`aido doctor` explique pourquoi une installation, un worker ou un projet ne peut pas exécuter ou reprendre normalement un travail. Il agrège des faits vérifiables en lecture seule et propose une action opérateur. Il ne remplace ni `status`, ni `validate`, ni la QA et ne répare rien.

## Contrat

- Mode par défaut : vérifications locales, sans connexion fournisseur, inférence, téléchargement ni écriture Git/SQLite/configuration. Fonctionne hors d'un projet et si une partie de la configuration est absente.
- `--probe` : opt-in explicite vers les sondes existantes des fournisseurs, avec délais bornés ; aucune inférence payante implicite. Disponibilité d'un fournisseur, quota disponible et capacité d'un modèle à répondre sont des faits distincts. Un ping modèle non exécuté vaut UNKNOWN.
- `--project` : examine le projet du répertoire courant sans lancer de QA, changer de branche, créer de dossier ni modifier son état. Si aucun projet n'est accessible, rapporter UNKNOWN avec motif.
- Les mises à jour sont contrôlées par `check_updates()` uniquement lorsqu'une vérification de mise à jour est explicitement demandée ; respecter le cache et l'opt-out existants. Ne jamais télécharger ni installer.
- Chaque contrôle renvoie un identifiant stable, l'état `OK`, `WARNING`, `ERROR` ou `UNKNOWN`, la source ou la condition vérifiée, une cause courte et une action opérateur lorsque c'est pertinent. Pas de secrets, jetons, variables sensibles, contenu de prompts ni chemins privés dans un rapport destiné à être partagé.
- Le résultat global n'est ERROR que sur un blocage confirmé ; un fournisseur non sondé reste UNKNOWN. Une erreur de sonde n'empêche pas les autres contrôles. Les valeurs sont des observations datées, jamais une garantie de succès du prochain WorkItem.

## Périmètre du moteur

- Compatibilité des paquets et présence de Python, Ralph et CLI nécessaires ; configuration et modes de permissions déclarés.
- Registre global de workers : profils valides, activation, capacités, modèles, critères d'éligibilité observables, indépendance de DEV B selon les règles existantes.
- États des fournisseurs : disponibilité et quota/reset quand les sondes existantes exposent ces données ; Ollama sur l'endpoint configuré, sans charger de modèle. Aucune deuxième sonde ni routage autonome.
- Projet facultatif : manifeste, roadmap, sources, état Git et branche du WorkItem, accès au stockage d'état, existence des commandes QA et prérequis déclarés. Aucune exécution de commande QA.
- Utiliser les API publiques et services existants ; ne pas relire les tables SQLite depuis AIDO Code, ni ajouter de store sans justification.

## Découpage proposé

### WI-DOC-01 — Rapport typé et diagnostics locaux (moteur)

Dependencies: none
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Une API publique fournit des contrôles typés et un état global déterministe, avec diagnostic partiel si une ressource manque ou est illisible.
- Sans projet et sans réseau, la commande reste possible. Des fixtures prouvent OK, WARNING, ERROR et UNKNOWN, ainsi que l'absence de fuite de données sensibles et de toute écriture dans Git, SQLite ou la configuration.
- Réutiliser la validation du registre, les faits d'installation et les services de lecture existants ; pas de seconde chaîne de décision.

### WI-DOC-02 — Sondes et diagnostic facultatif du projet (moteur)

Dependencies: WI-DOC-01
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- La sonde explicite réutilise `probe_workers()` et traite les fournisseurs lents, indisponibles, sans quota connu ou sans authentification observable, sans inférence payante implicite.
- Le diagnostic de projet signale configuration incomplète, branche divergente, WorkItem en attente et commande QA absente sans changer le dépôt ou l'état persistant.
- Tests hors ligne avec sondes simulées, délais bornés et échecs partiels ; aucun appel fournisseur réel en CI.

### WI-DOC-03 — Commande et rendu (AIDO Code)

Dependencies: publication du moteur contenant WI-DOC-01 et WI-DOC-02
Capabilities: development

Acceptance criteria:

- Exposer `aido doctor`, `--probe` et `--project` depuis la CLI, en français et anglais, avec un résultat lisible et la cause des diagnostics non OK.
- Consommer seulement les snapshots publics du moteur ; aucun accès direct à ses stores ou à ses sondes privées.
- Une erreur confirmée bloquante donne exit 1, une utilisation incorrecte exit 2, les avertissements ou données inconnues ne produisent pas une fausse erreur bloquante. Tests hors ligne en CLI et sur entrée non interactive.

## Qualité et exclusions

- Moteur : suite complète offline Python 3.14 sur le code exact du candidat.
- AIDO Code : suite complète offline Python 3.14 et tests CLI simulant le moteur ; publication moteur préalable à toute dépendance frontend.
- Aucun auto-fix, changement de modèle, d'ordre des workers, de quotas, de permissions, de branche ou de statut de WorkItem. Pas de benchmark, de daemon, de monitoring continu ni de nouvelle infrastructure de skills.
- Ne pas faire dépendre M6 de `phase-metrics` : le diagnostic de santé n'est pas une analyse de performance. Conserver les milestones `phase-metrics` existants en DRAFT.

## Activation

Après revue des critères et validation explicite, déplacer chaque partie dans le `## Current milestone` de son dépôt, d'abord le moteur, puis AIDO Code. Ne pas activer les deux dépôts en même temps et ne pas modifier les WorkItems persistés.
