"""Keeps the doorbell knowing where to write: configured, confirmed, checked - never assumed (1.8.1).

Everything the doorbell PUSHES reaches Home Assistant through one webhook URL the doorbell stores
(API_CONTRACT §4): the ring, the package, the events - and the door. When the doorbell's apps open
a door that Home Assistant drives (`door_m=1`), the doorbell asks Home Assistant THROUGH THAT URL.
So a doorbell that does not hold the right URL looks perfectly healthy from here (the entities live
off polling) while the house has no rings and no door from the apps.

## ⚠️ THE INCIDENT THIS MODULE EXISTS FOR (ER19, December 2026) - read before simplifying it

Home Assistant started with the network down. Configuring the webhook could not happen, the polls
recovered on their own a few minutes later - and the doorbell was never told where to write again.
Nobody reloaded the integration because nothing said anything was wrong: every entity was fine.
The door stopped opening from the apps.

What made that possible, and what each rule below answers:

1. **A failure path that said "done".** With no usable LAN address of its own (no DHCP lease yet,
   only loopback or the Supervisor's container bridges), `_local_base` found nothing and the old
   code returned "configured" with NO retry, on the theory that only a person could fix it.
   The network coming back fixes it too. -> Every failure that is not "you may not" is RETRIED.
   (Reproduced: tests/test_webhook_link.py, `test_er19_ha_without_an_address_at_setup_is_retried_too`.)
2. **A retry that only lived in a one-shot poll listener**, re-armed after each failure and silent
   from the second failure on. -> Retried on EVERY successful poll while unconfirmed AND on a backoff
   timer of its own, so it does not depend on any one mechanism staying armed.
3. **A one-shot write trusted forever.** Once configured, nothing ever looked again: a doorbell
   reset, an address change on this side, anything that made the stored URL wrong stayed wrong.
   -> The URL stored on the doorbell is READ BACK periodically and rewritten when it is missing or
   points at a dead address of ours.
4. **No visible failure.** -> A diagnostic entity says ok / pending / failed, and after a short
   grace period a repair issue says it in Settings. Both clear themselves when it works again.

Do NOT fold this back into a "try once at setup, retry once on the next poll" helper: that is
exactly the shape that failed. And do NOT remove the timer because "the poll listener already
retries": the poll listener only fires while the doorbell answers polls, and the address problem
(rule 1) is on THIS side.

## The one thing it must not do: fight another Home Assistant

The doorbell stores ONE webhook, and a second Home Assistant may take it over on purpose (the
config flow asks first, 1.4.5). Rewriting it back every ten minutes would turn that into a war.
So the periodic check rewrites only a URL that is EMPTY or whose host is one of THIS Home
Assistant's own addresses (or a container bridge, never reachable). A URL pointing at another host
is reported (`elsewhere`, repair issue) and left alone; reloading this integration takes it back,
the same as before 1.8.1.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from homeassistant.components import network
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later

from . import api
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STATE_OK = "ok"
STATE_PENDING = "pending"
STATE_FAILED = "failed"
STATES = [STATE_OK, STATE_PENDING, STATE_FAILED]

# Outcomes of one configuration attempt (`Attempt.outcome`).
OK = "ok"
RETRY = "retry"          # the network, the doorbell, our own address: fixes itself, keep trying
BLOCKED = "blocked"      # this pairing may not (not an admin): only re-pairing fixes it

# Reasons (`Attempt.reason`), also the repair issue they raise.
REASON_UNREACHABLE = "unreachable"
REASON_NO_ADDRESS = "no_local_address"
REASON_NOT_ADMIN = "not_admin"
REASON_ELSEWHERE = "elsewhere"

BACKOFF_FIRST_S = 30
BACKOFF_MAX_S = 600
# How long it may fail before it is called a failure (entity "failed" + repair issue). Long enough
# for a doorbell reboot or Home Assistant's own restart; short enough that nobody stands at the
# door first.
GRACE_S = 300
# A failed retry is logged as a WARNING at the first failure and then at most this often; the
# others go to DEBUG. Silence was the incident; a log line every 30 s for a night is its opposite.
LOG_EVERY_S = 1800
# Read back the doorbell's stored URL every this many successful polls (~10 min at 30 s), and
# right after the doorbell answers again following a failed poll (it may have been reset).
VERIFY_EVERY_POLLS = 20


@dataclass(frozen=True)
class Attempt:
    outcome: str
    reason: str = ""
    detail: str = ""


def _now() -> float:
    """Monotonic seconds. A function of its own so tests can drive the grace period."""
    return time.monotonic()


def issue_id(device_id: str) -> str:
    return f"webhook_link_{device_id}"


class WebhookLink:
    """One doorbell's webhook link. Created in `async_setup_entry`, read by the diagnostic sensor."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator,
        configure: Callable[[], Awaitable[Attempt]],
        expected_url: Callable[[], Awaitable[str | None]],
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._configure = configure
        self._expected_url = expected_url
        self.state = STATE_PENDING
        self.reason = ""
        self.detail = ""
        self.failures = 0
        self._failing_since: float | None = None
        self._last_logged = 0.0
        self._timer: CALLBACK_TYPE | None = None
        self._busy = False
        self._again = False
        self._stopped = False
        self._polls_since_verify = 0
        self._doorbell_was_down = False
        self._listeners: list[Callable[[], None]] = []

    @property
    def device_id(self) -> str:
        return self.coordinator.device_id

    # -- for the entity ---------------------------------------------------------------------------

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(update)

        @callback
        def _remove() -> None:
            if update in self._listeners:
                self._listeners.remove(update)

        return _remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    # -- lifecycle --------------------------------------------------------------------------------

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Follow the polls. Returns the stop callback for `entry.async_on_unload`."""
        unsub = self.coordinator.async_add_listener(self._on_poll)

        @callback
        def _stop() -> None:
            self._stopped = True
            unsub()
            self._cancel_timer()
            # Gone with the entry. A reload raises it again after the grace period if still true.
            ir.async_delete_issue(self.hass, DOMAIN, issue_id(self.device_id))

        return _stop

    @callback
    def _on_poll(self) -> None:
        if self._stopped:
            return
        if not self.coordinator.last_update_success:
            self._doorbell_was_down = True
            return
        came_back, self._doorbell_was_down = self._doorbell_was_down, False
        if self.reason == REASON_NOT_ADMIN:
            # A retry cannot change "you may not" (it is still visible: entity + repair issue).
            return
        if self.state != STATE_OK and self.reason != REASON_ELSEWHERE:
            # Rule 2: every good poll is a retry while unconfirmed.
            self._kick()
            return
        # Confirmed - or taken by another Home Assistant, which is only READ, never pushed over.
        self._polls_since_verify += 1
        if came_back or self._polls_since_verify >= VERIFY_EVERY_POLLS:
            self._polls_since_verify = 0
            self.entry.async_create_task(self.hass, self.async_verify(), eager_start=False)

    @callback
    def _kick(self) -> None:
        self._cancel_timer()
        self.entry.async_create_task(self.hass, self.async_push(), eager_start=False)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None

    # -- the work ---------------------------------------------------------------------------------

    async def async_push(self) -> None:
        """Configure the doorbell now. Overlapping requests collapse into one more attempt."""
        if self._stopped:
            return
        if self._busy:
            self._again = True
            return
        self._busy = True
        try:
            while True:
                self._again = False
                try:
                    attempt = await self._configure()
                except Exception as err:  # noqa: BLE001 - see below
                    # An unexpected exception must not END the retrying (a task that dies is
                    # exactly a parked retry, with nothing in the log but a traceback once).
                    _LOGGER.exception("%s: unexpected error configuring the webhook", self.device_id)
                    attempt = Attempt(RETRY, REASON_UNREACHABLE, f"unexpected error: {err!r}")
                if self._stopped:
                    return
                self._record(attempt)
                if not self._again:
                    return
        finally:
            self._busy = False

    async def async_verify(self) -> None:
        """Rule 3: read the URL the doorbell holds and rewrite it if it is missing or stale."""
        if self._stopped or self._busy:
            return
        if self.state != STATE_OK and self.reason != REASON_ELSEWHERE:
            return
        try:
            stored = await api.async_get_hass_config(
                self.coordinator.session, self.device_id, self.coordinator.credential
            )
        except api.DoorbellApiError as err:
            # Unreachable now (the polls say so already) or a firmware/pairing that cannot be
            # asked: nothing to conclude from it.
            _LOGGER.debug("%s: could not read back the webhook URL: %s", self.device_id, err)
            return
        current = stored.get("url") if isinstance(stored.get("url"), str) else ""
        current = current.strip()
        expected = await self._expected_url()
        if expected is None or self._stopped:
            return
        if current == expected:
            if self.state != STATE_OK:      # the other Home Assistant gave it back
                self._record(Attempt(OK))
            return
        if current and not await self._is_ours(current):
            if self.reason != REASON_ELSEWHERE:
                _LOGGER.warning(
                    "%s now sends its notices to %s, not to this Home Assistant (%s). If another "
                    "Home Assistant took this doorbell over, that is expected; otherwise reload this "
                    "integration to take it back.", self.device_id, current, expected,
                )
            self._set(STATE_FAILED, REASON_ELSEWHERE, urlsplit(current).netloc or current[:64])
            self._raise_issue()
            return
        _LOGGER.warning(
            "%s holds webhook URL %r, but this Home Assistant is at %s: rewriting it.",
            self.device_id, current, expected,
        )
        self._set(STATE_PENDING, "", "")
        await self.async_push()

    async def _is_ours(self, url: str) -> bool:
        """Is the host of `url` one of this Home Assistant's own addresses (or a dead bridge)?"""
        from . import _is_container_network  # noqa: PLC0415 - avoid an import cycle

        host = urlsplit(url).hostname or ""
        if _is_container_network(host):
            return True
        own: set[str] = set()
        try:
            for adapter in await network.async_get_adapters(self.hass):
                for ipv4 in adapter.get("ipv4") or []:
                    own.add(ipv4.get("address"))
        except Exception:  # noqa: BLE001 - no adapter list: only the expected host counts
            pass
        expected = await self._expected_url()
        if expected:
            own.add(urlsplit(expected).hostname)
        return host in own

    # -- bookkeeping ------------------------------------------------------------------------------

    def _record(self, attempt: Attempt) -> None:
        now = _now()
        if attempt.outcome == OK:
            if self.failures:
                _LOGGER.warning(
                    "%s: webhook configured after %d failed attempt(s); the doorbell's notices and "
                    "door orders reach Home Assistant again.", self.device_id, self.failures,
                )
            self.failures = 0
            self._failing_since = None
            self._last_logged = 0.0
            self._polls_since_verify = 0
            self._cancel_timer()
            ir.async_delete_issue(self.hass, DOMAIN, issue_id(self.device_id))
            self._set(STATE_OK, "", "")
            return

        self.failures += 1
        if self._failing_since is None:
            self._failing_since = now
        failing_for = now - self._failing_since

        if attempt.outcome == BLOCKED:
            # Not retried: only re-pairing fixes it, and re-pairing reloads the entry.
            if self.reason != attempt.reason:
                _LOGGER.error("%s: %s", self.device_id, attempt.detail)
            self._set(STATE_FAILED, attempt.reason, attempt.detail)
            self._raise_issue()
            return

        if self.failures == 1 or now - self._last_logged >= LOG_EVERY_S:
            self._last_logged = now
            _LOGGER.warning(
                "%s: could not configure the webhook (attempt %d, failing for %d s): %s. Retrying "
                "on its own; until then rings and door orders from the doorbell do not reach Home "
                "Assistant.", self.device_id, self.failures, int(failing_for), attempt.detail,
            )
        else:
            _LOGGER.debug("%s: webhook attempt %d failed: %s", self.device_id, self.failures,
                          attempt.detail)

        delay = min(BACKOFF_FIRST_S * 2 ** (self.failures - 1), BACKOFF_MAX_S)
        self._cancel_timer()
        self._timer = async_call_later(self.hass, delay, self._on_timer)

        if failing_for >= GRACE_S:
            if self.state != STATE_FAILED:
                _LOGGER.error(
                    "%s: the webhook has not been configured for %d s: rings and door orders from "
                    "the doorbell are not reaching Home Assistant (repair issue raised).",
                    self.device_id, int(failing_for),
                )
            self._set(STATE_FAILED, attempt.reason, attempt.detail)
            self._raise_issue()
        else:
            self._set(STATE_PENDING, attempt.reason, attempt.detail)

    @callback
    def _on_timer(self, _now) -> None:
        self._timer = None
        if not self._stopped:
            self.entry.async_create_task(self.hass, self.async_push(), eager_start=False)

    def _set(self, state: str, reason: str, detail: str) -> None:
        changed = (state, reason, detail) != (self.state, self.reason, self.detail)
        self.state, self.reason, self.detail = state, reason, detail
        if changed:
            self._notify()

    def _raise_issue(self) -> None:
        key = {
            REASON_NOT_ADMIN: "webhook_link_not_admin",
            REASON_ELSEWHERE: "webhook_link_elsewhere",
        }.get(self.reason, "webhook_link_failed")
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id(self.device_id), is_fixable=False,
            severity=ir.IssueSeverity.ERROR, translation_key=key,
            translation_placeholders={
                "name": self.coordinator.doorbell_name,
                "detail": self.detail or self.reason or "-",
            },
        )
