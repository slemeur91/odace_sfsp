# Changelog

Toutes les évolutions notables de l'intégration Schneider Odace SFSP sont consignées ici.

Le détail de chaque version, bêtas comprises, est disponible sur la page des [releases](https://github.com/slemeur91/odace_sfsp/releases).

## [2.3.0] - 2026-12-25

Réorganisation interne du code, et corrections qui concernent surtout les installations avec plusieurs contrôleurs ou un ESP32. Les entités et la configuration sont celles de la version 2.2.2 : rien n'est à refaire après la mise à jour.

### Corrections

#### Plusieurs contrôleurs

- Un module n'appartient plus qu'à un seul contrôleur. Le service `start_learn` ne l'enregistre plus sur chacun d'eux, et un module déjà enregistré sur un autre contrôleur est refusé à l'ajout, à la modification et à l'import.

#### Mode ESPHome

- ESP32 hors ligne ou appel en échec : la commande est signalée en erreur au lieu d'être affichée comme réussie.
- Avec plusieurs ESP32, la commande ne peut plus partir d'un autre appareil que celui choisi. L'action est retrouvée par le nom de l'appareil, et non plus seulement par son titre.

#### Association

- Mode apprentissage : une seule trame d'association par appui, même si deux annonces arrivent presque ensemble.
- Rechargement de l'intégration : plus aucune trame en attente n'est envoyée ensuite, et un désappairage en cours se termine normalement.

#### Contrôleur local

- `hcitool` : l'émission est arrêtée même si l'envoi est interrompu, par exemple à l'arrêt de Home Assistant.
- Adaptateur Bluetooth 4 : un refus d'émettre est signalé en erreur.

#### Scènes

- La recherche de scènes aboutit même si d'autres commandes sont en attente.

### Code

- `coordinator.py` est découpé : le contrôleur Bluetooth local passe dans `adapter.py`, l'association et le désappairage dans `pairing.py`.
- Les cinq plateformes partagent une base commune, `entity.py`.
- Le décodage des trames est décrit par des tables au lieu d'être répété pour chaque modèle.
- Un seul mécanisme de rallumage de l'adaptateur au lieu de deux. Une interface fantôme n'est plus jamais rallumée.
- Retrait du code et des constantes inutilisés.

### Journaux

- La ligne `Beagle found…` du mode débogage est retirée : la ligne `Odace SFSP RX` donne les mêmes informations.
- La ligne de démarrage a le même format dans tous les modes.

### Tests

- Le dépôt contient désormais des tests automatiques, dans `tests/` : décodage et construction des trames, choix de l'adaptateur, association, entités, services, menus et cas d'erreur. Home Assistant et les outils Bluetooth y sont simulés.

## [2.2.2] - 2026-12-25

Version corrective. Aucun module n'est à réassocier.

### Confidentialité

- La clé Jeedom apparaissait en clair dans les journaux lors d'une association, et dans le compte rendu de `test_send` avec `ac: pair`. Elle est désormais masquée. Avant de partager des journaux d'une version antérieure, la masquer à la main.

### Corrections

- Plusieurs contrôleurs : les états des modules du second contrôleur n'étaient pas mis à jour, le premier consommant les trames. Chaque contrôleur a maintenant son propre filtre anti-doublons.
- Désappairage : fermer la fenêtre avant d'appuyer sur le module annule réellement la demande. Auparavant, un appui dans la minute suivante désappairait et supprimait quand même le module.
- Association : si l'intégration est rechargée pendant l'échange (renommage d'un module, par exemple), la réponse du module est toujours prise en compte.
- Service `add_device` : un UUID déjà enregistré est refusé, au lieu d'écraser le module et de le marquer « à associer ».
- Adaptateur Bluetooth : si deux adaptateurs réels sont intervertis au démarrage, l'intégration retrouve celui qui a été choisi grâce à son adresse MAC.
- Adaptateur éteint au moment d'une commande : une fois l'adaptateur rallumé, la commande est renvoyée au lieu d'être signalée en échec. Le rallumage est tenté une fois par minute au plus.
- `hcitool` bloqué : l'envoi est abandonné dès le premier échec (environ 5 secondes au lieu de 20).
- Volet déjà ouvert ou fermé : une commande vers la même position ne l'affiche plus en mouvement pendant 2 minutes.

### Mode ESPHome

- Le service de l'ESP32 est appelé une seule fois par commande au lieu de cinq, car le firmware documenté diffuse déjà la trame pendant 0,5 seconde. Les commandes sont envoyées l'une après l'autre et ne s'accumulent plus dans l'ESP32.
- Nouveau réglage « Nombre d'appels du service par commande » dans **Configurer → Réseau** (1 par défaut), à augmenter seulement pour un firmware personnel qui n'émet que brièvement.

## [2.2.1] - 2026-11-11

Version corrective, recommandée à tous, en particulier si l'adaptateur Bluetooth apparaît tantôt en `hci0`, tantôt en `hci1`.

### Corrections

#### Adaptateur Bluetooth

- Choix de l'interface : le noyau ne publie pas l'adresse des adaptateurs dans sysfs, l'intégration ne pouvait donc pas reconnaître son adaptateur quand le système le renumérotait (`hci0` / `hci1`) ou laissait une interface fantôme (`00:00:00:00:00:00`). L'adresse est désormais lue par `hciconfig`, ou par le canal de gestion du noyau avec la méthode Noyau Linux. Le défaut touchait les deux méthodes d'émission.
- Un adaptateur réel éteint est rallumé quand aucune interface ne répond.
- L'interface fantôme n'est plus proposée par défaut et ne peut plus être choisie, à l'installation comme dans « Réseau ».

#### Association

- Méthode Noyau Linux : l'association ne fonctionnait pas, le module ignorant une trame d'association émise avec une adresse aléatoire. Les trames d'association passent désormais par `hcitool`, avec l'adresse réelle de l'adaptateur ; les commandes restent émises par le noyau. Sans `hcitool`, dernier recours par le noyau en annonce connectable.
- « Ajouter un module » : si le module vient d'être détecté, la trame d'association est envoyée immédiatement, comme avec Jeedom, et le modèle détecté est repris automatiquement.
- La marque « à associer » est conservée après un redémarrage de Home Assistant (30 minutes au maximum).
- Service `add_device` : lance l'association comme le menu. Service `bind_device` : refuse les scènes et les interrupteurs.

#### Émission

- `hcitool` : une trame refusée par l'adaptateur est signalée en erreur au lieu d'être annoncée comme envoyée. Un set d'advertising resté actif après une émission interrompue est libéré, puis l'envoi est réessayé.
- `hcitool` et `hciconfig` : abandon après 5 secondes sans réponse, pour ne plus bloquer les commandes suivantes.

#### Divers

- Modifier un module avec l'UUID d'un autre module affiche une erreur au lieu d'écraser cet autre module.
- Volet : sans annonce de fin de course, il n'est plus affiché en mouvement au-delà de 2 minutes.
- Import JSON : une valeur non textuelle n'interrompt plus l'import.

### Ajouts

- Journaux : chaque étape d'une association apparaît sous la forme « Association de <uuid> : … », avec un avertissement si le module ne répond pas.
- Service `test_send` : `ac: pair` envoie une trame d'association seule et retourne la réponse du module (`paired`, `unpaired`, `denied`, `no_answer`) ; option `connectable` pour la méthode `mgmt`.

### Dépôt

- `tests/validate_parser.py` : le log Jeedom à valider est passé en argument.
- Retrait de `gazpar_energy.py`, sans rapport avec l'intégration.

## [2.2.0] - 2026-10-11

Le fonctionnement par défaut est celui de la version 2.1.1. Cette version ajoute une seconde méthode d'émission pour le contrôleur Bluetooth local, proposée à titre expérimental.

### Ajouts

- Méthode d'émission **Noyau Linux** (expérimentale), pour le contrôleur Bluetooth local. Les trames sont confiées au noyau par son canal de gestion, celui que BlueZ utilise lui-même, au lieu d'être envoyées par l'outil `hcitool`. L'écoute Bluetooth de Home Assistant n'est plus interrompue à chaque commande, et le noyau choisit seul entre Bluetooth 4 et Bluetooth 5. Le choix se fait dans **Paramètres avancés → Modifier la clé Jeedom / MAC contrôleur**. `hcitool` reste la méthode par défaut ; le mode ESPHome n'est pas concerné.
- Repli automatique : si l'émission par le noyau échoue, la commande est rejouée par `hcitool` et l'échec est noté dans les journaux.
- Avec la méthode Noyau Linux, l'état de l'interface est lu et l'interface est rallumée par le noyau, sans `hcitool` ni `hciconfig`.
- Service de diagnostic `odace_sfsp.test_send` : envoie une commande et retourne la trace de ce que l'adaptateur a réellement émis (trame, type d'annonce, adresse, intervalle).

### Corrections

- Service `bind_device` : un échec d'émission de la trame d'association est signalé par une erreur au lieu d'être passé sous silence.
- Textes manquants : erreur d'import d'une liste invalide, erreur sur le nom du service ESPHome, titre de l'écran d'attente du désappairage.

### Documentation

- README (français et anglais) et wiki : méthode d'émission, service `test_send`, capture des paramètres avancés mise à jour.
- Wiki, protocole : les modules exigent les flags en tête de trame ; l'API D-Bus de BlueZ, qui les place après les données fabricant, ne peut pas être utilisée.

## [2.1.1] - 2026-10-11

Version finale, identique à la `2.1.1_beta2`.

### 2.1.1_beta2 - 2026-10-10

#### Corrections

- Scènes : elles peuvent enfin être envoyées. Leur identifiant fait 8 caractères hexadécimaux, alors que les formulaires, l'import et les services n'en acceptaient que 6 : la trame, trop courte, était rejetée avant l'émission.
- Ajout d'un contrôleur local : l'interface proposée par défaut est toujours une interface détectée.
- Interface `hci` présente mais éteinte (« Network is down ») : après un échec d'émission, l'interface est testée à nouveau et, si une autre interface répond, la commande est rejouée dessus. Auparavant seule la disparition de l'interface était détectée.
- Interface `hci` éteinte sans autre interface disponible : l'intégration tente de la rallumer (`hciconfig hciX up`, une tentative par minute au plus) puis rejoue la commande.
- Désappairage : le module n'est supprimé de Home Assistant que s'il confirme (code 13). La suppression forcée après 15 secondes est retirée.
- Désappairage : une seule trame est envoyée par appui. Si le module répond « associé » (code 12), il est conservé ; la seconde trame envoyée auparavant ne pouvait pas être acceptée, le module n'étant plus en apprentissage.
- Désappairage : la réponse du module est guettée dès le début de l'émission. Une confirmation arrivée pendant l'envoi n'est plus manquée.
- Association : un appui sur le bouton d'un module déjà associé ne déclenche plus l'envoi d'une trame d'association, qui le désassociait de Home Assistant.

#### Ajouts

- Module « à associer » : la trame d'association n'est envoyée, à l'appui sur le bouton, qu'à un module ajouté ou marqué à réassocier depuis moins de 30 minutes.
- Menu **Réassocier un module**, pour un module réinitialisé ou qui n'obéit plus.
- Alerte dans **Paramètres → Réparations** quand une trame d'association a désassocié un module ; elle disparaît dès que le module est réassocié.
- Désappairage : écran d'attente qui affiche le résultat (désappairé et supprimé, associé, sans réponse, sans appui).
- Menu **Rechercher les scènes d'un module** : Home Assistant interroge un module `dcl`, `shutter` ou `generic` et crée une entité pour chaque scène qu'il annonce, avec son type (personnalisée ou Schneider). C'est la méthode du plugin Jeedom.
- Type de scène réglable dans **Modifier un module**.
- Module `generic` : décodage des réponses de scènes et de groupes.

#### Évolutions

- Menus traduits : les menus et listes de choix ne sont plus écrits en français dans le code. Ils s'affichent en français ou en anglais selon la langue de Home Assistant. Les menus principaux deviennent des listes de boutons.
- Suppression d'une scène ou d'un interrupteur : le désappairage n'est plus proposé, seuls les modules commandables étant associés au contrôleur.
- `strings.json` réaligné sur la traduction française.

#### Documentation

- README (français et anglais) et wiki : menus **Réassocier un module** et **Rechercher les scènes d'un module**, avec leurs captures ; désappairage ; conservation de l'adresse MAC au changement de contrôleur.
- Captures du menu principal et des paramètres avancés mises à jour.

### 2.1.1_beta1 - 2026-10-09

Corrections issues d'un audit du code.

#### Corrections

- Sauvegarde des modules : les ajouts, renommages et imports successifs d'une même session sont désormais tous écrits sur disque. Auparavant, seule la première modification était détectée par Home Assistant.
- Changement de contrôleur : l'adresse MAC qui signe les trames est conservée, en mode local comme en mode ESPHome. Les modules restent associés. Seule une adresse vide ou `00:00:00:00:00:00` est remplacée.
- Interface `hci` renumérotée : l'adaptateur est reconnu par sa propre adresse MAC, mémorisée à part. La bascule fonctionne aussi quand une autre adresse (Jeedom par exemple) est saisie dans les paramètres avancés. L'absence de toute interface opérationnelle est signalée par une erreur.
- État affiché : après une commande, la prochaine annonce du module n'est plus écartée comme doublon. L'affichage se recale si la trame n'a pas été reçue, et un volet ne reste plus bloqué en « ouverture ».
- Module supprimé puis rajouté : son entité est recréée sans recharger l'intégration.
- Échec d'émission : une commande qui n'a pas pu partir affiche une erreur et ne modifie plus l'état de l'entité.
- Clé Jeedom : le formulaire refuse une clé qui ne fait pas 24 caractères hexadécimaux. Une clé, une MAC ou une commande invalide ne provoque plus d'exception à l'envoi.
- Rechargements inutiles : l'ajout, la modification ou la suppression d'un module ne recharge plus toute l'intégration.
- Renommage d'un module : l'entité est renommée aussi.
- Module `generic` : les codes d'association 10 à 13 sont décodés, comme pour `dcl` et `plug`. Le désappairage peut donc être confirmé.
- Scènes : le type (`custom` ou `schneider`) est conservé à l'export et à l'import.

#### Évolutions

- Redémarrage : lumières, prises, actionneurs et volets reprennent leur dernier état connu.
- Services : les paramètres sont validés, et avec plusieurs passerelles chaque appel est dirigé vers celle qui possède le module.
- Émission : `hcitool` est appelé directement, sans passer par un shell.
- Journaux : la clé Jeedom n'apparaît plus dans les traces de débogage.
- Manifest : `esphome` et `mqtt` sont déclarés en dépendances optionnelles.
- Traductions anglaises des services `add_device`, `remove_device` et `bind_device` corrigées.

## [2.1.0] - 2026-10-09

### Ajouts

- Support des contrôleurs Bluetooth 5 en mode HCI : l'émission passe par l'advertising étendu, avec repli automatique sur les commandes historiques pour les contrôleurs Bluetooth 4 (PR [#3](https://github.com/slemeur91/odace_sfsp/pull/3), merci @NeySlim).
- [Wiki](https://github.com/slemeur91/odace_sfsp/wiki) : installation, contrôleurs, gestion des modules, services, automatisations, migration depuis Jeedom, dépannage et protocole.
- Documentation en anglais (`README_EN.md`).
- Fichier `CHANGELOG.md`.

### Corrections

- Commandes rapprochées en mode HCI : les émissions sont désormais sérialisées par contrôleur. Allumer plusieurs modules en même temps ne corrompt plus les trames.
- Interface `hci` qui change au redémarrage ou en cours de session : l'interface est vérifiée avant chaque envoi, résolue à nouveau si elle a disparu, et le nouveau nom est enregistré dans la configuration.
- Liste des contrôleurs à l'ajout : l'adresse MAC n'est plus affichée `00:00:00:00:00:00` au premier démarrage.
- Advertising étendu : le jeu d'annonces est libéré même en cas d'échec, et un statut HCI illisible est signalé dans les journaux.

### Suppressions

- Dernières références au module `dimmer`, non supporté : option du service `add_device`, description du service `bind_device` et constante `groupdimmer`.

### Documentation

- README : procédure d'ajout d'un module corrigée (appuyer sur le module avant d'ouvrir l'écran, association automatique, saisie manuelle).
- README : export et import précisés (format JSON, écritures acceptées, lignes ignorées, pas de trame d'association à l'import).
- README : remerciements aux contributeurs, lien vers le wiki, captures d'écran mises à jour et affichées côte à côte.

## [2.0.1] - 2026-09-21

Version diffusée en bêta uniquement, de `v2.0.1_beta1` à `v2.0.1_beta11`. Elle porte surtout sur le volet roulant, le désappairage des modules et la détection de l'interface `hci`.

### 2.0.1_beta11 - 2026-09-21

- Suppression du module `dimmer`, non supporté : décodage des trames, constantes et association.
- Association : un délai minimal de 5 secondes entre deux trames d'association évite les envois en rafale quand le bouton du module est maintenu.
- Émission : un type de module inconnu produit une erreur explicite dans les journaux au lieu d'une exception.
- Scènes : un avertissement signale un paramètre `options` qui écrase le type de scène.
- Volet : l'état « fermé » n'est plus affiché pendant la fermeture.
- Services : ils sont désenregistrés au déchargement de l'intégration.
- Réception : la mémoire de déduplication des trames est plafonnée à 200 modules.

### 2.0.1_beta10 - 2026-09-19

- Interface `hci` : l'intégration vérifie que l'interface répond réellement, avec `hcitool`. Elle détecte ainsi une interface fantôme qui porte une adresse MAC valide mais dont la radio est éteinte.
- Changement de contrôleur : le titre de l'intégration reprend le nom de la nouvelle interface.

### 2.0.1_beta9 - 2026-09-18

- Remplacement d'appels dépréciés du registre des appareils de Home Assistant.
- Les modules `dcl`, `generic`, `plug` et `scene` sont rattachés à l'appareil passerelle, comme les volets et les interrupteurs depuis la bêta 8.

### 2.0.1_beta8 - 2026-09-07

- Contrôleur fantôme : l'interface réelle est recherchée directement dans le système, sans passer par la liste des adaptateurs de Home Assistant.
- Désappairage : si le module répond « associé » au lieu de « désappairé », une seconde trame est envoyée.
- Les volets et les interrupteurs sont rattachés à l'appareil passerelle.

### 2.0.1_beta7 - 2026-08-30

- Correction d'une erreur de syntaxe (virgule en trop) dans les fichiers de traduction français et anglais.

### 2.0.1_beta6 - 2026-08-30

- Désappairage : il se lance depuis le menu **Supprimer un module**, qui propose « Supprimer de HA uniquement » ou « Désappairer le module puis supprimer de HA ». Le bouton ajouté dans la bêta 5 est retiré.
- Interface `hci` : au démarrage, l'intégration détecte une interface fantôme (adresse MAC nulle) et bascule sur l'interface réelle.

### 2.0.1_beta5 - 2026-08-30

- Désappairage d'un module : un bouton « Désappairer et supprimer » est ajouté sur chaque module commandable. Après un appui sur le bouton physique du module, celui-ci est désappairé puis supprimé de Home Assistant, avec suppression forcée au bout de 15 secondes sans confirmation.
- Volet : la position demandée est envoyée telle quelle au module, sans la double inversion qui faussait le positionnement.
- Le réappairage automatique introduit dans la bêta 3 est retiré.

### 2.0.1_beta4 - 2026-08-21

- Volet : le format de trame propre au volet (UUID suivi de `FF`) ne s'applique plus qu'à lui. Les autres modules retrouvent le format d'origine (`FF` suivi de l'UUID), que la bêta 3 avait modifié pour tous.

### 2.0.1_beta3 - 2026-08-21

- Encodage de la cible dans les trames de commande : l'UUID est suivi de `FF`.
- Réappairage automatique quand un module se déclare désappairé, limité à une tentative par 30 secondes.

### 2.0.1_beta2 - 2026-08-20

- Émission HCI : le scan Bluetooth est coupé avant l'activation de l'advertising. Sur la plupart des contrôleurs, les deux sont incompatibles, ce qui pouvait produire des trames ignorées ou corrompues.

### 2.0.1_beta1 - 2026-08-19

- Volet : une position inconnue (module non calibré) est gérée, et la position est bornée entre 0 et 100 %.
- Volet : décodage des réponses d'association (refusée, acceptée, associé, désappairé), des groupes et des scènes.

### Hors bêta, entre la 2.0.0 et la 2.0.1_beta1

- Ajout des notices des modules dans le dossier `hardware/`.
- Ajout de la licence.
- Retrait du module `dimmer` de la liste des modules supportés du README.

## [2.0.0] - 2026-06-14

### Ajouts

- Contrôleur Bluetooth distant sur ESP32 via l'API native ESPHome : sélection de l'appareil et du service, détection de l'adresse MAC Bluetooth.
- Émission ESPHome alignée sur la logique du mode HCI.
- Filtrage des trames reçues.

### Modifications

- Vocabulaire de l'interface : « périphérique » devient « module », « dongle » devient « contrôleur ».
- Documentation et captures d'écran refondues.

[2.1.0]: https://github.com/slemeur91/odace_sfsp/compare/v2.0.1_beta11...v2.1.0
[2.0.1]: https://github.com/slemeur91/odace_sfsp/compare/V2.0.0...v2.0.1_beta11
[2.0.0]: https://github.com/slemeur91/odace_sfsp/releases/tag/V2.0.0
