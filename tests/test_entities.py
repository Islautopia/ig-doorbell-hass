"""Phase 0 rule 4 (English names + translations) and the live-view timeout entity.

The entry is set up for real with the network patched out, so this also proves the platforms load.
"""
from __future__ import annotations

import json
import pathlib
from unittest.mock import AsyncMock, patch

from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ig_doorbell import api, const, net
from custom_components.ig_doorbell.const import (
    CONF_CREDENTIAL, CONF_DEVICE_ID, CONF_HOST_HINT, DOMAIN,
)

from .conftest import CREDENTIAL, DEVICE_ID, LAN_IP

ROOT = pathlib.Path(const.__file__).parent
LANGUAGES = ["en", "es", "fr", "it", "de", "pt"]


async def _setup(hass):
    await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=DEVICE_ID,
        data={CONF_DEVICE_ID: DEVICE_ID, CONF_CREDENTIAL: CREDENTIAL, CONF_HOST_HINT: LAN_IP},
    )
    entry.add_to_hass(hass)
    state = {"m": 1, "door_m": 0, "webrtc_clients": 2, "dname": "Test", "panel": 1, "reader": 0}
    with patch.object(net, "is_this_doorbell", AsyncMock(return_value=True)), \
         patch.object(api, "async_get_states", AsyncMock(return_value=state)), \
         patch.object(api, "async_get_firmware_info", AsyncMock(return_value={"fw_version": "0.100.0"})), \
         patch.object(api, "async_get_role", AsyncMock(return_value="admin")), \
         patch.object(api, "async_set_hass_config", AsyncMock()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_every_entity_has_a_translation_key_and_english_name(hass):
    entry = await _setup(hass)
    reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(reg, entry.entry_id)
    # 1.2.0: + image.visitor. 1.3.0 (Phase 1): 57, of which 12 disabled by default (streams,
    # memory/boot diagnostics, mic gain) - and the open BUTTON is gone, replaced by the lock.
    # 1.4.0 (Phase 2): 61 - + quick-reply select, its play button, the firmware update, In call.
    # 1.7.0: 62 - + Cloud connection (enabled: it is what explains an "offline" push).
    # 1.8.0: 68 - + cloud region, home region, away from home (enabled), region list, boot watchdog,
    # video recovery (disabled). The er10v2-only ones are not created on this fake doorbell (no route).
    # 1.8.1: 69 - + door-open link with Home Assistant (enabled: it is what explains "no rings").
    assert len(entities) == 69
    assert sum(1 for e in entities if e.disabled_by is not None) == 15
    assert not [e for e in entities if e.domain == "button" and e.unique_id.endswith("_open")]
    en = json.loads((ROOT / "translations" / "en.json").read_text(encoding="utf-8"))["entity"]
    for e in entities:
        assert e.translation_key, e.entity_id
        assert e.translation_key in en[e.domain], (e.domain, e.translation_key)
        if e.disabled_by is not None:
            continue
        state = hass.states.get(e.entity_id)
        # friendly name = device name + the ENGLISH translation (test hass runs in English)
        assert state.attributes["friendly_name"] == f"Test {en[e.domain][e.translation_key]['name']}"


async def test_mode_state_is_a_stable_key_with_translated_label(hass):
    await _setup(hass)
    reg = er.async_get(hass)
    mode = reg.async_get_entity_id("select", DOMAIN, f"{DEVICE_ID}_mode")
    st = hass.states.get(mode)
    assert st.state == "away"
    assert st.attributes["options"] == ["normal", "away", "do_not_disturb", "custom"]


async def test_live_view_timeout_default_and_bounds(hass):
    await _setup(hass)
    reg = er.async_get(hass)
    ent = reg.async_get_entity_id("number", DOMAIN, f"{DEVICE_ID}_live_timeout")
    st = hass.states.get(ent)
    assert float(st.state) == 120
    assert st.attributes["min"] == 0          # 0 = disabled
    assert st.attributes["unit_of_measurement"] == "s"
    await hass.services.async_call("number", "set_value", {"entity_id": ent, "value": 300}, blocking=True)
    assert float(hass.states.get(ent).state) == 300


def test_all_languages_translate_every_entity():
    en = json.loads((ROOT / "translations" / "en.json").read_text(encoding="utf-8"))["entity"]
    for lang in LANGUAGES:
        d = json.loads((ROOT / "translations" / f"{lang}.json").read_text(encoding="utf-8"))["entity"]
        for domain, keys in en.items():
            for key, content in keys.items():
                assert d[domain][key]["name"], (lang, domain, key)
                if "state" in content:
                    assert set(d[domain][key]["state"]) == set(content["state"]), (lang, key)
    strings = json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))
    assert strings == json.loads((ROOT / "translations" / "en.json").read_text(encoding="utf-8"))
