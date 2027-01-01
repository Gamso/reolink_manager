"""Diagnostics download for Reolink Manager, to attach to a bug report.

Only lists chosen fields, rather than dumping everything and masking some:
credentials, network addresses, the camera's UID and MAC address, and camera
and entity names are never read, so none can slip through.
"""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ARCHIVE_INTERVAL_HOURS,
    CONF_ARCHIVE_MAX_SIZE_GB,
    CONF_ARCHIVE_PATH,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_ARCHIVE_STREAM,
    CONF_TRIGGER_ENTITIES,
    CONF_TRIGGER_SETTLE_SECONDS,
    PROBLEM_CAMERA_UNREACHABLE,
)
from .data import ReolinkManagerConfigEntry, ReolinkManagerData

OPTIONS = (
    CONF_ARCHIVE_PATH,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_ARCHIVE_MAX_SIZE_GB,
    CONF_ARCHIVE_INTERVAL_HOURS,
    CONF_ARCHIVE_STREAM,
    CONF_TRIGGER_SETTLE_SECONDS,
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ReolinkManagerConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics of a config entry."""
    diagnostics: dict[str, Any] = {
        "reolink_aio": await hass.async_add_executor_job(_library_version),
        "entry_state": entry.state.value,
        "options": {
            **{option: entry.options[option] for option in OPTIONS if option in entry.options},
            "trigger_entity_count": len(entry.options.get(CONF_TRIGGER_ENTITIES, [])),
        },
    }
    if entry.state is ConfigEntryState.LOADED:
        data = entry.runtime_data
        diagnostics["reolink_entry_state"] = data.reolink_entry.state.value
        diagnostics["device"] = _device(data.api)
        diagnostics["archive"] = _archive(data)
    return diagnostics


def _library_version() -> str | None:
    """Return the installed reolink_aio version. Blocking; run in an executor."""
    try:
        return version("reolink_aio")
    except PackageNotFoundError:
        return None


def _device(api: Any) -> dict[str, Any]:
    """Describe the camera or NVR, and each of its channels."""
    return {
        "model": api.model,
        "firmware": api.sw_version,
        "is_nvr": api.is_nvr,
        "baichuan_only": api.baichuan_only,
        "session_active": api.session_active,
        "channels": {
            str(channel): {
                "model": api.camera_model(channel),
                "firmware": api.camera_sw_version(channel),
                "online": api.camera_online(channel),
                "schedule": _schedule(api, channel),
            }
            for channel in api.stream_channels
        },
    }


def _schedule(api: Any, channel: int) -> dict[str, str] | str | None:
    """Summarise a channel's recording schedule, trigger by trigger."""
    settings = getattr(api, "_recording_settings", {}).get(channel)
    if not isinstance(settings, dict):
        return None
    table = (settings.get("schedule") or {}).get("table")
    if not isinstance(table, dict):
        # Older firmware has a single schedule, without triggers.
        return _summary(table)
    return {trigger: _summary(bits) for trigger, bits in table.items()}


def _summary(bits: Any) -> str:
    """Return what matters of a weekly schedule: "always", "never" or how much of it."""
    if not isinstance(bits, str) or not bits:
        return f"unexpected {type(bits).__name__}"
    hours = bits.count("1")
    if hours == len(bits):
        return "always" if hours == 168 else f"always ({len(bits)} entries)"
    return f"{hours} of {len(bits)}" if hours else "never"


def _archive(data: ReolinkManagerData) -> dict[str, Any] | None:
    """Describe the last archive pass, or None while the archive is off."""
    if data.archiver is None:
        return None
    status = data.archiver.status
    last_pass = status.last_complete_pass
    return {
        "pass_running": data.sync_running(),
        "last_complete_pass": last_pass.isoformat() if last_pass else None,
        "failed_recordings": status.failed_recordings,
        "size_bytes": status.size_bytes,
        "problem": status.problem,
        # A connection error can name the camera's address.
        "problem_detail": None if status.problem == PROBLEM_CAMERA_UNREACHABLE else status.problem_detail,
    }
