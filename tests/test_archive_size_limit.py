"""Tests for the maximum size of the archive."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.reolink_manager import vod_archive
from custom_components.reolink_manager.const import (
    ARCHIVE_MARKER_FILENAME,
    CONF_ARCHIVE_MAX_SIZE_GB,
    CONF_ARCHIVE_PATH,
)
from custom_components.reolink_manager.vod_archive import (
    ArchiveRootError,
    VodArchiver,
    _ArchivedFile,
    _ArchiveIndex,
    _delete_recordings,
)


class _Camera:
    """A fake camera whose recordings are `hours ago -> bytes`."""

    def __init__(self, recordings: dict[int, int], *, reported: int | None = None) -> None:
        self.downloads: list[int] = []
        self._now = dt_util.now()
        self._sizes = recordings
        self._reported = reported
        self.api = MagicMock()
        self.api.stream_channels = [0]
        self.api.baichuan_only = False
        self.api.camera_name = MagicMock(return_value="Front Door")
        self.api.request_vod_files = AsyncMock(side_effect=self._list)
        self.api.download_vod = AsyncMock(side_effect=self._download)

    async def _list(self, _channel, start, end, stream=None):
        vods = []
        for hours, size in self._sizes.items():
            begin = self._now - timedelta(hours=hours)
            if start <= begin <= end:
                vod = MagicMock(start_time=begin, end_time=begin + timedelta(minutes=1), triggers=[])
                vod.size = size if self._reported is None else self._reported
                vod.file_name = f"Mp4Record/{hours}.mp4"
                vods.append(vod)
        return [], vods

    async def _download(self, source, **_kwargs):
        hours = int(Path(source).stem)
        self.downloads.append(hours)
        size = self._sizes[hours]

        async def _chunks(_size):
            yield b"x" * size

        download = MagicMock(length=size)
        download.stream.iter_chunked = _chunks
        return download

    def add(self, hours: int, size: int) -> None:
        self._sizes[hours] = size

    def archived(self, root: Path) -> set[int]:
        """Return the archived recordings, as hours ago."""
        names = {(path.parent.name, path.name[:6]) for path in root.glob("*/*/*.mp4")}
        return {
            hours
            for hours in self._sizes
            if (f"{self._now - timedelta(hours=hours):%Y-%m-%d}", f"{self._now - timedelta(hours=hours):%H%M%S}") in names
        }


def _archiver(hass: HomeAssistant, camera: _Camera, root: Path, max_bytes: int) -> VodArchiver:
    return VodArchiver(hass, camera.api, root=root, retention_days=7, stream="main", max_bytes=max_bytes)


async def test_most_recent_recordings_that_fit_are_archived(hass: HomeAssistant, tmp_path: Path) -> None:
    camera = _Camera({hours: 10 for hours in (50, 40, 30, 20, 10)})
    archiver = _archiver(hass, camera, tmp_path, 30)

    await archiver.async_sync()

    assert camera.archived(tmp_path) == {30, 20, 10}
    assert camera.downloads == [10, 20, 30]  # the two others were never fetched
    assert archiver.status.size_bytes == 30
    assert archiver.status.last_complete_pass is not None
    assert archiver.status.failed_recordings == 0


async def test_new_recording_takes_the_place_of_the_oldest(hass: HomeAssistant, tmp_path: Path) -> None:
    camera = _Camera({hours: 10 for hours in (50, 40, 30)})
    archiver = _archiver(hass, camera, tmp_path, 30)
    await archiver.async_sync()
    camera.add(5, 15)

    await archiver.async_sync()
    assert camera.archived(tmp_path) == {30, 5}

    # What was given up is not fetched again, pass after pass.
    camera.downloads.clear()
    await archiver.async_sync()
    assert camera.downloads == []
    assert camera.archived(tmp_path) == {30, 5}


async def test_lowering_the_limit_deletes_the_oldest(hass: HomeAssistant, tmp_path: Path) -> None:
    camera = _Camera({hours: 10 for hours in (50, 40, 30)})
    await _archiver(hass, camera, tmp_path, 0).async_sync()
    assert camera.archived(tmp_path) == {50, 40, 30}

    await _archiver(hass, camera, tmp_path, 10).async_sync()

    assert camera.archived(tmp_path) == {30}


async def test_without_a_limit_everything_is_archived_oldest_first(hass: HomeAssistant, tmp_path: Path) -> None:
    camera = _Camera({hours: 10 for hours in (50, 40, 30)})

    await _archiver(hass, camera, tmp_path, 0).async_sync()

    assert camera.downloads == [50, 40, 30]


@pytest.mark.parametrize("reported", [0, 1])
async def test_limit_holds_when_the_camera_reports_wrong_sizes(
    hass: HomeAssistant, tmp_path: Path, reported: int
) -> None:
    camera = _Camera({hours: 10 for hours in (50, 40, 30, 20, 10)}, reported=reported)
    archiver = _archiver(hass, camera, tmp_path, 30)

    for _ in range(3):
        await archiver.async_sync()
        assert camera.archived(tmp_path) == {30, 20, 10}

    # At most one recording more than needed per pass, never the whole backlog.
    assert len(camera.downloads) <= 6


async def test_nothing_is_downloaded_when_the_size_is_unknown(hass: HomeAssistant, tmp_path: Path) -> None:
    camera = _Camera({10: 10})
    archiver = _archiver(hass, camera, tmp_path, 30)

    with patch.object(vod_archive, "_scan_archive", side_effect=OSError("I/O error")):
        await archiver.async_sync()

    assert camera.downloads == []
    assert archiver.status.problem == "archive_unavailable"


def _index(root: Path, hours: dict[str, int], max_bytes: int) -> _ArchiveIndex:
    files = []
    for key, size in hours.items():
        path = root / "cam" / f"{key}-235959_Motion.mp4"
        files.append(_ArchivedFile(key, size, path))
    return _ArchiveIndex(files, max_bytes)


def test_room_is_only_made_by_older_recordings() -> None:
    index = _index(Path("/a"), {"2026-09-01/100000": 10, "2026-09-02/100000": 10}, 20)

    assert index.has_room_for(Path("/a/cam/2026-09-03/100000-100100_Motion.mp4"), 20)
    assert index.has_room_for(Path("/a/cam/2026-09-01/120000-120100_Motion.mp4"), 10)
    assert not index.has_room_for(Path("/a/cam/2026-09-01/120000-120100_Motion.mp4"), 11)
    assert not index.has_room_for(Path("/a/cam/2026-08-31/120000-120100_Motion.mp4"), 1)


def test_delete_recordings_only_touches_a_marked_archive(tmp_path: Path) -> None:
    recording = tmp_path / "cam" / "2026-09-01" / "100000-100100_Motion.mp4"
    recording.parent.mkdir(parents=True)
    recording.write_bytes(b"x")

    with pytest.raises(ArchiveRootError):
        _delete_recordings(tmp_path, [recording])
    assert recording.exists()

    (tmp_path / ARCHIVE_MARKER_FILENAME).write_text("", encoding="utf-8")
    _delete_recordings(tmp_path, [recording])
    assert not recording.parent.exists()


def test_recording_that_cannot_be_deleted_does_not_keep_the_others(tmp_path: Path) -> None:
    (tmp_path / ARCHIVE_MARKER_FILENAME).write_text("", encoding="utf-8")
    day = tmp_path / "cam" / "2026-09-01"
    stuck = day / "100000-100100_Motion.mp4"
    stuck.mkdir(parents=True)  # unlink() refuses a folder
    other = day / "110000-110100_Motion.mp4"
    other.write_bytes(b"x")

    with pytest.raises(OSError):
        _delete_recordings(tmp_path, [stuck, other])

    assert not other.exists()


async def test_limit_is_set_in_the_options(
    hass: HomeAssistant, manager_entry: MockConfigEntry, tmp_path: Path
) -> None:
    assert await hass.config_entries.async_setup(manager_entry.entry_id)
    await hass.async_block_till_done()
    flow = await hass.config_entries.options.async_init(manager_entry.entry_id)
    defaults = flow["data_schema"]({CONF_ARCHIVE_PATH: str(tmp_path)})
    assert defaults[CONF_ARCHIVE_MAX_SIZE_GB] == 0

    await hass.config_entries.options.async_configure(
        flow["flow_id"], {**defaults, CONF_ARCHIVE_MAX_SIZE_GB: 250.0}
    )
    await hass.async_block_till_done()

    assert manager_entry.options[CONF_ARCHIVE_MAX_SIZE_GB] == 250
    assert manager_entry.runtime_data.archiver._max_bytes == 250 * 10**9
