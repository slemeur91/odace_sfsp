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
from typing import Any, Dict

from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, SIGNAL_DEVICES_CHANGED, SIGNAL_DEVICE_UPDATE
from .coordinator import OdaceSFSPCoordinator

_LOGGER = logging.getLogger(__name__)

# Durée maximale d'un mouvement. Passé ce délai sans annonce de fin de course du
# module (annonce perdue, commande non reçue), le volet n'est plus affiché « en
# ouverture » ou « en fermeture ».
_MOVE_TIMEOUT = 120.0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord: OdaceSFSPCoordinator = hass.data[DOMAIN][entry.entry_id]
    added: set[str] = set()

    # Résoudre l'ID du device gateway (pour via_device_id)
    _dev_reg = dr.async_get(hass)
    _gateway = _dev_reg.async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    gateway_id: str | None = _gateway.id if _gateway else None

    @callback
    def _sync() -> None:
        # Oublier les modules supprimés (ou changés de modèle) : sans cela, un
        # module retiré puis rajouté ne recréerait pas son entité.
        added.intersection_update(
            uuid for uuid, dev in coord.devices.items() if dev.get("model") == "shutter"
        )
        new = []
        for uuid, dev in coord.devices.items():
            if dev.get("model") == "shutter" and uuid not in added:
                added.add(uuid)
                new.append(OdaceSFSPCover(coord, dev, gateway_id))
        if new:
            async_add_entities(new)

    _sync()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_DEVICES_CHANGED, _sync))


class OdaceSFSPCover(CoverEntity, RestoreEntity):
    _attr_should_poll = False
    _attr_device_class = CoverDeviceClass.SHUTTER
    _attr_icon = "mdi:roller-blind"
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    def __init__(
        self,
        coordinator: OdaceSFSPCoordinator,
        device: Dict[str, Any],
        gateway_id: str | None = None,
    ) -> None:
        self._coord = coordinator
        self._uuid = device["uuid"].lower()
        self._attr_unique_id = f"odace_sfsp_shutter_{self._uuid}"
        self._attr_name = device.get("name") or f"Odace SFSP Shutter {self._uuid}"
        self._attr_current_cover_position: int | None = None  # 0=fermé, 100=ouvert
        self._attr_is_closed: bool | None = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._cancel_move_timeout = None
        # Dernière annonce reçue : (libellé, horodatage)
        self._last_report: tuple[str, float] = ("", 0.0)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._uuid)},
            name=self._attr_name,
            manufacturer="Schneider Electric",
            model="Odace SFSP Shutter",
            via_device_id=gateway_id,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Reprendre la dernière position connue après un redémarrage de Home Assistant
        last = await self.async_get_last_state()
        if last is not None:
            position = last.attributes.get(ATTR_CURRENT_POSITION)
            if isinstance(position, (int, float)):
                self._attr_current_cover_position = int(position)
                self._attr_is_closed = int(position) == 0
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATE.format(uuid=self._uuid),
                self._handle_update,
            )
        )
        self.async_on_remove(self._stop_move_timeout)

    @callback
    def _stop_move_timeout(self) -> None:
        if self._cancel_move_timeout is not None:
            self._cancel_move_timeout()
            self._cancel_move_timeout = None

    @callback
    def _refresh_move_timeout(self) -> None:
        """(Ré)arme le délai de sécurité tant que le volet est affiché en mouvement."""
        self._stop_move_timeout()
        if self._attr_is_opening or self._attr_is_closing:
            self._cancel_move_timeout = async_call_later(
                self.hass, _MOVE_TIMEOUT, self._on_move_timeout
            )

    @callback
    def _on_move_timeout(self, _now) -> None:
        self._cancel_move_timeout = None
        if self._attr_is_opening or self._attr_is_closing:
            _LOGGER.debug("Volet %s : pas d'annonce de fin de course, mouvement terminé", self._uuid)
            self._attr_is_opening = False
            self._attr_is_closing = False
            self.async_write_ha_state()

    @callback
    def _handle_update(self, result: Dict[str, Any]) -> None:
        data = result.get("data", {})
        if data.get("type") != "advertisement":
            return
        label = data.get("label", "")
        position = data.get("value")
        self._last_report = (label, time.monotonic())

        if label == "Ouvert":
            self._attr_current_cover_position = 100
            self._attr_is_closed = False
            self._attr_is_opening = False
            self._attr_is_closing = False
        elif label == "Fermé":
            self._attr_current_cover_position = 0
            self._attr_is_closed = True
            self._attr_is_opening = False
            self._attr_is_closing = False
        elif label == "Ouverture":
            self._attr_is_opening = True
            self._attr_is_closing = False
            if position is not None:
                self._attr_current_cover_position = int(position)
                self._attr_is_closed = False
        elif label == "Fermeture":
            self._attr_is_closing = True
            self._attr_is_opening = False
            self._attr_is_closed = False
            if position is not None:
                self._attr_current_cover_position = int(position)
        elif label == "Arrêté":
            self._attr_is_opening = False
            self._attr_is_closing = False
            if position is not None:
                pos = int(position)
                self._attr_current_cover_position = pos
                self._attr_is_closed = (pos == 0)

        self._refresh_move_timeout()
        self.async_write_ha_state()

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
        await self._coord.async_send_command(self._uuid, "up")
        if self._already_reported("Ouvert", start):
            return
        self._attr_is_opening = True
        self._attr_is_closing = False
        self._refresh_move_timeout()
        self.async_write_ha_state()

    async def async_close_cover(self, **kwargs: Any) -> None:
        start = time.monotonic()
        await self._coord.async_send_command(self._uuid, "down")
        if self._already_reported("Fermé", start):
            return
        self._attr_is_closing = True
        self._attr_is_opening = False
        self._refresh_move_timeout()
        self.async_write_ha_state()

    async def async_stop_cover(self, **kwargs: Any) -> None:
        await self._coord.async_send_command(self._uuid, "stop")
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._refresh_move_timeout()
        self.async_write_ha_state()

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Positionne le volet.

        HA transmet ``position`` entre 0 (fermé) et 100 (ouvert).
        La trame Beagle utilise ``options = 100 - position`` (pourcentage de
        fermeture), donc 0 = ouvert et 100 = fermé.
        """
        position = kwargs.get("position", 0)
        options = 100 - int(position)
        await self._coord.async_send_command(self._uuid, "goto", options=options)
        self._attr_current_cover_position = int(position)
        self._attr_is_closed = (position == 0)
        self.async_write_ha_state()
