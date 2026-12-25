"""Base commune des entités : une entité par module enregistré."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, SIGNAL_DEVICES_CHANGED, SIGNAL_DEVICE_UPDATE
from .coordinator import OdaceSFSPCoordinator

# Nom du modèle affiché dans Home Assistant
_MODEL_NAMES = {
    "dcl": "DCL",
    "shutter": "Shutter",
    "plug": "Plug",
    "generic": "Generic",
    "switch": "Switch",
    "scene": "Scene",
}


@callback
def async_setup_modules(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    entity_classes: Mapping[str, type[OdaceSFSPEntity]],
) -> None:
    """Crée une entité par module, maintenant puis à chaque ajout.

    ``entity_classes`` : classe d'entité pour chaque modèle géré par la plateforme.
    """
    coordinator: OdaceSFSPCoordinator = hass.data[DOMAIN][entry.entry_id]
    gateway = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    gateway_id = gateway.id if gateway else None
    added: set[str] = set()

    @callback
    def _sync() -> None:
        current = {
            uuid: device for uuid, device in coordinator.devices.items()
            if device.get("model") in entity_classes
        }
        # Oublier les modules supprimés (ou changés de modèle) : sans cela, un
        # module retiré puis rajouté ne recréerait pas son entité.
        added.intersection_update(current)
        new = [
            entity_classes[device["model"]](coordinator, device, gateway_id)
            for uuid, device in current.items() if uuid not in added
        ]
        added.update(current)
        if new:
            async_add_entities(new)

    _sync()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_DEVICES_CHANGED, _sync))


class OdaceSFSPEntity(Entity):
    """Entité rattachée à l'appareil d'un module."""

    _attr_should_poll = False

    def __init__(
        self, coordinator: OdaceSFSPCoordinator, device: dict[str, Any], gateway_id: str | None
    ) -> None:
        self._coord = coordinator
        self._uuid: str = device["uuid"].lower()
        model: str = device["model"]
        # Ne jamais modifier ce format : les entités existantes seraient perdues
        self._attr_unique_id = f"odace_sfsp_{model}_{self._uuid}"
        model_name = f"Odace SFSP {_MODEL_NAMES[model]}"
        self._attr_name = device.get("name") or f"{model_name} {self._uuid}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._uuid)},
            name=self._attr_name,
            manufacturer="Schneider Electric",
            model=model_name,
            via_device_id=gateway_id,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_DEVICE_UPDATE.format(uuid=self._uuid), self._handle_result
            )
        )

    @callback
    def _handle_result(self, result: dict[str, Any]) -> None:
        if result["data"].get("type") == "advertisement":
            self._handle_state(result["data"])

    @callback
    def _handle_state(self, data: dict[str, Any]) -> None:
        """Annonce du module. À redéfinir par les entités qui ont un état."""

    async def _async_command(self, ac: str, options: int | None = None) -> None:
        await self._coord.async_send_command(self._uuid, ac, options)


class OdaceSFSPOnOffEntity(OdaceSFSPEntity, RestoreEntity):
    """Module marche/arrêt : éclairage, prise ou actionneur."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        # Jamais comme attribut de classe ici : Home Assistant suit ``_attr_is_on``
        # par une propriété de LightEntity/SwitchEntity, qui serait masquée, et
        # l'état affiché ne changerait plus.
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        # Reprendre le dernier état connu : le module ne l'annonce pas forcément
        # juste après un redémarrage de Home Assistant.
        last = await self.async_get_last_state()
        if last is not None and last.state in (STATE_ON, STATE_OFF):
            self._attr_is_on = last.state == STATE_ON
        await super().async_added_to_hass()

    @callback
    def _handle_state(self, data: dict[str, Any]) -> None:
        if "value" in data:  # absent d'une réponse d'association
            self._set_on(data["value"] == "1")

    @callback
    def _set_on(self, is_on: bool) -> None:
        self._attr_is_on = is_on
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_command("on")
        self._set_on(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_command("off")
        self._set_on(False)
