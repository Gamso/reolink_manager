"""Tests for what Home Assistant shows about the archive: sensors and repair issues."""

from __future__ import annotations

import errno
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from reolink_aio.exceptions import ApiError, ReolinkConnectionError

from custom_components.reolink_manager import vod_archive
from custom_components.reolink_manager.const import (
    CONF_ARCHIVE_PATH,
    CONF_ARCHIVE_RETENTION_DAYS,
    DOMAIN,
)

LAST_PASS = "sensor.front_door_last_complete_archive_pass"
FAILED = "sensor.front_door_recordings_not_archived"
SIZE = "sensor.front_door_archive_size"
COMPONENT = Path(__file__).parent.parent / "custom_components" / "reolink_manager"


def _recording(age: timedelta) -> MagicMock:
    start = dt_util.now() - age
    vod = MagicMock(start_time=start, end_time=start + timedelta(minutes=1), triggers=[], size=5)
    vod.file_name = f"Mp4Record/{start:%H%M%S}.mp4"
    return vod


def _serve(api: MagicMock, recordings: list[MagicMock]) -> None:
    """Make the camera list *recordings* and deliver 5 bytes for each."""

    async def _request(_channel, start, end, stream=None):
        return [], [vod for vod in recordings if start <= vod.start_time <= end]

    async def _download(*_args, **_kwargs):
        async def _chunks(_size):
            yield b"video"

        download = MagicMock(length=5)
        download.stream.iter_chunked = _chunks
        return download

    api.request_vod_files = AsyncMock(side_effect=_request)
    api.download_vod = AsyncMock(side_effect=_download)


@pytest.fixture
def archive(hass: HomeAssistant, manager_entry: MockConfigEntry, tmp_path: Path) -> Path:
    """Turn the archive on, in a folder that does not exist yet."""
    root = tmp_path / "disk" / "archive"
    root.parent.mkdir()
    hass.config_entries.async_update_entry(
        manager_entry, options={CONF_ARCHIVE_PATH: str(root), CONF_ARCHIVE_RETENTION_DAYS: 2}
    )
    return root


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _run_pass(hass: HomeAssistant, entry: MockConfigEntry, *, recent: bool = False) -> None:
    data = entry.runtime_data
    (data.start_recent_sync if recent else data.start_sync)()
    await data.sync_task
    await hass.async_block_till_done()


def _issues(hass: HomeAssistant) -> set[str]:
    return {issue.translation_key for (domain, _), issue in ir.async_get(hass).issues.items() if domain == DOMAIN}


# --- sensors -------------------------------------------------------------------


async def test_sensors_follow_the_passes(
    hass: HomeAssistant, manager_entry: MockConfigEntry, api: MagicMock, archive: Path
) -> None:
    _serve(api, [_recording(timedelta(hours=30)), _recording(timedelta(hours=28))])
    await _setup(hass, manager_entry)
    assert {hass.states.get(sensor).state for sensor in (LAST_PASS, FAILED, SIZE)} == {"unknown"}

    before = dt_util.utcnow().replace(microsecond=0)
    await _run_pass(hass, manager_entry)

    assert dt_util.parse_datetime(hass.states.get(LAST_PASS).state) >= before
    assert hass.states.get(FAILED).state == "0"
    assert manager_entry.runtime_data.archiver.status.size_bytes == 10
    assert hass.states.get(SIZE).attributes["unit_of_measurement"] == "GB"
    assert float(hass.states.get(SIZE).state) == pytest.approx(10 / 1e9)


async def test_sensors_keep_their_value_across_a_reload(
    hass: HomeAssistant, manager_entry: MockConfigEntry, api: MagicMock, archive: Path
) -> None:
    _serve(api, [_recording(timedelta(hours=30))])
    await _setup(hass, manager_entry)
    await _run_pass(hass, manager_entry)
    before = [hass.states.get(sensor).state for sensor in (LAST_PASS, FAILED, SIZE)]

    await hass.config_entries.async_reload(manager_entry.entry_id)
    await hass.async_block_till_done()

    assert [hass.states.get(sensor).state for sensor in (LAST_PASS, FAILED, SIZE)] == before


async def test_sensors_only_exist_while_the_archive_is_on(
    hass: HomeAssistant, manager_entry: MockConfigEntry, archive: Path
) -> None:
    await _setup(hass, manager_entry)
    registry = er.async_get(hass)
    assert registry.async_get(SIZE) is not None

    hass.config_entries.async_update_entry(manager_entry, options={CONF_ARCHIVE_PATH: ""})
    await hass.async_block_till_done()

    assert registry.async_get(SIZE) is None
    assert hass.states.get(SIZE) is None


async def test_failed_recordings_are_counted_until_archived(
    hass: HomeAssistant, manager_entry: MockConfigEntry, api: MagicMock, archive: Path
) -> None:
    _serve(api, [_recording(timedelta(hours=30)), _recording(timedelta(hours=28))])
    works = api.download_vod
    await _setup(hass, manager_entry)

    api.download_vod = AsyncMock(side_effect=ApiError("404"))
    await _run_pass(hass, manager_entry)
    assert hass.states.get(FAILED).state == "2"
    # The camera and the disk were fine: the pass itself went to its end.
    assert hass.states.get(LAST_PASS).state != "unknown"

    # A short pass over today's recordings doesn't look at them: still failed.
    await _run_pass(hass, manager_entry, recent=True)
    assert hass.states.get(FAILED).state == "2"

    api.download_vod = works
    await _run_pass(hass, manager_entry)
    assert hass.states.get(FAILED).state == "0"


async def test_unreachable_camera_is_not_a_complete_pass(
    hass: HomeAssistant, manager_entry: MockConfigEntry, api: MagicMock, archive: Path
) -> None:
    await _setup(hass, manager_entry)
    await _run_pass(hass, manager_entry)
    complete = manager_entry.runtime_data.archiver.status.last_complete_pass

    api.request_vod_files = AsyncMock(side_effect=ReolinkConnectionError("offline"))
    await _run_pass(hass, manager_entry)

    assert manager_entry.runtime_data.archiver.status.problem == "camera_unreachable"
    assert manager_entry.runtime_data.archiver.status.last_complete_pass == complete
    assert _issues(hass) == set()  # the Reolink integration already reports it


async def test_day_that_cannot_be_listed_is_not_a_complete_pass(
    hass: HomeAssistant, manager_entry: MockConfigEntry, api: MagicMock, archive: Path
) -> None:
    api.request_vod_files = AsyncMock(side_effect=[([], []), ApiError("search failed"), ([], [])])
    await _setup(hass, manager_entry)

    await _run_pass(hass, manager_entry)

    assert hass.states.get(LAST_PASS).state == "unknown"


# --- repair issues ----------------------------------------------------------------


async def test_unmounted_disk_raises_an_issue_until_it_is_back(
    hass: HomeAssistant, manager_entry: MockConfigEntry, archive: Path
) -> None:
    archive.parent.rmdir()
    await _setup(hass, manager_entry)

    await _run_pass(hass, manager_entry)
    assert _issues(hass) == {"archive_unavailable"}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"archive_unavailable_{manager_entry.entry_id}")
    assert issue.translation_placeholders["path"] == str(archive)

    archive.parent.mkdir()
    await _run_pass(hass, manager_entry)
    assert _issues(hass) == set()


async def test_full_disk_issue_stays_until_something_proves_it_wrong(
    hass: HomeAssistant, manager_entry: MockConfigEntry, api: MagicMock, archive: Path
) -> None:
    _serve(api, [_recording(timedelta(hours=30))])
    await _setup(hass, manager_entry)
    with patch.object(vod_archive, "_open_for_write", side_effect=OSError(errno.ENOSPC, "No space left on device")):
        await _run_pass(hass, manager_entry)
    assert _issues(hass) == {"archive_not_writable"}

    # Nothing recorded today, so nothing was written: says nothing of the disk.
    await _run_pass(hass, manager_entry, recent=True)
    assert _issues(hass) == {"archive_not_writable"}

    await _run_pass(hass, manager_entry)
    assert _issues(hass) == set()


async def test_camera_without_http_raises_an_issue(
    hass: HomeAssistant, manager_entry: MockConfigEntry, api: MagicMock, archive: Path
) -> None:
    api.baichuan_only = True
    await _setup(hass, manager_entry)

    await _run_pass(hass, manager_entry)

    assert _issues(hass) == {"camera_without_http"}
    assert hass.states.get(LAST_PASS).state == "unknown"


async def test_issue_goes_away_with_the_entry(
    hass: HomeAssistant, manager_entry: MockConfigEntry, archive: Path
) -> None:
    archive.parent.rmdir()
    await _setup(hass, manager_entry)
    await _run_pass(hass, manager_entry)
    assert _issues(hass)

    await hass.config_entries.async_remove(manager_entry.entry_id)
    await hass.async_block_till_done()

    assert _issues(hass) == set()


# --- translations -------------------------------------------------------------------


def _keys(node, prefix: str = "") -> set[str]:
    if not isinstance(node, dict):
        return {prefix}
    return {key for name, child in node.items() for key in _keys(child, f"{prefix}.{name}")}


def test_translations_cover_every_string() -> None:
    strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
    english = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))
    french = json.loads((COMPONENT / "translations" / "fr.json").read_text(encoding="utf-8"))

    assert english == strings
    assert _keys(french) == _keys(strings)
