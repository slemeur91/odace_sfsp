"""Plateforme Switch : modèles Plug (prise) et Generic (relais, contacteur…).

Les deux modèles ont le même comportement et ne diffèrent que par leur présentation.
"""
from __future__ import annotations

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODEL_GENERIC, MODEL_PLUG
from .entity import OdaceSFSPOnOffEntity, async_setup_modules


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_setup_modules(
        hass, entry, async_add_entities,
        {MODEL_PLUG: OdaceSFSPPlug, MODEL_GENERIC: OdaceSFSPGeneric},
    )


class OdaceSFSPPlug(OdaceSFSPOnOffEntity, SwitchEntity):
    _attr_device_class = SwitchDeviceClass.OUTLET
    _attr_icon = "mdi:power-socket-fr"


class OdaceSFSPGeneric(OdaceSFSPOnOffEntity, SwitchEntity):
    _attr_device_class = SwitchDeviceClass.SWITCH
    _attr_icon = "mdi:toggle-switch-variant-off"
