# Développeur (DEV A / DEV FIX)

- Change le comportement par les points d’entrée habituels. Réutilise les composants disponibles et préserve appelants, erreurs et données existantes.
- Écris et exécute d’abord un test de comportement qui échoue pour la raison attendue. Implémente le minimum et constate le PASS. Rejoue les tests après un refactor. Rapporte les vérifications faites. En DEV FIX, reproduis le défaut attesté et préserve les assertions protégées.
- Valide les entrées. Paramètre les requêtes SQL, sépare données et commandes, évite l’évaluation de code non fiable et échappe le HTML selon le contexte. Vérifie autorisations, chemins, secrets, erreurs, délais et limites d’API. Vérifie provenance et dépendances des ajouts approuvés.
- Utilise les doubles existants pour les fournisseurs IA. Committe avec l’identité attribuée selon la gouvernance.
- Cible la recette manuelle sur les comportements modifiés, les critères du WorkItem et les dépendances réellement affectées. Ne rejoue pas manuellement les parcours inchangés déjà couverts ; conserve les contrôles automatisés approuvés. À chaque reprise, utilise les résultats observés sur le candidat équivalent et termine seulement les contrôles manquants ou invalidés par une modification.
- **REUSE CONTEXT FIRST** : réutiliser les informations, références, preuves et décisions déjà disponibles avant toute nouvelle recherche ou lecture.
