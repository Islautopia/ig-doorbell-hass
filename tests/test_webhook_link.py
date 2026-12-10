"""1.8.1 - the doorbell must end up knowing where to write, whatever happened at startup.

The incident (ER19, December 2026): Home Assistant started with the network down, configuring the
webhook on the doorbell failed, the polls recovered on their own minutes later - and the webhook was
never configured again. The entities looked perfectly healthy (polling), but nothing the doorbell
PUSHES arrived: no rings, and the door could not be opened from the doorbell's apps through Home
Assistant. Nothing in Home Assistant said so.

These tests replay that sequence with a fake doorbell and a fake network, polling through Home
Assistant's own scheduler (`async_fire_time_changed`), not by calling the coordinator by hand.
"""
from __future__ import annotations

import time
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

import custom_components.ig_doorbell as integration
from custom_components.ig_doorbell import api, net, webhook, webhook_link
from custom_components.ig_doorbell.const import (
    CONF_CREDENTIAL, CONF_DEVICE_ID, CONF_HOST_HINT, DOMAIN,
)

from .conftest import CREDENTIAL, DEVICE_ID, LAN_IP

HA_IP = "192.168.1.20"


class FakeHouse:
    """The doorbell and the network between it and Home Assistant."""

    def __init__(self, dname: str = "") -> None:
        self.network_up = False
        self.state = {"m": 0, "door_m": 1, "ha_e": "", "dname": dname, "ip": LAN_IP}
        # What the doorbell has stored (GET /api/hass -> url).
        self.stored_url = ""
        self.posts: list[str] = []
        # Extra failures of POST /api/hass AFTER the network is back (the "second failed retry").
        self.post_failures_left = 0

    async def get_states(self, *_a, **_k):
        if not self.network_up:
            raise api.DoorbellApiError("Could not reach the doorbell: network down")
        return dict(self.state)

    async def set_hass_config(self, _s, _d, _c, *, webhook_url, entities):
        self.posts.append(webhook_url)
        if not self.network_up:
            raise api.DoorbellApiError("Could not reach the doorbell to configure it: down")
        if self.post_failures_left > 0:
            self.post_failures_left -= 1
            raise api.DoorbellApiError("POST /api/hass -> HTTP 503: busy")
        self.stored_url = webhook_url

    async def get_hass_config(self, *_a, **_k):
        if not self.network_up:
            raise api.DoorbellApiError("Could not reach the doorbell: network down")
        return {"url": self.stored_url, "entities": []}

    async def source_ip(self, _hass, _target):
        # With the network down there is no route to anywhere: no outgoing address.
        if not self.network_up:
            raise OSError("Network is unreachable")
        return HA_IP

    async def is_this_doorbell(self, *_a, **_k):
        return self.network_up

    @property
    def expected_url(self) -> str:
        return f"http://{HA_IP}:8123/api/webhook/{webhook.webhook_id_for(DEVICE_ID)}"


@pytest.fixture
def house():
    fake = FakeHouse()
    with patch.object(net, "is_this_doorbell", AsyncMock(side_effect=fake.is_this_doorbell)), \
         patch.object(api, "async_get_states", AsyncMock(side_effect=fake.get_states)), \
         patch.object(api, "async_get_firmware_info", AsyncMock(return_value={})), \
         patch.object(api, "async_get_role", AsyncMock(return_value="admin")), \
         patch.object(api, "async_set_hass_config", AsyncMock(side_effect=fake.set_hass_config)), \
         patch.object(api, "async_get_hass_config", AsyncMock(side_effect=fake.get_hass_config),
                      create=True), \
         patch.object(integration.network, "async_get_source_ip",
                      AsyncMock(side_effect=fake.source_ip)):
        yield fake


async def _setup(hass, title: str = "IG Doorbell " + DEVICE_ID):
    await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=DEVICE_ID, title=title,
        data={CONF_DEVICE_ID: DEVICE_ID, CONF_CREDENTIAL: CREDENTIAL, CONF_HOST_HINT: LAN_IP},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


class FakeClock:
    """Drives both Home Assistant's timers and webhook_link's grace period (`webhook_link._now`).
    (freezegun is not used: freezing `time.monotonic` stalls the event loop's own timers.)"""

    def __init__(self) -> None:
        self.offset = 0.0
        self._start = time.monotonic()

    def __call__(self) -> float:
        return self._start + self.offset


@pytest.fixture
def freezer():
    clock = FakeClock()
    with patch.object(webhook_link, "_now", clock):
        yield clock


async def _advance(hass, freezer, seconds: float) -> None:
    """Let Home Assistant's clock run, in 10 s steps, so every timer due fires in order."""
    done = 0.0
    while done < seconds:
        done += 10.0
        freezer.offset += 10.0
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=freezer.offset))
        await hass.async_block_till_done()


async def _unload(hass, entry) -> None:
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize("dname", ["", "Puerta"])
async def test_er19_network_down_at_setup_then_a_second_failed_retry_still_ends_configured(
    hass, house, dname, freezer
):
    """THE INCIDENT. Network down at setup -> configure fails -> polls recover, and the first
    retry fails as well. The doorbell must still end up holding this Home Assistant's URL, without
    anyone reloading anything. `dname` empty is the case with no rename (no reload) in between."""
    house.state["dname"] = dname
    entry = await _setup(hass)
    assert house.stored_url == ""

    house.network_up = True
    house.post_failures_left = 1
    await _advance(hass, freezer, 15 * 60)

    assert house.stored_url == house.expected_url, house.posts
    await _unload(hass, entry)


async def test_er19_ha_without_an_address_at_setup_is_retried_too(hass, house, freezer):
    """Network down at setup can also mean Home Assistant has NO usable LAN address of its own yet
    (no DHCP lease, only loopback or the Supervisor's container bridges): `_local_base` finds
    nothing. Until 1.8.1 that path returned "done" and scheduled NO retry, so the doorbell was never
    told where to write once the network came back - one log line asking for a manual reload."""
    from homeassistant.helpers.network import NoURLAvailableError

    def _get_url(*_a, **_k):
        if not house.network_up:
            raise NoURLAvailableError
        return f"http://{HA_IP}:8123"

    with patch.object(integration, "get_url", _get_url):
        entry = await _setup(hass)
        assert house.stored_url == ""
        # Never "ok" while nothing was configured (the periodic read-back would only repair it
        # ten minutes later; this is the path itself).
        assert hass.data[DOMAIN][entry.entry_id]["webhook_link"].state == "pending"
        house.network_up = True
        house.post_failures_left = 1
        await _advance(hass, freezer, 15 * 60)
        assert house.stored_url == house.expected_url, house.posts
        await _unload(hass, entry)


def _link_state(hass):
    eid = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{DEVICE_ID}_webhook_link")
    assert eid is not None
    return hass.states.get(eid)


def _issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"webhook_link_{DEVICE_ID}")


async def test_the_timer_retries_even_when_no_poll_succeeds(hass, house, freezer):
    """Rule 2: the retry must not depend on the poll listener. Here the doorbell takes the POST but
    its state route keeps failing, so no poll ever succeeds - the backoff timer alone must do it."""
    entry = await _setup(hass)
    house.network_up = True
    with patch.object(api, "async_get_states",
                      AsyncMock(side_effect=api.DoorbellApiError("state route broken"))):
        await _advance(hass, freezer, 5 * 60)
    assert house.stored_url == house.expected_url, house.posts
    await _unload(hass, entry)


async def test_failed_retries_are_logged_but_not_every_time(hass, house, freezer, caplog):
    """Never silent (the incident), never a line per attempt for a whole night either."""
    import logging

    caplog.set_level(logging.DEBUG, logger="custom_components.ig_doorbell.webhook_link")
    house.network_up = True
    house.post_failures_left = 10_000
    entry = await _setup(hass)
    await _advance(hass, freezer, 2 * 3600)

    link = hass.data[DOMAIN][entry.entry_id]["webhook_link"]
    warnings = [r for r in caplog.records
                if r.name.endswith("webhook_link") and r.levelno >= logging.WARNING]
    assert link.failures > 100            # retried on every poll: ~240 in two hours
    assert warnings, "a failing webhook must be said in the log"
    assert "attempt 1" in warnings[0].getMessage()
    assert len(warnings) <= 8, [w.getMessage() for w in warnings]
    # ...and it keeps being said while it lasts (every 30 min), not only once at the start.
    repeats = [w for w in warnings if "could not configure the webhook" in w.getMessage()]
    assert len(repeats) >= 4, [w.getMessage() for w in warnings]
    await _unload(hass, entry)


async def test_entity_and_repair_issue_follow_the_link(hass, house, freezer):
    """Rule 4: pending during the grace period, then failed + a repair issue; both clear by
    themselves the moment the doorbell takes the URL."""
    house.network_up = True
    house.post_failures_left = 10_000
    entry = await _setup(hass)
    assert _link_state(hass).state == "pending"
    assert _issue(hass) is None

    await _advance(hass, freezer, 2 * 60)
    assert _link_state(hass).state == "pending"
    assert _issue(hass) is None

    await _advance(hass, freezer, 5 * 60)
    st = _link_state(hass)
    assert st.state == "failed"
    assert st.attributes["reason"] == "unreachable"
    issue = _issue(hass)
    assert issue is not None and issue.translation_key == "webhook_link_failed"
    assert issue.severity == ir.IssueSeverity.ERROR

    house.post_failures_left = 0
    await _advance(hass, freezer, 60)
    assert house.stored_url == house.expected_url
    assert _link_state(hass).state == "ok"
    assert _issue(hass) is None
    await _unload(hass, entry)


async def test_the_link_entity_stays_available_while_the_doorbell_does_not_answer(hass, house):
    """It is HA's own knowledge, and "the doorbell is gone" is when it matters most."""
    entry = await _setup(hass)
    assert _link_state(hass).state == "pending"
    await _unload(hass, entry)


async def test_not_admin_is_visible_at_once_and_not_retried(hass, house, freezer):
    house.network_up = True
    with patch.object(api, "async_set_hass_config",
                      AsyncMock(side_effect=api.NotAllowedError("admin_required"))) as post:
        entry = await _setup(hass)
        await _advance(hass, freezer, 10 * 60)
        assert post.await_count == 1
    assert _link_state(hass).state == "failed"
    assert _issue(hass).translation_key == "webhook_link_not_admin"
    await _unload(hass, entry)


async def test_a_wiped_url_on_the_doorbell_is_noticed_and_rewritten(hass, house, freezer):
    """Rule 3: once configured, the stored URL is read back - a doorbell that lost it (factory
    reset, anything) gets it again within one verification period."""
    house.network_up = True
    entry = await _setup(hass)
    assert house.stored_url == house.expected_url
    assert _link_state(hass).state == "ok"

    house.stored_url = ""
    await _advance(hass, freezer, 11 * 60)
    assert house.stored_url == house.expected_url
    assert _link_state(hass).state == "ok"
    await _unload(hass, entry)


async def test_a_stale_address_of_ours_is_rewritten(hass, house, freezer):
    """The doorbell holds a URL pointing at a container bridge (what a startup with the network
    down could hand out before 1.8.1): ours, unreachable, so rewritten."""
    house.network_up = True
    entry = await _setup(hass)
    house.stored_url = f"http://172.30.32.1:8123/api/webhook/{webhook.webhook_id_for(DEVICE_ID)}"
    await _advance(hass, freezer, 11 * 60)
    assert house.stored_url == house.expected_url
    await _unload(hass, entry)


async def test_a_doorbell_coming_back_is_checked_at_once(hass, house, freezer):
    """A doorbell that stopped answering may have been reset: checked on its first good poll back,
    not ten minutes later."""
    house.network_up = True
    entry = await _setup(hass)
    house.network_up = False
    await _advance(hass, freezer, 60)
    house.stored_url = ""
    house.network_up = True
    await _advance(hass, freezer, 60)
    assert house.stored_url == house.expected_url
    await _unload(hass, entry)


async def test_another_home_assistant_is_never_fought(hass, house, freezer):
    """The doorbell stores ONE webhook and another Home Assistant may take it on purpose (1.4.5).
    Its URL is reported, never overwritten - and if it is released, it is taken back."""
    house.network_up = True
    entry = await _setup(hass)
    other = f"http://192.168.1.77:8123/api/webhook/{webhook.webhook_id_for(DEVICE_ID)}"
    house.stored_url = other
    posts_before = len(house.posts)
    await _advance(hass, freezer, 40 * 60)
    assert house.stored_url == other
    assert len(house.posts) == posts_before
    assert _link_state(hass).state == "failed"
    assert _issue(hass).translation_key == "webhook_link_elsewhere"

    house.stored_url = ""
    await _advance(hass, freezer, 11 * 60)
    assert house.stored_url == house.expected_url
    assert _link_state(hass).state == "ok"
    assert _issue(hass) is None
    await _unload(hass, entry)


async def test_get_url_on_a_container_bridge_is_not_given_to_the_doorbell(hass, house, freezer):
    """`get_url` falls back to the address found when Home Assistant started; with the network down
    that can be the Supervisor's bridge. It must not be handed to the doorbell as "configured"."""
    def _get_url(*_a, **_k):
        return "http://172.30.32.1:8123" if not house.network_up else f"http://{HA_IP}:8123"

    house.network_up = True
    with patch.object(integration.network, "async_get_source_ip",
                      AsyncMock(side_effect=OSError("unreachable"))), \
         patch.object(integration, "get_url", _get_url):
        house.network_up = False
        entry = await _setup(hass)
        house.network_up = True
        # The doorbell answers, but this Home Assistant still has no address but the bridge.
        with patch.object(integration, "get_url",
                          lambda *a, **k: "http://172.30.32.1:8123"):
            await _advance(hass, freezer, 2 * 60)
        assert not [u for u in house.posts if "172.30.32.1" in u], house.posts
        assert house.stored_url == ""
        await _advance(hass, freezer, 5 * 60)
    assert house.stored_url == house.expected_url
    await _unload(hass, entry)


async def test_unload_removes_the_issue(hass, house, freezer):
    house.network_up = True
    house.post_failures_left = 10_000
    entry = await _setup(hass)
    await _advance(hass, freezer, 7 * 60)
    assert _issue(hass) is not None
    await _unload(hass, entry)
    assert _issue(hass) is None
