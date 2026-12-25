"""Contrôleur Bluetooth local : choix de l'interface, rallumage et émission.

Sous Linux, un adaptateur peut changer de nom (``hci0`` → ``hci1``) à un redémarrage
ou à un rebranchement, laisser une interface fantôme sans adresse, ou être éteint.
``HciAdapter`` retrouve l'adaptateur choisi grâce à sa MAC physique, le rallume si
nécessaire et rejoue la commande en échec.

L'état des interfaces est lu selon la méthode d'émission :
- ``mgmt`` : canal de gestion du noyau (``mgmt.py``), hcitool en secours ;
- ``hcitool`` : dossiers ``/sys/class/bluetooth/hci*``, MAC lue par hciconfig (le
  noyau ne la publie pas dans sysfs), test par hcitool.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from collections.abc import Callable

from homeassistant.core import HomeAssistant

from . import mgmt
from .const import HCI_METHOD_MGMT, NULL_MAC
from .sender import async_send, hci_index_from_name, hci_lock, read_controller_mac

_LOGGER = logging.getLogger(__name__)

# Délai minimal entre deux tentatives de rallumage, pour ne pas les relancer à
# chaque commande quand l'adaptateur refuse de s'allumer (secondes)
_POWER_ON_INTERVAL = 60.0


def _sysfs_exists(name: str) -> bool:
    return os.path.exists(f"/sys/class/bluetooth/{name}")


def _hcitool_responds(name: str) -> bool:
    """hcitool répond-il sur cette interface ? Non si elle est absente ou éteinte."""
    try:
        result = subprocess.run(["hcitool", "-i", name, "dev"], capture_output=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _hciconfig_up(name: str) -> str:
    """Rallume une interface. Retourne le message d'erreur, vide si OK."""
    try:
        result = subprocess.run(["hciconfig", name, "up"], capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as err:
        return str(err)
    if result.returncode != 0:
        return (result.stderr or result.stdout).decode(errors="ignore").strip() or "échec"
    return ""


class HciAdapter:
    """Adaptateur Bluetooth choisi par l'utilisateur, quel que soit son nom actuel.

    Les méthodes sans préfixe ``async_`` sont bloquantes : à appeler dans l'executor.
    """

    def __init__(
        self, hass: HomeAssistant, name: str, method: str, mac: str, signing_mac: str,
        on_change: Callable[[], None],
    ) -> None:
        self._hass = hass
        self.name = name
        self.method = method
        # MAC physique, mémorisée la première fois que l'interface répond. Une MAC
        # nulle (fantôme enregistré par une ancienne version) vaut « inconnue ».
        self.mac = "" if mac.upper() == NULL_MAC else mac.upper()
        # À défaut de MAC physique connue, celle qui signe les trames est la même sur
        # une installation qui ne vient pas d'un autre contrôleur.
        self._signing_mac = signing_mac.upper()
        # Appelé quand ``name`` ou ``mac`` a changé, pour les enregistrer
        self._on_change = on_change
        # Une seule recherche ou remise en route à la fois
        self._recovery_lock = asyncio.Lock()
        self._last_power_on = float("-inf")
        # Dernier rallumage réussi : les commandes en échec avant lui sont rejouées
        self._restored_at = float("-inf")

    @property
    def index(self) -> int:
        return hci_index_from_name(self.name)

    # ------------------------------------------------------------------
    # Émission
    # ------------------------------------------------------------------
    async def async_send(self, payload: str, method: str | None = None) -> bool:
        """Émet une trame. ``method`` remplace la méthode configurée."""
        method = method or self.method
        if not _sysfs_exists(self.name):
            _LOGGER.warning(
                "Odace SFSP — %s n'est plus présente dans sysfs, re-résolution...", self.name
            )
            async with self._recovery_lock:
                await self.async_resolve()
        started, used = time.monotonic(), self.name
        if await async_send(self.index, payload, method):
            return True
        # L'interface peut exister tout en étant éteinte ou renumérotée. La rechercher,
        # et rejouer la commande une fois si la situation a changé depuis l'envoi, y
        # compris grâce à une autre commande en échec au même moment.
        async with self._recovery_lock:
            await self.async_resolve()
        if self.name == used and self._restored_at < started:
            return False
        _LOGGER.info("Odace SFSP — commande rejouée sur %s", self.name)
        return await async_send(self.index, payload, method)

    async def async_send_connectable(self, payload: str) -> bool:
        """Émet par le noyau avec l'adresse réelle de l'adaptateur (association)."""
        async with hci_lock(self.index):
            return await mgmt.async_send_mgmt(self.index, payload, connectable=True)

    # ------------------------------------------------------------------
    # Recherche de l'interface
    # ------------------------------------------------------------------
    async def async_resolve(self) -> None:
        """Vérifie l'interface et bascule sur la bonne si nécessaire."""
        name, mac = await self._hass.async_add_executor_job(self._find)
        if name is None:
            _LOGGER.error(
                "Odace SFSP — %s ne répond pas et aucune autre interface Bluetooth"
                " opérationnelle n'a été trouvée", self.name,
            )
        elif name != self.name:
            _LOGGER.warning(
                "Odace SFSP — %s n'est pas opérationnelle (DOWN ou disparue) ou n'est plus"
                " l'adaptateur choisi → basculement sur %s", self.name, name,
            )
            self.name = name
            self._on_change()
        elif mac and not self.mac:
            self.mac = mac
            self._on_change()

    def _find(self) -> tuple[str | None, str]:
        """Interface à utiliser et sa MAC, ``(None, "")`` si aucune ne répond."""
        # 1. L'interface configurée répond : la garder, sauf si un autre adaptateur a
        # pris ce nom et que le nôtre est ailleurs.
        if self._is_up(self.name):
            mac = self._address(self.name) or ""
            if self.mac and mac not in ("", NULL_MAC, self.mac):
                for other, other_mac in self._interfaces(up=True):
                    if other_mac == self.mac:
                        return other, other_mac
            return self.name, "" if mac == NULL_MAC else mac

        # 2. Une autre interface répond : notre adaptateur en priorité.
        wanted = self.mac or self._signing_mac
        candidates = [item for item in self._interfaces(up=True) if item[0] != self.name]
        if candidates:
            return min(candidates, key=lambda item: item[1] != wanted)

        # 3. Rien ne répond : un adaptateur est peut-être simplement éteint.
        return self._power_on(wanted)

    def _power_on(self, wanted: str) -> tuple[str | None, str]:
        """Rallume un adaptateur réel, celui de MAC ``wanted`` en premier."""
        now = time.monotonic()
        if now - self._last_power_on < _POWER_ON_INTERVAL:
            return None, ""
        candidates = sorted(self._interfaces(up=False), key=lambda item: item[1] != wanted)
        if not candidates and _sysfs_exists(self.name) and self._address(self.name) is None:
            candidates = [(self.name, "")]  # adresse illisible : ce n'est pas un fantôme avéré
        for name, mac in candidates:
            self._last_power_on = now
            _LOGGER.warning(
                "Odace SFSP — %s (%s) est éteinte → tentative de rallumage", name, mac or "?"
            )
            error = self._turn_on(name)
            if error:
                _LOGGER.error("Odace SFSP — impossible de rallumer %s : %s", name, error)
                continue
            time.sleep(1.0)  # laisse le contrôleur terminer son initialisation
            if self._is_up(name):
                _LOGGER.warning("Odace SFSP — %s rallumée", name)
                self._restored_at = time.monotonic()
                return name, mac
            _LOGGER.error("Odace SFSP — %s ne répond toujours pas après rallumage", name)
        return None, ""

    # ------------------------------------------------------------------
    # État des interfaces (bloquant)
    # ------------------------------------------------------------------
    def _interfaces(self, up: bool) -> list[tuple[str, str]]:
        """Interfaces allumées (ou éteintes) avec leur MAC, sans les fantômes."""
        if self.method == HCI_METHOD_MGMT:
            controllers = mgmt.list_controllers()
            if controllers is not None:
                return [
                    (ctrl["name"], ctrl["address"].upper())
                    for ctrl in sorted(controllers, key=lambda ctrl: ctrl["index"])
                    if bool(ctrl.get("powered")) is up and ctrl.get("address", NULL_MAC) != NULL_MAC
                ]
        try:
            names = sorted(n for n in os.listdir("/sys/class/bluetooth") if n.startswith("hci"))
        except OSError:
            return []
        found = ((name, (read_controller_mac(name) or "").upper()) for name in names)
        return [
            (name, mac) for name, mac in found
            if mac not in ("", NULL_MAC) and _hcitool_responds(name) is up
        ]

    def _is_up(self, name: str) -> bool:
        if self.method == HCI_METHOD_MGMT:
            powered = mgmt.controller_is_powered(hci_index_from_name(name))
            if powered is not None:
                return powered
        return _hcitool_responds(name)

    def _address(self, name: str) -> str | None:
        """MAC de l'interface, nulle pour un fantôme, None si elle est illisible."""
        if self.method == HCI_METHOD_MGMT:
            info = mgmt.controller_info(hci_index_from_name(name))
            if info and info.get("address"):
                return info["address"].upper()
        mac = read_controller_mac(name)
        return mac.upper() if mac else None

    def _turn_on(self, name: str) -> str:
        if self.method == HCI_METHOD_MGMT:
            error = mgmt.controller_power_on(hci_index_from_name(name))
            if not error:
                return ""
            _LOGGER.debug(
                "Odace SFSP — rallumage de %s par le noyau refusé (%s), essai hciconfig", name, error
            )
        return _hciconfig_up(name)
