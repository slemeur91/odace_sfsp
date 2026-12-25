"""Plateforme Event : modèle Switch (interrupteur, réception seule).

Un interrupteur Odace ne se commande pas : chaque appui déclenche un évènement daté,
utilisable comme déclencheur d'automatisation.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODEL_SWITCH
from .entity import OdaceSFSPEntity, async_setup_modules

VALUE_TO_EVENT = {
    "0": "off", "1": "on", "2": "toggle",
    "3": "dim_up", "4": "dim_down",
    "5": "up", "6": "down", "7": "stop",
    "8": "scene_user", "9": "scene_in", "10": "scene_out",
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_setup_modules(hass, entry, async_add_entities, {MODEL_SWITCH: OdaceSFSPSwitchEvent})


class OdaceSFSPSwitchEvent(OdaceSFSPEntity, EventEntity):
    _attr_event_types = list(VALUE_TO_EVENT.values())
    _attr_icon = "mdi:light-switch"

    @callback
    def _handle_state(self, data: dict[str, Any]) -> None:
        event_type = VALUE_TO_EVENT.get(data.get("value", ""))
        if event_type:
            self._trigger_event(
                event_type, {"label": data.get("label"), "firmware": data.get("firmware")}
            )
            self.async_write_ha_state()
