# Interface utilisateur (UI)

- Réutilise les composants, styles, variables de thème et interactions du projet. Garde une hiérarchie lisible et des libellés traduisibles.
- Vérifie petites largeurs, textes longs, vide, chargement, erreur et actions désactivées. En terminal, couvre le redimensionnement et les sorties attendues.
- Rends les états lisibles sans dépendre de la couleur seule. Respecte focus, contraste et sémantique. Affiche l’état fourni par le moteur.
- **REUSE CONTEXT FIRST** : réutiliser les informations, références, preuves et décisions déjà disponibles avant toute nouvelle recherche ou lecture.

## Bibliothèques d’icônes et d’illustrations

- **Icônes de commande** : réutilise d’abord la famille déjà présente. Sinon, pars de [Tabler Icons](https://tabler.io/icons) ([MIT](https://github.com/tabler/tabler-icons/blob/main/LICENSE)). [Lucide](https://lucide.dev/icons/) ([conditions ISC et MIT selon les fichiers](https://lucide.dev/license)) et [Phosphor](https://phosphoricons.com/) ([MIT](https://github.com/phosphor-icons/core/blob/main/LICENSE)) sont des alternatives ; ne mélange pas les styles sans raison.
- **Illustrations** : [Open Doodles](https://www.opendoodles.com/about) (CC0, personnages et scènes). [OpenMoji](https://openmoji.org/about/) ([CC BY-SA 4.0 pour les graphismes](https://github.com/hfg-gmuend/openmoji/blob/master/FAQ.md)) est une option pour des pictogrammes illustrés si l’attribution et la licence des adaptations redistribuées conviennent au projet.
- Ne redessine pas une commande standard si une icône éprouvée convient. Prends le SVG à la source officielle et n’ajoute pas une dépendance uniquement pour quelques icônes. Vérifie la licence du fichier précis, garde la notice requise et indique l’URL, le nom de l’asset et sa version ou révision à côté des ressources. Gratuit ou visible en ligne ne veut pas dire réutilisable.
- Garde un style, une épaisseur et un contraste cohérents. Vérifie le rendu à la taille réelle, le libellé de l’action, la zone tactile et des états distincts autrement que par la couleur (par exemple une icône barrée pour le son coupé).
