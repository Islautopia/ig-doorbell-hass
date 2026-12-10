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

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

import custom_components.ig_doorbell as integration
from custom_components.ig_doorbell import api, net, webhook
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


async def _advance(hass, seconds: float) -> None:
    """Let Home Assistant's clock run, in poll-sized steps, so every timer due fires in order."""
    step = 10.0
    done = 0.0
    while done < seconds:
        done += step
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=done))
        await hass.async_block_till_done()


async def _unload(hass, entry) -> None:
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize("dname", ["", "Puerta"])
async def test_er19_network_down_at_setup_then_a_second_failed_retry_still_ends_configured(
    hass, house, dname
):
    """THE INCIDENT. Network down at setup -> configure fails -> polls recover, and the first
    retry fails as well. The doorbell must still end up holding this Home Assistant's URL, without
    anyone reloading anything. `dname` empty is the case with no rename (no reload) in between."""
    house.state["dname"] = dname
    entry = await _setup(hass)
    assert house.stored_url == ""

    house.network_up = True
    house.post_failures_left = 1
    await _advance(hass, 15 * 60)

    assert house.stored_url == house.expected_url, house.posts
    await _unload(hass, entry)


async def test_er19_ha_without_an_address_at_setup_is_retried_too(hass, house):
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
        house.network_up = True
        house.post_failures_left = 1
        await _advance(hass, 15 * 60)
        assert house.stored_url == house.expected_url, house.posts
        await _unload(hass, entry)
