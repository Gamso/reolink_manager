"""Sensor platform for Reolink Manager: how the recording archive is doing.

Updated at the end of every archive pass, never polled. Unlike the schedule
switches, these stay available while the camera or the Reolink entry is not:
that is when "the last complete pass was three days ago" matters.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    DOMAIN as SENSOR_DOMAIN,
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfInformation
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import REOLINK_DOMAIN
from .data import ReolinkManagerConfigEntry
from .vod_archive import ArchiveStatus, VodArchiver


@dataclass(frozen=True, kw_only=True)
class ArchiveSensorDescription(SensorEntityDescription):
    """An archive sensor, and where its value is in the archiver's status."""

    value: Callable[[ArchiveStatus], datetime | int | None]


SENSORS = (
    ArchiveSensorDescription(
        key="last_complete_pass",
        translation_key="archive_last_complete_pass",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda status: status.last_complete_pass,
    ),
    ArchiveSensorDescription(
        key="failed_recordings",
        translation_key="archive_failed_recordings",
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda status: status.failed_recordings,
    ),
    ArchiveSensorDescription(
        key="size",
        translation_key="archive_size",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES,
        suggested_display_precision=1,
        value=lambda status: status.size_bytes,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ReolinkManagerConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the archive sensors, if the archive is enabled."""
    data = entry.runtime_data
    if data.archiver is None:
        # The archive was turned off: don't leave dead sensors behind.
        registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain == SENSOR_DOMAIN:
                registry.async_remove(entity.entity_id)
        return
    async_add_entities(ArchiveSensor(data.archiver, data.host.unique_id, description) for description in SENSORS)


class ArchiveSensor(RestoreSensor):
    """One figure about the archive, as of the last pass."""

    entity_description: ArchiveSensorDescription
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, archiver: VodArchiver, host_unique_id: str, description: ArchiveSensorDescription) -> None:
        self.entity_description = description
        self._archiver = archiver
        self._attr_unique_id = f"{host_unique_id}_archive_{description.key}"
        # The camera's own device, or the NVR's: one archive covers all channels.
        self._attr_device_info = DeviceInfo(identifiers={(REOLINK_DOMAIN, host_unique_id)})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The first pass only runs minutes after startup.
        if (restored := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = restored.native_value
        self._read_status()
        self.async_on_remove(self._archiver.async_add_listener(self._handle_pass_finished))

    def _read_status(self) -> None:
        if (value := self.entity_description.value(self._archiver.status)) is not None:
            self._attr_native_value = value

    @callback
    def _handle_pass_finished(self) -> None:
        self._read_status()
        self.async_write_ha_state()
