"""Plateforme Scene : scènes mémorisées par les modules Odace SFSP.

Une scène s'active avec la commande ``on``. Son type (``custom`` ou ``schneider``),
enregistré avec le module, détermine le paramètre de la trame (voir ``build_frame``).
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.scene import Scene
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODEL_SCENE
from .entity import OdaceSFSPEntity, async_setup_modules


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_setup_modules(hass, entry, async_add_entities, {MODEL_SCENE: OdaceSFSPScene})


class OdaceSFSPScene(OdaceSFSPEntity, Scene):
    _attr_icon = "mdi:palette"

    async def async_activate(self, **kwargs: Any) -> None:
        await self._async_command("on")
