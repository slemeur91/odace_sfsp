"""Parseur de trames BLE Beagle.

Port fidèle du fichier ``resources/beagled/beagle.py`` du plugin Jeedom.

Le parseur peut être utilisé de deux façons :

* ``parse_trame(trame_hex, mac)`` : parse la trame complète telle que reçue
  par l'ancien daemon Jeedom (pybluez). La trame contient toute la payload
  advertising (à partir de ``0201041b...`` ou ``0201061b...``).

* ``parse_manufacturer_data(mfg_hex, mac)`` : parse uniquement les bytes de
  manufacturer-data (sans le préfixe flags / length / type). C'est la forme
  renvoyée par l'intégration ``bluetooth`` de Home Assistant qui fournit un
  ``BluetoothServiceInfoBleak`` avec ``manufacturer_data[0x02B6]``.

Les deux fonctions retournent le même dictionnaire normalisé si la trame est
reconnue, sinon ``None``.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from .const import SCENE_SOURCE_MODELS

_LOGGER = logging.getLogger(__name__)

# Taille maximale des dicts de déduplication — évite la croissance illimitée
# en cas d'exposition prolongée à des trames de nombreux UUIDs différents.
_DEDUPE_MAX_SIZE = 200


class DedupeState:
    """Mémoire anti-doublons (équivalent de globals.lastevent / globals.lastdata).

    Chaque passerelle possède la sienne : toutes reçoivent les mêmes trames, et
    une mémoire commune ferait passer pour un doublon, aux yeux de la seconde,
    ce que la première vient de traiter.
    """

    def __init__(self) -> None:
        self.last_event: Dict[str, str] = {}
        self.last_data: Dict[str, dict] = {}

    def trim(self) -> None:
        """Éjecte la moitié la plus ancienne des entrées si la limite est atteinte."""
        if len(self.last_event) > _DEDUPE_MAX_SIZE:
            for uuid in list(self.last_event)[: _DEDUPE_MAX_SIZE // 2]:
                self.forget(uuid)

    def is_duplicate(self, uuid: str, trame: str, model: str, data: Dict[str, Any]) -> bool:
        """Écarte une trame déjà traitée, et mémorise les autres.

        Doublon : même trame que la précédente (octet de répétition mis à part) ou,
        sauf pour un interrupteur, mêmes données. Un binding n'est jamais écarté.
        """
        cleaned = trame[0:30] + "00" + trame[32:]
        same_frame = self.last_event.get(uuid) == cleaned
        self.last_event[uuid] = cleaned
        if data.get("type") != "binding" and (
            same_frame or (model != "switch" and self.last_data.get(uuid) == data)
        ):
            return True
        self.last_data[uuid] = data
        self.trim()
        return False

    def forget(self, uuid: str) -> None:
        """Oublie la dernière trame mémorisée pour ``uuid``.

        La prochaine annonce du module est alors toujours transmise, même
        identique à la précédente, ce qui permet de recaler l'état affiché.
        """
        uuid = uuid.lower()
        self.last_event.pop(uuid, None)
        self.last_data.pop(uuid, None)


# Modèle et premier chiffre du champ « cf » pour chaque type de trame
_TYPES = {
    "8e44": ("switch", "0"),
    "9844": ("dcl", "1"),
    "9244": ("generic", "2"),
    "8f44": ("shutter", "3"),
    "9044": ("plug", "4"),
}

# État annoncé par un module marche/arrêt, et par un volet en fin de course
_ON_OFF = {"00": ("0", "Eteint"), "01": ("1", "Allumé")}
_END_STOPS = {"00": (100, "Ouvert"), "01": (0, "Fermé")}
_MOVES = {"05": "Ouverture", "06": "Fermeture", "07": "Arrêté"}

# Réponse d'un module à une trame d'association
_PAIR_REPLIES = {"10": "denied", "11": "ok", "12": "paired", "13": "unpaired"}

_SWITCH_ACTIONS = {
    "00": ("0", "Off"),
    "01": ("1", "On"),
    "02": ("2", "Toggle"),
    "03": ("3", "Dim Up"),
    "04": ("4", "Dim Down"),
    "05": ("5", "Haut"),
    "06": ("6", "Bas"),
    "07": ("7", "Stop"),
    "08": ("8", "Scene User"),
    "09": ("9", "Scene In"),
    "0a": ("10", "Scene Out"),
}


def _reconstruct_full_trame(mfg_hex: str) -> str:
    """Recrée une trame au format ``0201061bffb602<mfg>`` compatible avec l'ancien parseur.

    ``mfg_hex`` est la partie renvoyée par BlueZ/bleak pour le manufacturer
    data Schneider (0x02B6) sans les 2 octets du company-id. On fixe le
    préfixe au format utilisé historiquement ; il sera ignoré si la trame
    décodée est trop courte.
    """
    mfg_hex = mfg_hex.lower()
    return "0201061bffb602" + mfg_hex


def parse_manufacturer_data(
    mfg_hex: str, mac: str, dedupe: DedupeState | None = None
) -> Optional[Dict[str, Any]]:
    """Parse des bytes manufacturer-data hexadecimal (sans company id)."""
    return parse_trame(_reconstruct_full_trame(mfg_hex), mac, dedupe)


def parse_trame(
    trame: str, mac: str, dedupe: DedupeState | None = None
) -> Optional[Dict[str, Any]]:
    """Parse une trame advertising complète (même logique que Jeedom).

    ``dedupe`` : mémoire anti-doublons de la passerelle qui reçoit la trame. Sans
    elle, aucun doublon n'est écarté.
    """
    trame = trame.lower()
    if trame[0:14] not in ("0201041bffb602", "0201061bffb602"):
        return None
    if trame[14:18] not in _TYPES:
        # Dont « a244 » : nos propres trames, captées en retour par un proxy ESPHome
        return None
    model, family = _TYPES[trame[14:18]]
    uuid = trame[24:30]
    try:
        data = _parse_data(trame, model, family)
    except ValueError:
        _LOGGER.debug("Trame illisible : %s", trame)
        return None
    if dedupe is not None and dedupe.is_duplicate(uuid, trame, model, data):
        return None
    _LOGGER.debug(trame)
    return {"mac": mac, "uuid": uuid, "model": model, "data": data}


def _parse_data(trame: str, model: str, family: str) -> Dict[str, Any]:
    """Contenu de la trame. Vide si le champ « cf » n'est pas celui du modèle."""
    if len(trame) < 32:
        raise ValueError("trame trop courte")
    if trame[22] != family:
        return {}
    kind, code = trame[23], trame[32:34]
    if kind == "1":
        return {"type": "binding"}
    if kind == "0":
        if model == "switch":
            return _parse_switch(trame, code)
        return _parse_state(trame, code, is_shutter=model == "shutter")
    if model in SCENE_SOURCE_MODELS:
        if kind == "b":
            return {"type": "group", "groups": [trame[38:46], trame[46:54]]}
        if kind in "cd":
            return {
                "type": "scene",
                "subtype": "custom" if kind == "c" else "schneider",
                "scenes": [trame[38:46], trame[46:54], trame[54:62]],
            }
    return {}


def _parse_switch(trame: str, code: str) -> Dict[str, Any]:
    data = {"type": "advertisement", "firmware": trame[34:40]}
    if code in _SWITCH_ACTIONS:
        data["value"], data["label"] = _SWITCH_ACTIONS[code]
    return data


def _parse_state(trame: str, code: str, is_shutter: bool) -> Dict[str, Any]:
    """État d'un module commandable, ou sa réponse à une trame d'association."""
    states = _END_STOPS if is_shutter else _ON_OFF
    data: Dict[str, Any] = {"type": "advertisement", "firmware": trame[58:62]}
    if code in states:
        data["value"], data["label"] = states[code]
    elif code in _PAIR_REPLIES:
        data["paired"] = _PAIR_REPLIES[code]
    elif is_shutter and code in _MOVES:
        data["label"] = _MOVES[code]
        closed = int(trame[44:46], 16)  # pourcentage de fermeture
        if closed != 0xFF:  # position inconnue (module non calibré)
            data["value"] = max(0, min(100, 100 - closed))
    # Deux groupes : 4 octets d'identifiant et 1 octet d'état
    data["groups"] = {}
    for start in (36, 46):
        group, state = trame[start : start + 8], trame[start + 8 : start + 10]
        value = dict(zip(("value", "label"), states.get(state, ())))
        data["groups"][group] = {"data": value}
    return data
