"""Constants for the Beagle (Schneider Odace SFSP) integration.

Ported from Jeedom plugin Beagle (globals.py + beagle.py).
"""
from __future__ import annotations

DOMAIN = "odace_sfsp"

# Identifiant fabricant BLE Schneider Electric
MANUFACTURER_ID = 0x02B6  # 0xB602 en little-endian dans la trame

# Catégories de configuration communes
CONF_HCI = "hci"
CONF_MAC = "mac"
# MAC physique de l'adaptateur HCI choisi. Sert uniquement à retrouver l'adaptateur
# si le noyau le renumérote ; CONF_MAC reste la MAC utilisée pour signer les trames
# (elle peut être celle d'un ancien contrôleur Jeedom).
CONF_ADAPTER_MAC = "adapter_mac"
CONF_JEEDOM_KEY = "jeedom_key"
CONF_DEVICES = "devices"
# Modules « à associer » : UUID → échéance (horodatage). Conservé dans la
# configuration pour survivre à un redémarrage de Home Assistant.
CONF_AWAITING_PAIR = "awaiting_pair"
CONF_UUID = "uuid"
CONF_MODEL = "model"
CONF_NAME = "name"

DEFAULT_HCI = "hci0"

# Méthode d'émission en mode contrôleur local
CONF_HCI_METHOD = "hci_method"
HCI_METHOD_HCITOOL = "hcitool"  # commandes HCI brutes (historique, valeur par défaut)
HCI_METHOD_MGMT = "mgmt"        # canal de gestion du noyau, sans hcitool
HCI_METHODS = (HCI_METHOD_HCITOOL, HCI_METHOD_MGMT)

# Mode d'envoi des trames BLE
CONF_SEND_MODE = "send_mode"
SEND_MODE_HCI         = "hci"          # Dongle USB local (HAOS, Proxmox, etc.) — hcitool
SEND_MODE_MQTT        = "mqtt"         # ESP32 via MQTT
SEND_MODE_ESPHOME_API = "esphome_api"  # ESP32 BLE proxy via API native ESPHome

# Configuration MQTT (mode ESP32/MQTT)
CONF_MQTT_TOPIC = "mqtt_topic"
DEFAULT_MQTT_TOPIC = "odace_sfsp/send"
# Topic sur lequel l'ESP32 publie sa MAC Bluetooth au démarrage (découverte auto)
DEFAULT_MQTT_MAC_TOPIC = "odace_sfsp/mac"
# Durée max d'attente pour la découverte automatique de la MAC ESP32 (secondes)
MAC_DISCOVERY_TIMEOUT = 8

# Configuration ESPHome API (mode proxy natif)
CONF_ESPHOME_ENTRY_ID = "esphome_entry_id"   # entry_id de la config entry ESPHome
CONF_ESPHOME_SERVICE  = "esphome_service"    # nom du service ESPHome (ex: odace_send)
DEFAULT_ESPHOME_SERVICE = "odace_send"       # service par défaut attendu dans le firmware
# Nombre d'appels du service par commande. Le firmware documenté diffuse déjà la
# trame pendant 0,5 s à chaque appel : un seul suffit.
CONF_ESPHOME_REPEAT = "esphome_repeat"
DEFAULT_ESPHOME_REPEAT = 1

# Modèles supportés
MODEL_DCL = "dcl"
MODEL_SWITCH = "switch"
MODEL_SHUTTER = "shutter"
MODEL_GENERIC = "generic"
MODEL_PLUG = "plug"
MODEL_SCENE = "scene"

# Modèles commandables : ce sont les seuls à s'associer au contrôleur
PAIRABLE_MODELS = (MODEL_DCL, MODEL_SHUTTER, MODEL_PLUG, MODEL_GENERIC)

# Modèles capables de lister leurs scènes (réponse décodée par le parseur)
SCENE_SOURCE_MODELS = (MODEL_DCL, MODEL_SHUTTER, MODEL_GENERIC)

# Commande à envoyer à un module pour obtenir ses scènes, par type de scène
SCENE_QUERY_AC = {
    "custom": "customerScenes",
    "schneider": "schneiderScenes",
}

SUPPORTED_MODELS = [
    MODEL_DCL,
    MODEL_SWITCH,
    MODEL_SHUTTER,
    MODEL_GENERIC,
    MODEL_PLUG,
    MODEL_SCENE,
]

# Entête de trame (protocole Beagle)
UNIQUE_HEADER = "0201041BFFB602"
HEADER_VV = "01"
HEADER_FS = "01"
UUID_CONTROLLER = "443884"
UNIQUE_KEY = "9f5b9cced150d9d051b0b7da4c4e2de6"

# Type-id hex (2 octets) par modèle
TYPES = {
    "shutter": "8f44",
    "dcl": "9844",
    "generic": "9244",
    "switch": "8e44",
    "plug": "9044",
    "gateway": "A244",
}

# Commands "ac" (action code)
AC = {
    "off": "00",
    "on": "01",
    "toggle": "02",
    "up": "05",
    "down": "06",
    "stop": "07",
    "goto": "20",
    "customerScenes": "0C",
    "schneiderScenes": "0D",
    "groups": "0B",
}

# Control function "cf" par modèle (pour la trame sortante)
CFTARGET = {
    "switch": "0F",
    "dcl": "1F",
    "generic": "2F",
    "shutter": "3F",
    "plug": "4F",
    "scene": "FF",
    "groupdcl": "1F",
    "groupshutter": "3F",
    "groupplug": "4F",
}

GATEWAY = {
    "advertisement": "A0",
    "binding": "A1",
}

SCENES = {
    "schneider": "FD",
    "custom": "FC",
}

# Modèles pour lesquels le suffixe FF est placé APRÈS l'UUID dans le champ cible
# (uuid + FF). Pour les autres modèles, le FF est placé AVANT (FF + uuid), conformément
# au comportement Jeedom. Le volet a un comportement firmware différent des autres.
UUID_FF_SUFFIX_MODELS = {"shutter"}

# Signals dispatcher
SIGNAL_DEVICE_UPDATE = "odace_sfsp_device_update_{uuid}"
SIGNAL_DEVICES_CHANGED = "odace_sfsp_devices_changed"
