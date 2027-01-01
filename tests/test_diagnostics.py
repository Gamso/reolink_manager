"""Tests for the diagnostics download."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from reolink_aio.exceptions import ReolinkConnectionError

from custom_components.reolink_manager.const import (
    CONF_ARCHIVE_PATH,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_TRIGGER_ENTITIES,
)
from custom_components.reolink_manager.diagnostics import async_get_config_entry_diagnostics

SECRETS = {
    "host": "192.168.1.50",
    "username": "camera-admin",
    "password": "hunter2",
    "uid": "95270000ABCDEFGH",
    "mac_address": "aa:bb:cc:dd:ee:ff",
}


@pytest.fixture
def device(api: MagicMock) -> MagicMock:
    """Give the fake API what diagnostics read, and secrets they must not."""
    api.model = "RLC-811A"
    api.sw_version = "v3.1.0.4054"
    api.baichuan_only = False
    api.session_active = True
    api.camera_model = MagicMock(return_value="RLC-811A")
    api.camera_sw_version = MagicMock(return_value="v3.1.0.4054")
    api.camera_online = MagicMock(return_value=True)
    for name, value in SECRETS.items():
        setattr(api, name, value)
    return api


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, options: dict) -> None:
    hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_device_and_schedule(hass: HomeAssistant, manager_entry: MockConfigEntry, device: MagicMock) -> None:
    device._recording_settings[0]["schedule"]["table"]["AI_PEOPLE"] = "1" * 10 + "0" * 158
    await _setup(hass, manager_entry, {})

    diagnostics = await async_get_config_entry_diagnostics(hass, manager_entry)

    assert diagnostics["entry_state"] == diagnostics["reolink_entry_state"] == "loaded"
    assert diagnostics["reolink_aio"]
    assert diagnostics["archive"] is None
    assert diagnostics["device"]["model"] == "RLC-811A"
    assert diagnostics["device"]["channels"]["0"]["schedule"] == {
        "MD": "always",
        "AI_ANIMAL": "never",
        "AI_PEOPLE": "10 of 168",
    }


async def test_nothing_private_in_the_file(
    hass: HomeAssistant, manager_entry: MockConfigEntry, device: MagicMock, tmp_path: Path
) -> None:
    """Including in the error of a pass that could not reach the camera."""
    device.request_vod_files = AsyncMock(side_effect=ReolinkConnectionError(f"Cannot connect to {SECRETS['host']}"))
    options = {
        CONF_ARCHIVE_PATH: str(tmp_path),
        CONF_ARCHIVE_RETENTION_DAYS: 3,
        CONF_TRIGGER_ENTITIES: ["binary_sensor.front_door_person"],
    }
    await _setup(hass, manager_entry, options)
    manager_entry.runtime_data.start_sync()
    await manager_entry.runtime_data.sync_task

    diagnostics = await async_get_config_entry_diagnostics(hass, manager_entry)
    text = json.dumps(diagnostics)

    assert diagnostics["archive"]["problem"] == "camera_unreachable"
    assert diagnostics["options"] == {
        CONF_ARCHIVE_PATH: str(tmp_path),
        CONF_ARCHIVE_RETENTION_DAYS: 3,
        "trigger_entity_count": 1,
    }
    for secret in (*SECRETS.values(), "Front Door", "front_door"):
        assert secret not in text


async def test_entry_that_is_not_loaded(hass: HomeAssistant, manager_entry: MockConfigEntry) -> None:
    """That is when diagnostics are needed the most."""
    diagnostics = await async_get_config_entry_diagnostics(hass, manager_entry)

    assert diagnostics["entry_state"] == "not_loaded"
    assert "device" not in diagnostics


async def test_older_firmware_with_a_single_schedule(
    hass: HomeAssistant, manager_entry: MockConfigEntry, device: MagicMock
) -> None:
    await _setup(hass, manager_entry, {})
    device._recording_settings[0]["schedule"]["table"] = "1" * 168

    diagnostics = await async_get_config_entry_diagnostics(hass, manager_entry)

    assert diagnostics["device"]["channels"]["0"]["schedule"] == "always"
