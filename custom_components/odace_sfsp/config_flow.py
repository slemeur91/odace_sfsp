"""Config flow : sélection du mode d'envoi BLE.

Étapes pour une nouvelle installation :
  async_step_user    → Choix du mode (HCI / ESPHome API)
    ↓ HCI
  async_step_hci     → Sélection du dongle + clé Jeedom
    ↓ ESPHome API
  async_step_esphome → Sélection du device ESPHome (dropdown avec MAC BT) + nom du service

Changements v2 :
  - Mode ESP32/MQTT supprimé du choix initial (async_step_user).
    Les installations existantes en mode MQTT continuent de fonctionner ;
    leur écran "réseau" dans les options est conservé pour modification.
  - Écran ESPHome : champ MAC supprimé — la MAC est détectée automatiquement
    depuis runtime_data de la config entry ESPHome et stockée sans exposition
    dans l'interface.

Rétrocompatibilité :
  Les installations existantes (sans CONF_SEND_MODE) continuent de fonctionner
  en mode HCI grâce aux valeurs par défaut du coordinator.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from typing import Any, Dict

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)
from homeassistant.const import CONF_MAC
from homeassistant.data_entry_flow import FlowResult

from .sender import read_controller_mac
from .const import (
    CONF_ADAPTER_MAC,
    CONF_DEVICES,
    CONF_ESPHOME_ENTRY_ID,
    CONF_ESPHOME_REPEAT,
    CONF_ESPHOME_SERVICE,
    CONF_HCI,
    CONF_HCI_METHOD,
    CONF_JEEDOM_KEY,
    CONF_MODEL,
    CONF_MQTT_TOPIC,
    CONF_NAME,
    CONF_SEND_MODE,
    CONF_UUID,
    DEFAULT_ESPHOME_REPEAT,
    DEFAULT_ESPHOME_SERVICE,
    DEFAULT_HCI,
    DEFAULT_MQTT_TOPIC,
    DOMAIN,
    HCI_METHOD_HCITOOL,
    HCI_METHODS,
    MODEL_SCENE,
    PAIRABLE_MODELS,
    SCENE_SOURCE_MODELS,
    SEND_MODE_ESPHOME_API,
    SEND_MODE_HCI,
    SEND_MODE_MQTT,
    SUPPORTED_MODELS,
)

_LOGGER = logging.getLogger(__name__)
_MAC_RE  = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
_UUID_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
# Une scène n'est pas un module : son identifiant fait 4 octets (8 caractères hex)
_SCENE_UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
# Clé Jeedom : 12 octets, soit 24 caractères hexadécimaux (complète la clé AES-128)
_KEY_RE  = re.compile(r"^[0-9A-Fa-f]{24}$")
_NULL_MAC = "00:00:00:00:00:00"

_UUID_FORMAT_LOGS  = "logs"
_UUID_FORMAT_LABEL = "label"


def _is_valid_mac(mac: str) -> bool:
    return bool(_MAC_RE.match(mac.strip()))


def _is_valid_uuid(uuid: str, model: str = "") -> bool:
    """6 caractères hex pour un module, 8 pour une scène."""
    pattern = _SCENE_UUID_RE if model == MODEL_SCENE else _UUID_RE
    return bool(pattern.match(uuid.strip()))


def _reverse_uuid(uuid_hex: str) -> str:
    """Inverse l'ordre des octets (format étiquette ↔ format logs)."""
    h = uuid_hex.lower()
    return "".join(reversed([h[i : i + 2] for i in range(0, len(h), 2)]))


def _select(translation_key: str, options: list) -> SelectSelector:
    """Liste déroulante dont les libellés viennent des fichiers de traduction.

    ``options`` est soit une liste de valeurs (traduites via
    ``selector.<translation_key>``), soit une liste de SelectOptionDict dont le
    libellé sert de repli quand la valeur n'a pas de traduction (entrées dynamiques).
    """
    return SelectSelector(
        SelectSelectorConfig(
            options=options,
            translation_key=translation_key,
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


def _normalize_uuid(uuid_raw: str, fmt: str) -> str:
    uuid = uuid_raw.strip().lower()
    if fmt == _UUID_FORMAT_LABEL:
        uuid = _reverse_uuid(uuid)
    return uuid


# ---------------------------------------------------------------------------
# Helpers partagés
# ---------------------------------------------------------------------------

def _read_adapter_mac(hci_name: str) -> str | None:
    """MAC d'un adaptateur (synchrone, executor).

    hciconfig d'abord, puis le canal de gestion du noyau s'il est absent.
    Retourne ``00:00:00:00:00:00`` pour une interface fantôme, None si l'adresse
    ne peut pas être lue.
    """
    mac = read_controller_mac(hci_name)
    if mac is not None:
        return mac.upper()
    from .mgmt import controller_info  # noqa: PLC0415
    from .sender import hci_index_from_name  # noqa: PLC0415
    info = controller_info(hci_index_from_name(hci_name))
    if info is None:
        return None
    # {} : contrôleur non configuré, c'est-à-dire une interface fantôme
    return (info.get("address") or _NULL_MAC).upper()


def _scan_sysfs_adapters() -> Dict[str, str]:
    """Énumère les interfaces HCI et leur adresse MAC : {nom: MAC ou None}.

    Appelée via async_add_executor_job → les appels bloquants sont autorisés.

    Le noyau ne publie pas l'adresse dans sysfs : elle est lue par hciconfig ou
    par le canal de gestion. Une interface fantôme a l'adresse « 00:00:00:00:00:00 ».
    """
    import os
    result: Dict[str, str | None] = {}
    try:
        for name in sorted(os.listdir("/sys/class/bluetooth/")):
            if not name.startswith("hci"):
                continue
            result[name] = _read_adapter_mac(name)
    except Exception:
        pass
    return result


def _is_ghost(mac: str | None) -> bool:
    """Interface fantôme : adresse nulle (une adresse illisible n'est pas jugée)."""
    return mac is not None and mac.upper() in ("", _NULL_MAC)


def _guess_esphome_bt_mac(hass, entry_id: str) -> str:
    """Détecte la MAC Bluetooth de l'ESP32 via config_entry.runtime_data (HA 2024+)."""
    try:
        esphome_entry = hass.config_entries.async_get_entry(entry_id)
        if esphome_entry is None:
            return ""
        runtime_data = getattr(esphome_entry, "runtime_data", None)
        if runtime_data is None:
            return ""
        device_info = getattr(runtime_data, "device_info", None)
        if device_info is None:
            return ""

        bt_mac = getattr(device_info, "bluetooth_mac_address", None) or ""
        if bt_mac and bt_mac not in ("", "00:00:00:00:00:00"):
            return bt_mac.upper()

        wifi_mac = getattr(device_info, "mac_address", None) or ""
        if wifi_mac and wifi_mac not in ("", "00:00:00:00:00:00"):
            mac_int = int(wifi_mac.replace(":", ""), 16)
            bt_int  = mac_int + 2
            return ":".join(f"{(bt_int >> (8 * i)) & 0xFF:02X}" for i in range(5, -1, -1))
    except Exception as err:
        _LOGGER.debug("ESPHome BT MAC exception : %s", err)
    return ""


def _list_esphome_entries(hass) -> Dict[str, str]:
    return {e.entry_id: e.title for e in hass.config_entries.async_entries("esphome")}


def _list_esphome_services(hass, entry_id: str) -> Dict[str, str]:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None:
        return {}
    prefix = entry.title.lower().replace(" ", "_").replace("-", "_") + "_"
    services: Dict[str, str] = {}
    for svc in hass.services.async_services().get("esphome", {}):
        if svc.startswith(prefix):
            short = svc[len(prefix):]
            services[short] = short
    return services


async def _list_hci_adapters(hass) -> tuple[Dict[str, str], Dict[str, str | None], str]:
    """Adaptateurs proposés : (libellés, MAC, choix par défaut).

    Le choix par défaut est le premier adaptateur réel : une interface fantôme
    n'est jamais proposée par défaut.
    """
    macs = await hass.async_add_executor_job(_scan_sysfs_adapters)
    if not macs:
        macs = {DEFAULT_HCI: None}
    labels = {
        name: f"{name} ({mac or '?'})"
        for name, mac in macs.items()
    }
    default = next((name for name, mac in macs.items() if not _is_ghost(mac)), next(iter(macs)))
    return labels, macs, default


# ---------------------------------------------------------------------------
# Config flow
# ---------------------------------------------------------------------------

class OdaceSFSPConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow Odace SFSP — mode HCI ou ESPHome API."""

    VERSION = 1

    # ------------------------------------------------------------------
    # Étape 1 : choix du mode (menu traduit)
    # v2 : SEND_MODE_MQTT retiré — seuls HCI et ESPHome API sont proposés
    # ------------------------------------------------------------------
    async def async_step_user(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_show_menu(step_id="user", menu_options=["hci", "esphome"])

    # ------------------------------------------------------------------
    # Branche HCI
    # ------------------------------------------------------------------
    async def async_step_hci(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        adapters_labels, adapters_macs, default_hci = await _list_hci_adapters(self.hass)
        errors: Dict[str, str] = {}

        if user_input is not None:
            hci_name = user_input[CONF_HCI]
            mac = await self.hass.async_add_executor_job(_read_adapter_mac, hci_name)
            if _is_ghost(mac):
                # Interface fantôme : les trames seraient signées avec une MAC nulle
                errors[CONF_HCI] = "ghost_adapter"
        if user_input is not None and not errors:
            mac = mac or "00:00:00:00:00:00"
            await self.async_set_unique_id(f"odace_sfsp-{mac}")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=f"Odace SFSP ({hci_name})",
                data={
                    CONF_SEND_MODE: SEND_MODE_HCI,
                    CONF_HCI: hci_name,
                    CONF_MAC: mac,
                    CONF_ADAPTER_MAC: "" if mac == _NULL_MAC else mac,
                    CONF_JEEDOM_KEY: secrets.token_hex(12),
                    CONF_DEVICES: {},
                },
            )

        return self.async_show_form(
            step_id="hci",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HCI, default=default_hci): vol.In(adapters_labels),
                }
            ),
            errors=errors,
            description_placeholders={
                "adapters": ", ".join(adapters_labels.keys()),
            },
        )

    # ------------------------------------------------------------------
    # Branche ESPHome API
    # v2 : champ MAC supprimé — détection automatique silencieuse uniquement
    # ------------------------------------------------------------------
    async def async_step_esphome(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        """Sélection du device ESPHome + nom du service custom BLE.

        La MAC Bluetooth est détectée automatiquement depuis runtime_data
        et affichée dans le label du dropdown pour identification visuelle.
        Elle est stockée en config sans être exposée dans le formulaire.
        """
        errors: Dict[str, str] = {}
        esphome_entries = _list_esphome_entries(self.hass)
        if not esphome_entries:
            return self.async_abort(reason="no_esphome_device")

        esphome_labels: Dict[str, str] = {}
        esphome_macs:   Dict[str, str] = {}
        for eid, title in esphome_entries.items():
            mac = _guess_esphome_bt_mac(self.hass, eid)
            esphome_macs[eid] = mac
            esphome_labels[eid] = f"{title} — BT: {mac or '?'}"

        default_entry = next(iter(esphome_entries))

        if user_input is not None:
            entry_id = user_input[CONF_ESPHOME_ENTRY_ID]
            service  = user_input.get(CONF_ESPHOME_SERVICE, DEFAULT_ESPHOME_SERVICE).strip()
            # MAC auto-détectée — pas de saisie manuelle en v2
            esp32_mac = esphome_macs.get(entry_id, "")

            if not service:
                errors[CONF_ESPHOME_SERVICE] = "invalid_service"

            if not errors:
                entry_title = esphome_entries.get(entry_id, entry_id)
                await self.async_set_unique_id(f"odace_sfsp_esphome-{entry_id}")
                self._abort_if_unique_id_configured()
                if not esp32_mac:
                    _LOGGER.warning(
                        "MAC BT ESP32 introuvable pour %s — le pairing sera impossible. "
                        "Consulter les logs ESPHome : 'Bluetooth controller initialized, address XX:XX:XX:XX:XX:XX'",
                        entry_title,
                    )
                return self.async_create_entry(
                    title=f"Odace SFSP ({entry_title})",
                    data={
                        CONF_SEND_MODE:        SEND_MODE_ESPHOME_API,
                        CONF_ESPHOME_ENTRY_ID: entry_id,
                        CONF_ESPHOME_SERVICE:  service,
                        CONF_MAC:              esp32_mac,
                        CONF_JEEDOM_KEY:       secrets.token_hex(12),
                        CONF_DEVICES:          {},
                    },
                )

        available_services = _list_esphome_services(self.hass, default_entry)
        schema_fields: Dict[Any, Any] = {
            vol.Required(CONF_ESPHOME_ENTRY_ID, default=default_entry): vol.In(esphome_labels),
        }
        if available_services:
            default_svc = (
                DEFAULT_ESPHOME_SERVICE if DEFAULT_ESPHOME_SERVICE in available_services
                else next(iter(available_services))
            )
            schema_fields[vol.Required(CONF_ESPHOME_SERVICE, default=default_svc)] = vol.In(available_services)
        else:
            schema_fields[vol.Required(CONF_ESPHOME_SERVICE, default=DEFAULT_ESPHOME_SERVICE)] = str

        return self.async_show_form(
            step_id="esphome",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={
                "service_name": DEFAULT_ESPHOME_SERVICE,
            },
        )

    @staticmethod
    def async_get_options_flow(entry: config_entries.ConfigEntry) -> "OdaceSFSPOptionsFlow":
        return OdaceSFSPOptionsFlow(entry)


# ---------------------------------------------------------------------------
# Options flow
# ---------------------------------------------------------------------------

class OdaceSFSPOptionsFlow(config_entries.OptionsFlow):
    """Gestion des devices + configuration réseau + paramètres avancés."""

    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self.entry = entry
        self._editing: str = ""
        self._remove_uuid: str = ""
        self._scenes_result: Dict[str, list] = {"found": [], "created": []}
        self._unpair_task: asyncio.Task | None = None
        self._unpair_name: str = ""

    # ------------------------------------------------------------------
    # Menu principal
    # ------------------------------------------------------------------
    async def async_step_init(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        # Une entrée de menu par mode d'envoi : chacune a son libellé traduit.
        send_mode = self.entry.data.get(CONF_SEND_MODE, SEND_MODE_HCI)
        network_step = {
            SEND_MODE_MQTT:        "network_mqtt",
            SEND_MODE_ESPHOME_API: "network_esphome",
        }.get(send_mode, "network_hci")
        return self.async_show_menu(
            step_id="init",
            menu_options=["add", "select_edit", "select_remove", "rebind", "scenes", network_step, "advanced"],
        )

    async def async_step_network_hci(self, user_input=None) -> FlowResult:
        return await self.async_step_network(user_input)

    async def async_step_network_esphome(self, user_input=None) -> FlowResult:
        return await self.async_step_network(user_input)

    async def async_step_network_mqtt(self, user_input=None) -> FlowResult:
        return await self.async_step_network(user_input)

    # ------------------------------------------------------------------
    # Configuration réseau
    # ------------------------------------------------------------------
    async def async_step_network(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        send_mode = self.entry.data.get(CONF_SEND_MODE, SEND_MODE_HCI)
        errors: Dict[str, str] = {}

        # Branche MQTT conservée pour les installations existantes uniquement.
        # Aucune nouvelle installation MQTT n'est possible depuis le config flow v2.
        if send_mode == SEND_MODE_MQTT:
            current_mac   = self.entry.data.get(CONF_MAC, "")
            current_topic = self.entry.data.get(CONF_MQTT_TOPIC, DEFAULT_MQTT_TOPIC)
            if user_input is not None:
                esp32_mac = user_input[CONF_MAC].upper().strip()
                if not _is_valid_mac(esp32_mac):
                    errors[CONF_MAC] = "invalid_mac"
                if not errors:
                    self.hass.config_entries.async_update_entry(
                        self.entry,
                        data={**self.entry.data, CONF_MAC: esp32_mac, CONF_MQTT_TOPIC: user_input[CONF_MQTT_TOPIC].strip()},
                    )
                    return self.async_create_entry(title="", data={})
            return self.async_show_form(
                step_id="network",
                data_schema=vol.Schema(
                    {vol.Required(CONF_MAC, default=current_mac): str, vol.Required(CONF_MQTT_TOPIC, default=current_topic): str}
                ),
                errors=errors,
            )

        elif send_mode == SEND_MODE_ESPHOME_API:
            esphome_entries = _list_esphome_entries(self.hass)
            if not esphome_entries:
                return self.async_abort(reason="no_esphome_device")
            current_entry_id = self.entry.data.get(CONF_ESPHOME_ENTRY_ID, "")
            current_service  = self.entry.data.get(CONF_ESPHOME_SERVICE, DEFAULT_ESPHOME_SERVICE)
            default_entry    = current_entry_id if current_entry_id in esphome_entries else next(iter(esphome_entries))

            esphome_labels: Dict[str, str] = {}
            esphome_macs:   Dict[str, str] = {}
            for eid, title in esphome_entries.items():
                mac = _guess_esphome_bt_mac(self.hass, eid)
                esphome_macs[eid] = mac
                esphome_labels[eid] = f"{title} — BT: {mac or '?'}"

            available_services = _list_esphome_services(self.hass, default_entry)

            if user_input is not None:
                entry_id  = user_input[CONF_ESPHOME_ENTRY_ID]
                service   = user_input.get(CONF_ESPHOME_SERVICE, "").strip()
                # La MAC de signature déjà enregistrée est conservée (les modules ont
                # été associés avec elle) ; la MAC auto-détectée ne sert que si aucune
                # n'est encore connue.
                esp32_mac = self.entry.data.get(CONF_MAC, "")
                if esp32_mac in ("", _NULL_MAC):
                    esp32_mac = esphome_macs.get(entry_id, "")
                if not service:
                    errors[CONF_ESPHOME_SERVICE] = "invalid_service"
                if not errors:
                    self.hass.config_entries.async_update_entry(
                        self.entry,
                        data={
                            **self.entry.data,
                            CONF_ESPHOME_ENTRY_ID: entry_id,
                            CONF_ESPHOME_SERVICE:  service,
                            CONF_ESPHOME_REPEAT:   user_input.get(CONF_ESPHOME_REPEAT, DEFAULT_ESPHOME_REPEAT),
                            CONF_MAC:              esp32_mac,
                        },
                    )
                    return self.async_create_entry(title="", data={})

            network_schema: Dict[Any, Any] = {
                vol.Required(CONF_ESPHOME_ENTRY_ID, default=default_entry): vol.In(esphome_labels),
            }
            if available_services:
                default_svc = current_service if current_service in available_services else next(iter(available_services))
                network_schema[vol.Required(CONF_ESPHOME_SERVICE, default=default_svc)] = vol.In(available_services)
            else:
                network_schema[vol.Required(CONF_ESPHOME_SERVICE, default=current_service)] = str
            network_schema[
                vol.Required(
                    CONF_ESPHOME_REPEAT,
                    default=self.entry.data.get(CONF_ESPHOME_REPEAT, DEFAULT_ESPHOME_REPEAT),
                )
            ] = vol.All(vol.Coerce(int), vol.Range(min=1, max=10))

            return self.async_show_form(
                step_id="network",
                data_schema=vol.Schema(network_schema),
                errors=errors,
            )

        else:  # HCI
            adapters, _macs, default_hci = await _list_hci_adapters(self.hass)
            current_hci = self.entry.data.get(CONF_HCI, DEFAULT_HCI)
            if current_hci not in adapters or _is_ghost(_macs.get(current_hci)):
                current_hci = default_hci
            if user_input is not None:
                hci_name = user_input[CONF_HCI]
                mac = await self.hass.async_add_executor_job(_read_adapter_mac, hci_name)
                if _is_ghost(mac):
                    errors[CONF_HCI] = "ghost_adapter"
            if user_input is not None and not errors:
                # La MAC de signature (CONF_MAC) est celle avec laquelle les modules
                # ont été associés : elle n'est pas remplacée par celle du nouvel
                # adaptateur, sinon tous les modules seraient à réassocier. Elle se
                # modifie dans Paramètres avancés. Seule une MAC encore nulle est
                # initialisée ici.
                new_data = {**self.entry.data, CONF_HCI: hci_name, CONF_ADAPTER_MAC: mac or ""}
                if self.entry.data.get(CONF_MAC, _NULL_MAC) in ("", _NULL_MAC) and mac:
                    new_data[CONF_MAC] = mac
                self.hass.config_entries.async_update_entry(
                    self.entry,
                    title=f"Odace SFSP ({hci_name})",
                    data=new_data,
                )
                return self.async_create_entry(title="", data={})
            return self.async_show_form(
                step_id="network",
                data_schema=vol.Schema({vol.Required(CONF_HCI, default=current_hci): vol.In(adapters)}),
                errors=errors,
            )

    # ------------------------------------------------------------------
    # Paramètres avancés : menu avec sous-étapes
    # ------------------------------------------------------------------
    async def async_step_advanced(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu des paramètres avancés."""
        return self.async_show_menu(
            step_id="advanced", menu_options=["advanced_settings", "import_export"]
        )

    async def async_step_advanced_settings(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        """Clé Jeedom + MAC contrôleur."""
        current_key = self.entry.data.get(CONF_JEEDOM_KEY, "")
        current_mac = self.entry.data.get(CONF_MAC, "00:00:00:00:00:00")
        # Méthode d'émission : réglage propre au mode contrôleur Bluetooth local
        is_hci = self.entry.data.get(CONF_SEND_MODE, SEND_MODE_HCI) == SEND_MODE_HCI
        current_method = self.entry.data.get(CONF_HCI_METHOD, HCI_METHOD_HCITOOL)
        errors: Dict[str, str] = {}

        if user_input is not None:
            new_key = user_input.get(CONF_JEEDOM_KEY, "").strip()
            new_mac = user_input.get(CONF_MAC, "").strip()
            if new_mac and not _is_valid_mac(new_mac):
                errors[CONF_MAC] = "invalid_mac"
            if new_key and not _KEY_RE.match(new_key):
                errors[CONF_JEEDOM_KEY] = "invalid_key"
            if not errors:
                new_data = {**self.entry.data}
                if new_key:
                    new_data[CONF_JEEDOM_KEY] = new_key
                if new_mac:
                    new_data[CONF_MAC] = new_mac.upper()
                if is_hci and user_input.get(CONF_HCI_METHOD) in HCI_METHODS:
                    new_data[CONF_HCI_METHOD] = user_input[CONF_HCI_METHOD]
                self.hass.config_entries.async_update_entry(self.entry, data=new_data)
                return self.async_create_entry(title="", data={})

        settings_fields: Dict[Any, Any] = {
            vol.Optional(CONF_JEEDOM_KEY, default=current_key): str,
            vol.Optional(CONF_MAC, default=current_mac): str,
        }
        if is_hci:
            settings_fields[vol.Required(CONF_HCI_METHOD, default=current_method)] = _select(
                "hci_method", list(HCI_METHODS)
            )
        return self.async_show_form(
            step_id="advanced_settings",
            data_schema=vol.Schema(settings_fields),
            errors=errors,
            description_placeholders={
                "current_key": current_key or "—",
                "current_mac": current_mac,
            },
        )

    # ------------------------------------------------------------------
    # Export / Import des périphériques
    # ------------------------------------------------------------------
    async def async_step_import_export(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        """Exporte les périphériques actuels en JSON et permet d'en importer.

        Export : le champ ``export_json`` est pré-rempli avec le JSON des
        devices actuels. L'utilisateur peut le copier.

        Import : coller un JSON dans ``import_json``.
        Les UUIDs déjà présents sont ignorés ; seuls les nouveaux sont ajoutés.
        Format attendu :
          {
            "UUID": {"uuid": "UUID", "mac": "XX:XX", "model": "dcl", "name": "..."},
            ...
          }
        """
        coord = self.hass.data[DOMAIN][self.entry.entry_id]
        errors: Dict[str, str] = {}

        # Construit le JSON d'export — une entrée par ligne, sans accolades externes
        # Format : "UUID": {"uuid": "...", "mac": "...", "model": "...", "name": "..."},
        export_lines = []
        for uid, d in sorted(coord.devices.items()):
            entry = {
                "uuid":  d.get("uuid", uid),
                "mac":   d.get("mac", ""),
                "model": d.get("model", ""),
                "name":  d.get("name", ""),
            }
            if d.get("type"):
                entry["type"] = d["type"]
            export_lines.append(
                f'"{uid}": {json.dumps(entry, ensure_ascii=False)},'
            )
        export_json = "\n".join(export_lines)

        if user_input is not None:
            import_raw = (user_input.get("import_json") or "").strip()

            if not import_raw:
                # Rien à importer — sortie normale
                return self.async_create_entry(title="", data={})

            # Validation et import
            # Accepte deux formats :
            #   1. JSON complet : {"uuid": {...}, ...}
            #   2. Lignes sans accolades : "uuid": {...},\n"uuid2": {...},
            def _parse_import(raw: str) -> Dict[str, Any]:
                raw = raw.strip()
                # Format 1 : JSON dict complet
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        return obj
                    raise ValueError("pas un dict")
                except json.JSONDecodeError:
                    pass
                # Format 2 : lignes "uuid": {...},  — on enveloppe dans {}
                # Supprimer la virgule finale éventuelle, puis wrapper
                cleaned = raw.rstrip().rstrip(",")
                try:
                    obj = json.loads("{" + cleaned + "}")
                    if isinstance(obj, dict):
                        return obj
                    raise ValueError("pas un dict")
                except json.JSONDecodeError as exc:
                    raise ValueError(f"JSON non parsable : {exc}") from exc

            try:
                imported: Dict[str, Any] = _parse_import(import_raw)
            except ValueError as err:
                errors["import_json"] = "invalid_json"
                _LOGGER.debug("Import JSON invalide : %s", err)
            else:
                to_add: list[Dict[str, Any]] = []
                skipped = 0
                invalid: list[str] = []

                for key, entry in imported.items():
                    if not isinstance(entry, dict):
                        invalid.append(key)
                        continue
                    # Valeur non textuelle (nombre, liste…) : ligne ignorée, pas de plantage
                    def _text(value: Any) -> str:
                        return value.strip() if isinstance(value, str) else ""

                    uuid  = (_text(entry.get("uuid")) or _text(key)).lower()
                    model = _text(entry.get("model"))
                    name  = _text(entry.get("name"))
                    mac   = _text(entry.get("mac"))

                    if model not in SUPPORTED_MODELS:
                        invalid.append(key)
                        continue
                    if not _is_valid_uuid(uuid, model):
                        invalid.append(key)
                        continue
                    if not name:
                        name = f"Odace SFSP {model} {uuid}"

                    if uuid in coord.devices:
                        skipped += 1
                        continue

                    device = {"uuid": uuid, "mac": mac, "model": model, "name": name}
                    if entry.get("type") in ("custom", "schneider"):
                        device["type"] = entry["type"]  # type de scène
                    to_add.append(device)

                # Ajout en masse : une seule persistance + un seul signal
                if to_add:
                    await coord.async_add_devices(to_add)

                if invalid:
                    _LOGGER.warning(
                        "Import : %d entrée(s) ignorée(s) (uuid/model invalide) : %s",
                        len(invalid), invalid,
                    )
                _LOGGER.info(
                    "Import périphériques : %d ajouté(s), %d ignoré(s) (déjà présents), "
                    "%d invalide(s)",
                    len(to_add), skipped, len(invalid),
                )
                return self.async_create_entry(title="", data={})

        _textarea = TextSelector(TextSelectorConfig(multiline=True))
        return self.async_show_form(
            step_id="import_export",
            data_schema=vol.Schema(
                {
                    vol.Optional("export_json", default=export_json): _textarea,
                    vol.Optional("import_json", default=""): _textarea,
                }
            ),
            errors=errors,
            description_placeholders={
                "count": str(len(coord.devices)),
            },
        )

    # ------------------------------------------------------------------
    # Ajout d'un périphérique
    # ------------------------------------------------------------------
    async def async_step_add(
        self, user_input: Dict[str, Any] | None = None
    ) -> FlowResult:
        coord = self.hass.data[DOMAIN][self.entry.entry_id]
        errors: Dict[str, str] = {}

        pending = coord.get_pending_uuids()
        # Modules détectés : libellés neutres ; « manual » est traduit
        detected_options: list = [
            SelectOptionDict(value=p["uuid"], label=f"{p['uuid']} ({p['model']}, {p['seconds_ago']} s)")
            for p in pending
        ]
        # Libellé de repli si la traduction manque ; sinon « selector.detected_uuid »
        detected_options.append(SelectOptionDict(value="manual", label="Manuel / Manual"))

        if user_input is not None:
            selected = user_input.get("detected_uuid", "manual")
            if selected != "manual":
                raw_uuid = selected
                uuid_fmt = _UUID_FORMAT_LOGS
            else:
                raw_uuid = user_input.get(CONF_UUID, "").strip()
                uuid_fmt = user_input.get("uuid_format", _UUID_FORMAT_LOGS)

            uuid  = _normalize_uuid(raw_uuid, uuid_fmt) if raw_uuid else ""
            model = user_input.get(CONF_MODEL, "dcl")
            if selected != "manual":
                # Module détecté : son modèle est connu par sa trame, il prime sur
                # le champ « modèle » (pré-rempli seulement quand un seul module est
                # détecté).
                detected = next((p["model"] for p in pending if p["uuid"] == selected), None)
                if detected in SUPPORTED_MODELS:
                    model = detected

            if not uuid or not _is_valid_uuid(uuid, model):
                errors[CONF_UUID] = "invalid_uuid"
            elif uuid in coord.devices:
                errors["base"] = "already_exists"
            else:
                name  = user_input.get(CONF_NAME, "").strip()
                if not name:
                    name = f"Odace SFSP {model} {uuid}"
                # Binding reçu il y a moins d'une minute : le module est en mode
                # association, la trame peut partir tout de suite (comme Jeedom).
                in_pairing_mode = any(p["uuid"] == uuid for p in pending)
                await coord.async_add_device(
                    {CONF_UUID: uuid, CONF_MAC: user_input.get(CONF_MAC, ""), CONF_MODEL: model, CONF_NAME: name}
                )
                # Module « à associer » : sinon, la trame part au prochain appui
                # sur son bouton (marque conservée 30 min, même après redémarrage).
                coord.start_pairing(uuid, send_now=in_pairing_mode)
                return self.async_create_entry(title="", data={})

        default_uuid  = pending[0]["uuid"]  if len(pending) == 1 else ""
        default_model = pending[0]["model"] if len(pending) == 1 else "dcl"

        default_detected = pending[0]["uuid"] if len(pending) == 1 else "manual"
        schema_fields: Dict[Any, Any] = {
            vol.Required("detected_uuid", default=default_detected): _select("detected_uuid", detected_options),
            vol.Required("uuid_format", default=_UUID_FORMAT_LOGS): _select(
                "uuid_format", [_UUID_FORMAT_LOGS, _UUID_FORMAT_LABEL]
            ),
            vol.Optional(CONF_UUID, default=default_uuid): str,
            vol.Optional(CONF_NAME, default=""): str,
            vol.Required(CONF_MODEL, default=default_model): vol.In(SUPPORTED_MODELS),
            vol.Optional(CONF_MAC, default=""): str,
        }

        pending_info  = ", ".join(f"{p['uuid']} ({p['model']})" for p in pending) if pending else "—"
        reversed_hint = _reverse_uuid(pending[0]["uuid"]) if len(pending) == 1 else "—"

        return self.async_show_form(
            step_id="add",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={"pending": pending_info, "reversed_hint": reversed_hint},
        )

    # ------------------------------------------------------------------
    # Édition d'un périphérique
    # ------------------------------------------------------------------
    async def async_step_select_edit(self, user_input=None) -> FlowResult:
        coord = self.hass.data[DOMAIN][self.entry.entry_id]
        if user_input is not None:
            self._editing = user_input["uuid"]
            return await self.async_step_edit()
        choices = {uid: f"{d.get('name','?')} [{d.get('model','?')}]" for uid, d in coord.devices.items()}
        return self.async_show_form(
            step_id="select_edit",
            data_schema=vol.Schema({vol.Required("uuid"): vol.In(choices)}),
        )

    async def async_step_edit(self, user_input=None) -> FlowResult:
        coord   = self.hass.data[DOMAIN][self.entry.entry_id]
        current = coord.devices[self._editing]
        errors: Dict[str, str] = {}

        if user_input is not None:
            raw_uuid = user_input.get(CONF_UUID, self._editing).strip()
            uuid_fmt = user_input.get("uuid_format", _UUID_FORMAT_LOGS)
            new_uuid = _normalize_uuid(raw_uuid, uuid_fmt)

            if not _is_valid_uuid(new_uuid, user_input[CONF_MODEL]):
                errors[CONF_UUID] = "invalid_uuid"
            elif new_uuid != self._editing and new_uuid in coord.devices:
                # Le nouvel UUID est celui d'un autre module : il serait écrasé
                errors[CONF_UUID] = "already_exists"
            else:
                updates = {CONF_NAME: user_input[CONF_NAME], CONF_MODEL: user_input[CONF_MODEL], CONF_MAC: user_input.get(CONF_MAC, "")}
                if user_input[CONF_MODEL] == MODEL_SCENE:
                    # Type de scène (custom/schneider) : détermine le paramètre de la trame
                    updates["type"] = user_input.get("scene_type", current.get("type", "custom"))
                model_changed = user_input[CONF_MODEL] != current.get("model")
                uuid_changed  = new_uuid != self._editing
                name_changed  = user_input[CONF_NAME] != current.get("name")
                if uuid_changed or model_changed:
                    # UUID ou modèle changé : suppression complète (efface toutes les
                    # entités liées à l'ancien modèle) puis recréation propre.
                    await coord.async_remove_device(self._editing)
                    await coord.async_add_device({CONF_UUID: new_uuid, **updates})
                    if model_changed and not uuid_changed:
                        # Même UUID, modèle différent : les sets 'added' des plateformes
                        # contiennent encore l'ancien UUID → _sync() skiperait la recréation.
                        # Un rechargement complet remet ces sets à zéro et recrée les
                        # entités du nouveau modèle depuis les données déjà persistées.
                        self.hass.async_create_task(
                            self.hass.config_entries.async_reload(self.entry.entry_id)
                        )
                else:
                    await coord.async_update_device(self._editing, updates)
                    if name_changed:
                        # Les entités gardent le nom lu à leur création : un
                        # rechargement applique le nouveau nom sans redémarrage.
                        self.hass.async_create_task(
                            self.hass.config_entries.async_reload(self.entry.entry_id)
                        )
                return self.async_create_entry(title="", data={})

        reversed_current = _reverse_uuid(self._editing)
        edit_fields: Dict[Any, Any] = {
            vol.Required("uuid_format", default=_UUID_FORMAT_LOGS): _select(
                "uuid_format", [_UUID_FORMAT_LOGS, _UUID_FORMAT_LABEL]
            ),
            vol.Required(CONF_UUID, default=self._editing): str,
            vol.Required(CONF_NAME, default=current.get("name", "")): str,
            vol.Required(CONF_MODEL, default=current.get("model", "dcl")): vol.In(SUPPORTED_MODELS),
            vol.Optional(CONF_MAC, default=current.get("mac", "")): str,
        }
        if current.get("model") == MODEL_SCENE:
            edit_fields[vol.Required("scene_type", default=current.get("type", "custom"))] = _select(
                "scene_type", ["custom", "schneider"]
            )
        return self.async_show_form(
            step_id="edit",
            data_schema=vol.Schema(edit_fields),
            errors=errors,
            description_placeholders={"current_uuid": self._editing, "reversed_uuid": reversed_current},
        )

    # ------------------------------------------------------------------
    # Suppression d'un périphérique
    # ------------------------------------------------------------------
    async def async_step_select_remove(self, user_input=None) -> FlowResult:
        coord = self.hass.data[DOMAIN][self.entry.entry_id]
        if user_input is not None:
            self._remove_uuid = user_input["uuid"]
            return await self.async_step_confirm_remove()
        choices = {uid: f"{d.get('name','?')} [{d.get('model','?')}]" for uid, d in coord.devices.items()}
        return self.async_show_form(
            step_id="select_remove",
            data_schema=vol.Schema({vol.Required("uuid"): vol.In(choices)}),
        )

    async def async_step_confirm_remove(self, user_input=None) -> FlowResult:
        coord = self.hass.data[DOMAIN][self.entry.entry_id]
        uuid = self._remove_uuid
        if user_input is not None:
            if user_input["action"] == "unpair_and_remove":
                self._unpair_task = None
                return await self.async_step_unpair_instructions()
            await coord.async_remove_device(uuid)
            return self.async_create_entry(title="", data={})
        device = coord.devices.get(uuid, {})
        name = device.get("name", uuid)
        # Seuls les modules commandables s'associent au contrôleur : rien à
        # désappairer pour une scène ou un interrupteur.
        actions = ["remove_only"]
        if device.get("model") in PAIRABLE_MODELS:
            actions.append("unpair_and_remove")
        return self.async_show_form(
            step_id="confirm_remove",
            description_placeholders={"name": name, "uuid": uuid},
            data_schema=vol.Schema({
                vol.Required("action", default="remove_only"): _select("remove_action", actions),
            }),
        )

    async def async_step_unpair_instructions(self, user_input=None) -> FlowResult:
        """Écran d'attente du désappairage : appui sur le module puis réponse."""
        coord = self.hass.data[DOMAIN][self.entry.entry_id]
        uuid = self._remove_uuid
        if self._unpair_task is None:
            self._unpair_name = coord.devices.get(uuid, {}).get("name", uuid)
            self._unpair_task = self.hass.async_create_task(self._async_wait_unpair(coord, uuid))
        if not self._unpair_task.done():
            return self.async_show_progress(
                step_id="unpair_instructions",
                progress_action="unpair_wait",
                progress_task=self._unpair_task,
                description_placeholders={"uuid": uuid, "name": self._unpair_name},
            )
        return self.async_show_progress_done(next_step_id="unpair_finish")

    @staticmethod
    async def _async_wait_unpair(coord, uuid: str) -> str:
        return await coord.start_unpair(uuid)

    async def async_step_unpair_finish(self, user_input=None) -> FlowResult:
        """Affiche le résultat du désappairage (un message par issue)."""
        try:
            result = self._unpair_task.result() if self._unpair_task else "no_press"
        except Exception:  # noqa: BLE001 - tâche annulée ou en erreur
            result = "no_answer"
        self._unpair_task = None
        return self.async_abort(
            reason=f"unpair_{result}",
            description_placeholders={"uuid": self._remove_uuid, "name": self._unpair_name},
        )

    # ------------------------------------------------------------------
    # Réassociation d'un module (pose la marque « à associer »)
    # ------------------------------------------------------------------
    async def async_step_rebind(self, user_input=None) -> FlowResult:
        coord = self.hass.data[DOMAIN][self.entry.entry_id]
        choices = {
            uid: f"{d.get('name','?')} [{d.get('model','?')}]"
            for uid, d in coord.devices.items()
            if d.get("model") in PAIRABLE_MODELS
        }
        if not choices:
            return self.async_abort(reason="no_pairable_module")
        if user_input is not None:
            uuid = user_input["uuid"]
            coord.start_pairing(uuid, send_now=False)
            return self.async_abort(
                reason="rebind_armed",
                description_placeholders={"uuid": uuid, "name": coord.devices[uuid].get("name", uuid)},
            )
        return self.async_show_form(
            step_id="rebind",
            data_schema=vol.Schema({vol.Required("uuid"): vol.In(choices)}),
        )

    # ------------------------------------------------------------------
    # Recherche des scènes mémorisées par un module
    # ------------------------------------------------------------------
    async def async_step_scenes(self, user_input=None) -> FlowResult:
        """Interroge un module et crée les scènes qu'il annonce (comme Jeedom)."""
        coord = self.hass.data[DOMAIN][self.entry.entry_id]
        errors: Dict[str, str] = {}
        choices = {
            uid: f"{d.get('name','?')} [{d.get('model','?')}]"
            for uid, d in coord.devices.items()
            if d.get("model") in SCENE_SOURCE_MODELS
        }
        if not choices:
            return self.async_abort(reason="no_scene_source")

        if user_input is not None:
            scene_types = {"custom": ["custom"], "schneider": ["schneider"]}.get(
                user_input["scene_kind"], ["custom", "schneider"]
            )
            try:
                self._scenes_result = await coord.async_discover_scenes(user_input["uuid"], scene_types)
            except HomeAssistantError:
                errors["base"] = "send_failed"
            else:
                return await self.async_step_scenes_result()

        return self.async_show_form(
            step_id="scenes",
            data_schema=vol.Schema(
                {
                    vol.Required("uuid"): vol.In(choices),
                    vol.Required("scene_kind", default="both"): _select(
                        "scene_kind", ["both", "custom", "schneider"]
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_scenes_result(self, user_input=None) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data={})
        result = self._scenes_result
        return self.async_show_form(
            step_id="scenes_result",
            data_schema=vol.Schema({}),
            description_placeholders={
                "found":   ", ".join(result["found"]) or "—",
                "created": str(len(result["created"])),
            },
        )
