"""Download Reolink recordings to a local archive and prune old copies.

Playing recordings straight from the camera is slow (they stream over the
camera's own HTTP interface, which is not built for seeking through days of
footage). This module keeps a local mirror instead: a periodic pass lists the
recordings the camera holds for the retention window, downloads the ones not
already on disk, and deletes archived copies that have aged out.

Everything goes through the `reolink_aio` `Host` the official integration
already owns (see __init__.py), so the archive shares the camera's single
connection rather than opening a competing one. Downloads therefore run
strictly one at a time.

Pruning only ever touches this integration's own archive tree, and only when
the marker file it writes at the root is present - see `_prune_archive`. It
never deletes anything from the camera itself.
"""
from __future__ import annotations

import asyncio
import bisect
import contextlib
import errno
import logging
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from typing import Any, NamedTuple

import aiohttp
from reolink_aio.exceptions import CredentialsInvalidError, LoginError, ReolinkConnectionError

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.util import dt as dt_util, slugify

from .const import (
    ARCHIVE_MARKER_FILENAME,
    PROBLEM_CAMERA_UNREACHABLE,
    PROBLEM_DISK_FULL,
    PROBLEM_DISK_UNAVAILABLE,
    PROBLEM_NO_HTTP,
)

_LOGGER = logging.getLogger(__name__)

DATE_DIR_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
# Storage mount prefix of an absolute recording path, e.g. "/mnt/sda/".
MOUNT_PREFIX_PATTERN = re.compile(r"/mnt/[^/]+/")
DOWNLOAD_CHUNK_SIZE = 1024 * 1024
BYTES_PER_GIB = 1024**3
BYTES_PER_GB = 10**9

# Download timeouts. Without them a camera that stops sending in the middle
# of a file leaves the pass waiting forever, and since overlapping passes are
# skipped, the archive silently stops until Home Assistant restarts.
# - starting a download (the camera answering the request at all);
DOWNLOAD_START_TIMEOUT_SECONDS = 60
# - the gap between two chunks of one download (a stalled stream);
DOWNLOAD_CHUNK_TIMEOUT_SECONDS = 60
# - one whole file, however steadily it trickles in: generous enough for a
#   large main-stream recording over the camera's slow HTTP interface.
DOWNLOAD_FILE_TIMEOUT_SECONDS = 3 * 60 * 60

# Errors that say the camera cannot be reached at all, as opposed to a problem
# with one recording. TimeoutError covers reolink_aio's ReolinkTimeoutError and
# the timeouts above.
UNREACHABLE_ERRORS = (
    CredentialsInvalidError,
    LoginError,
    ReolinkConnectionError,
    TimeoutError,
    aiohttp.ClientConnectionError,
)
# This many of them in a row end the pass. Carrying on would spend up to a
# minute on each remaining recording. One answer from the camera (a listing, a
# download that starts, even an error about a recording) starts the count
# again, so recordings that always stall can't keep newer ones from being
# archived.
MAX_UNREACHABLE_ERRORS = 3
# No later recording can be written either.
DISK_FULL_ERRNOS = {errno.ENOSPC, errno.EDQUOT, errno.EROFS}

# A recording whose end time is this recent may still be being written by the
# camera. Downloading it now would store a truncated file under its final
# name, and the existence check would never re-fetch it; leave it for the next
# pass instead.
STILL_RECORDING_MARGIN = timedelta(minutes=2)

# A detection-triggered pass only lists today's recordings - the one that just
# finished is there - instead of the whole retention window, which would cost
# one Search request per day of retention and per channel after every
# detection. Within this long after midnight it lists yesterday too, so a
# recording that ended just before midnight is not left to the next full pass.
RECENT_SYNC_MIDNIGHT_MARGIN = timedelta(hours=1)

# Downloads land on `<name>.mp4.part` and are renamed only once complete, so an
# interrupted run never leaves a short file that looks like a finished one.
PART_SUFFIX = ".part"

MARKER_CONTENT = (
    "This directory is a Reolink Manager recording archive.\n"
    "Files under <camera>/<YYYY-MM-DD>/ are managed (and pruned after the\n"
    "configured retention window) by the reolink_manager Home Assistant\n"
    "integration. Deleting this marker file disables pruning.\n"
)


class ArchiveRootError(OSError):
    """The archive root is unusable, and using it anyway could cause damage."""


def _prepare_root(root: Path) -> None:
    """Create the archive root and its marker file. Blocking; run in an executor.

    Two safety rules, both raising `ArchiveRootError` instead of going ahead:

    * the root's parent must already exist, and only the root itself is ever
      created (never its ancestors): when an external disk is unmounted, its
      mount point is still there but the archive folder on it is not, and
      recreating it would silently fill the system disk (an SD card on a Pi
      or HA Green) with a tree that pruning would then refuse to touch;
    * the marker that authorises pruning is only written into a folder this
      call just created, or one that is empty. A pre-existing folder holding
      someone else's `<name>/<YYYY-MM-DD>/*.mp4` files (another exporter, a
      NAS share) would otherwise be marked as ours and pruned.
    """
    if not root.parent.is_dir():
        raise ArchiveRootError(
            f"its parent folder {root.parent} does not exist (is the disk mounted?)"
        )
    root.mkdir(exist_ok=True)
    if not root.is_dir():
        raise ArchiveRootError(f"{root} is not a folder")

    marker = root / ARCHIVE_MARKER_FILENAME
    if marker.exists():
        return
    if any(root.iterdir()):
        raise ArchiveRootError(
            f"{root} already holds files but no {ARCHIVE_MARKER_FILENAME} marker, so "
            "it is not a Reolink Manager archive; pick an empty or new folder"
        )
    marker.write_text(MARKER_CONTENT, encoding="utf-8")


def _iter_day_dirs(root: Path) -> Iterator[tuple[date, Path]]:
    """Yield the `<camera>/<YYYY-MM-DD>/` folders of the archive. Blocking."""
    for camera_dir in root.iterdir():
        if not camera_dir.is_dir():
            continue
        for date_dir in camera_dir.iterdir():
            if not date_dir.is_dir() or not DATE_DIR_PATTERN.fullmatch(date_dir.name):
                continue
            try:
                yield date.fromisoformat(date_dir.name), date_dir
            except ValueError:
                continue


class _ArchivedFile(NamedTuple):
    """One archived recording. Sorts oldest first."""

    # Day folder and start time, e.g. "2026-09-01/143005".
    age_key: str
    size: int
    path: Path


def _age_key(path: Path) -> str:
    """Return the sort key of a recording archived at *path*."""
    return f"{path.parent.name}/{path.name[:6]}"


class _ArchiveIndex:
    """The archived recordings and their total size, kept up to date in memory.

    Also decides which recordings stay when the archive has a maximum size
    (*max_bytes*, 0 for none): always the most recent ones. Room is only ever
    made by giving up recordings older than the one it is for, so what was
    deleted is not downloaded again only to be deleted once more.
    """

    def __init__(self, files: list[_ArchivedFile], max_bytes: int = 0) -> None:
        self._files = sorted(files)
        self._max_bytes = max_bytes
        self.size = sum(file.size for file in files)

    def add(self, path: Path, size: int) -> None:
        """Record a newly archived file."""
        bisect.insort(self._files, _ArchivedFile(_age_key(path), size, path))
        self.size += size

    def has_room_for(self, path: Path, size: int) -> bool:
        """Return True if a recording fits, giving up older ones if need be."""
        if not self._max_bytes:
            return True
        excess = self.size + size - self._max_bytes
        key = _age_key(path)
        for file in self._files:
            if excess <= 0 or file.age_key >= key:
                break
            excess -= file.size
        return excess <= 0

    def pop_excess(self) -> list[Path]:
        """Drop the oldest recordings over the limit; returns the files to delete."""
        count = 0
        while self._max_bytes and self.size > self._max_bytes and count < len(self._files):
            self.size -= self._files[count].size
            count += 1
        if not count:
            return []
        excess, self._files = self._files[:count], self._files[count:]
        return [file.path for file in excess]

    @property
    def average_size(self) -> int:
        """Return what to expect of a recording whose size the camera doesn't report."""
        return self.size // len(self._files) if self._files else 0

    def select(self, recordings: list[tuple[Path, int]]) -> list[Path]:
        """Return which *recordings* (path, size) to download, most recent first.

        Stops at the first one that doesn't fit: a smaller, older one may, but
        would be given up for it on the next pass.
        """
        trial = _ArchiveIndex(self._files, self._max_bytes)
        selected: list[Path] = []
        for path, size in sorted(recordings, key=lambda item: _age_key(item[0]), reverse=True):
            size = size or self.average_size
            if not trial.has_room_for(path, size):
                break
            trial.add(path, size)
            trial.pop_excess()
            selected.append(path)
        return selected


def _scan_archive(root: Path) -> list[_ArchivedFile]:
    """Return every archived recording. Blocking; run in an executor."""
    files = []
    for _, date_dir in _iter_day_dirs(root):
        with os.scandir(date_dir) as entries:
            for entry in entries:
                if entry.name.endswith(".mp4") and entry.is_file():
                    path = date_dir / entry.name
                    files.append(_ArchivedFile(_age_key(path), entry.stat().st_size, path))
    return files


def _delete_recordings(root: Path, paths: list[Path]) -> None:
    """Delete archived recordings, and day folders left empty. Blocking; run in an executor.

    Like pruning, only in a tree that still carries the archive marker. One
    that cannot be deleted doesn't keep the others; the error is raised after.
    """
    if not (root / ARCHIVE_MARKER_FILENAME).exists():
        raise ArchiveRootError(f"{root} is no longer available (marker file missing)")
    error: OSError | None = None
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as err:
            error = error or err
    for day_dir in {path.parent for path in paths}:
        with contextlib.suppress(OSError):
            day_dir.rmdir()
    if error is not None:
        raise error


def _prune_archive(root: Path, cutoff: date) -> int:
    """Delete archived recordings from before *cutoff*. Blocking; run in an executor.

    Deliberately narrow, because the archive root is a user-supplied path that
    may well be an external disk holding other data:

    * refuses to do anything unless the marker file written by `_prepare_root`
      is present - and that marker is only ever written into a folder that
      was new or empty - so it can only run against a tree this integration
      made;
    * only descends into `<camera>/<YYYY-MM-DD>/` directories, and only ones
      whose name really parses as a date;
    * only unlinks `.mp4` files and interrupted `.part` downloads, leaving any
      other file untouched;
    * removes an emptied date directory but gives up silently when it still
      holds something, rather than forcing it.

    Ages are taken from the date directory (the recording's own start date),
    not file mtimes, which would reflect download time instead.
    """
    if not (root / ARCHIVE_MARKER_FILENAME).exists():
        _LOGGER.warning(
            "Not pruning %s: marker file %s is missing, so this directory is not a "
            "Reolink Manager archive (or the marker was removed)",
            root,
            ARCHIVE_MARKER_FILENAME,
        )
        return 0

    removed = 0
    for dir_date, date_dir in _iter_day_dirs(root):
        if dir_date >= cutoff:
            continue

        for entry in date_dir.iterdir():
            if not entry.is_file():
                continue
            if entry.suffix != ".mp4" and not entry.name.endswith(PART_SUFFIX):
                continue
            entry.unlink()
            removed += 1

        try:
            date_dir.rmdir()
        except OSError:
            # Still holds files we don't manage; leave the directory alone.
            pass

    return removed


def _trigger_slug(vod_file: Any) -> str:
    """Return a filename-safe description of what triggered a recording.

    Iterating a `Flag` composite yields its members in the order they're
    *defined* in the enum, not alphabetically - for reolink_aio's
    `VOD_trigger` that happens to be the same order Reolink's own recording
    browser lists them in (e.g. "Motion Animal Person"). Keeping that order
    (previously this sorted alphabetically) and title-casing each name makes
    an archived filename read the same way as the entry it came from.
    """
    try:
        names = [flag.name.title() for flag in vod_file.triggers if flag.name]
    except TypeError:
        return "Unknown"
    return "_".join(names) or "Unknown"


def _target_path(root: Path, camera_dir: str, vod_file: Any) -> Path:
    """Return where a recording is archived.

    The name is derived from the recording's own start/end time and triggers
    rather than the camera's filename, which varies by model and is sometimes
    just a bare timestamp with no extension. Only the day folder and the times
    identify the recording (see `_recording_id`): the triggers are there for
    the reader, and may differ from one listing to the next.
    """
    start = vod_file.start_time
    name = f"{start:%H%M%S}-{vod_file.end_time:%H%M%S}_{_trigger_slug(vod_file)}.mp4"
    return root / camera_dir / f"{start:%Y-%m-%d}" / name


def _recording_id(file_name: str) -> str:
    """Return the `HHMMSS-HHMMSS` part of an archived file's name.

    The triggers after it are not stable. reolink_aio gets them from a separate
    Baichuan search, limited to the queried window, and falls back to what the
    file list itself says when that search fails; the two can disagree (the
    file list adds "Timer" for a scheduled recording). Comparing whole names
    would download the same recording again under its other name.
    """
    return file_name.partition("_")[0]


def _download_source(file_name: str) -> str:
    """Return the name the camera's HTTP Download command accepts for a recording.

    Since reolink_aio 0.23 (Home Assistant 2026.12) the recording list comes
    from the Baichuan protocol, which names files by their absolute path on
    the camera's storage ("/mnt/sda/Mp4Record/2026-12-04/RecM0A_....mp4").
    The HTTP Download command only knows the path relative to that storage
    ("Mp4Record/2026-12-04/RecM0A_....mp4", what the HTTP Search returned)
    and answers 404 to the absolute one, so strip the mount prefix.
    """
    if match := MOUNT_PREFIX_PATTERN.match(file_name):
        return file_name[match.end():]
    return file_name


def _is_still_recording(end_time: datetime, now: datetime) -> bool:
    """Return True when a recording looks like the camera is still writing it."""
    if end_time.tzinfo is None:
        # The camera reported no timezone; compare in naive local terms, which
        # is what its clock is set to in practice.
        now = now.replace(tzinfo=None)
    return end_time > now - STILL_RECORDING_MARGIN


def _vod_size(vod_file: Any) -> int:
    """Return a recording's size in bytes, or 0 when the camera didn't report one.

    `VOD_file.size` reads a key that isn't present on every model/firmware and
    raises if it's missing. It is only used for a log line and to choose what
    fits under the maximum size, which can do with an estimate, so a missing
    size must not take the whole pass down with it.
    """
    try:
        return int(vod_file.size)
    except (KeyError, TypeError, ValueError):
        return 0


@dataclass
class _SyncStats:
    """What one archive pass (or one channel of it) actually did."""

    downloaded: int = 0
    failed: int = 0
    already_archived: int = 0
    unlisted_days: int = 0

    def add(self, other: _SyncStats) -> None:
        self.downloaded += other.downloaded
        self.failed += other.failed
        self.already_archived += other.already_archived
        self.unlisted_days += other.unlisted_days


@dataclass
class ArchiveStatus:
    """How the archive is doing, as of the last pass."""

    # End of the last pass that reached the camera and the disk throughout.
    last_complete_pass: datetime | None = None
    # Recordings that could not be archived and are still to be retried.
    failed_recordings: int | None = None
    size_bytes: int | None = None
    # One of the PROBLEM_* constants, and what exactly was reported.
    problem: str | None = None
    problem_detail: str = ""


class VodArchiver:
    """Mirrors a camera's recordings into a local directory."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: Any,
        *,
        root: Path,
        retention_days: int,
        stream: str,
        max_bytes: int = 0,
    ) -> None:
        self._hass = hass
        self._api = api
        self._root = root
        self._retention_days = retention_days
        # Why the pass in progress is being cut short, if it is.
        self._stop_reason: str | None = None
        self._stop_problem: str | None = None
        self._unreachable_errors = 0
        self.status = ArchiveStatus()
        self._listeners: list[CALLBACK_TYPE] = []
        self._max_bytes = max_bytes
        # Built by the first pass, and again by every full one.
        self._index: _ArchiveIndex | None = None
        # Recordings deleted by the current pass to stay under the maximum size.
        self._deleted_over_limit = 0
        # Recordings that failed, by day folder and times, until archived.
        self._failed: set[tuple[Path, str]] = set()
        self._no_http_warned = False
        self._stream = stream
        self._running = False
        self._recent_sync_queued = False

    @property
    def running(self) -> bool:
        """Return True while an archive pass is in progress."""
        return self._running

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> Callable[[], None]:
        """Call *listener* after every pass; returns a function to stop that."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            self._listeners.remove(listener)

        return _remove

    @callback
    def _async_finish_pass(self, problem: str | None, detail: str = "", *, complete: bool = False) -> None:
        """Publish the outcome of a pass."""
        previous = self.status
        self.status = ArchiveStatus(
            last_complete_pass=dt_util.utcnow() if complete else previous.last_complete_pass,
            failed_recordings=len(self._failed),
            size_bytes=self._index.size if self._index is not None else previous.size_bytes,
            problem=problem,
            problem_detail=detail,
        )
        for listener in list(self._listeners):
            listener()

    def queue_recent_sync(self) -> None:
        """Run a `recent_only` pass right after the one in progress.

        For a detection that ends mid-pass: the running pass may have listed
        the camera before that recording existed. However many detections are
        queued, one pass covers them all.
        """
        self._recent_sync_queued = True

    async def async_sync(self, *, recent_only: bool = False) -> None:
        """Run one archive pass, unless one is already in progress.

        Overlapping passes are skipped rather than queued: they would fight
        over the camera's single connection and re-download the same files.

        A full pass (periodic, service) re-checks the whole retention window
        and prunes; a `recent_only` pass (detection trigger) only lists today,
        plus yesterday shortly after midnight, and does not prune.
        """
        if self._running:
            _LOGGER.debug("Archive pass already in progress for %s; skipping", self._root)
            return
        self._running = True
        try:
            await self._async_sync(recent_only)
            while self._recent_sync_queued:
                self._recent_sync_queued = False
                await self._async_sync(recent_only=True)
        finally:
            self._running = False
            self._recent_sync_queued = False

    def _channels_to_sync(self) -> list[int]:
        """Return the channels to archive: none when recordings can't be downloaded.

        reolink_aio only downloads recordings over HTTP(S). A camera reachable
        through Baichuan alone still lists them, and every download would fail.
        """
        if getattr(self._api, "baichuan_only", False) is not True:
            return self._api.stream_channels
        if not self._no_http_warned:
            self._no_http_warned = True
            _LOGGER.warning(
                "Recordings of %s cannot be archived: it has no HTTP(S) access, which "
                "downloading them requires. If the camera supports HTTP or HTTPS, enable it "
                "in its network settings and reload the Reolink integration; otherwise clear "
                "the archive folder in the Reolink Manager options",
                self._api.nvr_name,
            )
        return []

    def _register_failure(self, err: Exception, message: str, *args: Any) -> None:
        """Log a failure, and decide whether going on with the pass makes sense."""
        if isinstance(err, OSError) and err.errno in DISK_FULL_ERRNOS:
            self._stop_reason = f"cannot write to {self._root}: {err.strerror}"
            self._stop_problem = PROBLEM_DISK_FULL
        elif isinstance(err, UNREACHABLE_ERRORS):
            self._unreachable_errors += 1
            if self._unreachable_errors >= MAX_UNREACHABLE_ERRORS:
                self._stop_reason = f"the camera cannot be reached ({err!r})"
                self._stop_problem = PROBLEM_CAMERA_UNREACHABLE
        else:
            # Unexpected, so worth a stack trace.
            self._unreachable_errors = 0
            _LOGGER.error(message, *args, exc_info=err)
            return
        _LOGGER.warning(f"{message}: %r", *args, err)

    async def _async_sync(self, recent_only: bool) -> None:
        self._unreachable_errors = 0
        self._stop_reason = None
        self._stop_problem = None
        self._deleted_over_limit = 0
        try:
            await self._hass.async_add_executor_job(_prepare_root, self._root)
        except OSError as err:
            # An unmounted disk, a foreign non-empty folder, or a permissions
            # / read-only mount problem - worth a clear one-line error instead
            # of a bare stack trace, since this fires on every
            # scheduled/triggered pass until fixed. Nothing is created,
            # downloaded or pruned.
            _LOGGER.error(
                "Skipping archive pass: cannot use %s as the recording archive: %s. "
                "Check that the folder is new or empty (or already a Reolink Manager "
                "archive), that its disk is mounted read-write, and that Home "
                "Assistant can write to it.",
                self._root,
                err,
            )
            self._async_finish_pass(PROBLEM_DISK_UNAVAILABLE, str(err))
            return

        now = dt_util.now()
        window_start = now - timedelta(days=self._retention_days)
        if recent_only:
            window_start = max(window_start, _recent_window_start(now))
        started = monotonic()
        _LOGGER.debug(
            "Archive pass starting: '%s' stream, recordings since %s, into %s",
            self._stream,
            window_start,
            self._root,
        )

        # Pruning comes first, so that on a full disk it makes room for the
        # recordings this very pass is about to download.
        cutoff = (now - timedelta(days=self._retention_days)).date()
        removed = 0
        try:
            if not recent_only:
                removed = await self._hass.async_add_executor_job(_prune_archive, self._root, cutoff)
        except OSError as err:
            _LOGGER.error("Could not prune the archive in %s: %s", self._root, err)
        try:
            if not recent_only or self._index is None:
                files = await self._hass.async_add_executor_job(_scan_archive, self._root)
                self._index = _ArchiveIndex(files, self._max_bytes)
                await self._async_enforce_limit()  # it may have been lowered
        except OSError as err:
            _LOGGER.error("Could not measure the archive in %s, or bring it under its maximum size: %s", self._root, err)
            if self._max_bytes and self._index is None:
                # Without knowing its size, downloading could fill the disk.
                self._async_finish_pass(PROBLEM_DISK_UNAVAILABLE, str(err))
                return

        # A full pass looks at every recording again, so it starts a new list
        # of failures; if it is cut short, the old ones are still to be retried.
        earlier_failures = self._failed
        if not recent_only:
            self._failed = set()

        stats = _SyncStats()
        try:
            for channel in self._channels_to_sync():
                stats.add(await self._async_sync_channel(channel, window_start, now))
                if self._stop_reason:
                    break
        except ArchiveRootError as err:
            # The archive vanished mid-pass (disk unmounted, marker deleted):
            # stop instead of recreating it somewhere it does not belong.
            _LOGGER.error("Aborting archive pass for %s: %s", self._root, err)
            self._failed |= earlier_failures
            self._async_finish_pass(PROBLEM_DISK_UNAVAILABLE, str(err))
            return

        if self._stop_reason:
            _LOGGER.error(
                "Archive pass cut short, %s. Whatever is missing is retried on the next pass",
                self._stop_reason,
            )
            self._failed |= earlier_failures

        # An uneventful pass (nothing new, nothing pruned) is the normal case
        # every few hours, so it stays at debug; anything that actually changed
        # the archive - or failed to - is worth seeing without turning debug on.
        summary = (
            "Archive pass finished in %.0fs: %d downloaded, %d failed, "
            "%d already archived, %d pruned (older than %s)"
        )
        args = (
            monotonic() - started,
            stats.downloaded,
            stats.failed,
            stats.already_archived,
            removed,
            cutoff,
        )
        if stats.downloaded or stats.failed or removed:
            _LOGGER.info(summary, *args)
        else:
            _LOGGER.debug(summary, *args)

        if self._deleted_over_limit:
            _LOGGER.info(
                "Deleted the %d oldest recording(s) from %s to stay under %d GB",
                self._deleted_over_limit,
                self._root,
                self._max_bytes // BYTES_PER_GB,
            )

        problem, detail = self._stop_problem, self._stop_reason or ""
        if self._no_http_warned:
            problem = PROBLEM_NO_HTTP
        elif problem is None and recent_only and not stats.downloaded and self.status.problem == PROBLEM_DISK_FULL:
            # Nothing was written, so nothing says the disk is fine again.
            problem, detail = self.status.problem, self.status.problem_detail
        self._async_finish_pass(problem, detail, complete=problem is None and not stats.unlisted_days)

    async def _async_list_vod_files(
        self, channel: int, start: datetime, end: datetime, camera_name: str, stats: _SyncStats | None = None
    ) -> list[Any]:
        """List every recording in [start, end], one calendar day at a time.

        Days that could not be listed are counted in *stats*.

        The camera's Search command silently caps how many entries it returns
        per call - there's no truncation flag to detect, it just drops the
        rest. A single request spanning the whole retention window returns
        only a handful of files on a busy camera, most of the day quietly
        missing. Splitting into one request per calendar day (matching what
        Reolink's own recording browser does) keeps each request's result
        count low enough that the cap is never hit in practice.
        """
        all_files: list[Any] = []
        day_start = start
        while day_start.date() <= end.date():
            day_end = min(end, datetime.combine(day_start.date(), time.max, tzinfo=day_start.tzinfo))
            try:
                _, day_files = await self._api.request_vod_files(
                    channel, day_start, day_end, stream=self._stream
                )
            except Exception as err:  # pylint: disable=broad-exception-caught
                if stats is not None:
                    stats.unlisted_days += 1
                self._register_failure(
                    err,
                    "Could not list recordings for %s (channel %s) on %s",
                    camera_name,
                    channel,
                    day_start.date(),
                )
                if self._stop_reason:
                    break
            else:
                self._unreachable_errors = 0
                all_files.extend(day_files)
            day_start = datetime.combine(
                day_start.date() + timedelta(days=1), time.min, tzinfo=day_start.tzinfo
            )
        return all_files

    def _camera_dir(self, channel: int) -> str:
        """Return the folder *channel* is archived in, one per channel.

        Both lenses of a dual lens camera have the same name, and nothing stops
        two NVR channels from sharing one. In a common folder, a recording of
        the second would pass for an already archived one of the first whenever
        their times match, so only the lowest channel gets the plain name.
        """
        camera_dir = slugify(self._api.camera_name(channel)) or f"channel_{channel}"
        for other in self._api.stream_channels:
            if other < channel and slugify(self._api.camera_name(other)) == camera_dir:
                return f"{camera_dir}_ch{channel}"
        return camera_dir

    async def _async_sync_channel(
        self, channel: int, start: datetime, now: datetime
    ) -> _SyncStats:
        """Download every not-yet-archived recording for one channel."""
        camera_name = self._api.camera_name(channel)
        camera_dir = self._camera_dir(channel)
        stats = _SyncStats()

        vod_files = await self._async_list_vod_files(channel, start, now, camera_name, stats)
        if self._stop_reason:
            return stats

        # One per recording, because one that spans midnight is returned by
        # both days' searches (the camera's Search matches any recording
        # overlapping the window, not only ones starting inside it) and would
        # otherwise be downloaded twice.
        candidates: dict[Path, Any] = {}
        seen: set[tuple[Path, str]] = set()
        for vod_file in vod_files:
            if _is_still_recording(vod_file.end_time, now):
                continue
            target = _target_path(self._root, camera_dir, vod_file)
            identity = (target.parent, _recording_id(target.name))
            if identity not in seen:
                seen.add(identity)
                candidates[target] = vod_file

        # One executor job (one listdir per day folder) for the whole channel,
        # rather than one per listed recording.
        existing = await self._hass.async_add_executor_job(_existing_files, list(candidates))
        pending: dict[Path, Any] = {}
        for target, vod_file in candidates.items():
            if target in existing:
                stats.already_archived += 1
            else:
                pending[target] = vod_file

        _LOGGER.debug(
            "%s (channel %s): %d recording(s) listed, %d already archived, %d to download",
            camera_name,
            channel,
            len(vod_files),
            stats.already_archived,
            len(pending),
        )

        if not pending:
            return stats

        if self._max_bytes and self._index is not None:
            # Most recent first: those are the ones that stay, so nothing is
            # downloaded only to be given up for the next one.
            sizes = [(target, _vod_size(vod_file)) for target, vod_file in pending.items()]
            selected = await self._hass.async_add_executor_job(self._index.select, sizes)
            ordered = [(target, pending[target]) for target in selected]
            if left_out := len(pending) - len(ordered):
                _LOGGER.debug(
                    "%s (channel %s): leaving out the %d oldest recording(s), over the archive's maximum size",
                    camera_name,
                    channel,
                    left_out,
                )
            if not ordered:
                return stats
        else:
            # Oldest first, so an interrupted run always makes deterministic
            # progress from the far end of the retention window.
            ordered = sorted(pending.items(), key=lambda item: item[1].start_time)
        total_bytes = sum(_vod_size(vod_file) for _, vod_file in ordered)
        _LOGGER.info(
            "Archiving %d recording(s) (%.2f GiB) for %s (channel %s)",
            len(ordered),
            total_bytes / BYTES_PER_GIB,
            camera_name,
            channel,
        )

        for target, vod_file in ordered:
            if self._index is not None and not self._index.has_room_for(
                target, _vod_size(vod_file) or self._index.average_size
            ):
                # The previous ones turned out bigger than expected.
                break
            identity = (target.parent, _recording_id(target.name))
            if await self._async_download(channel, vod_file, target):
                stats.downloaded += 1
                self._failed.discard(identity)
            else:
                stats.failed += 1
                self._failed.add(identity)
            if self._stop_reason:
                break
        return stats

    async def _async_download(self, channel: int, vod_file: Any, target: Path) -> bool:
        """Download one recording to *target*, via a .part file.

        Returns True when the file landed complete. A failure is logged and
        swallowed rather than raised: one unreadable recording must not stop
        the rest of the pass, and it will be retried on the next one.
        """
        part = target.with_name(target.name + PART_SUFFIX)
        try:
            await self._hass.async_add_executor_job(_make_parent, self._root, target)
        except ArchiveRootError:
            raise
        except OSError as err:
            self._register_failure(err, "Could not create the folder of %s", target)
            return False

        try:
            async with asyncio.timeout(DOWNLOAD_START_TIMEOUT_SECONDS):
                download = await self._api.download_vod(
                    _download_source(vod_file.file_name),
                    start_time=vod_file.start_time_id,
                    end_time=vod_file.end_time_id,
                    channel=channel,
                    stream=self._stream,
                )
        except Exception as err:  # pylint: disable=broad-exception-caught
            self._register_failure(err, "Could not start download of %s", vod_file.file_name)
            return False
        self._unreachable_errors = 0

        try:
            written = await self._async_write(download, part)
        except asyncio.CancelledError:
            # Entry unloaded, or the Reolink host went away: don't leave the
            # unfinished download on the disk until pruning finds it.
            await self._hass.async_add_executor_job(_unlink_quietly, part)
            raise
        except Exception as err:  # pylint: disable=broad-exception-caught
            self._register_failure(err, "Download of %s failed", vod_file.file_name)
            await self._hass.async_add_executor_job(_unlink_quietly, part)
            return False
        finally:
            download.close()

        if download.length and written != download.length:
            _LOGGER.warning(
                "Discarding truncated download of %s: got %d bytes, expected %d",
                vod_file.file_name,
                written,
                download.length,
            )
            await self._hass.async_add_executor_job(_unlink_quietly, part)
            return False

        try:
            await self._hass.async_add_executor_job(part.replace, target)
        except OSError as err:
            self._register_failure(err, "Could not rename %s to its final name", part)
            await self._hass.async_add_executor_job(_unlink_quietly, part)
            return False
        _LOGGER.debug("Archived %s (%d bytes)", target, written)
        if self._index is not None:
            self._index.add(target, written)
            try:
                await self._async_enforce_limit()
            except ArchiveRootError:
                raise
            except OSError as err:
                self._register_failure(err, "Could not delete recordings over the maximum size from %s", self._root)
        return True

    async def _async_enforce_limit(self) -> None:
        """Delete the oldest recordings while the archive is over its maximum size."""
        if self._index is None or not (excess := self._index.pop_excess()):
            return
        self._deleted_over_limit += len(excess)
        await self._hass.async_add_executor_job(_delete_recordings, self._root, excess)

    async def _async_write(self, download: Any, part: Path) -> int:
        """Stream a download to disk, returning the number of bytes written.

        Raises TimeoutError when the camera stalls for longer than
        DOWNLOAD_CHUNK_TIMEOUT_SECONDS between two chunks, or the whole file
        takes longer than DOWNLOAD_FILE_TIMEOUT_SECONDS; the caller then
        discards the .part file and the recording is retried next pass.
        """
        handle = await self._hass.async_add_executor_job(_open_for_write, part)
        written = 0
        chunks = download.stream.iter_chunked(DOWNLOAD_CHUNK_SIZE).__aiter__()
        try:
            async with asyncio.timeout(DOWNLOAD_FILE_TIMEOUT_SECONDS):
                while True:
                    async with asyncio.timeout(DOWNLOAD_CHUNK_TIMEOUT_SECONDS):
                        try:
                            chunk = await anext(chunks)
                        except StopAsyncIteration:
                            break
                    await self._hass.async_add_executor_job(handle.write, chunk)
                    written += len(chunk)
        finally:
            await self._hass.async_add_executor_job(handle.close)
        return written


def _recent_window_start(now: datetime) -> datetime:
    """Return where a detection-triggered pass starts listing."""
    start = dt_util.start_of_local_day(now)
    if now - start < RECENT_SYNC_MIDNIGHT_MARGIN:
        start -= timedelta(days=1)
    return start


def _existing_files(targets: list[Path]) -> set[Path]:
    """Return which of *targets* are already archived. Blocking; run in an executor.

    A recording counts as archived whatever triggers its file is named after.
    Lists each distinct parent folder once instead of stat-ing every file, and
    goes through the targets once: re-scanning them all for every folder takes
    half a minute for a year of recordings.
    """
    by_parent: dict[Path, list[Path]] = {}
    for target in targets:
        by_parent.setdefault(target.parent, []).append(target)

    existing: set[Path] = set()
    for parent, siblings in by_parent.items():
        try:
            archived = {_recording_id(name) for name in os.listdir(parent) if name.endswith(".mp4")}
        except FileNotFoundError:
            continue
        existing.update(target for target in siblings if _recording_id(target.name) in archived)
    return existing


def _make_parent(root: Path, target: Path) -> None:
    """Create *target*'s `<camera>/<date>` folders under *root*. Blocking; run in an executor.

    Only below a root that still carries the archive marker: if the disk was
    unmounted since the pass started, `parents=True` would otherwise rebuild
    the whole tree on the mount point.
    """
    if not (root / ARCHIVE_MARKER_FILENAME).exists():
        raise ArchiveRootError(f"{root} is no longer available (marker file missing)")
    target.parent.mkdir(parents=True, exist_ok=True)


def _open_for_write(path: Path):
    """Blocking; run in an executor."""
    return path.open("wb")


def _unlink_quietly(path: Path) -> None:
    """Best-effort clean-up, never raises OSError. Blocking; run in an executor."""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
