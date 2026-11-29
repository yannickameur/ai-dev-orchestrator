# Audit — orchestration des LLM locaux (Jarvis, 2026-11-29)

**Statut :** audit et spécification pour revue, pas une implémentation testée. **Sources :** résultats V2/V3 fournis par l'opérateur, code GitHub du moteur et d'AIDO Code. Ne pas déclarer PASS sans recette. Dépendances : [issue moteur #67](https://github.com/yannickameur/ai-dev-orchestrator/issues/67), [issue AIDO #23](https://github.com/yannickameur/aido-code/issues/23). Le M4 courant et ses états persistants restent inchangés.

## Résultats de référence, non généralisables

| Modèle | Débit V2 (t/s) | V3 projets résolus | Décision expérimentale |
|---|---:|---:|---|
| `gemma4:26b-a4b` | 30,51 | 2/3 | DEV A local prioritaire, sous réserve d'une recette Ralph/Codex et du respect des marges mémoire |
| `qwen3.6:35b` | 24,93 | 0/3 | Alternative, investiguer cas limites et format de sortie |
| `qwen3.8:27b` | 9,50 | 0/3 | Comparaison contrôlée uniquement ; pas de 32K avant stabilité |
| `laguna-xs-2.1:latest` | 27,16 | 0/3 | Examiner template/protocole, pas d'activation automatique |
| `lfm2.5:24b` | 40,57 | 0/3 | Rapport débit/agentique défavorable dans ce protocole |
| `devstral-small-2:24b` | 5,10 | 0/3 | Pas prioritaire |

Jarvis : Ryzen 7 8745HS, Radeon 780M/Vulkan, RAM partagée 32 Gio, Ollama 0.40.19. L'endpoint `http://192.168.1.99:11434` est une information d'environnement, **pas** une valeur à inscrire en dur dans le code ou les defaults. Ce service peut être partagé : aucune mutation automatique des réglages système/HA-AI. Préférer un endpoint dédié et vérifié pour la recette AIDO.

## Constats concrets dans le code

1. **Indisponibilité globale incorrecte.** `project_runtime.resolve_provider_adapters()` transmet **l'union de tous les modèles de tous les profils Ollama activés** à `OllamaAdapter(required_models=...)`. `OllamaAdapter._models_present()` exige **ALL(required)**. Un modèle optionnel absent rend donc **tous** les workers Ollama inéligibles, même lorsque Gemma est installé. Ce n'est pas une vraie sélection par modèle. Corriger la granularité à la frontière WorkerSelector/WorkerRegistry/ProviderAdapter, sans contourner les règles de disponibilité/quota.
2. **Identité et modèle sont déjà séparés.** `Worker` fournit `worker_id`, provider, backend, capabilities, priority ; `ExecutionProfile` fournit model, quality_tier, cost_rank, reasoning_effort. Conserver cette architecture ; ne pas coder `gemma4` ni `qwen3.6` en dur dans `MVPManager` ou AIDO Code. Les deux identités de revue doivent rester différentes.
3. **La découverte Ollama ne concerne que la disponibilité.** Probe borné `/api/tags`, aucun chargement en mémoire, pas d'inventaire public par modèle ni observation de mémoire GPU. `/api/ps` peut enrichir l'observation read-only sans confondre « installé » et « chargé ».
4. **Monitoring limité.** `MVPManager` transmet événements de sortie et heartbeat neutre ; `ralph_execution_engine` limite le temps global et surveille l'inactivité de **stdout/stderr** (360 s dans main). Ce n'est pas une preuve de progression et ce n'est pas un budget de tokens. Pas de détecteur générique de lectures/tests répétitifs, de JSON invalide, de sortie exclusivement reasoning, ou de contexte épuisé.
5. **Protocole de terminaison robuste mais dépendant des événements.** Succès gouverné seulement sur un `work.completed` attribuable ; sortie processus 0 ou `LOOP_COMPLETE` seule ≠ PASS. Conserver ce fail-closed, et distinguer erreurs techniques d'échecs fonctionnels.
6. **AIDO Code est frontend uniquement.** `aido_code.worker_config` charge les workers globaux puis laisse le moteur sélectionner ; aucune sélection parallèle de modèle à introduire côté frontend.

## WorkItems proposés (dépendances séquentielles, non activés)

### WI-LOCAL-01 — Éligibilité locale modèle par modèle
- Découverte `/api/tags`, inventaire horodaté borné et éligibilité par `ExecutionProfile.model` ; modèle manquant = worker/profil indisponible, **pas** tout Ollama.
- Tester Gemma installé + Qwen absent, tags exacts/`:latest`, endpoint coupé, JSON malformé, requêtes lentes, profils multiples, fallback cloud. Ni faux crédits ni quota Ollama fictif.
- Préserver `WorkerSelector` propriétaire unique des règles capacité/disponibilité et `QuotaManager` des états fournisseur.

### WI-LOCAL-02 — Profils Gemma/Qwen et protections de ressource
- Exemple de registre BMAX **opt-in** : Gemma DEV A prioritaire, Qwen3.6 alternative, Qwen3.8 comparaison désactivée par défaut ; au moins deux **workers indépendants** en cas de DEV B. Ne pas activer un modèle non présent.
- Budget initial : `num_ctx=4096`, `num_batch=128` **dans une instance d'inférence isolée** ; requête locale et modèle chargé : maximum un ; au moins 6 Gio libres **avant** lancement ; mesure RAM, température, observabilité des erreurs AMD/OOM.
- Vérifier que le backend réellement utilisé respecte ces options. Les réglages globaux de l'Ollama partagé et la sécurité HA-AI restent inchangés. Réduire/refuser la tâche si impossible d'appliquer les garde-fous ; ne jamais élargir le contexte à 32K par défaut.

### WI-LOCAL-03 — Stagnation, budget et erreurs typées
- Collecter des événements **structurés** d'appels d'outils (sans raw chain-of-thought) : famille d'action, hash de chemin normalisé, résultat, SHA/code digest avant/après, tests + SHA évalué, budget d'interactions/tokens, durée. N'utiliser des sorties textuelles qu'en dernier recours ; pas de regex fragile servant de preuve de succès.
- Détecter séquences répétées de même lecture sans nouvel état, relance des mêmes tests sans mutation de SHA, réponses vides, JSON malformé ; traiter par diagnostic borné, consigne de récupération et changement de worker si nécessaire.
- Distinction `OUTPUT`/activité, `PROGRESS` étayée par preuve et `STALLED` suspecté ; protection contre réécriture triviale de fichiers, répétition d'outils ou tests.
- Timeout d'inactivité + plafond absolu, budget de tokens/interactions si mesurable ; capter causes techniques (OOM, timeout, template/protocole) indépendamment de `work.failed`. Conserver les handoffs, la reprise bornée, DEV B distinct et QA SHA.
- Context compaction uniquement des données utiles non privées : objectifs/critères, décisions, fichiers modifiés, diff/revue et erreurs non résolues ; pas de purge sans preuve de préservation.

### WI-LOCAL-04 — Compatibilité tool calling et validation réelle
- Vérifier via contrat et test réel que Codex OSS → Ollama supporte le modèle choisi et sa génération d'appels d'outils. Quand non supporté, **protocole alternatif explicitement testé**, pas fallback silencieux. Ne pas reparser du JSON de raisonnement comme une action réussie.
- Tests offline déterministes, CI Python 3.14 exclusivement ; recette avec Gemma et Qwen dans dépôts jetables, DEV A/DEV B indépendant, QA sur SHA exact et merge gouverné. Tester les échecs techniques et les fallbacks cloud existants.
- Ne reprendre `WI-M4-03` `FAILED` que par API de réouverture auditée et après validation des gates ; n'inventer aucun verdict.

## Ordre et conditions de déploiement

1. Audit read-only de Jarvis : versions **effectivement exécutées** et logs historiques, état de la branche M4, `/api/tags`, `/api/ps`, RAM, GPU/température, processus. Conserver les trois générations de benchmarks comme fixtures et leurs limites.
2. PR gouvernée du moteur avec WI-LOCAL-01 à 04 ; suite Python 3.14 + CI + recette isolée. Contrat API public documenté et versionné, pas de régression Qwen/cloud.
3. PR AIDO Code uniquement pour registres **d'exemple**, restitution d'événements publics, codes de sortie et docs si la façade moteur l'exige.
4. Adapter le plan M4 sans réécrire SQL/états. Reprise auditée de WI-M4-03 après la recette.
5. Release moteur, puis frontend, **dans de nouveaux venvs**, préserver versions précédentes ; vérifier `aido version`, exécuter `aido -p status`, recette DEV A/DEV B/QA/merge, rollback et réactivation.
6. Ne jamais déclarer Jarvis stable sur la seule absence de crash pendant un test ; exiger critères mesurables de marge mémoire et plusieurs recettes consécutives sans erreur AMD/OOM.

## Tableau de suivi à renseigner par les exécutions

| Étape | Défaut initial | Cause prouvée | Correctif | Gemma | Qwen3.6 | Régression | Final |
|---|---|---|---|---|---|---|---|
| WI-M4-01 | anciens blocages Qwen | à relier aux logs | déjà livré dans M4 | non testé | non testé | existants | COMPLETED historique |
| WI-M4-02 | revue Qwen interrompue | délai observé, pas cause amont certifiée | fallback cloud déjà livré | non testé | non testé | existants | COMPLETED historique |
| WI-M4-03 | 6 tentatives DEV A sans verdict ni commit | non établie | à faire | non testé | non testé | à faire | FAILED |
| Éligibilité multi-modèle | modèle optionnel absent coupe Ollama | `ALL(required_models)` dans adaptateur | à faire | non testé | non testé | à faire | OUVERT |
| Sécurité GPU/RAM | redémarrages et erreurs AMD rapportés | inconnue | protections ciblées à faire | non testé | test 32K interdit | à faire | OUVERT |

**Interdiction de considérer ce document comme un résultat de recette Jarvis.** Toute donnée produite par une future exécution doit être distinctement datée, attribuée et liée aux logs/SHAs.
