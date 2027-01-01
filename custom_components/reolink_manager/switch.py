"""Switch platform for Reolink Manager.

Each switch controls one recording-schedule trigger type (motion, person,
vehicle, animal, ...) for one channel, by editing the per-hour bitstring that
`SetRecV20`/`GetRecV20` use (see the Reolink HTTP API guide, `Rec.schedule.table`).
reolink_aio caches this table verbatim in `Host._recording_settings` but has no
public accessor for it - the official integration only ever reads/writes the
single `enable` flag. There's no clean API to build on, so this reads the
cached dict directly and writes through the already-public `send_setting()`.

The cached dict is shared with the official integration, so it is never
mutated here: the table is re-read from the camera, then a change is sent as a
fresh `{"schedule": {"channel", "table"}}`
body - nothing else of the cached `Rec` (enable, scheduleEnable, overwrite,
saveDay, postRec...) is resent - and `send_setting()` re-reads `GetRecV20`
into the cache once the camera has accepted it. A failed write therefore
leaves the cache, and `is_on`, reflecting the camera.

A custom schedule set from the Reolink app (only some hours of the week) counts
as "on": `is_on` is True if any hour is set, so it doesn't look falsely off.
Turning the switch off clears the whole week but remembers such a schedule, and
turning it on again puts it back. Without one, on means the full week.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    SIGNAL_REOLINK_AVAILABILITY,
    TRIGGER_FALLBACK_TRANSLATION_KEY,
    TRIGGER_TRANSLATION_KEYS,
)
from .data import ReolinkManagerConfigEntry, ReolinkManagerData

_LOGGER = logging.getLogger(__name__)

# Domain of the official integration entities are attached to, so the
# switches show up on the same HA device as the camera's own entities
# instead of spawning a duplicate device.
REOLINK_DOMAIN = "reolink"

# The official integration's update command for the recording settings, as
# registered by its own switch.record (`cmd_key="GetRec"`); reolink_aio sends
# GetRecV20 for it on firmware that supports it.
UPDATE_CMD = "GetRec"

ATTR_CUSTOM_SCHEDULE = "custom_schedule"


def _schedule_table(api: Any, channel: int) -> dict[str, str]:
    """Return the cached per-trigger schedule table for a channel, if any.

    Only `GetRecV20` reports a per-trigger dict; the legacy `GetRec` table is
    a single bitstring with no trigger breakdown, which yields no switch.
    """
    params = api._recording_settings.get(channel, {})  # pylint: disable=protected-access
    table = params.get("schedule", {}).get("table")
    return table if isinstance(table, dict) else {}


def _is_custom(bits: Any) -> bool:
    """Return True for a schedule that records some hours of the week, not all."""
    return isinstance(bits, str) and set(bits) == {"0", "1"}


def _device_identifier(host: Any, api: Any, channel: int) -> str:
    """Reproduce the official Reolink integration's device identifier for a channel.

    Mirrors `ReolinkChannelCoordinatorEntity` in homeassistant/components/reolink:
    a standalone camera is one device keyed on the host's unique_id, while an
    NVR gets one device per channel, keyed on the camera's UID when the channel
    reports one and on the channel number otherwise. Matching it exactly is
    what makes these switches land on the camera's existing device page rather
    than creating a second, half-empty device beside it.
    """
    if not api.is_nvr:
        return host.unique_id
    if api.supported(channel, "UID"):
        return f"{host.unique_id}_{api.camera_uid(channel)}"
    return f"{host.unique_id}_ch{channel}"


def _unique_id(host: Any, api: Any, channel: int, trigger_key: str) -> str:
    """Return a switch's unique_id, derived from the camera, not the config entry.

    Same channel prefix as the official `ReolinkChannelCoordinatorEntity`
    (camera UID on an NVR when available, channel number otherwise), so
    removing and re-adding the Reolink Manager entry gives the switches back
    their entity_id, settings and history instead of new `_2` duplicates.
    """
    if api.is_nvr and api.supported(channel, "UID"):
        prefix = f"{host.unique_id}_{api.camera_uid(channel)}"
    else:
        prefix = f"{host.unique_id}_{channel}"
    return f"{prefix}_{trigger_key}_recording"


async def _async_migrate_unique_ids(hass: HomeAssistant, entry: ConfigEntry, data: ReolinkManagerData) -> None:
    """Move switches from the old `<entry_id>_<channel>_<KEY>_recording` unique_ids.

    Version 0.1.x keyed them on the config entry id. Rewriting the registry
    entries in place keeps their entity_id (and so their history) and any
    user customisation.
    """
    old_prefix = f"{entry.entry_id}_"

    @callback
    def _migrate(entity_entry: er.RegistryEntry) -> dict[str, Any] | None:
        if not entity_entry.unique_id.startswith(old_prefix):
            return None
        channel_str, _, rest = entity_entry.unique_id.removeprefix(old_prefix).partition("_")
        if not channel_str.isdigit() or not rest.endswith("_recording"):
            return None
        channel = int(channel_str)
        if channel not in data.api.channels:
            return None
        trigger_key = rest.removesuffix("_recording")
        new_unique_id = _unique_id(data.host, data.api, channel, trigger_key)
        _LOGGER.debug("Migrating %s unique_id to %s", entity_entry.entity_id, new_unique_id)
        return {"new_unique_id": new_unique_id}

    await er.async_migrate_entries(hass, entry.entry_id, _migrate)


async def async_setup_entry(
    hass: HomeAssistant, entry: ReolinkManagerConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Reolink Manager switches from a config entry."""
    data = entry.runtime_data
    api = data.api

    await _async_migrate_unique_ids(hass, entry, data)

    entities: list[ReolinkScheduleSwitch] = []
    for channel in api.channels:
        try:
            await api.get_state(cmd="GetRecV20", ch=channel)
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.exception(
                "Could not read the recording schedule for channel %s (%s)",
                channel,
                api.camera_name(channel),
            )
            continue

        table = _schedule_table(api, channel)
        if not table:
            _LOGGER.debug(
                "Camera '%s' (channel %s) does not expose a per-trigger recording schedule",
                api.camera_name(channel),
                channel,
            )
            continue

        for trigger_key in table:
            entities.append(ReolinkScheduleSwitch(entry, data, channel, trigger_key))

    async_add_entities(entities)


class ReolinkScheduleSwitch(CoordinatorEntity, RestoreEntity, SwitchEntity):
    """Toggle one recording-schedule trigger type on/off.

    State comes from reolink_aio's GetRecV20 cache, refreshed by the official
    integration's device coordinator - but that coordinator only sends the
    commands some entity registered for: GetRec is registered by the
    official `switch.<camera>_record`, and only while that switch is enabled.
    So each switch registers GetRec for its channel itself, exactly like the
    official channel entities do, and is written whenever that coordinator
    refreshes. No polling and no request of our own: one more command in the
    official integration's existing batched poll.
    """

    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, data: ReolinkManagerData, channel: int, trigger_key: str) -> None:
        super().__init__(data.coordinator)
        self._data = data
        self._api = data.api
        self._channel = channel
        self._trigger_key = trigger_key
        # The custom schedule to put back when turned on again, if there was one.
        self._custom_schedule: str | None = None
        self._availability_signal = SIGNAL_REOLINK_AVAILABILITY.format(entry.entry_id)

        if trigger_key in TRIGGER_TRANSLATION_KEYS:
            self._attr_translation_key = TRIGGER_TRANSLATION_KEYS[trigger_key]
        else:
            self._attr_translation_key = TRIGGER_FALLBACK_TRANSLATION_KEY
            self._attr_translation_placeholders = {"trigger": trigger_key.replace("_", " ").title()}
        self._attr_unique_id = _unique_id(data.host, data.api, channel, trigger_key)
        self._attr_device_info = DeviceInfo(
            identifiers={(REOLINK_DOMAIN, _device_identifier(data.host, data.api, channel))},
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (extra := await self.async_get_last_extra_data()) is not None:
            saved = extra.as_dict().get(ATTR_CUSTOM_SCHEDULE)
            if _is_custom(saved):
                self._custom_schedule = saved
        self._data.host.async_register_update_cmd(UPDATE_CMD, self._channel)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                self._availability_signal,
                self.async_write_ha_state,
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        self._data.host.async_unregister_update_cmd(UPDATE_CMD, self._channel)
        await super().async_will_remove_from_hass()

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Keep the remembered schedule across reloads and restarts."""
        return RestoredExtraData({ATTR_CUSTOM_SCHEDULE: self._custom_schedule})

    @property
    def available(self) -> bool:
        return (
            super().available
            and self._data.is_current()
            and self._trigger_key in _schedule_table(self._api, self._channel)
        )

    @property
    def is_on(self) -> bool:
        bits = _schedule_table(self._api, self._channel).get(self._trigger_key, "")
        return "1" in bits

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)

    async def _async_set(self, enabled: bool) -> None:
        # Every trigger of a channel shares one table, which is sent whole: two
        # switches changed together (scene, group, area) would otherwise both
        # start from the same cached table, and the second write would undo the
        # first. send_setting() refreshes the cache before the lock is released,
        # so the next switch builds on the table just written.
        async with self._data.schedule_lock:
            await self._async_write_schedule(enabled)
        self.async_write_ha_state()

    def _wanted_schedule(self, current: str, enabled: bool) -> str:
        """Return the week to write for this trigger, which now has *current*."""
        if not enabled:
            return "0" * len(current)
        if "1" in current:
            return current  # already on; don't flatten a custom schedule
        if self._custom_schedule is not None and len(self._custom_schedule) == len(current):
            return self._custom_schedule
        return "1" * len(current)

    async def _async_write_schedule(self, enabled: bool) -> None:
        """Send the channel's schedule with this trigger turned on or off."""
        # The cache is only as fresh as the official integration's last poll.
        # The whole table is sent, so anything changed in the Reolink app since
        # then would be reverted: read it again first.
        try:
            await self._api.get_state(cmd="GetRecV20", ch=self._channel)
        except Exception as err:  # pylint: disable=broad-exception-caught
            raise HomeAssistantError(
                f"Could not read the recording schedule of {self._api.camera_name(self._channel)}, "
                f"so it was left unchanged: {err}"
            ) from err

        table = _schedule_table(self._api, self._channel)
        if self._trigger_key not in table:
            raise HomeAssistantError(
                f"Camera on channel {self._channel} no longer exposes trigger '{self._trigger_key}'"
            )

        # A copy: the cached table belongs to reolink_aio (and so to the
        # official integration) and must only change once the camera agreed.
        current = table[self._trigger_key]
        wanted = self._wanted_schedule(current, enabled)
        if wanted == current:
            return
        new_table = dict(table)
        new_table[self._trigger_key] = wanted

        # Only the schedule: the global recording flags (`scheduleEnable`,
        # `enable`) belong to the official integration's switch.record and
        # are left as they are, so turning one trigger off never re-enables
        # recording the user had turned off there.
        cmd = "SetRecV20" if self._api.api_version("GetRec") >= 1 else "SetRec"
        body = [
            {
                "cmd": cmd,
                "action": 0,
                "param": {"Rec": {"schedule": {"channel": self._channel, "table": new_table}}},
            }
        ]
        try:
            # On success reolink_aio re-reads GetRecV20 into its cache.
            await self._api.send_setting(body)
        except Exception as err:  # pylint: disable=broad-exception-caught
            raise HomeAssistantError(
                f"Could not update the recording schedule of {self._api.camera_name(self._channel)}: {err}"
            ) from err
        if not enabled:
            # A full week forgets an older custom schedule: it was replaced.
            self._custom_schedule = current if _is_custom(current) else None
