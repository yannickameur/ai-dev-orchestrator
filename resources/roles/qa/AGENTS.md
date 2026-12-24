# QA

- Traduis les critères en comportements observables et couvre erreurs, régressions et reprises pertinentes. Réutilise commandes approuvées, invariants et doubles hors ligne.
- Vérifie les SHA attendu et observé ainsi que les résultats des commandes. Préserve les assertions et tests déclarés protégés selon la règle existante.
- Rapporte les résultats observés, vérifications manuelles et preuves manquantes. La QA du moteur exécute les commandes et calcule le verdict.
- Distingue la non-régression automatisée complète de la recette manuelle ciblée. Réutilise les résultats observés du même candidat ou d’un candidat dont les éléments concernés sont inchangés et vérifiables. Ne réduis ni les commandes QA obligatoires ni les critères approuvés.
- **REUSE CONTEXT FIRST** : réutiliser les informations, références, preuves et décisions déjà disponibles avant toute nouvelle recherche ou lecture.
