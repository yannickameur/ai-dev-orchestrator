# ROADMAP — AI Dev Orchestrator

Seule la section `## Current milestone` est un contrat exécutable. Toutes les
autres sections sont du plan : elles ne créent aucun WorkItem. Git et les tags
conservent l'historique.

## État des versions

| Moteur | AIDO Code associé | Contenu | État |
|---|---|---|---|
| 0.2.22 | 0.2.13 | `reconcile` (0.2.21), `cancel` (0.2.22) | Publié (release GitHub) |
| 0.2.23 | 0.2.14 | Budget DEV paramétrable : 900 s, puis au plus 2 × 300 s sur progression nouvelle | Sur `main` local, ni poussé ni publié |
| 0.2.24 | 0.2.15 | QA par étape `workitem`, `post_merge`, `release` ([contrat](docs/QA_GOVERNANCE.md#delivery-stages-and-campaigns)) | Publié (release GitHub) |
| 0.2.25 | 0.2.16 | Cause d'un contrôle non passé, repli sur refus de quota Codex, `TMPDIR` privé, verdict par maquette, `check_updates()` | Publié (release GitHub) |
| 0.2.26 | 0.2.16 | Codex n'est plus relancé par Ralph après 300 s sans affichage, TDD solo dans chaque phase de développement, lanceur `scripts/run_recipe.py`, sources d'icônes dans les guides UI/UX | Publié (release GitHub) |
| 0.2.27 | 0.2.17 | Entrée standard des workers et des contrôles toujours fermée : Codex ne reste plus bloqué au démarrage selon la façon de lancer AIDO | Publié (release GitHub) |
| 0.2.28 | 0.2.18 | Toute reprise (revue, attente de quota, QA seule) se place d'abord sur la branche du WorkItem ; `reopen` accepte un lot resté en cours après une exécution refusée ; approbation d'un changement exact de test protégé ; ping du modèle NVIDIA avant de lui confier un travail | Publié (release GitHub) |
| 0.2.29 | 0.2.18 | Un script jetable qui échoue ne déclenche plus d'alerte de plantage Ubuntu : le moteur journalise un avertissement (WorkItem, worker ou contrôle, heure, cause) | Publié (release GitHub) |
| 0.2.30 | 0.2.18 | DEV B revoit le code puis le produit ; signe de vie léger de chaque modèle avant de lui confier un travail (Claude, Codex, NVIDIA) ; pause d'un worker après des pannes répétées et remise en service par l'API ; aucun processus oublié après une exécution ou un arrêt brutal ; tests isolés des réglages Git du poste | Publié (release GitHub) |

La paire 0.2.25 / 0.2.16 contient les trois lignes précédentes.

Acquis du moteur : exécution et reprise gouvernées, sélection des workers par
capacité et disponibilité, attente durable d'un quota dont le reset est annoncé
par la sonde, revue DEV B indépendante jugée sur le modèle réellement exécuté, QA
déterministe liée au SHA, intégration Git confirmée avant clôture, contexte du
jalon transmis à chaque phase, guides de rôle chargés par `Instruction scope:`,
admission des modèles locaux par profil qualifié, échéance d'inactivité bornée.
Depuis 0.2.25 : [cause d'un contrôle non passé](docs/QA_GOVERNANCE.md#cause-of-a-check-that-did-not-pass)
conservée et transmise au DEV FIX, repli après un
[refus de quota](docs/ENGINE_EVENTS.md#quota-refusal-during-an-execution),
[`TMPDIR` privé](docs/PROJECT_CONFIG.md#private-tmpdir) par exécution et
[signalement des mises à jour](docs/UPDATES_CYCLE.md).

- [Releases](https://github.com/yannickameur/ai-dev-orchestrator/releases)
  · [Preuves P2](docs/P2_ACCEPTANCE.json)

## Règles et état persistant

- REUSE FIRST, KISS, YAGNI. Le moteur décide et AIDO Code affiche les résultats
  via le contrat existant. Une seule couche d'orchestration. HA-AI reste hors
  périmètre.
- Un changement du moteur part d'un défaut constaté, reproductible et non
  résoluble dans le projet cible.
- Le déblocage manuel (Git, livraison) reste une voie de secours autorisée ;
  `reconcile_delivery` et `cancel_work_item` rétablissent ensuite un état
  cohérent.
- Aucun gate requis n'est contourné ; un contrôle encore valide n'est pas refait
  sans motif.
- SQLite conserve ce qu'il faut pour reprendre au bon point et prouver les
  décisions : états, attentes, exécutions, passations, revue, QA et SHA. Les
  états des jalons antérieurs sont inertes et ne sont pas réécrits.

## Lots proposés

`worker-health` est livré en 0.2.30 ; reste à faire dans AIDO Code : afficher les pauses et remettre un worker en service. L'activation d'un lot demande la validation du PO, le passage du
lot en `## Current milestone`, puis `Status: APPROVED`.

| Priorité | Lot | Nature | Dépôts | Dépend de |
|---|---|---|---|---|
| P1 | Pauses des workers — affichage et remise en service | code | AIDO Code | aucune |
| P1 | M6 `aido doctor` — diagnostic de santé | code | moteur, puis AIDO Code | aucune |
| P2 | `phase-metrics` — durée et consommation par phase | code | moteur, puis AIDO Code | aucune |

`qa-evidence`, `quota-failover`, `exec-tmp-isolation`, `ui-acceptance` et
`updates-engine` sont livrés en 0.2.25, réalisés hors cycle AIDO. Restent à
confirmer ou à traiter sur besoin constaté :

- `ui-acceptance` : la règle n'a été vérifiée que hors ligne (le guide de revue
  et les critères parviennent à DEV B). Le prochain lot d'écran réel doit
  confirmer que chaque référence est ouverte, que le verdict par écran figure au
  compte rendu et qu'un écart bloquant est refusé. Reprendre le moteur seulement
  si cela ne suffit pas.
- `quota-failover` : seul le refus Codex est reconnu. Un autre backend demande
  d'abord une fixture réelle anonymisée.
- `exec-tmp-isolation` : sur Linux, après un arrêt brutal, le prochain `run`
  prend le verrou exclusif du projet, arrête et signale les processus qui
  portent encore une marque enregistrée de ses workers ou contrôles QA, y
  compris après `setsid`. La reprise laisse en place les processus sans marque
  enregistrée ou lisible, ainsi que les anciens fichiers temporaires.
- Updates : la comparaison d'empreintes des modèles Ollama repose sur un
  comportement non documenté du registre.

## Current milestone

Status: APPROVED

### ID

worker-health

### Objective

Rendre l'exécution des workers fiable : DEV A développe, DEV B (autre worker, autre modèle) revoit le code puis le produit intégré ; aucun processus oublié, des tests qui se nettoient, et un travail confié seulement à un worker qui répond.

Revue du produit : la QA du moteur se limite aux commandes du projet et personne n'est chargé d'utiliser le produit. DEV B le fait dans sa revue, sans exécution supplémentaire.

Processus : le 2026-12-31, 26 `flutter_tester` sont restés actifs après des exécutions interrompues, pour environ 6 Gio. Cause observée sur un lot en cours : OpenCode ouvre son shell dans une autre session POSIX, que `_terminate_process_group` ne voit pas ; ces descendants conservent l'environnement reçu du moteur. Le test qui attendait sans fin est un défaut distinct du projet cible.

Santé : ne confier un travail qu'à un worker qui répond, à un coût négligeable, et écarter quelque temps un worker qui tombe en panne à répétition. Aujourd'hui, seul NVIDIA est interrogé sur le modèle du worker, par un appel OpenCode d'environ 8 000 jetons ; la sonde Claude en consomme environ 27 000 et interroge un autre modèle ; Codex ne donne que son quota. Rien n'est retenu d'une panne une fois l'exécution finie.

Faits mesurés le 2026-12-31, à reprendre comme données de test, sans appel réel en CI :

- Codex `app-server` : `model/list` après `initialize` répond en 0,5 s sans inférence ; chaque élément de `result.data` porte `model`.
- Claude : `claude -p --model <modèle> --tools "" --system-prompt "Reply OK." --strict-mcp-config --setting-sources "" --output-format stream-json --verbose "OK"` coûte environ 600 jetons et émet toujours `rate_limit_event` avec `unifiedWindows` (`five_hour`, `seven_day`). Un modèle inconnu donne le code de sortie 1.
- NVIDIA : `POST https://integrate.api.nvidia.com/v1/chat/completions` avec `max_tokens: 1` coûte 20 jetons. L'identifiant est celui du registre sans son premier préfixe `nvidia/`. Modèle absent : 404 ; clé refusée : 401.

### Acceptance criteria

- Chaque worker choisi, pour développer comme pour relire, a un modèle qui a donné signe de vie depuis moins de 10 minutes.
- Seules les pannes du worker comptent. Un quota épuisé, un arrêt manuel, un délai dépassé, un test figé ou un refus motivé du travail ne mettent jamais un worker en pause.
- Une mise en pause est toujours visible : qui, pourquoi, jusqu'à quand. Aucun secret dans un message, un journal ou l'état persistant.
- Aucun test n'appelle un fournisseur réel ni n'écrit dans le dossier personnel de l'utilisateur.
- DEV B revoit le code et le produit dans une seule exécution ; les commandes QA obligatoires restent nécessaires à l'intégration.
- À la fin d'une exécution, aucun processus qu'elle a lancé ne reste actif ; aucun processus étranger n'est arrêté.

### WorkItems

#### WI-TESTS-01 — Tests indépendants et qui nettoient derrière eux

Dependencies: none
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- La consigne native de développement, correction et relecture demande, en quelques phrases valables pour tout langage : chaque test passe seul, en suite et dans un autre ordre ; il prépare son propre état et ne partage rien de modifiable ; le nettoyage est enregistré dès qu'une ressource est ouverte (base, fichier, flux, minuteur, processus, état global) et s'exécute aussi en cas d'échec ; toute attente est bornée, sans pause arbitraire ; les aides de test du projet sont réutilisées.
- La relecture vérifie ces points sur les tests du diff et corrige un défaut avéré. Un test protégé n'est pas modifié sans l'approbation existante.
- Ces règles parviennent à DEV A, DEV FIX et DEV B, avec ou sans `Instruction scope:`, sans dépendre d'un skill. La consigne TDD existante est inchangée.
- Les guides `resources/roles/dev` et `review` de ce dépôt donnent l'équivalent pytest en une ligne chacun (fixtures avec `yield`, `tmp_path`, `monkeypatch`), sans répéter la consigne native.

#### WI-QA-01 — DEV B revoit le code, puis le produit

Dependencies: WI-TESTS-01
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- La consigne native de DEV B demande deux temps dans la même exécution : la revue du code, puis celle du produit intégré. Pour la seconde, il utilise le produit par ses points d'entrée réels, vérifie chaque critère d'acceptation, les erreurs et les régressions sur ce qui a changé et ce qui en dépend, puis corrige en TDD les défauts avérés.
- Son compte rendu donne un résultat par critère : vérifié, corrigé, ou non vérifié avec la raison. Un critère non vérifié n'est jamais présenté comme conforme. Un défaut qu'il ne peut pas corriger est signalé par l'événement d'échec existant.
- La consigne vaut pour tout projet, avec ou sans `Instruction scope:`, y compris à la reprise. DEV A et DEV FIX ne la reçoivent pas.
- Avec `Instruction scope:`, DEV B reçoit aussi `resources/roles/qa/AGENTS.md` s'il existe à la base Git ; son absence ne change rien. Celui de ce dépôt s'adresse à DEV B et ne répète ni le guide `review` ni la consigne native.
- Aucune exécution, phase ni statut nouveau. Les commandes QA du projet et le verdict du moteur sont inchangés.
- `docs/MULTI_ROLE_GUIDANCE.md`, `docs/QA_GOVERNANCE.md` et l'inventaire des instructions décrivent ce rôle.

#### WI-SANTE-01 — Signe de vie de Codex sans inférence

Dependencies: WI-QA-01
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Le ping Codex est positif si le modèle demandé figure dans `model/list`, négatif s'il n'y figure pas.
- Une erreur, une réponse illisible ou un délai de 30 s dépassé donnent un ping négatif, sans exception, et le processus lancé est terminé.
- La sonde de quota existante garde son comportement ; l'échange avec `app-server` n'est pas dupliqué.

#### WI-SANTE-02 — Sonde et signe de vie de Claude allégés

Dependencies: WI-SANTE-01
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- La sonde Claude part sans outils, sans serveurs MCP, sans réglages utilisateur et avec une consigne système courte ; elle rapporte les mêmes quotas et disponibilités qu'avant.
- Le ping Claude envoie la même demande légère au modèle du worker, pas au modèle de la sonde ; il est positif seulement si un résultat sans erreur revient.
- Un modèle inconnu, une erreur ou un délai de 60 s dépassé donnent un ping négatif, sans exception.

#### WI-SANTE-03 — Signe de vie NVIDIA par appel direct

Dependencies: WI-SANTE-02
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Le ping NVIDIA est une requête directe d'un seul jeton en sortie, sans lancer OpenCode, avec la clé de `NVIDIA_API_KEY` et l'identifiant du modèle sans son premier préfixe `nvidia/`.
- Il est positif sur une réponse 200 contenant un choix ; négatif sur 401, 404, autre erreur, réponse illisible ou délai de 60 s dépassé, sans exception.
- La clé n'apparaît dans aucun message, journal ou exception. Aucune dépendance nouvelle.

#### WI-SANTE-04 — Signe de vie valable dix minutes

Dependencies: WI-SANTE-03
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Un ping positif vaut 10 minutes pour ce fournisseur et ce modèle, quel que soit le worker ; ensuite le modèle est interrogé de nouveau.
- Une exécution réussie vaut un ping positif pour le modèle réellement utilisé.
- Un ping négatif n'est jamais conservé : la sélection suivante interroge de nouveau, si bien qu'un worker revient seul dès que son modèle répond, par exemple après le renouvellement d'une clé.
- La règle s'applique à la sélection d'un développeur comme d'un relecteur. Un modèle Ollama n'est jamais chargé pour un ping.
- `docs/PROJECT_CONFIG.md` (sélection, NVIDIA) décrit ces règles.

#### WI-SANTE-05 — Règles de pause d'un worker

Dependencies: WI-SANTE-04
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Compte comme panne : une erreur technique (`technical_error`), ou une inactivité pendant laquelle le worker n'a rien produit depuis son lancement. Aucune autre cause d'arrêt ne compte ni n'efface le compteur.
- Trois pannes sur trois WorkItems différents, sans succès du worker entre elles, le mettent en pause 1 heure. Plusieurs pannes sur le même WorkItem comptent une fois.
- À la fin d'une pause, le worker est de nouveau sélectionnable. Un succès remet compteur et palier à zéro ; une seule nouvelle panne déclenche le palier suivant : 24 heures, puis 7 jours, puis hors service sans date de fin.
- Une remise en service manuelle, avec un motif obligatoire, remet compteur et palier à zéro.
- L'état survit à un redémarrage et est commun à tous les projets de l'utilisateur. Il contient le worker, le palier, la fin de pause, les WorkItems et causes comptés, jamais de sortie de worker.
- Un état illisible n'empêche pas AIDO de travailler : aucun worker n'est alors en pause et un avertissement le dit.

#### WI-SANTE-06 — Pauses appliquées à la sélection

Dependencies: WI-SANTE-05
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Le résultat de chaque exécution de développement, de relecture ou de correction est transmis aux règles de WI-SANTE-05.
- Un worker en pause ou hors service n'est choisi ni pour développer ni pour relire ; le travail passe au worker éligible suivant sans arrêter le lot.
- Si tous les workers éligibles sont en pause, le refus nomme chaque worker, sa cause et la fin de sa pause. AIDO n'utilise jamais un worker en pause en silence.
- Chaque mise en pause produit un avertissement dans le journal et un événement public `worker.paused` : worker, WorkItem, cause, palier, fin de pause.
- `docs/ENGINE_EVENTS.md` et `docs/PROJECT_CONFIG.md` décrivent l'événement et les paliers.

#### WI-SANTE-07 — État et remise en service par l'API publique

Dependencies: WI-SANTE-06
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- `OrchestratorEngine.workers()` et `status()` exposent pour chaque worker son éventuelle pause : cause, palier, fin ou absence de fin. La lecture n'écrit rien et ne crée aucun fichier.
- Une méthode publique remet un worker en service avec un motif obligatoire ; un worker inconnu ou qui n'est pas en pause est refusé clairement.
- Les appels existants d'AIDO Code continuent de fonctionner sans modification.

#### WI-PROC-01 — Aucun processus d'une exécution ne lui survit

Dependencies: WI-SANTE-07
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Chaque exécution (worker ou contrôle QA) transmet à ses descendants une marque unique par l'environnement. À sa fin, tout processus du même utilisateur qui porte cette marque est terminé, même passé dans une autre session (`setsid`) ou rattaché à systemd.
- Vrai après une fin normale, une exception, un délai ou une inactivité, un refus de quota et une annulation : SIGTERM, puis SIGKILL après un délai borné, et la fin effective est attendue. Le statut, la sortie et les résultats de l'exécution ne changent pas.
- Un processus sans la marque, ou dont l'environnement est illisible, n'est jamais arrêté ; un numéro de processus réutilisé entre-temps non plus. Un émulateur, un serveur adb ou une session lancés hors de l'exécution restent donc intacts.
- Les processus arrêtés sont signalés par le canal existant (`execution.cleanup`, journal, sortie du contrôle) ; ceux qui résistent aussi.
- Tests sur de vrais processus jetables (parent, enfant, petit-enfant, processus détaché, processus étranger), sans Flutter ni IA. Le mécanisme de `posix_subprocess.py` et `exec_tmp.py` est étendu, pas doublé.

#### WI-PROC-02 — Reprise après un arrêt brutal d'AIDO

Dependencies: WI-PROC-01
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Si AIDO a été tué, le `run` suivant du même projet, une fois son verrou obtenu, termine et signale les processus marqués par une exécution antérieure de ce projet, avant de lancer un worker.
- Les processus d'un autre projet, d'un `run` encore actif ou sans marque ne sont jamais touchés. `status` et `validate` n'arrêtent rien.
- `docs/PROJECT_CONFIG.md` (Private TMPDIR) et la limite `exec-tmp-isolation` de cette roadmap décrivent le nouveau comportement et ce qui reste hors de portée.

#### WI-TESTS-03 — Les tests n'utilisent pas les réglages Git du poste

Dependencies: WI-PROC-02
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Tous les dépôts Git créés par la suite de tests ignorent la configuration Git globale et système du poste, y compris dans les sous-processus lancés par les tests : ni ses hooks, ni son identité, ni ses alias ne s'y appliquent.
- Un test place un hook global témoin qui échoue et constate qu'un commit dans un dépôt de test réussit sans l'exécuter. Il échoue sans la correction.
- Le réglage est posé une seule fois, dans la préparation commune des tests, et l'environnement d'origine est rétabli à la fin.
- Un test qui vérifie le comportement d'un hook ou d'une identité le configure lui-même dans son dépôt.
- Le code du moteur, les hooks du poste, ceux du projet et les contrôles d'identité des vrais commits ne changent pas.
- Aucun test n'est supprimé, ignoré ni allégé.

### QA

#### QA-ENGINE — Full offline engine suite

Kind: unit_test
Required: true
Timeout: 1800
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

### Out of scope

- Commande et affichage dans AIDO Code : lot suivant, après publication du moteur.
- Paliers ou durées configurables, surveillance continue, changement du registre des workers ou de l'ordre de sélection.

## Prochain lot proposé — M6 Doctor

Status: DRAFT (non exécutable).

Objectif : établir la santé de l'installation, des workers et du projet, en lecture seule, sans réparer automatiquement ni, par défaut, appeler de modèle. Les sondes des fournisseurs et le ping des modèles sont facultatifs et explicitement demandés ; les résultats non observés restent `UNKNOWN`.

Spécification et critères testables : [docs/DOCTOR_SPEC.md](docs/DOCTOR_SPEC.md).

- WI-DOC-01 : rapport typé et diagnostics locaux, moteur.
- WI-DOC-02 : sondes facultatives et projet courant, moteur.
- WI-DOC-03 : commande et rendu, AIDO Code, après publication de l'API moteur.

Ce lot n'est pas activé. Il suit `worker-health`, dont il affichera les pauses, et nécessite une validation explicite avant développement.

## Lot en attente — phase-metrics

Status: DRAFT (non exécutable).

Lot P2, reste de P14. `execution_times()` donne le temps d'exécution IA par fournisseur ; l'opérateur doit voir par WorkItem le temps écoulé en DEV A, DEV B, DEV FIX, QA et attente, pour régler budgets et découpage sur des mesures.

**Acceptance criteria**

- Un instantané public typé donne la durée par WorkItem et par phase ; une métrique non fournie reste `UNKNOWN`.
- Aucune influence sur la sélection des workers ni sur le verdict QA.
- Tests hors ligne avec et sans tokens. Les événements et stores existants sont réutilisés.

**WorkItems**

**WI-PHASE-01 — Instantané des durées par phase**

Dependencies: none
Capabilities: development
Instruction scope: backend

Acceptance criteria:

- Tests avec des exécutions DEV A, DEV B, DEV FIX, des runs QA et une attente : chaque durée est attribuée à sa phase, une donnée absente reste `UNKNOWN`.
- Lecture seule : aucun schéma nouveau sans nécessité démontrée, aucune écriture pendant `status`.

**QA**

**QA-ENGINE — Full offline engine suite**

Kind: unit_test
Required: true
Timeout: 600
Argv: ["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

**Out of scope**

- Affichage dans AIDO Code (lot frontend ultérieur), coûts monétaires et optimisation automatique.

## Backlog différé

Ces sujets gardent leurs exigences ; aucun n'est prêt à être activé.

### Supervision et budget DEV

Le budget DEV (0.2.23) remplace la proposition de supervision par progression Git
([#128](https://github.com/yannickameur/ai-dev-orchestrator/issues/128), fermée).
Aucun changement de délai sans mesure ni recette ; un battement de cœur ne vaut
pas progression. Des phases longues et actives atteignent le plafond de 1500 s :
ajuster d'abord `execution.dev_budget` dans le projet ou découper le WorkItem.
Le budget de reprise d'un WorkItem est commun à DEV A, DEV FIX et DEV B ; le
revoir seulement si le cas se reproduit depuis que les refus de quota ne le
consomment plus (0.2.25).

### QA

- Distinguer une régression du WorkItem, un diagnostic préexistant et une preuve
  de recette manquante ; préférer une règle dans le projet cible. Ne jamais
  ignorer une nouvelle erreur.
- Un échec d'environnement va aujourd'hui au DEV FIX et compte dans les cycles
  QA. Réévaluer sur usage, maintenant que la cause est transmise (0.2.25).
- Suites possibles, sur usage réel : consigner une recette manuelle ciblée liée
  au SHA, transmettre à DEV B un compte rendu de DEV A, inclure une identité
  d'environnement dans la réutilisation des résultats.

### Contexte et coût des workers

Base mesurée : [INSTRUCTIONS_CYCLE](docs/INSTRUCTIONS_CYCLE.md).

- Hypothèse à mesurer : désactiver `memories`, `tasks` et `skills` de Ralph sur
  la route NVIDIA/OpenCode réduirait l'entrée relue d'environ 10 %.
- Factorisation des guides, isolation des environnements de workers et bancs de
  comportement (WI-INSTR-03 à 05) restent différés.
- Évaluer séparément Ponytail, Token Skill / compression de contexte et
  Graphify, contre les fonctions natives de Codex, Ralph et des fournisseurs, sur
  les mêmes tâches, modèles et critères de QA, avec tokens d'entrée et de sortie
  mesurés. Aucune installation globale ni injection permanente.

### Modèles locaux : qualification et budget mémoire dynamique

L'admission par profil qualifié est livrée (v0.2.5) ; sans profil qualifié, un
worker local n'est jamais admis et ne sert pas de repli. Le remplacement du
garde-fou fixe de 6 Gio par un budget dynamique n'est pas qualifié sur Jarvis.
Exigences conservées :

- Calculer le budget sur l'hôte qui exécute Ollama : plus petite marge entre
  `MemAvailable` et les limites cgroup applicables, moins une réserve système
  adaptative justifiée, avec plancher validé ; sans double déduction, borne basse
  zéro, le swap n'augmentant jamais le budget.
- Estimer le besoin complet avant chargement (poids et quantification, contexte
  et cache KV, buffers du runner, modèles auxiliaires, outils). Dépassement :
  INELIGIBLE ; donnée manquante ou périmée : UNKNOWN. Endpoint distant : sa
  propre télémétrie. Aucun plafond fixe en Gio ni seuil fondé sur la taille.
- En pression dangereuse (swap, pression mémoire, cgroup), arrêter proprement,
  enregistrer un échec et reprendre par le repli cloud autorisé. Gros modèles
  séquentiels. Après un refus, ne pas répéter à conditions inchangées.
- Qualification : processus Ollama jetable, une inférence, un modèle, contexte
  4096, batch 128, seuils d'arrêt préparés avant ; comparer besoin estimé et pic
  observé, vérifier refus, arrêt et repli. HA-AI, service Ollama partagé, GPU
  global et protections OOM restent intacts.

### Autres sujets approuvés

- **P15 — Optimisation de prompts** (approuvée pour étude) : dépend de
  `phase-metrics` ; MESURER → IDENTIFIER → DATASET → OPTIMISER → QA → COMPARER →
  DÉCISION HUMAINE ; jamais de modification automatique en production.
- **P16 — Revue de simplification** (approuvée pour revue) :
  `Project.current_mvp_id` (compatibilité SQLite et API à analyser) ; empreinte
  d'environnement QA non Python rejetée sans besoin réel.

### Propositions `À VOTER`

| ID | Question |
|---|---|
| P5 | Continuer la validation sur des projets externes plus complexes ? |
| P6 | Étendre la gouvernance Git locale à push/PR/statut CI distants ? |
| P7 | Une instance gérant plusieurs projets isolés ? |
| P8 | Exécution parallèle de WorkItems/projets/workers ? |
| P9 | QA avancée/externe, seulement quand une stack réelle l'exige ? |
| P10 | Isolation de la QA lecture seule (worktree/copie vs solution Ralph) ? |
| P11 | Productiser le cycle planning → approbation → application de roadmap ? |

Aucun WorkItem n'est créé pour une proposition `À VOTER` sans vote explicite.
