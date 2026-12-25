"""Plateforme Light : modèle DCL (éclairage marche/arrêt)."""
from __future__ import annotations

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODEL_DCL
from .entity import OdaceSFSPOnOffEntity, async_setup_modules


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_setup_modules(hass, entry, async_add_entities, {MODEL_DCL: OdaceSFSPLight})


class OdaceSFSPLight(OdaceSFSPOnOffEntity, LightEntity):
    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}
    _attr_icon = "mdi:ceiling-light-outline"
