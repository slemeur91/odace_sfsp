"""Association et désappairage des modules.

La même trame sert aux deux : c'est une bascule, qui associe un module libre et
désassocie un module associé. Elle n'est donc envoyée qu'à un module marqué « à
associer » (ajout, réassociation demandée) ou dont le désappairage est demandé, et
seulement quand il est en mode association, c'est-à-dire après un appui sur son
bouton (trame « binding »).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_AWAITING_PAIR,
    DOMAIN,
    HCI_METHOD_HCITOOL,
    HCI_METHOD_MGMT,
    PAIRABLE_MODELS,
)

if TYPE_CHECKING:
    from .coordinator import OdaceSFSPCoordinator

_LOGGER = logging.getLogger(__name__)

# Clé de hass.data : échanges d'association en cours, par entry_id
DATA_PAIRING = f"{DOMAIN}_pairing"

# Durée pendant laquelle un module reste « à associer » (secondes)
_AWAITING_PAIR_TTL = 30 * 60.0
# Une réponse d'association (codes 10 à 13) n'est attribuée à ce contrôleur que
# si elle suit de près une trame d'association qu'il a lui-même envoyée.
_PAIR_REPLY_WINDOW = 30.0
# Un appui produit plusieurs trames binding : une seule réponse dans ce délai
_PAIR_DEBOUNCE = 5.0
# Délai après lequel l'absence de réponse à une trame d'association est signalée
_PAIR_NO_REPLY_DELAY = 5.0

# Résultats possibles d'un désappairage (voir start_unpair)
UNPAIR_UNPAIRED    = "unpaired"     # code 13 reçu, module supprimé
UNPAIR_PAIRED      = "paired"       # code 12 reçu : le module s'est associé, il est conservé
UNPAIR_NO_PRESS    = "no_press"     # aucun appui sur le bouton du module
UNPAIR_NO_ANSWER   = "no_answer"    # trame envoyée, pas de réponse : module conservé
UNPAIR_SEND_FAILED = "send_failed"  # la trame n'a pas pu être émise
UNPAIR_UNKNOWN     = "unknown"      # module inconnu


class PairingManager:
    """Suit l'association des modules d'une passerelle."""

    def __init__(self, coordinator: OdaceSFSPCoordinator) -> None:
        self._coord = coordinator
        self._hass = coordinator.hass
        # Modules « à associer » : UUID → échéance. Conservés dans la configuration :
        # un redémarrage ne les perd pas.
        now = time.time()
        self._awaiting: dict[str, float] = {
            uid: float(expires)
            for uid, expires in coordinator.entry.data.get(CONF_AWAITING_PAIR, {}).items()
            if uid in coordinator.devices and float(expires) > now
        }
        # Échanges en cours, conservés hors de la passerelle : si l'intégration est
        # rechargée entre l'envoi de la trame et la réponse du module (renommage, par
        # exemple), la réponse doit rester reconnue.
        exchanges = self._hass.data.setdefault(DATA_PAIRING, {}).setdefault(
            coordinator.entry.entry_id, {"sent": {}, "reply": {}, "unpair": {}}
        )
        self._last_sent: dict[str, float] = exchanges["sent"]
        self._last_reply: dict[str, tuple[float, str]] = exchanges["reply"]
        # Désappairage : modules dont on attend l'appui, puis la réponse (échéance)
        self._unpair_press: set[str] = set()
        self._unpair_confirm: dict[str, float] = exchanges["unpair"]
        self._unpair_futures: dict[str, asyncio.Future] = {}
        self._unpair_confirm_timeout = 15.0
        # Tâches en cours, et celles qui sont en train d'émettre
        self._tasks: set[asyncio.Task] = set()
        self._sending: set[asyncio.Task] = set()
        self._stopped = False

    def stop(self) -> None:
        """Arrête les attentes et libère les écrans de désappairage.

        Une émission commencée va jusqu'au bout : la réponse du module sera traitée
        après le rechargement.
        """
        self._stopped = True
        for task in self._tasks - self._sending:
            task.cancel()
        for uuid in list(self._unpair_futures):
            self._finish_unpair(uuid, UNPAIR_NO_ANSWER if self._is_unpairing(uuid) else UNPAIR_NO_PRESS)
        self._unpair_press.clear()

    def _create_task(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Lance une tâche qui ne survit pas au déchargement de l'intégration."""
        if self._stopped:
            coro.close()
            return
        task = self._hass.async_create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------
    # Modules « à associer »
    # ------------------------------------------------------------------
    def awaiting_to_store(self) -> dict[str, float]:
        """Marques en cours de validité, à enregistrer dans la configuration."""
        now = time.time()
        return {
            uid: expires for uid, expires in self._awaiting.items()
            if uid in self._coord.devices and expires > now
        }

    def is_awaiting_pair(self, uuid: str) -> bool:
        return self._awaiting.get(uuid.lower(), 0.0) > time.time()

    def mark_awaiting_pair(self, uuid: str) -> bool:
        """Marque un module « à associer » : le prochain appui déclenchera la trame.

        Retourne False si le module est inconnu ou n'est pas commandable.
        """
        if self._coord.devices.get(uuid, {}).get("model") not in PAIRABLE_MODELS:
            return False
        self._awaiting[uuid] = time.time() + _AWAITING_PAIR_TTL
        self._coord.schedule_persist()
        return True

    @callback
    def _set_paired(self, uuid: str) -> None:
        """Le module est associé : retirer la marque et l'alerte éventuelle."""
        if self._awaiting.pop(uuid, None) is not None:
            self._coord.schedule_persist()
        ir.async_delete_issue(self._hass, DOMAIN, f"module_unpaired_{uuid}")

    @callback
    def forget(self, uuid: str) -> None:
        """Le module est supprimé (l'appelant enregistre la configuration)."""
        self._awaiting.pop(uuid, None)
        ir.async_delete_issue(self._hass, DOMAIN, f"module_unpaired_{uuid}")

    @callback
    def start_pairing(self, uuid: str, send_now: bool) -> bool:
        """Démarre l'association d'un module ajouté ou à réassocier.

        ``send_now`` : le module vient d'émettre un binding, la trame part aussitôt,
        comme le fait Jeedom après la création d'un module. Sinon elle partira au
        prochain appui sur son bouton. Retourne False si le module ne s'associe pas.
        """
        uuid = uuid.lower()
        if not self.mark_awaiting_pair(uuid):
            return False
        if not send_now:
            _LOGGER.info(
                "Association de %s : en attente d'un appui sur le bouton du module"
                " (%d min)", uuid, int(_AWAITING_PAIR_TTL // 60),
            )
            return True
        _LOGGER.info(
            "Association de %s : module en mode association → envoi immédiat de la"
            " trame d'association", uuid,
        )
        self._coord.forget_binding(uuid)
        # Un binding reçu pendant l'envoi ne doit pas déclencher une seconde trame
        # (elle désassocierait le module) : même anti-rebond que pour un appui.
        self._last_sent[uuid] = time.time()

        async def _send_later() -> None:
            await asyncio.sleep(1.0)
            await self.async_send_pair(uuid)

        self._create_task(_send_later())
        return True

    @callback
    def pair_learned(self, uuid: str) -> None:
        """Associe un module que le mode apprentissage vient d'enregistrer."""
        if self.mark_awaiting_pair(uuid):
            # Avant la tâche : un second binding du même appui peut arriver aussitôt
            self._last_sent[uuid] = time.time()
            self._create_task(self.async_send_pair(uuid))

    # ------------------------------------------------------------------
    # Trames reçues
    # ------------------------------------------------------------------
    @callback
    def handle_binding(self, uuid: str) -> None:
        """Appui sur le bouton d'un module connu."""
        if uuid in self._unpair_press:
            self._unpair_press.discard(uuid)
            _LOGGER.info("Désappariage %s : binding reçu → envoi de la trame pair", uuid)
            self._create_task(self._async_unpair_send(uuid))
            return
        if self._coord.devices[uuid].get("model") not in PAIRABLE_MODELS:
            return
        if not self.is_awaiting_pair(uuid):
            # Module considéré comme associé : la trame le désassocierait
            _LOGGER.info(
                "Association de %s : appui sur le bouton reçu mais module déjà"
                " associé, rien n'est envoyé (« Réassocier un module » pour forcer)", uuid,
            )
            return
        now = time.time()
        if now - self._last_sent.get(uuid, 0.0) <= _PAIR_DEBOUNCE:
            _LOGGER.debug("Binding %s ignoré (anti-rebond)", uuid)
            return
        self._last_sent[uuid] = now
        _LOGGER.info(
            "Association de %s : appui sur le bouton reçu → envoi de la trame d'association", uuid
        )
        self._create_task(self.async_send_pair(uuid))

    @callback
    def handle_reply(self, uuid: str, state: str) -> bool:
        """Réponse d'un module à une trame d'association.

        Retourne True si elle conclut un désappairage : rien d'autre n'est à faire.
        """
        if self._is_unpairing(uuid) and state != "denied":
            self._last_reply[uuid] = (time.time(), state)
            del self._unpair_confirm[uuid]
            if state == "unpaired":
                _LOGGER.info(
                    "Odace SFSP — désappariage confirmé (code 13) pour %s → suppression", uuid
                )
                # Non annulable : le module est désappairé, il doit être supprimé
                self._hass.async_create_task(self._async_remove_unpaired(uuid))
            else:
                # Le module n'était pas associé, la trame vient de l'associer. Aucune
                # seconde trame : il n'est plus en mode association et l'ignorerait.
                _LOGGER.warning(
                    "Odace SFSP — %s s'est associé (code 12) au lieu de se désappairer :"
                    " module conservé, relancer le désappairage si nécessaire", uuid,
                )
                self._set_paired(uuid)
                self._finish_unpair(uuid, UNPAIR_PAIRED)
            return True

        if time.time() - self._last_sent.get(uuid, 0.0) > _PAIR_REPLY_WINDOW:
            return False  # réponse à un autre contrôleur : ne nous concerne pas
        self._last_reply[uuid] = (time.time(), state)
        if state in ("paired", "ok"):
            _LOGGER.info("Association de %s : réussie, le module a répondu « associé »", uuid)
            self._set_paired(uuid)
        elif state == "unpaired":
            # La trame a désassocié un module qui l'était déjà. Il reste « à
            # associer » : un nouvel appui sur son bouton le réassociera.
            _LOGGER.warning(
                "Odace SFSP — module %s désassocié (code 13) : appuyer à nouveau sur"
                " son bouton pour le réassocier", uuid,
            )
            self.mark_awaiting_pair(uuid)
            ir.async_create_issue(
                self._hass, DOMAIN, f"module_unpaired_{uuid}",
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="module_unpaired",
                translation_placeholders={
                    "name": self._coord.devices[uuid].get("name", uuid), "uuid": uuid,
                },
            )
        elif state == "denied":
            _LOGGER.warning("Odace SFSP — module %s : association refusée (code 10)", uuid)
        return False

    # ------------------------------------------------------------------
    # Envoi de la trame d'association
    # ------------------------------------------------------------------
    def expect_reply(self, uuid: str) -> float:
        """Une trame part : sa réponse sera prise en compte. Retourne l'heure d'envoi."""
        # Même identique à la précédente, la réponse ne doit pas être écartée
        self._coord.dedupe.forget(uuid)
        self._last_sent[uuid] = sent_at = time.time()
        return sent_at

    def reply_since(self, uuid: str, sent_at: float) -> str | None:
        """Réponse reçue depuis ``sent_at``, None si le module n'a pas répondu."""
        replied_at, state = self._last_reply.get(uuid, (0.0, ""))
        return state if replied_at >= sent_at else None

    async def async_send_pair(self, uuid: str) -> bool:
        """Envoie une trame d'association. Retourne True si elle a été émise."""
        task = asyncio.current_task()
        self._sending.add(task)
        try:
            return await self._async_send_pair(uuid)
        finally:
            self._sending.discard(task)

    async def _async_send_pair(self, uuid: str) -> bool:
        uuid = uuid.lower()
        if uuid not in self._coord.devices:
            _LOGGER.error("async_send_pair: device %s inconnu", uuid)
            return False
        payload = self._coord.craft_pair(uuid)
        if not payload:
            _LOGGER.error("async_send_pair: payload vide pour uuid=%s", uuid)
            return False
        # Méthode « noyau » : la trame d'association part quand même par hcitool.
        # Le noyau émet avec une adresse aléatoire, que le module accepte pour une
        # commande mais pas pour s'associer (constaté : aucune réponse par le noyau,
        # « associé » immédiat par hcitool avec la même trame).
        adapter = self._coord.adapter
        method = HCI_METHOD_HCITOOL if adapter else ""
        sent_at = self.expect_reply(uuid)
        sent = await self._coord.async_dispatch(payload, method or None)
        if not sent and adapter and adapter.method == HCI_METHOD_MGMT:
            # hcitool indisponible : dernier recours par le noyau, en annonce
            # connectable, pour émettre avec l'adresse réelle de l'adaptateur.
            _LOGGER.warning(
                "Association de %s : hcitool indisponible, essai par le noyau avec"
                " l'adresse réelle de l'adaptateur (non vérifié sur matériel)", uuid,
            )
            method = "mgmt connectable"
            sent = await adapter.async_send_connectable(payload)
        if not sent:
            _LOGGER.error("Association de %s : échec de l'envoi de la trame d'association", uuid)
            return False
        _LOGGER.info(
            "Association de %s : trame d'association envoyée [%s%s], attente de la réponse du module",
            uuid, self._coord.send_mode, f"/{method}" if method else "",
        )
        if not self._is_unpairing(uuid):
            self._create_task(self._async_warn_no_reply(uuid, sent_at))
        return True

    async def _async_warn_no_reply(self, uuid: str, sent_at: float) -> None:
        """Signale dans les journaux un module qui n'a pas répondu."""
        await asyncio.sleep(_PAIR_NO_REPLY_DELAY)
        if self.reply_since(uuid, sent_at) or self._last_sent.get(uuid, 0.0) > sent_at:
            return  # réponse reçue, ou une autre trame est partie : c'est elle qui compte
        _LOGGER.warning(
            "Association de %s : aucune réponse du module après %.0f s. Vérifier qu'il est"
            " en mode association (voyant clignotant) puis appuyer à nouveau sur son bouton"
            " : la trame repartira tant qu'il est marqué « à associer ».",
            uuid, _PAIR_NO_REPLY_DELAY,
        )

    # ------------------------------------------------------------------
    # Désappairage
    # ------------------------------------------------------------------
    def start_unpair(
        self, uuid: str, press_timeout: float = 60.0, confirm_timeout: float = 15.0
    ) -> asyncio.Future:
        """Lance le désappairage d'un module et retourne un Future portant son résultat.

        Déroulement :
        1. attente d'un appui sur le bouton du module, ``press_timeout`` s ;
        2. envoi d'une seule trame d'association (bascule → désappairé) ;
        3. attente de la réponse du module, ``confirm_timeout`` s.

        Le module n'est supprimé de HA que s'il confirme (code 13). Dans tous les
        autres cas il est conservé. Résultat : une des constantes ``UNPAIR_*``.
        """
        uuid = uuid.lower()
        future: asyncio.Future = self._hass.loop.create_future()
        if uuid not in self._coord.devices:
            _LOGGER.error("start_unpair: device %s inconnu", uuid)
            future.set_result(UNPAIR_UNKNOWN)
            return future

        # Un désappairage déjà en cours pour ce module est remplacé
        self._finish_unpair(uuid, UNPAIR_NO_PRESS)
        self._unpair_futures[uuid] = future
        self._unpair_confirm.pop(uuid, None)
        self._unpair_press.add(uuid)
        self._unpair_confirm_timeout = confirm_timeout
        _LOGGER.info("Odace SFSP — désappariage en attente pour %s (%.0fs)", uuid, press_timeout)

        async def _cancel_after_timeout() -> None:
            await asyncio.sleep(press_timeout)
            if uuid in self._unpair_press and self._unpair_futures.get(uuid) is future:
                self._unpair_press.discard(uuid)
                _LOGGER.info("Odace SFSP — désappariage annulé (pas d'appui) pour %s", uuid)
                self._finish_unpair(uuid, UNPAIR_NO_PRESS)

        self._create_task(_cancel_after_timeout())
        future.add_done_callback(lambda fut: self._on_unpair_future_done(uuid, fut))
        return future

    @callback
    def _on_unpair_future_done(self, uuid: str, future: asyncio.Future) -> None:
        """Fenêtre fermée avant l'appui : ne plus réagir au bouton du module.

        Si l'appui a déjà eu lieu, la trame est partie : la réponse du module reste
        attendue et traitée normalement.
        """
        if not future.cancelled() or self._unpair_futures.get(uuid) is not future:
            return
        if uuid in self._unpair_press:
            self._unpair_press.discard(uuid)
            self._unpair_futures.pop(uuid, None)
            _LOGGER.info("Odace SFSP — désappariage de %s annulé : fenêtre fermée", uuid)

    def _is_unpairing(self, uuid: str) -> bool:
        """La trame du désappairage est partie, ou part, et sa réponse est attendue."""
        return self._unpair_confirm.get(uuid, 0.0) > time.time()

    @callback
    def _finish_unpair(self, uuid: str, result: str) -> None:
        """Communique le résultat du désappairage à l'écran qui l'attend."""
        future = self._unpair_futures.pop(uuid, None)
        if future is not None and not future.done():
            future.set_result(result)

    async def _async_unpair_send(self, uuid: str) -> None:
        """Envoie la trame du désappairage et attend la réponse du module."""
        future = self._unpair_futures.get(uuid)
        # Guetter la réponse AVANT l'envoi : le module peut répondre pendant les
        # ~0,5 s que dure l'émission.
        self._unpair_confirm[uuid] = float("inf")
        if not await self.async_send_pair(uuid):
            self._unpair_confirm.pop(uuid, None)
            self._finish_unpair(uuid, UNPAIR_SEND_FAILED)
            return
        if uuid in self._unpair_confirm:
            self._unpair_confirm[uuid] = time.time() + self._unpair_confirm_timeout
        if self._stopped:
            return  # rechargement pendant l'émission : la nouvelle passerelle prend le relais
        _LOGGER.info(
            "Odace SFSP — trame pair envoyée pour %s, attente confirmation désappariage (code 13)", uuid
        )
        await asyncio.sleep(self._unpair_confirm_timeout)
        if uuid in self._unpair_confirm and self._unpair_futures.get(uuid) is future:
            del self._unpair_confirm[uuid]
            _LOGGER.warning(
                "Odace SFSP — pas de confirmation de désappariage pour %s : module conservé", uuid,
            )
            self._finish_unpair(uuid, UNPAIR_NO_ANSWER)

    async def _async_remove_unpaired(self, uuid: str) -> None:
        """Supprime un module dont le désappairage est confirmé."""
        await self._coord.async_remove_device(uuid)
        self._finish_unpair(uuid, UNPAIR_UNPAIRED)
