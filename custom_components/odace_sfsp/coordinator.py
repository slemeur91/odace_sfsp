"""Coordinator : réception des annonces, modules enregistrés et envoi des trames.

La réception (API Bluetooth de Home Assistant) est identique dans tous les modes.
Seul l'envoi diffère, selon CONF_SEND_MODE :
  - SEND_MODE_HCI         → contrôleur Bluetooth local (voir ``adapter.py``).
  - SEND_MODE_ESPHOME_API → ESP32 via un service de l'API native ESPHome.
  - SEND_MODE_MQTT        → ESP32 via MQTT (installations existantes uniquement).

L'association et le désappairage sont dans ``pairing.py``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import mgmt
from .adapter import HciAdapter
from .const import (
    CONF_ADAPTER_MAC,
    CONF_AWAITING_PAIR,
    CONF_DEVICES,
    CONF_ESPHOME_ENTRY_ID,
    CONF_ESPHOME_REPEAT,
    CONF_ESPHOME_SERVICE,
    CONF_HCI,
    CONF_HCI_METHOD,
    CONF_JEEDOM_KEY,
    CONF_MAC,
    CONF_MQTT_TOPIC,
    CONF_SEND_MODE,
    DEFAULT_ESPHOME_REPEAT,
    DEFAULT_ESPHOME_SERVICE,
    DEFAULT_HCI,
    DEFAULT_MQTT_TOPIC,
    DOMAIN,
    HCI_METHOD_HCITOOL,
    MANUFACTURER_ID,
    MODEL_SCENE,
    NULL_MAC,
    PAIRABLE_MODELS,
    SCENE_QUERY_AC,
    SEND_MODE_ESPHOME_API,
    SEND_MODE_HCI,
    SEND_MODE_MQTT,
    SIGNAL_DEVICES_CHANGED,
    SIGNAL_DEVICE_UPDATE,
)
from .pairing import PairingManager
from .parser import DedupeState, parse_manufacturer_data
from .sender import (
    async_send as hci_send,
    async_send_esphome_api,
    async_send_mqtt,
    craft_payload,
    hci_lock,
    redact_key,
)

_LOGGER = logging.getLogger(__name__)

# Durée pendant laquelle une trame binding est mémorisée en attente (secondes).
# Si start_learn est appelé dans cette fenêtre, le périphérique est enregistré
# sans que l'utilisateur ait à appuyer à nouveau sur le bouton.
_PENDING_BINDING_TTL = 60.0

# Paramètres de connexion et leur valeur par défaut. Les modifier demande un
# rechargement de l'intégration.
_CONNECTION_DEFAULTS: dict[str, Any] = {
    CONF_SEND_MODE: SEND_MODE_HCI,  # installations antérieures au choix du mode
    CONF_HCI: DEFAULT_HCI,
    CONF_HCI_METHOD: HCI_METHOD_HCITOOL,
    CONF_MAC: NULL_MAC,
    CONF_JEEDOM_KEY: "",
    CONF_MQTT_TOPIC: DEFAULT_MQTT_TOPIC,
    CONF_ESPHOME_ENTRY_ID: "",
    CONF_ESPHOME_SERVICE: DEFAULT_ESPHOME_SERVICE,
    CONF_ESPHOME_REPEAT: DEFAULT_ESPHOME_REPEAT,
}


def connection_settings(data: Mapping[str, Any]) -> dict[str, Any]:
    """Paramètres de connexion d'une entrée, valeurs par défaut comprises."""
    settings = {key: data.get(key, default) for key, default in _CONNECTION_DEFAULTS.items()}
    if settings[CONF_SEND_MODE] != SEND_MODE_HCI:
        settings[CONF_HCI] = ""  # sans objet avec un ESP32
    return settings


class OdaceSFSPCoordinator:
    """Passerelle : reçoit les annonces, envoie les trames et enregistre les modules."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.settings = connection_settings(entry.data)
        self.send_mode: str = self.settings[CONF_SEND_MODE]
        # MAC qui signe les trames : celle avec laquelle les modules ont été associés,
        # pas forcément celle de l'adaptateur (migration depuis Jeedom).
        self.dongle_mac: str = self.settings[CONF_MAC]
        self.jeedom_key: str = self.settings[CONF_JEEDOM_KEY]
        # Copie indépendante : entry.data ne doit jamais être modifié en place, sinon
        # async_update_entry ne voit aucune différence et n'écrit rien sur disque.
        self.devices: dict[str, dict[str, Any]] = {
            uid: dict(dev) for uid, dev in entry.data.get(CONF_DEVICES, {}).items()
        }
        # Contrôleur Bluetooth local, None avec un ESP32
        self.adapter: HciAdapter | None = None
        if self.send_mode == SEND_MODE_HCI:
            self.adapter = HciAdapter(
                hass, self.settings[CONF_HCI], self.settings[CONF_HCI_METHOD],
                entry.data.get(CONF_ADAPTER_MAC) or "", self.dongle_mac, self._on_adapter_change,
            )
        # Mémoire anti-doublons propre à cette passerelle
        self.dedupe = DedupeState()
        self.pairing = PairingManager(self)

        self._unsub_bt = None
        # Mode apprentissage actif jusqu'à cette heure (0 : inactif)
        self._learn_until = 0.0
        # Trames binding de modules inconnus : UUID → (heure de réception, trame décodée)
        self._bindings: dict[str, tuple[float, dict[str, Any]]] = {}
        # Modules dont on attend la liste des scènes. Sans demande, elle est ignorée.
        self._scene_discovery: set[str] = set()
        self._scenes_found: list[str] = []
        self._scenes_created: list[str] = []

    # ------------------------------------------------------------------
    # Cycle de vie
    # ------------------------------------------------------------------
    async def async_start(self) -> None:
        """Prépare l'émission et s'abonne aux annonces des modules."""
        if self.adapter:
            await self.adapter.async_resolve()
            target = self.adapter.name
        elif self.send_mode == SEND_MODE_MQTT:
            target = self.settings[CONF_MQTT_TOPIC]
        else:
            target = f"{self.settings[CONF_ESPHOME_ENTRY_ID]}/{self.settings[CONF_ESPHOME_SERVICE]}"
        self._unsub_bt = bluetooth.async_register_callback(
            self.hass, self._on_ble_advertisement,
            BluetoothCallbackMatcher(manufacturer_id=MANUFACTURER_ID),
            BluetoothScanningMode.PASSIVE,
        )
        _LOGGER.info(
            "Odace SFSP [%s] — %s (MAC %s) — %d modules",
            self.send_mode, target, self.dongle_mac, len(self.devices),
        )

    async def async_stop(self) -> None:
        if self._unsub_bt is not None:
            self._unsub_bt()
            self._unsub_bt = None
        self.pairing.stop()

    @callback
    def _on_adapter_change(self) -> None:
        """L'adaptateur a changé de nom, ou sa MAC est connue : l'enregistrer."""
        # Avant la mise à jour : ce changement ne demande pas de rechargement
        self.settings[CONF_HCI] = self.adapter.name
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={
                **self.entry.data,
                CONF_HCI: self.adapter.name,
                CONF_ADAPTER_MAC: self.adapter.mac,
            },
        )

    # ------------------------------------------------------------------
    # Réception
    # ------------------------------------------------------------------
    @callback
    def _on_ble_advertisement(
        self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        mfg_bytes = service_info.manufacturer_data.get(MANUFACTURER_ID)
        if not mfg_bytes:
            return
        result = parse_manufacturer_data(mfg_bytes.hex(), service_info.address, self.dedupe)
        if not result:
            return
        uuid, data = result["uuid"], result["data"]
        _LOGGER.debug("Odace SFSP RX uuid=%s model=%s data=%s", uuid, result["model"], data)
        known = uuid in self.devices

        if data.get("type") == "binding":
            if known:
                self.pairing.handle_binding(uuid)
            elif self.is_known_elsewhere(uuid):
                _LOGGER.debug("Binding de %s ignoré : module d'un autre contrôleur", uuid)
            elif time.time() < self._learn_until:
                _LOGGER.info("Learn mode: binding reçu pour %s (model=%s)", uuid, result["model"])
                self._learn_new_device(result)
            else:
                # Mémoriser pour que start_learn puisse traiter a posteriori
                self._bindings[uuid] = (time.time(), result)
                _LOGGER.debug("Binding de %s mémorisé %.0fs (learn mode off)", uuid, _PENDING_BINDING_TTL)
            return

        if not known:
            _LOGGER.debug("Frame from unknown device %s - ignored", uuid)
            return
        if not self.devices[uuid].get("mac"):
            self.devices[uuid]["mac"] = service_info.address

        if data.get("type") == "scene":
            if uuid in self._scene_discovery:
                self._register_scenes(data)
            return
        if data.get("paired") and self.pairing.handle_reply(uuid, data["paired"]):
            return
        async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATE.format(uuid=uuid), result)

    # ------------------------------------------------------------------
    # Autres contrôleurs
    # ------------------------------------------------------------------
    def _others(self) -> list[OdaceSFSPCoordinator]:
        return [c for c in self.hass.data.get(DOMAIN, {}).values() if c is not self]

    def is_known_elsewhere(self, uuid: str) -> bool:
        """Module enregistré sur un autre contrôleur.

        Tous reçoivent les mêmes annonces, mais un module n'appartient qu'à un seul :
        deux trames d'association l'associeraient puis le désassocieraient.
        """
        return any(uuid in other.devices for other in self._others())

    # ------------------------------------------------------------------
    # Mode apprentissage
    # ------------------------------------------------------------------
    def _recent_bindings(self) -> list[tuple[float, dict[str, Any]]]:
        """Modules inconnus en mode association, le plus récent en premier."""
        limit = time.time() - _PENDING_BINDING_TTL
        self._bindings = {
            uid: item for uid, item in self._bindings.items()
            if item[0] > limit and uid not in self.devices and not self.is_known_elsewhere(uid)
        }
        return sorted(self._bindings.values(), key=lambda item: item[0], reverse=True)

    def forget_binding(self, uuid: str) -> None:
        self._bindings.pop(uuid, None)

    def get_pending_uuids(self) -> list[dict[str, Any]]:
        """Modules récemment vus en mode association et non enregistrés.

        Utilisé par le config flow pour pré-remplir l'UUID lors d'un ajout manuel.
        Chaque entrée : {"uuid": str, "model": str, "seconds_ago": int}.
        """
        now = time.time()
        return [
            {"uuid": result["uuid"], "model": result["model"], "seconds_ago": int(now - seen_at)}
            for seen_at, result in self._recent_bindings()
        ]

    def start_learn(self, timeout: float = 60.0) -> bool:
        """Enregistre le prochain module inconnu dont le bouton est pressé.

        Si un module vient de se signaler, il est enregistré immédiatement et la
        méthode retourne True.
        """
        recent = self._recent_bindings()
        if recent:
            seen_at, result = recent[0]
            _LOGGER.info(
                "Learn mode: traitement du binding en attente pour %s (reçu il y a %.0fs)",
                result["uuid"], time.time() - seen_at,
            )
            self._learn_new_device(result)
            return True
        self._learn_until = time.time() + timeout
        _LOGGER.info(
            "Learn mode activé pour %ds [%s] — appuyer sur le bouton de binding",
            timeout, self.send_mode,
        )
        return False

    @callback
    def _learn_new_device(self, parsed: dict[str, Any]) -> None:
        # Un seul module par demande, tous contrôleurs confondus
        for coordinator in (self, *self._others()):
            coordinator._learn_until = 0.0
        uuid, model = parsed["uuid"], parsed["model"]
        self.forget_binding(uuid)
        self.devices[uuid] = {
            "uuid": uuid, "mac": parsed.get("mac", ""),
            "model": model, "name": f"Odace SFSP {model} {uuid}",
        }
        async_dispatcher_send(self.hass, SIGNAL_DEVICES_CHANGED)
        self.schedule_persist()
        self.pairing.pair_learned(uuid)

    # ------------------------------------------------------------------
    # Modules enregistrés
    # ------------------------------------------------------------------
    async def async_add_device(self, device: dict[str, Any]) -> None:
        await self.async_add_devices([device])

    async def async_add_devices(self, devices: list[dict[str, Any]]) -> None:
        """Ajoute des modules : un seul enregistrement et un seul signal."""
        for device in devices:
            uuid = device["uuid"].lower()
            self.devices[uuid] = {**device, "uuid": uuid}
        self._persist()
        async_dispatcher_send(self.hass, SIGNAL_DEVICES_CHANGED)

    async def async_remove_device(self, uuid: str) -> None:
        uuid = uuid.lower()
        self.devices.pop(uuid, None)
        self.pairing.forget(uuid)
        self._persist()
        # Supprimer l'appareil (et ses entités) du registre HA
        registry = dr.async_get(self.hass)
        if device := registry.async_get_device_by_identifier((DOMAIN, uuid), self.entry.entry_id):
            registry.async_remove_device(device.id)
        async_dispatcher_send(self.hass, SIGNAL_DEVICES_CHANGED)

    async def async_update_device(self, uuid: str, updates: dict[str, Any]) -> None:
        uuid = uuid.lower()
        if uuid not in self.devices:
            return
        self.devices[uuid].update(updates)
        self._persist()
        if "name" in updates:
            registry = dr.async_get(self.hass)
            if device := registry.async_get_device_by_identifier((DOMAIN, uuid), self.entry.entry_id):
                registry.async_update_device(device.id, name=updates["name"])
        async_dispatcher_send(self.hass, SIGNAL_DEVICES_CHANGED)

    @callback
    def schedule_persist(self) -> None:
        """Enregistre au prochain tour de boucle : regroupe les changements en cours."""
        self.hass.loop.call_soon(self._persist)

    @callback
    def _persist(self) -> None:
        # Copie : entry.data doit recevoir un objet distinct de self.devices, sinon
        # les modifications suivantes seraient faites « en place » et HA, ne voyant
        # aucune différence, ne les écrirait pas sur disque.
        new_data = {
            **self.entry.data,
            CONF_DEVICES: {uid: dict(dev) for uid, dev in self.devices.items()},
            CONF_AWAITING_PAIR: self.pairing.awaiting_to_store(),
        }
        if new_data != dict(self.entry.data):
            self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    # ------------------------------------------------------------------
    # Scènes
    # ------------------------------------------------------------------
    @callback
    def _register_scenes(self, data: dict[str, Any]) -> None:
        """Crée les scènes listées par un module (même logique que Jeedom).

        Une scène n'est pas un module : c'est un identifiant de 4 octets
        (8 caractères hex) mémorisé par les modules. ``ffffffff`` = emplacement vide.
        """
        scene_type = data["subtype"]
        created = False
        for uuid in data["scenes"]:
            if uuid == "ffffffff" or len(uuid) != 8:
                continue
            if uuid not in self._scenes_found:
                self._scenes_found.append(uuid)
            if uuid in self.devices:
                continue
            self.devices[uuid] = {
                "uuid": uuid, "mac": "", "model": MODEL_SCENE,
                "type": scene_type, "name": f"Odace SFSP scene {uuid}",
            }
            self._scenes_created.append(uuid)
            created = True
            _LOGGER.info("Odace SFSP — scène %s (%s) ajoutée", uuid, scene_type)
        if created:
            async_dispatcher_send(self.hass, SIGNAL_DEVICES_CHANGED)
            self.schedule_persist()

    async def async_discover_scenes(
        self, uuid: str, scene_types: list[str], wait: float = 2.0
    ) -> dict[str, list[str]]:
        """Demande à un module la liste de ses scènes et crée celles qui manquent.

        Retourne ``{"found": [...], "created": [...]}`` (identifiants de scènes).
        Lève HomeAssistantError si la demande n'a pas pu être émise.
        """
        uuid = uuid.lower()
        self._scenes_found = []
        self._scenes_created = []
        try:
            for scene_type in scene_types:
                # Dès maintenant : le module peut répondre pendant l'émission
                self._scene_discovery.add(uuid)
                await self.async_send_command(uuid, SCENE_QUERY_AC[scene_type])
                await asyncio.sleep(wait)
        finally:
            self._scene_discovery.discard(uuid)
        return {"found": list(self._scenes_found), "created": list(self._scenes_created)}

    # ------------------------------------------------------------------
    # Envoi
    # ------------------------------------------------------------------
    def _device(self, uuid: str) -> dict[str, Any]:
        device = self.devices.get(uuid)
        if device is None:
            raise HomeAssistantError(f"Odace SFSP : module {uuid} inconnu")
        return device

    def _craft_command(self, device: dict[str, Any], ac: str, options: int | None = None) -> str:
        target = {"uuid": device["uuid"].upper(), "model": device["model"]}
        if device.get("type"):
            target["type"] = device["type"]  # scène : « custom » ou « schneider »
        data: dict[str, Any] = {"ac": ac}
        if options is not None:
            data["options"] = options
        return craft_payload(target, "advertisement", self.jeedom_key, self.dongle_mac, data)

    def craft_pair(self, uuid: str) -> str:
        """Trame d'association (``""`` si elle ne peut pas être construite)."""
        device = self.devices[uuid]
        return craft_payload(
            {"uuid": device["uuid"].upper(), "model": device["model"]},
            "pair", self.jeedom_key, self.dongle_mac,
        )

    async def async_dispatch(self, payload: str, method: str | None = None) -> bool:
        """Envoie une trame par le mode configuré. Retourne False en cas d'échec.

        ``method`` (contrôleur local) remplace la méthode d'émission configurée.
        """
        if not payload:
            return False
        if self.adapter:
            return await self.adapter.async_send(payload, method)
        if self.send_mode == SEND_MODE_ESPHOME_API:
            return await async_send_esphome_api(
                self.hass, self.settings[CONF_ESPHOME_ENTRY_ID],
                self.settings[CONF_ESPHOME_SERVICE], payload, self.settings[CONF_ESPHOME_REPEAT],
            )
        return await async_send_mqtt(self.hass, self.settings[CONF_MQTT_TOPIC], payload)

    async def async_send_command(self, uuid: str, ac: str, options: int | None = None) -> None:
        """Envoie une commande à un module.

        Lève HomeAssistantError si le module est inconnu ou si la trame n'a pas pu
        être émise : l'appelant (entité, service) ne doit alors pas considérer la
        commande comme partie.
        """
        uuid = uuid.lower()
        payload = self._craft_command(self._device(uuid), ac, options)
        # La réponse du module doit passer le filtre anti-doublon, même identique à sa
        # précédente annonce : c'est elle qui confirme (ou dément) l'état affiché de
        # façon optimiste par l'entité. Avant l'envoi, car le module peut répondre
        # pendant les ~0,5 s d'émission ; après, pour l'annonce qui suit.
        self.dedupe.forget(uuid)
        if not await self.async_dispatch(payload):
            raise HomeAssistantError(
                f"Odace SFSP : la commande {ac} n'a pas pu être envoyée au module {uuid}"
                " (voir les journaux)"
            )
        self.dedupe.forget(uuid)
        _LOGGER.info("Odace SFSP TX [%s] uuid=%s ac=%s options=%s", self.send_mode, uuid, ac, options)

    async def async_test_send(
        self, uuid: str, ac: str, method: str | None, duration: float, interval_ms: int,
        connectable: bool = False,
    ) -> dict[str, Any]:
        """Diagnostic — envoie une commande et retourne ce qui a été émis.

        Utilisé par le service ``test_send``. Même trame et même signature que
        ``async_send_command``. ``method`` choisit le moyen d'émission (par
        défaut celui configuré), sans repli. Le compte rendu contient la trace HCI :
        les commandes réellement passées à l'adaptateur. L'état de l'entité n'est pas
        modifié : c'est l'annonce du module qui le mettra à jour.

        ``ac == "pair"`` envoie une seule trame d'association, sans les étapes
        automatiques (marque, appui sur le bouton), puis attend la réponse du
        module : ``pair_reply`` vaut ``paired``, ``unpaired``, ``denied`` ou
        ``no_answer``. Le module doit être en mode association. ``connectable``
        (méthode mgmt) émet avec l'adresse publique.
        """
        uuid = uuid.lower()
        device = self._device(uuid)
        adapter = self.adapter
        if adapter is None:
            raise HomeAssistantError(
                "Odace SFSP : ce diagnostic ne concerne que le mode contrôleur Bluetooth local"
            )
        method = method or adapter.method
        is_pair = ac == "pair"
        if is_pair and device["model"] not in PAIRABLE_MODELS:
            raise HomeAssistantError(f"Odace SFSP : le module {uuid} ne s'associe pas")
        payload = self.craft_pair(uuid) if is_pair else self._craft_command(device, ac)
        if not payload:
            raise HomeAssistantError("Odace SFSP : trame impossible à construire (voir les journaux)")
        if is_pair:
            sent_at = self.pairing.expect_reply(uuid)
        else:
            self.dedupe.forget(uuid)

        trace = mgmt.HciTrace(adapter.index)
        trace.start()
        try:
            if method == HCI_METHOD_HCITOOL:
                # Prend lui-même le verrou de l'interface
                report: dict[str, Any] = {"success": await hci_send(adapter.index, payload, method)}
            else:
                async with hci_lock(adapter.index):
                    report = await mgmt.async_send_mgmt_report(
                        adapter.index, payload, duration=duration, interval_ms=interval_ms,
                        connectable=connectable,
                    )
            await asyncio.sleep(0.2)  # laisse arriver les dernières commandes (arrêt de l'annonce)
        finally:
            hci_trace = trace.stop()
        report.update({
            "adapter": adapter.name, "method": method, "configured_method": adapter.method,
            "uuid": uuid, "ac": ac, "payload": payload, "hci_trace": hci_trace,
        })
        if is_pair:
            reply = None
            deadline = time.time() + 3.0
            while report.get("success") and not reply and time.time() < deadline:
                reply = self.pairing.reply_since(uuid, sent_at)
                await asyncio.sleep(0.1)
            report["pair_reply"] = {None: "no_answer", "ok": "paired"}.get(reply, reply)
            _LOGGER.info(
                "Test d'association de %s [%s%s] : réponse du module = %s", uuid, method,
                ", connectable" if connectable and method != HCI_METHOD_HCITOOL else "",
                report["pair_reply"],
            )
        # Une trame d'association contient la clé : le compte rendu est fait pour être partagé
        return redact_key(report, self.jeedom_key)
