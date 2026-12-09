# Cycle Instructions — maîtrise du contexte des workers

**Statut : `instructions-engine` est le `Current milestone` du moteur, `APPROVED`
(approbation du plan, distincte de la disponibilité des workers, qui ne conditionne
que l'exécution).** Ce document porte les mesures
de départ, le protocole et les conditions d'activation. Le contrat des
WorkItems est dans `ROADMAP.md`. WI-INSTR-01 est livré en v0.2.17 (contexte du
MVP transmis à chaque phase, ordre d'autorité, refus d'un contexte trop long) ;
voir [PROJECT_CONFIG](PROJECT_CONFIG.md#what-a-development-worker-receives).

## Principe

Factoriser les instructions comme du code : DRY, KISS, YAGNI, REUSE FIRST,
responsabilité unique, composition, divulgation progressive. Deux niveaux, sans
appel LLM supplémentaire, sans compresseur externe, sans nouveau framework :

1. **À la source** (conception et maintenance des guides) : une source
   canonique par règle générique ; les guides spécialisés ne gardent que leurs
   compléments.
2. **À l'exécution** : les constructeurs de prompts existants composent les
   seuls blocs utiles à la phase et à la tâche. Dédupliquer seulement des blocs
   strictement identiques, de même portée et de même autorité. Deux phrases
   proches mais de portée ou de responsabilité différente restent toutes deux.
   Dédupliquer n'est pas supprimer une contrainte.

Les contrôles critiques (permissions, indépendance de DEV B, QA liée au SHA,
gouvernance Git) restent appliqués par le code, jamais par un texte.

## Mesures de départ (2026-12-09, estimation caractères / 4)

| Bloc | Caractères | Tokens |
|---|---|---|
| En-tête du contexte MVP (ordre d'autorité) | 729 | 182 |
| Règles d'exécution, commit, clôture (constantes) | 741 | 185 |
| `AGENTS.md` du moteur | 1872 | 468 |
| Guide DEV | 1014 | 254 |
| Guide REVIEW | 746 | 186 |
| Guides UX, UI, QA | 645, 619, 626 | 161, 155, 156 |
| Ligne `REUSE CONTEXT FIRST` (copiée dans 6 fichiers) | 149 | 37 par copie |

Un prompt DEV A avec guides chargés pèse environ 1,5 k tokens, dont l'objectif
et les critères du jalon (environ 400 tokens sur AIDO Code). Constats :

- **Le gain en tokens d'une factorisation des guides est faible** : environ 40
  à 100 tokens par phase, soit quelques pour cent du prompt statique, et moins
  encore d'une exécution entière dominée par les lectures et les appels d'outils.
  Son intérêt est la cohérence et la maintenance d'une source unique.
- **Les guides de rôle n'atteignent aujourd'hui aucun worker** : le chargement
  est conditionné par `Instruction scope:`, qu'aucun WorkItem actif ne déclare.
  Optimiser leur chargement d'exécution avant la décision sur `instruction_scope`
  serait optimiser du code qui ne tourne pas.
- **La redondance la plus coûteuse est à vérifier ailleurs** : un backend qui
  découvre `AGENTS.md` lui-même (Codex, OpenCode, à confirmer par version dans
  WI-INSTR-02) le recevrait deux fois si le moteur l'injectait aussi, soit 468
  tokens en double. S'y ajoutent `initial_prompt` de `aido.yaml`, qui répète
  REUSE FIRST, KISS, YAGNI déjà présents dans `AGENTS.md`.

Ordre de travail qui en découle : décider d'abord ce qui est chargé et
découvert (WI-INSTR-02), puis factoriser (WI-INSTR-03), puis mesurer l'effet
sur le travail (WI-INSTR-05).

## Dépendances

```
WI-DOC-01 → WI-INSTR-02 → WI-INSTR-03 ─┐
                       └→ WI-INSTR-04 ─┴→ WI-INSTR-05
```

WI-INSTR-03 et WI-INSTR-04 sont indépendants entre eux. WI-DOC-01 est séparé
entre les dépôts : celui du moteur (`ROADMAP.md` moteur) et WI-DOC-02 dans
AIDO Code (`ROADMAP.md` d'AIDO Code), sans dépendance entre eux. Un WorkItem
du moteur ne modifie pas le dépôt AIDO Code.

## Limites connues des garde-fous de WI-INSTR-01

Conservés tels quels jusqu'à mesure, sans troncature destructive :

- les tailles (8000 et 4000 caractères) sont en caractères, pas en tokens ;
- les fenêtres de contexte diffèrent selon les modèles ;
- `mvp.objective` assemble des responsabilités différentes (règles du projet,
  objectif du jalon, chemins des sources) que le moteur ne distingue pas.

Ne pas multiplier les abstractions pour un problème encore rare : un contexte
au-delà de la limite est refusé avec un message explicite. Les projets réels
mesurent environ 1000 caractères (objectif) et 700 (critères).

## Protocole de mesure de la factorisation (WI-INSTR-03)

Déterministe, hors ligne, sans appel de worker :

1. **Avant** : construire, avec les constructeurs réels, le prompt de chaque
   phase (DEV A, DEV B, DEV FIX) pour un WorkItem de référence de chaque projet
   (moteur, AIDO Code), avec et sans guides chargés. Enregistrer caractères et
   tokens par bloc et par phase.
2. **Factoriser** les guides et le chargement.
3. **Après** : rejouer la même construction, comparer bloc à bloc.
4. **Conservation** : un fichier de données liste les règles protégées
   (négations, contraintes opérateur, provenance, critères, règles de sécurité
   et de gouvernance). Un test vérifie que chaque règle protégée figure dans
   chaque prompt composé où elle s'appliquait avant. Une règle absente fait
   échouer le test, quelle que soit l'économie de tokens.
5. **Packaging** : installer la wheel hors du dépôt, vérifier que les guides
   sont trouvés et qu'aucune instruction de développement du dépôt n'est
   injectée dans un projet tiers.

Critère de décision : garder la factorisation si la conservation est totale et
si la source canonique est unique. Le gain en tokens est rapporté, pas exigé.

## Protocole de mesure du comportement (WI-INSTR-05)

Trois configurations sur les mêmes tâches, modèles et critères de QA :
référence, guides optimisés, guides optimisés avec skills spécialisés.

- **Tâches discriminantes** : le résultat ne s'obtient pas en lisant une autre
  copie de la consigne dans le workspace (la recette de WI-INSTR-01 n'était pas
  discriminante pour cette raison). Exemples : une règle absente du workspace
  et fournie seulement par le contexte transmis ; un défaut introduit dans un
  diff que DEV B doit trouver ; une contrainte négative à ne pas violer.
- **Mesures** : réussite fonctionnelle, défauts détectés, tokens observables
  (entrée et sortie, si le backend les expose), durée, appels d'outils, échecs
  et reprises. Plusieurs répétitions par cellule : un seul essai ne conclut pas.
- **Isolation** : registre de workers dédié à l'essai, sans modifier le
  registre de l'opérateur ; aucun skill ni guide personnel ajouté à l'insu de
  l'essai.

### Budget de consommation (à valider avant tout appel autorisé)

Formule : `runs = tâches × configurations × répétitions × backends`. Proposition
de départ : 3 tâches × 3 configurations × 3 répétitions = 27 runs par backend.

| Étape | Backend | Coût | Autorisation |
|---|---|---|---|
| A | OpenCode NVIDIA (Vivi), Ollama local | quota NVIDIA, électricité locale | non payant, à confirmer |
| B | Claude Code | quota d'abonnement, à estimer à partir de A | requise |
| C | Codex | quota d'abonnement, à estimer à partir de A | requise |

Faire A d'abord. Les étapes B et C ne sont lancées qu'avec un plafond de runs
et de tokens approuvé par l'opérateur et selon ce que A a montré.

## Compaction native

Les backends et Ralph ont chacun leurs mécanismes de compaction de contexte.
WI-INSTR-02 les documente. Ni modification ni activation systématique dans ce
cycle. Toute intégration future d'un outil externe de compression exige un
audit de sécurité préalable.

## Conditions d'exécution

L'approbation du plan (`Status: APPROVED`) n'exige aucun worker. L'exécution
d'un WorkItem exige une paire indépendante : DEV A et DEV B ont des modèles
distincts, jugés sur le modèle réellement exécuté.

- **Paire utilisée :** Vidia sur `nvidia/nvidia/nemotron-3-ultra-550b-a55b` et
  Vivi sur `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, fournisseur NVIDIA,
  backend OpenCode, non payants.
- **Registre :** un `workers.yaml` isolé dans un `XDG_CONFIG_HOME` temporaire,
  qui ne contient que ces deux workers. Le registre global de l'opérateur n'est
  jamais modifié, et `aido.yaml` ne déclare aucun worker (contrat du frontend).
  Les workers Claude et Codex, payants, restent hors de l'exécution.
- **Un WorkItem à la fois** : le pilotage appelle l'API publique avec
  `max_cycles=1`, ce qui évite d'enchaîner WI-INSTR-05 après ses dépendances.
- **Intégration Git :** la fusion gouvernée avance `main` en local. Chaque
  incrément est poussé sur une branche dédiée, passe par une PR et la CI, puis
  est fusionné en squash ; `main` local est ensuite réaligné sur `origin/main`
  après vérification que les arbres sont identiques. Les commits gouvernés
  restent atteignables par leur branche et leur tag `feature/<wi>/done`.
- WI-DOC-01 s'exécute dans le moteur, WI-DOC-02 dans AIDO Code.
