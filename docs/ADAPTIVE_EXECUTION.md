# ADAPTIVE_EXECUTION.md — Sélection adaptative worker/profil

**État actuel (2026) :** `AdaptiveExecutionSelector` est implémenté dans
`src/orchestrator/adaptive_execution.py` (`resolve_profile`,
`AdaptiveExecutionDecisionStore`, persistance insert-only des
`AdaptiveExecutionDecision`), testé par `tests/test_adaptive_execution.py`,
et aucun code n'a été supprimé.

Il n'est **pas le chemin d'exécution par défaut** : le runtime standard
(`MVPManager._select_dev_worker`, `src/orchestrator/mvp_manager.py`)
retient `WorkerSelector` avec le `Worker.profile()` par défaut dès qu'aucun
sélecteur adaptatif n'est fourni.

Le sélecteur est **optionnellement câblé** : quand une instance
`AdaptiveExecutionSelector` est passée à `MVPManager` (défaut `None` ;
jamais instanciée à l'intérieur de `src/orchestrator`), le chemin
développement/rework (candidat frais, reprise après attente de quota,
reprise après récupération) appelle
`AdaptiveExecutionSelector.select()` pour résoudre un `Worker` et un
`ExecutionProfile` concrets — sans rétrogradation silencieuse sous le
tier minimum recommandé, et tout échec de sélection se propage
(fail-closed). Ce câblage optionnel est exercé par
`tests/integration/test_cross_worker_resume_e2e.py`.

`orchestrator/planning.py` compose les mêmes primitives (estimation,
filtre de tier, `resolve_profile`) directement pour le choix du
planificateur/synthétiseur, sans instancier `AdaptiveExecutionSelector`.

La machinerie adaptative (Slices 15-19) reste disponible, non activée par
défaut, et n'est pas enrichie sans besoin démontré (KISS/YAGNI).
