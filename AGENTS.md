
# AI Dev Orchestrator — Instructions Codex

## Objectif
Développer un orchestrateur multi-agents IA fiable, modulaire,
économique et maintenable.

## Principes d'architecture
- Respecter l'architecture et les contrats existants.
- Préférer les intégrations directes aux fournisseurs IA.
- Éviter toute dépendance à une gateway multi-modèles payante.
- Maintenir une séparation stricte Developer / Reviewer.
- Préserver le support des modèles locaux Ollama/Qwen.
- Ne jamais coder de secrets ou de tokens en dur.
- **REUSE CONTEXT FIRST** : réutiliser les informations, références, preuves et décisions déjà disponibles avant toute nouvelle recherche ou lecture.

## Méthode de développement
- Examiner les fichiers concernés avant modification.
- Consulter la spécification pertinente uniquement si nécessaire.
- Sur une tâche complexe, proposer un plan court puis implémenter.
- Privilégier les modifications minimales et ciblées.
- Réutiliser les composants existants.
- Éviter les abstractions prématurées.

## Qualité
- Ajouter des tests aux comportements nouveaux ou modifiés.
- Utiliser des mocks pour éviter les appels IA payants en test.
- Vérifier les chemins d'erreur, timeouts et quotas fournisseurs.
- Exécuter les validations pertinentes du projet.
- Ne jamais masquer un test en échec.

## Collaboration
- Le Developer implémente et vérifie son travail.
- Le Reviewer examine indépendamment les modifications.
- Pour les changements significatifs, demander une review.
- Ne jamais assimiler une auto-review à une validation indépendante.
- Ne pas merger automatiquement une modification non validée.

## Livraison
- Résumer les modifications, tests exécutés et risques résiduels.
- Signaler explicitement les vérifications non réalisées.
- Ne pas modifier les fichiers sans rapport avec la demande.
- Ne pas pousser ni déployer sans instruction explicite.

