"""Plateforme Cover : modèle Shutter (volet roulant Odace SFSP).

Supporte : ouverture, fermeture, arrêt et positionnement (0 % = fermé,
100 % = ouvert) conformément à la convention Home Assistant.

Le positionnement utilise la commande ``goto`` avec ``options = 100 - position``
(même logique que Jeedom : options représente le pourcentage de fermeture,
donc 0 = ouvert et 100 = fermé).
"""
from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity

from .const import MODEL_SHUTTER
from .entity import OdaceSFSPEntity, async_setup_modules

_LOGGER = logging.getLogger(__name__)

# Durée maximale d'un mouvement. Passé ce délai sans annonce de fin de course du
# module (annonce perdue, commande non reçue), le volet n'est plus affiché « en
# ouverture » ou « en fermeture ».
_MOVE_TIMEOUT = 120.0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_setup_modules(hass, entry, async_add_entities, {MODEL_SHUTTER: OdaceSFSPCover})


class OdaceSFSPCover(OdaceSFSPEntity, CoverEntity, RestoreEntity):
    _attr_device_class = CoverDeviceClass.SHUTTER
    _attr_icon = "mdi:roller-blind"
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self._attr_current_cover_position: int | None = None  # 0=fermé, 100=ouvert
        self._attr_is_closed: bool | None = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._cancel_move_timeout = None
        # Dernière annonce reçue : (libellé, horodatage)
        self._last_report: tuple[str, float] = ("", 0.0)

    async def async_added_to_hass(self) -> None:
        # Reprendre la dernière position connue après un redémarrage de Home Assistant
        last = await self.async_get_last_state()
        if last is not None:
            position = last.attributes.get(ATTR_CURRENT_POSITION)
            if isinstance(position, (int, float)):
                self._set_position(int(position))
        self.async_on_remove(self._stop_move_timeout)
        await super().async_added_to_hass()

    @callback
    def _set_position(self, position: int) -> None:
        self._attr_current_cover_position = position
        self._attr_is_closed = position == 0

    @callback
    def _set_movement(self, opening: bool = False, closing: bool = False) -> None:
        """Met à jour le mouvement affiché, arrêté par défaut, et publie l'état."""
        self._attr_is_opening = opening
        self._attr_is_closing = closing
        self._stop_move_timeout()
        if opening or closing:
            self._cancel_move_timeout = async_call_later(
                self.hass, _MOVE_TIMEOUT, self._on_move_timeout
            )
        self.async_write_ha_state()

    @callback
    def _stop_move_timeout(self) -> None:
        if self._cancel_move_timeout is not None:
            self._cancel_move_timeout()
            self._cancel_move_timeout = None

    @callback
    def _on_move_timeout(self, _now) -> None:
        self._cancel_move_timeout = None
        _LOGGER.debug("Volet %s : pas d'annonce de fin de course, mouvement terminé", self._uuid)
        self._set_movement()

    @callback
    def _handle_state(self, data: dict[str, Any]) -> None:
        label = data.get("label", "")
        self._last_report = (label, time.monotonic())
        if not label:
            return  # réponse d'association
        if data.get("value") is not None:
            self._set_position(data["value"])
            if label == "Ouverture":
                self._attr_is_closed = False  # même à 0 % : il n'est plus fermé
        if label == "Fermeture":
            self._attr_is_closed = False  # pas encore fermé
        self._set_movement(opening=label == "Ouverture", closing=label == "Fermeture")

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def _already_reported(self, label: str, since: float) -> bool:
        """Le module a-t-il annoncé cette fin de course pendant l'envoi de la commande ?

        C'est le cas d'un volet déjà ouvert à qui l'on redemande l'ouverture : il ne
        bougera pas, il ne faut donc pas l'afficher en mouvement.
        """
        return self._last_report[0] == label and self._last_report[1] >= since

    async def async_open_cover(self, **kwargs: Any) -> None:
        start = time.monotonic()
        await self._async_command("up")
        if not self._already_reported("Ouvert", start):
            self._set_movement(opening=True)

    async def async_close_cover(self, **kwargs: Any) -> None:
        start = time.monotonic()
        await self._async_command("down")
        if not self._already_reported("Fermé", start):
            self._set_movement(closing=True)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        await self._async_command("stop")
        self._set_movement()

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Positionne le volet.

        HA transmet ``position`` entre 0 (fermé) et 100 (ouvert), la trame attend le
        pourcentage de fermeture.
        """
        position = int(kwargs["position"])
        await self._async_command("goto", options=100 - position)
        self._set_position(position)
        self.async_write_ha_state()
