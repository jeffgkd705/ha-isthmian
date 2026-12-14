"""Tests for setup, entities, writes and the power-cycle service."""
from __future__ import annotations

from datetime import timedelta
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.uisp_nms.api import UispAuthError, UispConnectionError
from custom_components.uisp_nms.const import (
    CARD_URL,
    CONF_FINGERPRINT,
    DOMAIN,
    SERVICE_CABLE_TEST,
    SERVICE_GET_PORT_CLIENTS,
    SERVICE_POWER_CYCLE_PORT,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .conftest import ROUTER, SWITCH_8, SWITCH_10X, FakeUisp

AP_POE = "switch.family_room_switch_2_port_8_poe"
ES8_PORT3_POE = "switch.edgeswitch_8_port_3_poe"
ES8_PORT8_POE = "switch.edgeswitch_8_port_8_poe"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_entities(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """Devices, ports and PoE controls become entities with sensible names."""
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED

    assert hass.states.get("binary_sensor.family_room_switch_2_connected_to_uisp").state == "on"
    assert hass.states.get("sensor.family_room_switch_2_cpu_usage").state == "18"
    assert hass.states.get("sensor.family_room_switch_2_last_boot").state.startswith("2026-08-14")
    # Temperature only where the device reports one.
    assert hass.states.get("sensor.family_room_switch_2_temperature") is None
    assert hass.states.get("sensor.edgeswitch_8_temperature").state == "41.0"

    link = hass.states.get("binary_sensor.family_room_switch_2_port_8_link")
    assert link.state == "on"
    assert link.attributes["description"] == "Family Room AP"
    assert link.attributes["speed"] == "1000-full"
    rx = hass.states.get("sensor.family_room_switch_2_port_8_rx_rate")
    assert float(rx.state) == pytest.approx(4.195512)
    assert rx.attributes["unit_of_measurement"] == "Mbit/s"

    # Router ethernet ports, but not VLAN interfaces or LAGs.
    assert hass.states.get("binary_sensor.gw_eth0_link").state == "on"
    assert not [s for s in hass.states.async_entity_ids() if "eth1_10" in s or "lag" in s]

    # PoE switch on PoE ports only; a select only where there is a choice.
    assert hass.states.get(AP_POE).state == "on"
    assert hass.states.get("switch.family_room_switch_2_port_1_poe") is None
    assert hass.states.get("select.family_room_switch_2_port_8_poe_output") is None
    select = hass.states.get("select.edgeswitch_8_port_3_poe_output")
    assert select.state == "24v"
    assert select.attributes["options"] == ["off", "active", "24v"]

    # Port enable switches exist but are disabled by default.
    reg = er.async_get(hass)
    enabled = reg.async_get("switch.family_room_switch_2_port_1_enabled")
    assert enabled.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_poe_off_and_on_restores_output(
    hass: HomeAssistant, config_entry, fake_uisp: FakeUisp
) -> None:
    """Turning PoE back on uses the output that was on before."""
    await _setup(hass, config_entry)

    await hass.services.async_call("switch", "turn_off", {"entity_id": ES8_PORT3_POE}, blocking=True)
    assert hass.states.get(ES8_PORT3_POE).state == "off"
    device_id, name, body = fake_uisp.puts[-1]
    assert (device_id, name, body["poe"]["output"]) == (SWITCH_8, "port3", "off")
    # The full interface object is sent back, as the UISP UI does.
    assert body["statistics"]["rxrate"] == 4195512

    await hass.services.async_call("switch", "turn_on", {"entity_id": ES8_PORT3_POE}, blocking=True)
    assert fake_uisp.puts[-1][2]["poe"]["output"] == "24v"
    assert hass.states.get(ES8_PORT3_POE).state == "on"


async def test_poe_on_never_guesses_voltage(
    hass: HomeAssistant, config_entry, fake_uisp: FakeUisp
) -> None:
    """A port with several outputs and no known last output refuses to turn on."""
    await _setup(hass, config_entry)
    with pytest.raises(HomeAssistantError, match="more than one PoE output"):
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": ES8_PORT8_POE}, blocking=True
        )
    assert fake_uisp.puts == []

    # Choosing the output with the select works and is remembered.
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.edgeswitch_8_port_8_poe_output", "option": "active"},
        blocking=True,
    )
    await hass.services.async_call("switch", "turn_off", {"entity_id": ES8_PORT8_POE}, blocking=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done()
    await hass.services.async_call("switch", "turn_on", {"entity_id": ES8_PORT8_POE}, blocking=True)
    assert fake_uisp.puts[-1][2]["poe"]["output"] == "active"


async def test_poe_single_output_turns_on(
    hass: HomeAssistant, config_entry, fake_uisp: FakeUisp
) -> None:
    """With only one output besides off (ES-10X: 24v), turning on needs no history."""
    for iface in fake_uisp.interfaces[SWITCH_10X]:
        if iface["identification"]["name"] == "port8":
            iface["poe"]["output"] = "off"
    await _setup(hass, config_entry)
    await hass.services.async_call("switch", "turn_on", {"entity_id": AP_POE}, blocking=True)
    assert fake_uisp.puts[-1][2]["poe"]["output"] == "24v"


async def test_last_output_restored_after_restart(
    hass: HomeAssistant, config_entry, fake_uisp: FakeUisp
) -> None:
    """The last output survives a Home Assistant restart."""
    mock_restore_cache(hass, [State(ES8_PORT8_POE, "off", {"last_on_output": "active"})])
    await _setup(hass, config_entry)
    await hass.services.async_call("switch", "turn_on", {"entity_id": ES8_PORT8_POE}, blocking=True)
    assert fake_uisp.puts[-1][2]["poe"]["output"] == "active"


async def test_power_cycle(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """power_cycle_port turns PoE off and back on with the same output."""
    await _setup(hass, config_entry)
    with patch("custom_components.uisp_nms.asyncio.sleep") as sleep:
        await hass.services.async_call(
            DOMAIN, SERVICE_POWER_CYCLE_PORT, {"entity_id": AP_POE, "off_seconds": 3}, blocking=True
        )
    sleep.assert_awaited_once_with(3)
    assert [p[2]["poe"]["output"] for p in fake_uisp.puts] == ["off", "24v"]

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_POWER_CYCLE_PORT,
            {"entity_id": "sensor.family_room_switch_2_cpu_usage"},
            blocking=True,
        )


async def test_power_cycle_refuses_port_that_is_off(
    hass: HomeAssistant, config_entry, fake_uisp: FakeUisp
) -> None:
    """Power-cycling a port that is off would turn it on; refuse instead."""
    await _setup(hass, config_entry)
    with pytest.raises(ServiceValidationError, match="is off"):
        await hass.services.async_call(
            DOMAIN, SERVICE_POWER_CYCLE_PORT, {"entity_id": ES8_PORT8_POE}, blocking=True
        )


async def test_disconnected_device(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """A device UISP lost contact with: connected sensor off, the rest unavailable."""
    await _setup(hass, config_entry)
    fake_uisp.devices[0]["overview"]["status"] = "disconnected"
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("binary_sensor.family_room_switch_2_connected_to_uisp").state == "off"
    assert hass.states.get(AP_POE).state == "unavailable"
    assert hass.states.get("binary_sensor.gw_eth0_link").state == "on"


async def test_rejected_write(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """A write UISP rejects (e.g. read-only token) is reported, state unchanged."""
    await _setup(hass, config_entry)
    with (
        patch(
            "custom_components.uisp_nms.api.UispClient.update_interface",
            side_effect=UispAuthError("PUT rejected (HTTP 403)"),
        ),
        pytest.raises(HomeAssistantError, match="rejected"),
    ):
        await hass.services.async_call("switch", "turn_off", {"entity_id": AP_POE}, blocking=True)
    assert hass.states.get(AP_POE).state == "on"


async def test_router_port_enable_uses_block(
    hass: HomeAssistant, config_entry, fake_uisp: FakeUisp, entity_registry: er.EntityRegistry
) -> None:
    """EdgeRouter ports are enabled with block/unblock, as the UISP web UI does."""
    entity_id = "switch.gw_eth0_enabled"
    await _setup(hass, config_entry)
    entity_registry.async_update_entity(entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "on"

    await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
    assert hass.states.get(entity_id).state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    assert hass.states.get(entity_id).state == "on"

    prefix = f"/nms/api/v2.1/devices/{ROUTER}/interfaces/eth0"
    assert fake_uisp.blocks == [f"{prefix}/block?isComposeRequest=true", f"{prefix}/unblock"]
    assert fake_uisp.puts == []


async def test_auth_failure_starts_reauth(hass: HomeAssistant, config_entry) -> None:
    """A rejected token at setup asks the user for a new one."""
    with patch(
        "custom_components.uisp_nms.api.UispClient.get_devices",
        side_effect=UispAuthError("rejected"),
    ):
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == ["reauth"]


async def test_unload(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """The entry unloads cleanly."""
    await _setup(hass, config_entry)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.NOT_LOADED
    # Router is unaffected by the switch-specific fixtures.
    assert ROUTER


async def test_brand_icon_served(hass: HomeAssistant, hass_client) -> None:
    """Home Assistant serves the integration's own icon from brand/."""
    assert await async_setup_component(hass, "brands", {})
    client = await hass_client()
    brand = Path(__file__).parent.parent / "custom_components" / DOMAIN / "brand"
    expected = {
        "icon.png": "icon.png",
        "icon@2x.png": "icon@2x.png",
        "logo.png": "icon.png",
        "dark_icon.png": "icon.png",
    }
    for image, source in expected.items():
        response = await client.get(f"/api/brands/integration/{DOMAIN}/{image}")
        assert response.status == 200, image
        assert await response.read() == (brand / source).read_bytes(), image


async def test_card_served(hass: HomeAssistant, hass_client) -> None:
    """The dashboard card is served and loaded on every dashboard."""
    assert await async_setup_component(hass, "http", {})
    hass.config.components.add("frontend")
    with patch("homeassistant.components.frontend.add_extra_js_url") as add_js:
        assert await async_setup_component(hass, DOMAIN, {})
    (url,) = add_js.call_args.args[1:]
    assert url.startswith(f"{CARD_URL}?v=")
    response = await (await hass_client()).get(url)
    assert response.status == 200
    assert "customElements.define('uisp-nms-card'" in await response.text()


async def test_vlans(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """Link sensors carry VLAN membership; switch VLANs are re-read only every 10 minutes."""
    await _setup(hass, config_entry)
    port3 = hass.states.get("binary_sensor.edgeswitch_8_port_3_link").attributes
    assert port3["native_vlan"] == 50
    assert port3["native_vlan_name"] == "Cameras"  # named on another switch
    assert port3["tagged_vlans"] == []
    eth1 = hass.states.get("binary_sensor.gw_eth1_link").attributes
    # The router's VLAN interface description wins over the switch's name.
    assert eth1["tagged_vlans"] == [{"id": 10, "name": "General"}]
    assert eth1["native_vlan"] is None
    uplink = hass.states.get("binary_sensor.family_room_switch_2_port_1_link").attributes
    assert (uplink["native_vlan"], uplink["native_vlan_name"]) == (1, "default")
    # The VLAN range is skipped.
    assert uplink["tagged_vlans"] == [{"id": 10, "name": "General"}, {"id": 50, "name": "Cameras"}]
    reads = fake_uisp.vlan_reads
    assert reads == 2  # one per switch; the router's VLANs are its interfaces

    fake_uisp.vlans[SWITCH_8]["vlans"][0]["participation"] = []
    fake_uisp.vlans[SWITCH_8]["vlans"][1]["participation"] = [{"interface": {"id": "port3"}, "mode": "untagged"}]
    coordinator = config_entry.runtime_data
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert fake_uisp.vlan_reads == reads
    assert hass.states.get("binary_sensor.edgeswitch_8_port_3_link").attributes["native_vlan"] == 50

    with patch("custom_components.uisp_nms.coordinator.time.monotonic", return_value=time.monotonic() + 601):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    attrs = hass.states.get("binary_sensor.edgeswitch_8_port_3_link").attributes
    assert (attrs["native_vlan"], attrs["native_vlan_name"]) == (10, "General")


async def test_vlan_read_failure_keeps_entities(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """A failing VLAN request does not fail the update."""
    with patch(
        "custom_components.uisp_nms.api.UispClient.get_device_vlans",
        side_effect=UispConnectionError("timeout"),
    ):
        await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    attrs = hass.states.get("binary_sensor.edgeswitch_8_port_3_link").attributes
    assert attrs["native_vlan"] is None


async def test_get_port_clients(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """Clients of a port come from a fresh MAC table, including those learned on its LAG."""
    await _setup(hass, config_entry)
    ap = await hass.services.async_call(
        DOMAIN, SERVICE_GET_PORT_CLIENTS, {"entity_id": "binary_sensor.family_room_switch_2_port_8_link"},
        blocking=True, return_response=True,
    )
    assert fake_uisp.mac_refreshes == 1
    assert ap == {
        "lag": None,
        "lag_ports": None,
        "clients": [
            {"mac": "02:00:00:00:00:a1", "hostname": "office-ap", "vendor": "Ubiquiti Inc",
             "ip_addresses": ["192.0.2.21"], "vlan": 10, "vlan_name": "General"},
            {"mac": "02:00:00:00:00:a2", "hostname": None, "vendor": "Ubiquiti Inc",
             "ip_addresses": [], "vlan": 50, "vlan_name": "Cameras"},
        ],
    }
    # Any entity of the port works; a lookup soon after reuses the table.
    uplink = await hass.services.async_call(
        DOMAIN, SERVICE_GET_PORT_CLIENTS, {"entity_id": "sensor.family_room_switch_2_port_1_rx_rate"},
        blocking=True, return_response=True,
    )
    assert fake_uisp.mac_refreshes == 1
    assert (uplink["lag"], uplink["lag_ports"]) == ("lag1", ["port1"])
    assert [c["hostname"] for c in uplink["clients"]] == ["Desk PC", "router"]

    with patch("custom_components.uisp_nms.coordinator.time.monotonic", return_value=time.monotonic() + 31):
        await hass.services.async_call(
            DOMAIN, SERVICE_GET_PORT_CLIENTS, {"entity_id": "binary_sensor.family_room_switch_2_port_8_link"},
            blocking=True, return_response=True,
        )
    assert fake_uisp.mac_refreshes == 2

    # A device entity is not a port.
    assert hass.states.get("binary_sensor.edgeswitch_8_connected_to_uisp")
    with pytest.raises(ServiceValidationError, match="not an entity of an Isthmian port"):
        await hass.services.async_call(
            DOMAIN, SERVICE_GET_PORT_CLIENTS, {"entity_id": "binary_sensor.edgeswitch_8_connected_to_uisp"},
            blocking=True, return_response=True,
        )


async def test_cable_test(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """A cable test returns the result per pair and refuses ports that can't test."""
    await _setup(hass, config_entry)
    assert hass.states.get("binary_sensor.edgeswitch_8_port_3_link").attributes["cable_test"] is True
    result = await hass.services.async_call(
        DOMAIN, SERVICE_CABLE_TEST, {"entity_id": "binary_sensor.edgeswitch_8_port_3_link"},
        blocking=True, return_response=True,
    )
    assert fake_uisp.cable_tests == [(SWITCH_8, "port3")]
    assert result["status"] == "normal"
    assert (result["length_from"], result["length_to"]) == (10, 15)
    assert result["pairs"]["a"] == {"state": "normal", "length_from": 10, "length_to": 15}
    assert sorted(result["pairs"]) == ["a", "b", "c", "d"]
    assert "raw" not in result

    assert hass.states.get("binary_sensor.edgeswitch_8_port_8_link").attributes["cable_test"] is False
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, SERVICE_CABLE_TEST, {"entity_id": "binary_sensor.edgeswitch_8_port_8_link"},
            blocking=True, return_response=True,
        )
    assert len(fake_uisp.cable_tests) == 1


async def test_pin_dropped_when_certificate_becomes_trusted(
    hass: HomeAssistant, config_entry, fake_uisp: FakeUisp
) -> None:
    """A pinned self-signed certificate replaced by a trusted one: the pin is dropped and the entry reloads."""
    await _setup(hass, config_entry)
    fake_uisp.certificate = "trusted"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()

    assert CONF_FINGERPRINT not in config_entry.data
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.client._ssl is True
    assert hass.states.get("sensor.family_room_switch_2_cpu_usage").state == "18"


async def test_pin_dropped_at_startup(hass: HomeAssistant, config_entry, fake_uisp: FakeUisp) -> None:
    """The same when the certificate was replaced while Home Assistant was down."""
    fake_uisp.certificate = "trusted"
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert CONF_FINGERPRINT not in config_entry.data
    assert config_entry.state is ConfigEntryState.LOADED


async def test_pin_kept_when_new_certificate_untrusted(
    hass: HomeAssistant, config_entry, fake_uisp: FakeUisp
) -> None:
    """A replacement that doesn't verify either keeps the pin: the user must confirm it with Reconfigure."""
    await _setup(hass, config_entry)
    fake_uisp.certificate = "untrusted"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()

    assert config_entry.data[CONF_FINGERPRINT]
    assert hass.states.get("sensor.family_room_switch_2_cpu_usage").state == "unavailable"
