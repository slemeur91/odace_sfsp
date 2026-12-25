"""Génération et envoi de trames BLE Beagle.

La construction et la signature des trames (build_frame, craft_payload) sont
communes à tous les modes d'envoi. Trois moyens d'émission :

- ``async_send`` : contrôleur Bluetooth local (dongle USB sur HAOS, Proxmox…).
  Deux méthodes : ``hcitool`` (commandes HCI directes, advertising étendu puis
  legacy) ou le canal de gestion du noyau (voir ``mgmt.py``), avec repli sur
  hcitool en cas d'échec.

- ``async_send_esphome_api`` : appel d'un service déclaré dans le firmware d'un
  ESP32 ESPHome, qui diffuse la trame.

- ``async_send_mqtt`` : publication sur un topic MQTT auquel un ESP32 est
  abonné. Conservé pour les installations existantes.
"""
from __future__ import annotations

import asyncio
import binascii
import logging
import re
import secrets
import subprocess
import time
from typing import Any, Dict

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import cmac
from cryptography.hazmat.primitives.ciphers import algorithms

from . import mgmt
from .const import (
    AC,
    CFTARGET,
    GATEWAY,
    HCI_METHOD_HCITOOL,
    HCI_METHOD_MGMT,
    HEADER_FS,
    HEADER_VV,
    SCENES,
    TYPES,
    UNIQUE_HEADER,
    UNIQUE_KEY,
    UUID_CONTROLLER,
    UUID_FF_SUFFIX_MODELS,
)

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Verrous HCI — sérialise les séquences d'advertising par contrôleur
# ---------------------------------------------------------------------------
# La séquence complète (scan-off → set-adv-data → enable-adv → sleep(0.5s) →
# disable-adv → restore-scan) dure ~0.6s et n'est pas réentrante sur le même
# contrôleur BLE. Si deux turn_on arrivent simultanément (ex. "allumer toutes
# les lumières de la pièce"), les deux coroutines concurrentes interleave leurs
# commandes HCI, corrompant au moins une des trames → un module ne reçoit rien.
# Le Lock garantit qu'une seule séquence s'exécute à la fois par hci_index.
_hci_locks: dict[int, asyncio.Lock] = {}


def hci_lock(hci_index: int) -> asyncio.Lock:
    """Verrou de l'interface hci<hci_index>."""
    return _hci_locks.setdefault(hci_index, asyncio.Lock())


# ---------------------------------------------------------------------------
# Construction de trame (commune aux deux modes d'envoi)
# ---------------------------------------------------------------------------

def _random_counter() -> str:
    return binascii.hexlify(secrets.token_bytes(2)).decode().upper()


def build_frame(device: Dict[str, Any], frame_type: str, jeedom_key: str, data: Any = "") -> str:
    """Recrée la trame binaire avant chiffrement."""
    model = device.get("model", "")
    if model not in CFTARGET:
        raise ValueError(f"Modèle inconnu '{model}' — modèles valides : {list(CFTARGET)}")
    param = "FF"
    target_uuid = device["uuid"]
    cf_model = CFTARGET[model]
    header = UNIQUE_HEADER + TYPES["gateway"] + HEADER_VV + HEADER_FS

    if frame_type == "pair":
        _LOGGER.debug("Building pairing data")
        payload = GATEWAY["binding"] + UUID_CONTROLLER + str(jeedom_key)
    else:
        if data["ac"] not in AC:
            raise ValueError(f"Commande inconnue '{data['ac']}' — commandes valides : {list(AC)}")
        data_ac = AC[data["ac"]]
        if model == "scene":
            param = SCENES[device.get("type", "custom")]
        elif model.startswith("group"):
            param = "FB"
        else:
            if model in UUID_FF_SUFFIX_MODELS:
                target_uuid = target_uuid + "FF"
            else:
                target_uuid = "FF" + target_uuid
        if "options" in data:
            if model == "scene":
                _LOGGER.warning(
                    "build_frame : 'options' (%s) écrase le param de scène dérivé du type '%s'"
                    " — comportement probablement non intentionnel",
                    data["options"], device.get("type", "custom"),
                )
            param = format(int(data["options"]), '02x')
        payload = (
            GATEWAY["advertisement"]
            + UUID_CONTROLLER
            + "01"
            + data_ac
            + cf_model
            + target_uuid
            + param
            + "FFFF"
        )
        payload = payload + _random_counter()
    return header + payload


def _compute_buffer(dongle_mac: str, trame: str) -> bytes:
    mac = "".join(reversed(dongle_mac.lower().split(":")))
    replaced = trame[22:30] + "FF" + trame[32:]
    payload = replaced.replace(" ", "").lower()
    if trame[22:24].upper() != GATEWAY["binding"]:  # une trame d'association contient la clé
        _LOGGER.debug("Mac payload is %s%s", mac, payload)
    return binascii.unhexlify(mac + payload)


def _cmac_hash(secret: str, buffer: bytes) -> str:
    c = cmac.CMAC(algorithms.AES(binascii.unhexlify(secret)), backend=default_backend())
    c.update(buffer)
    return binascii.hexlify(bytearray(c.finalize())).decode()


def craft_payload(
    device: Dict[str, Any],
    frame_type: str,
    jeedom_key: str,
    dongle_mac: str,
    data: Any = "",
) -> str:
    """Construit la trame finale (62 caractères hex).

    ``dongle_mac`` est la MAC du contrôleur BLE :
    - Mode HCI  : MAC du dongle USB (lue par hciconfig ou par le noyau)
    - Mode ESP32 : MAC Bluetooth de l'ESP32 (saisie dans le config flow)
    """
    try:
        frame = build_frame(device, frame_type, jeedom_key, data)
        buffer = _compute_buffer(dongle_mac, frame)
        if frame_type == "pair":
            key = UNIQUE_KEY.replace(" ", "").lower()
        else:
            key = (GATEWAY["binding"] + UUID_CONTROLLER + str(jeedom_key)).replace(" ", "").lower()
        hashed = _cmac_hash(key, buffer)
    except ValueError as err:
        # ValueError couvre aussi binascii.Error : clé Jeedom, MAC ou UUID non hexadécimal
        _LOGGER.error("craft_payload : trame impossible à construire — %s", err)
        return ""
    cmac_short = hashed[:8]
    payload = (frame + cmac_short).upper()
    _LOGGER.debug("Final payload is %s", redact_payload(payload))
    return payload


def redact_payload(payload: str) -> str:
    """Trame prête à être journalisée : la clé d'une trame d'association est masquée.

    Une trame d'association transporte la clé Jeedom en clair (caractères 30 à
    53). Une commande ne la contient pas et est retournée telle quelle.
    """
    p = payload.replace(" ", "").upper()
    if p[22:24] == GATEWAY["binding"]:
        return p[:30] + "*" * len(p[30:54]) + p[54:]
    return p


def redact_key(value: Any, key: str) -> Any:
    """Masque la clé Jeedom dans un compte rendu (dictionnaires et listes compris)."""
    if not key:
        return value
    if isinstance(value, dict):
        return {k: redact_key(v, key) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_key(v, key) for v in value]
    if isinstance(value, str):
        return re.sub(re.escape(key), "*" * len(key), value, flags=re.IGNORECASE)
    return value


def validate_payload(payload: str) -> bool:
    """Vérifie la longueur et le header de la trame finale."""
    p = payload.replace(" ", "")
    if len(p) != 62:
        _LOGGER.debug("Invalid length %d (expected 62)", len(p))
        return False
    expected = UNIQUE_HEADER + TYPES["gateway"] + HEADER_VV + HEADER_FS
    if p[:22].lower() != expected.lower():
        _LOGGER.debug("Invalid header %s (expected %s)", p[:22], expected)
        return False
    return True


# ---------------------------------------------------------------------------
# Mode HCI — envoi via hcitool (dongle USB local)
# ---------------------------------------------------------------------------

# Set d'advertising étendu dédié (le set 0 appartient au noyau).
_EXT_ADV_HANDLE = "03"


# Valeur retournée par _hcitool quand la commande n'a pas pu être exécutée du tout
# (hcitool absent, interface inexistante ou DOWN, ou bloqué) — à distinguer d'un
# status HCI.
_HCITOOL_FAILED = -1

# Durée maximale d'une commande hcitool ou hciconfig. Un adaptateur USB qui
# décroche peut bloquer l'outil indéfiniment : sans limite, le verrou de
# l'interface ne serait jamais rendu et toutes les commandes suivantes
# attendraient en silence.
_TOOL_TIMEOUT = 5.0

# Durée de diffusion d'une trame (secondes)
_ADV_DURATION = 0.5

# Status HCI « Command Disallowed »
_HCI_COMMAND_DISALLOWED = 0x0C


async def _hcitool(hci_index: int, args: str) -> int | None:
    """Exécute ``hcitool cmd`` et retourne le status HCI.

    - status HCI (0 = accepté) si la réponse du contrôleur a pu être lue ;
    - None si la sortie de hcitool est illisible ;
    - ``_HCITOOL_FAILED`` si hcitool n'a pas pu s'exécuter.

    hcitool sort en 0 même si le contrôleur rejette la commande.
    """
    cmd = ["hcitool", "-i", f"hci{hci_index}", "cmd", *args.split()]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except OSError as err:
        _LOGGER.warning("hcitool introuvable ou non exécutable : %s", err)
        return _HCITOOL_FAILED
    try:
        out, err = await asyncio.wait_for(proc.communicate(), _TOOL_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        try:
            # Un processus bloqué dans le noyau peut ignorer kill : ne pas l'attendre
            await asyncio.wait_for(proc.wait(), 1.0)
        except asyncio.TimeoutError:
            pass
        _LOGGER.error(
            "hcitool bloqué plus de %.0f s sur hci%d (adaptateur qui ne répond plus ?) : abandon",
            _TOOL_TIMEOUT, hci_index,
        )
        return _HCITOOL_FAILED
    if proc.returncode != 0:
        # Seul le code de la commande est journalisé : la trame peut contenir la clé
        _LOGGER.warning(
            "hcitool failed (hci%d, cmd %s): %s", hci_index, args[:11], err.decode(errors="ignore").strip()
        )
        return _HCITOOL_FAILED
    # Command Complete : <ncmd> <opcode lo> <opcode hi> <status> ...
    text = out.decode(errors="ignore")
    event = text.split("> HCI Event:", 1)[-1].splitlines()[1:]
    params = " ".join(event).split()
    status = int(params[3], 16) if len(params) >= 4 else None
    _LOGGER.debug("hcitool %s -> status %s", args[:14], status)
    return status


async def _send_extended(hci_index: int, payload_spaced: str) -> int | None:
    """Émission via LE Extended Advertising (contrôleurs BT 5.x).

    Une fois le noyau passé en commandes étendues, les commandes legacy sont
    rejetées (Command Disallowed). Le PDU émis reste un ADV_NONCONN_IND legacy.
    """
    h = _EXT_ADV_HANDLE
    # props 0x0010 (legacy non connectable), 100 ms, canaux 37/38/39, adresse publique, PHY 1M
    params = f"0x08 0x0036 {h} 10 00 A0 00 00 A0 00 00 07 00 00 00 00 00 00 00 00 00 7F 01 00 01 00 00"
    status = await _hcitool(hci_index, params)
    if status == _HCI_COMMAND_DISALLOWED:
        # Set encore actif : émission précédente interrompue (arrêt de Home Assistant
        # pendant l'envoi). Le désactiver et le libérer, puis réessayer une fois.
        _LOGGER.debug("hci%d : set d'advertising %s resté actif, libération", hci_index, h)
        await _hcitool(hci_index, f"0x08 0x0039 00 01 {h} 00 00 00")
        await _hcitool(hci_index, f"0x08 0x003C {h}")
        status = await _hcitool(hci_index, params)
    if status != 0:
        return status
    enabled = False
    try:
        status = await _hcitool(hci_index, f"0x08 0x0037 {h} 03 01 1F {payload_spaced}")
        if status == 0:
            enabled = True  # dès maintenant : l'attente peut être interrompue après l'envoi
            status = await _hcitool(hci_index, f"0x08 0x0039 01 01 {h} 00 00 00")
        if status == 0:
            await asyncio.sleep(_ADV_DURATION)
        return status
    finally:
        # Toujours arrêter l'annonce et libérer le set, y compris si l'envoi est
        # interrompu (arrêt de Home Assistant) : sans cela l'adaptateur continuerait
        # à diffuser la dernière commande.
        if status != _HCITOOL_FAILED:
            if enabled:
                await _hcitool(hci_index, f"0x08 0x0039 00 01 {h} 00 00 00")
            await _hcitool(hci_index, f"0x08 0x003C {h}")


async def _send_legacy(hci_index: int, payload_spaced: str) -> bool:
    """Émission via les commandes LE legacy (contrôleurs BT 4.x).

    Retourne False si rien n'a été émis : interface absente, ou contrôleur qui refuse
    la trame ou l'émission (adaptateur Bluetooth 5 passé en commandes étendues).
    """
    # Désactive le scan passif de BlueZ avant d'activer l'advertising.
    # Sur la plupart des chipsets BLE, scan et advertising sont mutuellement
    # exclusifs : si BlueZ maintient le scan actif, cmd 0x000a 01 peut être
    # ignoré ou produire une trame corrompue → CMAC invalide → module rejette.
    if await _hcitool(hci_index, "0x08 0x000c 00 00") == _HCITOOL_FAILED:
        return False  # interface injoignable : inutile d'enchaîner les commandes
    status: int | None = None
    enabled = False
    try:
        await asyncio.sleep(0.05)  # laisse le contrôleur sortir du mode scan
        status = await _hcitool(hci_index, f"0x08 0x0008 1F {payload_spaced}")
        if status in (0, None):
            await _hcitool(hci_index, "0x08 0x0006 A0 00 A0 00 03 00 00 00 00 00 00 00 00 07 00")
            enabled = True  # dès maintenant : l'attente peut être interrompue après l'envoi
            status = await _hcitool(hci_index, "0x08 0x000a 01")
        if status in (0, None):
            await asyncio.sleep(_ADV_DURATION)
            return True
    finally:
        # Toujours arrêter l'annonce et rétablir le scan passif, même si l'envoi est
        # interrompu (voir _send_extended)
        if status != _HCITOOL_FAILED:
            if enabled:
                await _hcitool(hci_index, "0x08 0x000a 00")
                await _hcitool(hci_index, "0x08 0x000b 00 10 00 10 00 00 00")
            await _hcitool(hci_index, "0x08 0x000c 01 00")
    if status == _HCITOOL_FAILED:
        _LOGGER.error("hci%d : émission impossible, hcitool ne peut pas piloter l'interface", hci_index)
    else:
        _LOGGER.error(
            "hci%d : le contrôleur refuse l'émission en mode legacy (status 0x%02x) : rien n'a été émis",
            hci_index, status,
        )
    return False


async def async_send(hci_index: int, payload: str, method: str = HCI_METHOD_HCITOOL) -> bool:
    """Envoie la trame sur un contrôleur local.

    ``method`` = ``mgmt`` : émission par le canal de gestion du noyau, avec repli
    sur ``hcitool`` si elle échoue. Sinon ``hcitool`` : advertising étendu, puis
    legacy.

    Acquiert le verrou de l'interface hci<hci_index> avant d'exécuter la
    séquence d'advertising, pour éviter l'interleaving de commandes HCI
    lorsque plusieurs turn_on arrivent simultanément (ex. scène de pièce).
    """
    if not validate_payload(payload):
        _LOGGER.error("Payload invalide, envoi HCI annulé : %s", redact_payload(payload))
        return False
    payload_spaced = " ".join(payload[i : i + 2] for i in range(0, len(payload), 2)).upper()
    _LOGGER.info("Send to BLE [HCI hci%d]: %s", hci_index, redact_payload(payload))

    async with hci_lock(hci_index):
        if method == HCI_METHOD_MGMT:
            if await mgmt.async_send_mgmt(hci_index, payload):
                return True
            _LOGGER.warning("hci%d : émission par le noyau en échec, repli sur hcitool", hci_index)
        status = await _send_extended(hci_index, payload_spaced)
        if status == 0:
            return True
        if status == _HCITOOL_FAILED:
            # hcitool absent, bloqué, ou interface injoignable : les commandes legacy
            # échoueraient de la même façon, après autant de délais d'attente.
            _LOGGER.error("hci%d : émission impossible, hcitool ne peut pas piloter l'interface", hci_index)
            return False
        if status is None:
            _LOGGER.warning(
                "hci%d : impossible de lire le status HCI (output hcitool inattendu)"
                " — tentative legacy",
                hci_index,
            )
        else:
            _LOGGER.debug(
                "hci%d : advertising étendu refusé (status 0x%02x), tentative legacy",
                hci_index, status,
            )
        return await _send_legacy(hci_index, payload_spaced)


# ---------------------------------------------------------------------------
# Mode ESP32 — envoi via MQTT
# ---------------------------------------------------------------------------

async def async_send_mqtt(hass, topic: str, payload: str) -> bool:
    """Publie la trame BLE sur un topic MQTT pour qu'un ESP32 la diffuse.

    L'ESP32 (ESPHome) souscrit à ``topic``, reçoit le payload hex (62 chars)
    et le diffuse comme un paquet BLE advertising non-connectable.

    Retourne True si la publication a réussi, False sinon.
    """
    if not validate_payload(payload):
        _LOGGER.warning("Payload invalide, envoi MQTT annulé : %s", redact_payload(payload))
        return False

    payload_clean = payload.replace(" ", "").upper()

    try:
        from homeassistant.components import mqtt as ha_mqtt

        if not await ha_mqtt.async_wait_for_mqtt_client(hass):
            _LOGGER.error(
                "Client MQTT non disponible — vérifier la configuration MQTT dans HA"
            )
            return False

        await ha_mqtt.async_publish(hass, topic, payload_clean, qos=1, retain=False)
        _LOGGER.info("Send to BLE [ESP32 MQTT %s]: %s", topic, redact_payload(payload))
        return True

    except Exception as err:
        _LOGGER.error("Erreur lors de la publication MQTT : %s", err)
        return False


# ---------------------------------------------------------------------------
# Mode ESPHome API — envoi via service natif ESPHome
# ---------------------------------------------------------------------------

# Durée d'un appel : le firmware documenté diffuse la trame pendant 0,5 s et ne
# traite rien d'autre pendant ce temps. On attend la même durée (avec une petite
# marge) avant l'appel suivant, pour ne pas empiler les commandes dans l'ESP32.
_ESPHOME_CALL_DURATION = 0.55

# Verrous ESPHome — une émission à la fois par ESP32
_esphome_locks: dict[str, asyncio.Lock] = {}


# Délai maximal pour que Home Assistant transmette un appel à l'ESP32
_ESPHOME_CALL_TIMEOUT = 10.0


def esphome_service_prefixes(entry) -> list[str]:
    """Préfixes possibles des actions ``esphome.*`` d'un appareil, le plus sûr d'abord.

    Home Assistant nomme ces actions ``<nom de l'appareil>_<service>``. Le titre de
    l'entrée peut être différent (nom convivial) : il ne sert qu'en dernier.
    """
    device_info = getattr(getattr(entry, "runtime_data", None), "device_info", None)
    names = (
        getattr(device_info, "name", None),
        (getattr(entry, "data", None) or {}).get("device_name"),
        entry.title,
    )
    prefixes = (f"{n.lower().replace(' ', '_').replace('-', '_')}_" for n in names if n)
    return list(dict.fromkeys(prefixes))


def _find_esphome_action(hass, entry, service_name: str) -> str | None:
    """Action ``esphome.*`` de cet appareil, None si elle n'existe pas."""
    actions = hass.services.async_services().get("esphome", {})
    for prefix in esphome_service_prefixes(entry):
        if prefix + service_name in actions:
            return prefix + service_name
    # Nom non reconnu : chercher par la fin du nom, sauf s'il existe un autre ESP32.
    # La trame partirait alors peut-être du mauvais appareil.
    if len(hass.config_entries.async_entries("esphome")) == 1:
        found = [a for a in actions if a == service_name or a.endswith(f"_{service_name}")]
        if len(found) == 1:
            return found[0]
    _LOGGER.error(
        "Service ESPHome '%s' introuvable pour '%s'. Services ESPHome disponibles : %s",
        service_name, entry.title,
        sorted(actions) or ["(aucun — firmware pas encore flashé ?)"],
    )
    return None


async def async_send_esphome_api(
    hass, entry_id: str, service_name: str, payload: str, repeat: int = 1
) -> bool:
    """Envoie la trame par un service déclaré dans le firmware d'un ESP32 ESPHome.

    Le firmware doit exposer un service ``service_name`` (ex. ``odace_send``) avec une
    variable ``payload`` (string), qui diffuse la trame. ``entry_id`` est l'entrée de
    configuration ESPHome de l'appareil.

    Le firmware documenté répète lui-même la trame pendant 0,5 s à chaque appel :
    un seul appel (``repeat`` = 1) équivaut au mode HCI. ``repeat`` sert aux
    firmwares personnels dont le service n'émet que brièvement. Les commandes
    sont envoyées l'une après l'autre.

    Retourne False si l'ESP32 est hors ligne ou si l'appel échoue.
    """
    if not validate_payload(payload):
        _LOGGER.warning("Payload invalide, envoi ESPHome API annulé : %s", redact_payload(payload))
        return False
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None:
        _LOGGER.error("Config entry ESPHome introuvable (entry_id=%s)", entry_id)
        return False

    try:
        async with _esphome_locks.setdefault(entry_id, asyncio.Lock()):
            if not getattr(getattr(entry, "runtime_data", None), "available", True):
                _LOGGER.error("ESP32 '%s' hors ligne : rien n'a été émis", entry.title)
                return False
            action = _find_esphome_action(hass, entry, service_name)
            if action is None:
                return False
            for _ in range(max(1, int(repeat))):
                started = time.monotonic()
                # Attendre la fin de l'appel : c'est le seul moyen de connaître un échec
                async with asyncio.timeout(_ESPHOME_CALL_TIMEOUT):
                    await hass.services.async_call(
                        "esphome", action, {"payload": payload}, blocking=True
                    )
                await asyncio.sleep(max(0.0, _ESPHOME_CALL_DURATION - (time.monotonic() - started)))
    except Exception as err:  # noqa: BLE001 - quelle que soit la cause, rien n'est parti
        _LOGGER.error("Échec de l'envoi par l'ESP32 '%s' : %s: %s", entry.title, type(err).__name__, err)
        return False
    _LOGGER.info(
        "Send to BLE [ESPHome API esphome.%s]: %s (%d appel(s))", action, redact_payload(payload), repeat
    )
    return True


# ---------------------------------------------------------------------------
# Utilitaires HCI
# ---------------------------------------------------------------------------

def hci_index_from_name(name: str) -> int:
    """``hci0`` → 0, ``hci2`` → 2. Retourne 0 pour les noms non-HCI (ESP32)."""
    try:
        return int(name.replace("hci", "").strip() or 0)
    except ValueError:
        return 0


def read_controller_mac(hci_name: str) -> str | None:
    """Lit la MAC d'un contrôleur Bluetooth avec ``hciconfig`` (lecture synchrone).

    Le noyau Linux ne publie pas l'adresse d'un adaptateur dans sysfs (le dossier
    ``/sys/class/bluetooth/hciX`` existe, mais sans fichier ``address``) : il faut
    passer par hciconfig, ou par le canal de gestion du noyau (voir ``mgmt.py``).
    Retourne ``00:00:00:00:00:00`` pour un contrôleur sans adresse valide (interface
    fantôme), None si hciconfig est indisponible.
    """
    try:
        out = subprocess.check_output(
            ["hciconfig", hci_name], stderr=subprocess.STDOUT, timeout=_TOOL_TIMEOUT
        ).decode()
        for line in out.splitlines():
            line = line.strip()
            if "BD Address:" in line:
                return line.split("BD Address:")[1].split()[0].strip()
    except Exception as err:
        _LOGGER.debug("read_controller_mac hciconfig failed: %s", err)

    return None
