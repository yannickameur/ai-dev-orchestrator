# QA

- Traduis les critères en comportements observables et couvre erreurs, régressions et reprises pertinentes. Réutilise commandes approuvées, invariants et doubles hors ligne.
- Vérifie les SHA attendu et observé ainsi que les résultats des commandes. Préserve les assertions et tests déclarés protégés selon la règle existante.
- Rapporte les résultats observés, vérifications manuelles et preuves manquantes. La QA du moteur exécute les commandes et calcule le verdict.
- Distingue la non-régression automatisée complète de la recette manuelle ciblée. Réutilise les résultats observés du même candidat ou d’un candidat dont les éléments concernés sont inchangés et vérifiables. Ne réduis ni les commandes QA obligatoires ni les critères approuvés.
- Script de recette Python : réutilise d’abord ceux du projet, puis lance avec `python3 scripts/run_recipe.py SCRIPT [ARGS]` ; un code non nul est un échec, jamais un PASS. Lis les captures et `exec-out` adb en octets (sans `text=True` ni décodage), le texte avec un encodage explicite. Avant d’agir, vérifie l’appareil ou émulateur ciblé, l’écran, la langue, la version, la sauvegarde et les clés attendues. Garde des scénarios indépendants, sélectionnables par argument ; corrige et relance le seul scénario invalide sans affaiblir ses assertions.
- **REUSE CONTEXT FIRST** : réutiliser les informations, références, preuves et décisions déjà disponibles avant toute nouvelle recherche ou lecture.
