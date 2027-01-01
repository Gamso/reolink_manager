"""Tests for the recording-archive download and prune logic."""

import asyncio
import errno
from datetime import date, datetime, timedelta, timezone
from enum import IntFlag, auto
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from reolink_aio.exceptions import ApiError, ReolinkConnectionError

from custom_components.reolink_manager import vod_archive
from custom_components.reolink_manager.const import ARCHIVE_MARKER_FILENAME
from custom_components.reolink_manager.vod_archive import (
    ArchiveRootError,
    VodArchiver,
    _is_still_recording,
    _download_source,
    _existing_files,
    _prepare_root,
    _prune_archive,
    _recent_window_start,
    _target_path,
    _trigger_slug,
    _vod_size,
)


class _Trigger(IntFlag):
    """Stand-in for reolink_aio's VOD_trigger, which behaves the same way."""

    NONE = 0
    MOTION = auto()
    PERSON = auto()
    ANIMAL = auto()


def _vod_file(
    start: datetime,
    end: datetime,
    *,
    triggers: _Trigger = _Trigger.MOTION,
    name: str = "Mp4Record/2026-09-01/RecM01_x.mp4",
    size: int = 1024,
) -> MagicMock:
    vod = MagicMock()
    vod.start_time = start
    vod.end_time = end
    vod.triggers = triggers
    vod.file_name = name
    vod.size = size
    vod.start_time_id = start.strftime("%Y%m%d%H%M%S")
    vod.end_time_id = end.strftime("%Y%m%d%H%M%S")
    return vod


# --- naming -----------------------------------------------------------------


def test_trigger_slug_uses_definition_order_not_alphabetical() -> None:
    """Matches Reolink's own recording browser, which lists triggers in this
    same (definition) order rather than alphabetically."""
    vod = _vod_file(datetime(2026, 9, 1), datetime(2026, 9, 1), triggers=_Trigger.PERSON | _Trigger.MOTION)
    assert _trigger_slug(vod) == "Motion_Person"


def test_trigger_slug_without_triggers_is_unknown() -> None:
    vod = _vod_file(datetime(2026, 9, 1), datetime(2026, 9, 1), triggers=_Trigger.NONE)
    assert _trigger_slug(vod) == "Unknown"


def test_target_path_derives_stable_name_from_recording_times() -> None:
    vod = _vod_file(
        datetime(2026, 9, 1, 14, 30, 5),
        datetime(2026, 9, 1, 14, 31, 0),
        triggers=_Trigger.ANIMAL,
    )
    target = _target_path(Path("/archive"), "front-door", vod)
    assert target == Path("/archive/front-door/2026-09-01/143005-143100_Animal.mp4")


# --- still-recording guard --------------------------------------------------


def test_recording_that_just_ended_is_skipped() -> None:
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    assert _is_still_recording(now - timedelta(seconds=30), now) is True


def test_finished_recording_is_not_skipped() -> None:
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    assert _is_still_recording(now - timedelta(minutes=10), now) is False


def test_naive_camera_timestamps_do_not_raise() -> None:
    """Cameras that report no timezone must not break the comparison."""
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    assert _is_still_recording(datetime(2026, 9, 1, 11, 0), now) is False


# --- pruning ----------------------------------------------------------------


def _seed_archive(root: Path, camera: str, day: str, filenames: list[str]) -> Path:
    day_dir = root / camera / day
    day_dir.mkdir(parents=True, exist_ok=True)
    for filename in filenames:
        (day_dir / filename).write_bytes(b"x")
    return day_dir


def test_prune_removes_old_recordings_and_empty_day(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    old = _seed_archive(tmp_path, "front", "2026-08-01", ["a.mp4", "b.mp4"])

    removed = _prune_archive(tmp_path, date(2026, 9, 1))

    assert removed == 2
    assert not old.exists()


def test_prune_keeps_recordings_inside_retention(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    kept = _seed_archive(tmp_path, "front", "2026-09-05", ["a.mp4"])

    assert _prune_archive(tmp_path, date(2026, 9, 1)) == 0
    assert (kept / "a.mp4").exists()


def test_prune_removes_interrupted_part_downloads(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    old = _seed_archive(tmp_path, "front", "2026-08-01", ["a.mp4.part"])

    assert _prune_archive(tmp_path, date(2026, 9, 1)) == 1
    assert not old.exists()


def test_prune_refuses_without_marker_file(tmp_path: Path) -> None:
    """Pointing the archive at a pre-existing directory must never delete anything."""
    old = _seed_archive(tmp_path, "front", "2026-08-01", ["a.mp4"])

    assert _prune_archive(tmp_path, date(2026, 9, 1)) == 0
    assert (old / "a.mp4").exists()


def test_prune_leaves_foreign_files_and_their_directory(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    old = _seed_archive(tmp_path, "front", "2026-08-01", ["a.mp4", "notes.txt"])

    assert _prune_archive(tmp_path, date(2026, 9, 1)) == 1
    assert not (old / "a.mp4").exists()
    assert (old / "notes.txt").exists()
    assert old.exists()


def test_prune_ignores_non_date_directories(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    other = tmp_path / "front" / "exports"
    other.mkdir(parents=True)
    (other / "keep.mp4").write_bytes(b"x")

    assert _prune_archive(tmp_path, date(2026, 9, 1)) == 0
    assert (other / "keep.mp4").exists()


def test_prepare_root_is_idempotent_and_preserves_marker(tmp_path: Path) -> None:
    root = tmp_path / "archive"
    _prepare_root(root)
    marker = root / ARCHIVE_MARKER_FILENAME
    marker.write_text("custom", encoding="utf-8")

    _prepare_root(root)

    assert marker.read_text(encoding="utf-8") == "custom"


def test_prepare_root_marks_an_empty_existing_folder(tmp_path: Path) -> None:
    root = tmp_path / "archive"
    root.mkdir()

    _prepare_root(root)

    assert (root / ARCHIVE_MARKER_FILENAME).exists()


def test_prepare_root_refuses_a_non_empty_foreign_folder(tmp_path: Path) -> None:
    """A folder already holding another exporter's files must never be marked."""
    foreign = _seed_archive(tmp_path, "front", "2026-08-01", ["a.mp4"])

    with pytest.raises(ArchiveRootError):
        _prepare_root(tmp_path)

    assert not (tmp_path / ARCHIVE_MARKER_FILENAME).exists()
    assert (foreign / "a.mp4").exists()


def test_prepare_root_never_recreates_a_missing_mount_point(tmp_path: Path) -> None:
    """An unmounted disk: the parent is gone, nothing may be created."""
    root = tmp_path / "usb" / "reolink"

    with pytest.raises(ArchiveRootError):
        _prepare_root(root)

    assert not (tmp_path / "usb").exists()


def test_download_source_strips_the_baichuan_mount_prefix() -> None:
    name = "/mnt/sda/Mp4Record/2026-12-04/RecM0A_20261204_072058_072125_0_6D288800000000_E48761.mp4"
    assert _download_source(name) == "Mp4Record/2026-12-04/RecM0A_20261204_072058_072125_0_6D288800000000_E48761.mp4"


def test_download_source_keeps_a_relative_http_search_name() -> None:
    assert _download_source("Mp4Record/2026-09-01/RecM01_x.mp4") == "Mp4Record/2026-09-01/RecM01_x.mp4"


# --- sync -------------------------------------------------------------------


def _hass() -> MagicMock:
    """Home Assistant stub that runs executor jobs inline."""
    hass = MagicMock()
    hass.async_add_executor_job = AsyncMock(side_effect=lambda func, *a: func(*a))
    return hass


class _Stream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int):
        for chunk in self._chunks:
            yield chunk


def _api(vod_files: list, *, channels: list[int] | None = None, payload: bytes = b"data") -> MagicMock:
    """A fake Host.api whose request_vod_files only returns files that actually
    fall within the queried [start, end] window - like the real camera does,
    and unlike a plain fixed return_value would. This matters now that the
    archiver queries one calendar day at a time (see test_vod_archive's
    per-day tests): a naive mock would hand back every file on every day
    queried, masking bugs in the day-splitting logic.
    """
    api = MagicMock()
    api.stream_channels = channels if channels is not None else [0]
    api.camera_name = MagicMock(return_value="Front Door")

    async def _request_vod_files(_channel, start, end, stream=None):  # noqa: ARG001
        matched = [v for v in vod_files if start <= v.start_time <= end]
        return ([], matched)

    api.request_vod_files = AsyncMock(side_effect=_request_vod_files)
    download = MagicMock()
    download.length = len(payload)
    download.stream = _Stream([payload])
    download.close = MagicMock()
    api.download_vod = AsyncMock(return_value=download)
    api._download = download
    return api


async def test_list_vod_files_queries_one_day_at_a_time(tmp_path: Path) -> None:
    """The camera's Search command silently caps results per call; querying
    one calendar day at a time (like Reolink's own recording browser does)
    is what keeps each call's result count under that cap."""
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    start = datetime(2026, 9, 1, 6, 0, tzinfo=timezone.utc)
    vod_on_day_2 = _vod_file(datetime(2026, 9, 2, 8, 0, tzinfo=timezone.utc), datetime(2026, 9, 2, 8, 1, tzinfo=timezone.utc))
    api = _api([vod_on_day_2])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    found = await archiver._async_list_vod_files(0, start, now, "Front Door")

    assert found == [vod_on_day_2]
    assert api.request_vod_files.call_count == 3  # Sep 1, 2, 3


async def test_list_vod_files_survives_one_days_failure(tmp_path: Path) -> None:
    """A failure listing one day must not stop the other days from being checked."""
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    start = datetime(2026, 9, 1, 6, 0, tzinfo=timezone.utc)
    vod_on_day_3 = _vod_file(datetime(2026, 9, 3, 8, 0, tzinfo=timezone.utc), datetime(2026, 9, 3, 8, 1, tzinfo=timezone.utc))
    api = _api([vod_on_day_3])

    real_request = api.request_vod_files

    async def _flaky(channel, start_arg, end_arg, stream=None):
        if start_arg.day == 2:
            raise OSError("camera hiccup")
        return await real_request(channel, start_arg, end_arg, stream=stream)

    api.request_vod_files = AsyncMock(side_effect=_flaky)
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    found = await archiver._async_list_vod_files(0, start, now, "Front Door")

    assert found == [vod_on_day_3]


def test_vod_size_falls_back_to_zero_when_camera_reports_none() -> None:
    """Size is only used for a log line; a model that omits it must not take
    the whole pass down."""
    vod = MagicMock()
    type(vod).size = property(lambda _self: (_ for _ in ()).throw(KeyError("size")))
    assert _vod_size(vod) == 0


async def test_recording_spanning_midnight_is_downloaded_once(tmp_path: Path) -> None:
    """The camera's Search returns any recording overlapping the queried window,
    so one spanning midnight comes back from both days - it must not be
    downloaded twice."""
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    start = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
    across_midnight = _vod_file(
        datetime(2026, 9, 1, 23, 59, 30, tzinfo=timezone.utc),
        datetime(2026, 9, 2, 0, 0, 30, tzinfo=timezone.utc),
    )

    api = _api([])
    # Both the Sep 1 and Sep 2 windows return the same recording.
    api.request_vod_files = AsyncMock(return_value=([], [across_midnight]))
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    stats = await archiver._async_sync_channel(0, start, now)

    assert api.download_vod.call_count == 1
    assert stats.downloaded == 1


async def test_sync_channel_counts_already_archived(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod])
    target = _target_path(tmp_path, "front_door", vod)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"already here")

    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    stats = await archiver._async_sync_channel(0, now - timedelta(days=7), now)

    assert stats.already_archived == 1
    assert stats.downloaded == 0


async def test_recording_is_not_downloaded_again_when_its_triggers_change(tmp_path: Path) -> None:
    """reolink_aio reports other triggers for the same recording when its
    trigger search fails; that must not archive a second copy."""
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    times = (now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([_vod_file(*times, triggers=_Trigger.MOTION)])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    await archiver._async_sync_channel(0, now - timedelta(days=1), now)

    relisted = _api([_vod_file(*times, triggers=_Trigger.MOTION | _Trigger.PERSON)])
    archiver = VodArchiver(_hass(), relisted, root=tmp_path, retention_days=7, stream="main")
    stats = await archiver._async_sync_channel(0, now - timedelta(days=1), now)

    assert stats.already_archived == 1
    relisted.download_vod.assert_not_called()
    assert [path.name for path in tmp_path.rglob("*.mp4")] == ["100000-100100_Motion.mp4"]


async def test_recording_listed_twice_with_other_triggers_is_downloaded_once(tmp_path: Path) -> None:
    """A recording spanning midnight is listed by both days, each search only
    seeing the triggers of its own day."""
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    times = (datetime(2026, 9, 1, 23, 59, 30, tzinfo=timezone.utc), datetime(2026, 9, 2, 0, 0, 30, tzinfo=timezone.utc))
    api = _api([])
    api.request_vod_files = AsyncMock(
        side_effect=[
            ([], [_vod_file(*times, triggers=_Trigger.MOTION)]),
            ([], [_vod_file(*times, triggers=_Trigger.PERSON)]),
            ([], []),
        ]
    )
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    stats = await archiver._async_sync_channel(0, datetime(2026, 9, 1, tzinfo=timezone.utc), now)

    assert stats.downloaded == 1


def test_interrupted_download_does_not_count_as_archived(tmp_path: Path) -> None:
    day = tmp_path / "front_door" / "2026-09-01"
    day.mkdir(parents=True)
    (day / "100000-100100_Motion.mp4.part").write_bytes(b"x")

    assert _existing_files([day / "100000-100100_Motion.mp4"]) == set()


async def test_failed_download_is_counted_not_raised(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod])
    api.download_vod = AsyncMock(side_effect=OSError("camera dropped the connection"))

    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    stats = await archiver._async_sync_channel(0, now - timedelta(days=7), now)

    assert stats.failed == 1
    assert stats.downloaded == 0


async def test_sync_downloads_new_recording_atomically(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod], payload=b"video-bytes")
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    await archiver._async_sync_channel(0, now - timedelta(days=7), now)

    target = _target_path(tmp_path, "front_door", vod)
    assert target.read_bytes() == b"video-bytes"
    assert not target.with_name(target.name + ".part").exists()
    api._download.close.assert_called_once()


async def test_baichuan_listed_recording_is_downloaded_by_its_relative_name(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    vod = _vod_file(
        now - timedelta(hours=2),
        now - timedelta(hours=1, minutes=59),
        name="/mnt/sda/Mp4Record/2026-12-04/RecM0A_x.mp4",
    )
    api = _api([vod])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    await archiver._async_sync_channel(0, now - timedelta(days=1), now)

    assert api.download_vod.await_args.args[0] == "Mp4Record/2026-12-04/RecM0A_x.mp4"


async def test_channels_sharing_a_name_get_their_own_folder(tmp_path: Path) -> None:
    """Both lenses of a dual lens camera record at the same time under the same
    name; each one's recording must be archived."""
    now = datetime.now(timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod], channels=[0, 1])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    await archiver.async_sync()

    assert [call.kwargs["channel"] for call in api.download_vod.await_args_list] == [0, 1]
    assert {path.relative_to(tmp_path).parts[0] for path in tmp_path.rglob("*.mp4")} == {"front_door", "front_door_ch1"}


async def test_sync_skips_already_archived_recording(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod])
    target = _target_path(tmp_path, "front_door", vod)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"already here")

    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    await archiver._async_sync_channel(0, now - timedelta(days=7), now)

    api.download_vod.assert_not_called()
    assert target.read_bytes() == b"already here"


async def test_sync_skips_recording_still_being_written(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    vod = _vod_file(now - timedelta(minutes=3), now - timedelta(seconds=10))
    api = _api([vod])

    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    await archiver._async_sync_channel(0, now - timedelta(days=7), now)

    api.download_vod.assert_not_called()


async def test_truncated_download_is_discarded(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod], payload=b"short")
    api._download.length = 999  # camera announced more than it sent

    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    await archiver._async_sync_channel(0, now - timedelta(days=7), now)

    target = _target_path(tmp_path, "front_door", vod)
    assert not target.exists()
    assert not target.with_name(target.name + ".part").exists()


async def test_disk_error_on_one_recording_does_not_abort_the_pass(tmp_path: Path, monkeypatch) -> None:
    """Failing to create a folder, or to rename the finished download, costs
    that recording only: the others are still archived."""
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    vods = [_vod_file(now - timedelta(days=d, minutes=1), now - timedelta(days=d)) for d in (2, 1)]
    vods.append(_vod_file(now - timedelta(hours=2), now - timedelta(hours=1)))
    real_replace, real_mkdir = Path.replace, Path.mkdir

    def _replace(self, target):
        if "2026-09-02" in str(self):
            raise OSError("I/O error")
        return real_replace(self, target)

    def _mkdir(self, *args, **kwargs):
        if self.name == "2026-09-01":
            raise PermissionError("denied")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "replace", _replace)
    monkeypatch.setattr(Path, "mkdir", _mkdir)
    archiver = VodArchiver(_hass(), _api(vods), root=tmp_path, retention_days=7, stream="main")

    stats = await archiver._async_sync_channel(0, now - timedelta(days=3), now)

    assert (stats.failed, stats.downloaded) == (2, 1)
    assert [path.parent.name for path in tmp_path.rglob("*.mp4*")] == ["2026-09-03"]


async def test_listing_failure_does_not_abort_the_pass(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    api = _api([])
    api.request_vod_files = AsyncMock(side_effect=OSError("camera unreachable"))

    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    await archiver._async_sync_channel(0, now - timedelta(days=7), now)

    api.download_vod.assert_not_called()


def _ten_recordings() -> list:
    now = datetime.now(timezone.utc)
    return [_vod_file(now - timedelta(hours=3, minutes=m + 1), now - timedelta(hours=3, minutes=m)) for m in range(10)]


async def test_unreachable_camera_ends_the_pass(tmp_path: Path, caplog) -> None:
    api = _api(_ten_recordings())
    api.download_vod = AsyncMock(side_effect=ReolinkConnectionError("offline"))
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=1, stream="main")

    await archiver.async_sync()

    assert api.download_vod.await_count == vod_archive.MAX_UNREACHABLE_ERRORS
    assert "Archive pass cut short" in caplog.text
    assert "Traceback" not in caplog.text

    await archiver.async_sync()  # the next pass starts afresh
    assert api.download_vod.await_count == 2 * vod_archive.MAX_UNREACHABLE_ERRORS


async def test_unreachable_camera_stops_listing_every_day_and_channel(tmp_path: Path) -> None:
    api = _api([], channels=[0, 1])
    api.request_vod_files = AsyncMock(side_effect=ReolinkConnectionError("offline"))
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=30, stream="main")

    await archiver.async_sync()

    assert api.request_vod_files.await_count == vod_archive.MAX_UNREACHABLE_ERRORS


async def test_bad_recordings_never_block_the_ones_after_them(tmp_path: Path) -> None:
    """Downloads go oldest first: giving up on errors about the recordings
    themselves would keep newer ones from ever being archived."""
    api = _api(_ten_recordings())
    good = api._download
    api.download_vod = AsyncMock(side_effect=[ApiError("404")] * 9 + [good])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=1, stream="main")

    await archiver.async_sync()

    assert api.download_vod.await_count == 10
    assert len(list(tmp_path.rglob("*.mp4"))) == 1


async def test_stalling_recordings_never_block_the_ones_after_them(tmp_path: Path, monkeypatch) -> None:
    """A download that starts proves the camera is there, even if it stalls."""
    monkeypatch.setattr(vod_archive, "DOWNLOAD_CHUNK_TIMEOUT_SECONDS", 0.01)
    api = _api(_ten_recordings())
    good = api._download
    stalled = MagicMock(length=4, stream=_StallingStream())
    api.download_vod = AsyncMock(side_effect=[stalled] * 9 + [good])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=1, stream="main")

    await archiver.async_sync()

    assert api.download_vod.await_count == 10
    assert len(list(tmp_path.rglob("*.mp4"))) == 1


async def test_full_disk_ends_the_pass_but_still_prunes(tmp_path: Path, monkeypatch) -> None:
    _prepare_root(tmp_path)
    expired = _seed_archive(tmp_path, "front_door", "2020-01-01", ["old.mp4"])
    api = _api(_ten_recordings())

    def _full(_path):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(vod_archive, "_open_for_write", _full)
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=1, stream="main")

    await archiver.async_sync()

    assert api.download_vod.await_count == 1
    assert not expired.exists()


async def test_camera_without_http_warns_once_and_only_prunes(tmp_path: Path, caplog) -> None:
    _prepare_root(tmp_path)
    expired = _seed_archive(tmp_path, "front_door", "2020-01-01", ["old.mp4"])
    api = _api(_ten_recordings())
    api.baichuan_only = True
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=1, stream="main")

    await archiver.async_sync()
    await archiver.async_sync()

    api.request_vod_files.assert_not_called()
    api.download_vod.assert_not_called()
    assert caplog.text.count("has no HTTP(S) access") == 1
    assert not expired.exists()


async def test_concurrent_sync_is_skipped(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    api = _api([])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    archiver._running = True

    await archiver.async_sync()

    api.request_vod_files.assert_not_called()


async def test_unwritable_archive_root_logs_and_does_not_raise(tmp_path: Path) -> None:
    """A permission error on the archive root (e.g. a read-only mount) must not
    crash the background sync task - it should be logged and skipped instead."""
    _prepare_root(tmp_path)
    api = _api([])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    hass = MagicMock()

    async def _raise_on_prepare(func, *args):
        if func.__name__ == "_prepare_root":
            raise PermissionError("Permission denied")
        return func(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=_raise_on_prepare)
    archiver._hass = hass

    await archiver.async_sync()  # must not raise

    api.request_vod_files.assert_not_called()


# --- archive-root safety, end to end ---------------------------------------


async def test_sync_on_a_foreign_tree_deletes_nothing(tmp_path: Path, caplog) -> None:
    """Pointing the archive at a folder another exporter already fills: the
    pass must be skipped with an ERROR, no marker written, nothing pruned."""
    foreign = _seed_archive(tmp_path, "front_door", "2020-01-01", ["old.mp4", "old.mp4.part"])
    api = _api([])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=1, stream="main")

    await archiver.async_sync()
    await archiver.async_sync()  # and still nothing on the next pass

    assert (foreign / "old.mp4").exists()
    assert (foreign / "old.mp4.part").exists()
    assert not (tmp_path / ARCHIVE_MARKER_FILENAME).exists()
    api.request_vod_files.assert_not_called()
    assert any(r.levelname == "ERROR" and "Skipping archive pass" in r.message for r in caplog.records)


async def test_sync_with_unmounted_disk_creates_nothing(tmp_path: Path, caplog) -> None:
    mount_point = tmp_path / "mnt"
    mount_point.mkdir()
    root = mount_point / "usb" / "reolink"  # /mnt/usb is gone: disk unplugged
    api = _api([])
    archiver = VodArchiver(_hass(), api, root=root, retention_days=7, stream="main")

    await archiver.async_sync()

    assert list(mount_point.iterdir()) == []
    api.request_vod_files.assert_not_called()
    assert any(r.levelname == "ERROR" for r in caplog.records)


async def test_disk_vanishing_mid_pass_aborts_without_recreating_it(tmp_path: Path, caplog) -> None:
    root = tmp_path / "archive"
    now = datetime.now(timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod])
    real_request = api.request_vod_files.side_effect

    async def _unmount_then_list(*args, **kwargs):
        # The disk goes away after the pass started.
        if root.exists():
            (root / ARCHIVE_MARKER_FILENAME).unlink()
            root.rmdir()
        return await real_request(*args, **kwargs)

    api.request_vod_files = AsyncMock(side_effect=_unmount_then_list)
    archiver = VodArchiver(_hass(), api, root=root, retention_days=7, stream="main")

    await archiver.async_sync()

    assert not root.exists()
    api.download_vod.assert_not_called()
    assert any("Aborting archive pass" in r.message for r in caplog.records)


# --- download timeouts -------------------------------------------------------


class _StallingStream:
    """Sends one chunk, then never sends anything again."""

    async def iter_chunked(self, _size: int):
        yield b"first"
        await asyncio.sleep(3600)
        yield b"never"


async def test_stalled_download_times_out_and_frees_the_archiver(tmp_path: Path, monkeypatch) -> None:
    """A camera that stops sending mid-file must not block every later pass."""
    monkeypatch.setattr(vod_archive, "DOWNLOAD_CHUNK_TIMEOUT_SECONDS", 0.05)
    _prepare_root(tmp_path)
    now = datetime.now(timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod])
    api._download.stream = _StallingStream()
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    stats = await asyncio.wait_for(archiver._async_sync_channel(0, now - timedelta(days=1), now), 5)

    assert stats.failed == 1
    target = _target_path(tmp_path, "front_door", vod)
    assert not target.exists()
    assert not target.with_name(target.name + ".part").exists()
    api._download.close.assert_called_once()

    await asyncio.wait_for(archiver.async_sync(), 5)
    assert archiver.running is False


async def test_cancelled_download_leaves_no_part_file(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    api = _api([_vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))])
    api._download.stream = _StallingStream()
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")
    task = asyncio.create_task(archiver.async_sync())
    async with asyncio.timeout(5):
        while not list(tmp_path.rglob("*.part")):
            await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not list(tmp_path.rglob("*.part"))
    api._download.close.assert_called_once()


async def test_whole_file_timeout_bounds_a_trickling_download(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(vod_archive, "DOWNLOAD_FILE_TIMEOUT_SECONDS", 0.1)

    class _Trickle:
        async def iter_chunked(self, _size: int):
            while True:
                await asyncio.sleep(0.01)
                yield b"x"

    _prepare_root(tmp_path)
    now = datetime.now(timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod])
    api._download.stream = _Trickle()
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    stats = await asyncio.wait_for(archiver._async_sync_channel(0, now - timedelta(days=1), now), 5)

    assert stats.failed == 1


async def test_download_that_never_starts_times_out(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(vod_archive, "DOWNLOAD_START_TIMEOUT_SECONDS", 0.05)

    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(3600)

    _prepare_root(tmp_path)
    now = datetime.now(timezone.utc)
    vod = _vod_file(now - timedelta(hours=2), now - timedelta(hours=1, minutes=59))
    api = _api([vod])
    api.download_vod = AsyncMock(side_effect=_hang)
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=7, stream="main")

    stats = await asyncio.wait_for(archiver._async_sync_channel(0, now - timedelta(days=1), now), 5)

    assert stats.failed == 1


# --- detection-triggered (recent-only) passes --------------------------------


def _local_tz():
    """Home Assistant's configured time zone, which local midnight is based on."""
    return vod_archive.dt_util.get_default_time_zone()


def test_recent_window_starts_at_local_midnight() -> None:
    now = datetime(2026, 9, 3, 14, 0, tzinfo=_local_tz())
    assert _recent_window_start(now) == datetime(2026, 9, 3, 0, 0, tzinfo=_local_tz())


def test_recent_window_includes_yesterday_just_after_midnight() -> None:
    now = datetime(2026, 9, 3, 0, 20, tzinfo=_local_tz())
    assert _recent_window_start(now) == datetime(2026, 9, 2, 0, 0, tzinfo=_local_tz())


async def test_recent_only_pass_lists_one_day_and_does_not_prune(tmp_path: Path, monkeypatch) -> None:
    now = datetime(2026, 9, 3, 14, 0, tzinfo=_local_tz())
    monkeypatch.setattr(vod_archive.dt_util, "now", lambda: now)
    _prepare_root(tmp_path)
    old = _seed_archive(tmp_path, "front_door", "2026-01-01", ["old.mp4"])
    api = _api([])
    archiver = VodArchiver(_hass(), api, root=tmp_path, retention_days=30, stream="main")

    await archiver.async_sync(recent_only=True)

    assert api.request_vod_files.call_count == 1
    assert api.request_vod_files.call_args.args[1] == datetime(2026, 9, 3, 0, 0, tzinfo=_local_tz())
    assert (old / "old.mp4").exists()

    await archiver.async_sync()  # a full pass still covers the window and prunes

    assert api.request_vod_files.call_count == 1 + 31
    assert not (old / "old.mp4").exists()


def test_existing_files_checks_each_day_folder_once(tmp_path: Path) -> None:
    day = tmp_path / "front_door" / "2026-09-01"
    day.mkdir(parents=True)
    (day / "a.mp4").write_bytes(b"x")
    targets = [day / "a.mp4", day / "b.mp4", tmp_path / "front_door" / "2026-09-02" / "c.mp4"]

    assert _existing_files(targets) == {day / "a.mp4"}


def test_existing_files_cost_does_not_grow_with_the_number_of_days(tmp_path: Path) -> None:
    """Each target is looked at once, not once per day folder (a 365-day
    retention used to take about 30 s)."""
    reads = 0

    class _CountingPath(type(tmp_path)):
        @property
        def parent(self):
            nonlocal reads
            reads += 1
            return super().parent

    targets = [_CountingPath(tmp_path / f"2026-09-{day:02}" / f"{n}.mp4") for day in range(1, 31) for n in range(10)]
    for folder in {target.parent for target in targets}:
        folder.mkdir()
    targets[0].touch()
    reads = 0

    assert _existing_files(targets) == {targets[0]}
    assert reads <= 2 * len(targets)


async def test_sync_channel_checks_existence_in_one_executor_job(tmp_path: Path) -> None:
    _prepare_root(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    vods = [_vod_file(now - timedelta(hours=h, minutes=1), now - timedelta(hours=h)) for h in (2, 3, 4)]
    hass = _hass()
    archiver = VodArchiver(hass, _api(vods), root=tmp_path, retention_days=7, stream="main")

    await archiver._async_sync_channel(0, now - timedelta(days=1), now)

    funcs = [call.args[0] for call in hass.async_add_executor_job.await_args_list]
    assert funcs.count(_existing_files) == 1
