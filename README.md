# Reolink Manager

Custom Home Assistant integration that adds two things the official
[`reolink`](https://www.home-assistant.io/integrations/reolink/) integration
doesn't provide:

1. **Per-trigger recording-schedule switches** (motion / person / vehicle /
   animal / ...), where the official integration only has one global
   `switch.<camera>_record`.
2. **A local recording archive** - a background task that downloads the
   camera's recordings to a disk you choose and keeps the last N days, so
   playback is fast instead of streaming slowly from the camera.

Neither opens its own connection to the camera: both reuse the connection the
official integration already holds.

## Why this exists

The official integration's `switch.record` only flips one flag: whether the
camera's recording schedule (whatever it is) runs at all. It never touches
*which* trigger types (motion, AI person, AI vehicle, AI animal, continuous...)
are scheduled to record. That per-trigger schedule is configured on the
camera/NVR itself (or in the Reolink app), not from Home Assistant.

Reolink's HTTP API *does* support reading and writing that schedule
(`GetRecV20`/`SetRecV20`, documented in Reolink's *Camera HTTP API User
Guide*, available from Reolink support),
and the `reolink_aio` library HA already depends on caches the raw schedule
table - it just never parses or exposes it. Reolink Manager reuses that cache
and that connection directly, so you get toggles like *"Animal recording"* or
*"Person recording"* per camera, without opening a second connection to it.

## How it works

Reolink Manager has no config of its own beyond "which Reolink entry to
manage" - picked once in its config flow. At setup it:

1. Looks up the official Reolink config entry the user selected.
2. Reaches into its already-running `ReolinkHost`
   (`entry.runtime_data.host`) and grabs the underlying `reolink_aio`
   `Host.api` object - the *same* live connection the official integration
   uses, not a new one. (Reolink cameras support a limited number of
   simultaneous connections; a second connection from a naive custom
   integration is exactly the kind of thing that causes drops.)
3. For each channel, reads the cached `Rec.schedule.table` bitstring
   (one character per hour, 7 days x 24h) and creates one switch per trigger
   key actually present for that camera/firmware (`MD`, `AI_PEOPLE`,
   `AI_VEHICLE`, `AI_ANIMAL`, `TIMING`, ...).
4. Turning a switch off clears that trigger's entire weekly bitstring and
   sends it back via `SetRecV20`/`SetRec`. Turning it on puts back the custom
   schedule it had before (say, 08:00-20:00 set in the Reolink app), which is
   remembered across restarts, or a full week if it had none. Turning on a
   trigger that is already on changes nothing. Only the schedule table is
   sent: the global recording switch (`switch.<camera>_record`) is left as it
   is, so turning one trigger on or off never re-enables recording overall.
   The schedule is read from the camera again just before, so a change made in
   the Reolink app a moment earlier is kept.

Switches are attached to the *same* Home Assistant device as the camera's own
Reolink entities (matching the official integration's device-identifier
scheme), so they show up alongside `switch.<camera>_record` rather than under
a separate device.

Their state follows the official integration's own periodic poll: each switch
asks it to include `GetRecV20` for its channel (the official integration
otherwise only polls it while its own `switch.<camera>_record` is enabled), so
a schedule changed from the Reolink app shows up at the next poll, without any
request of Reolink Manager's own.

Reolink Manager also follows the Reolink entry's lifecycle. While that entry is
reloading (after changing its options, a reauthentication...) or unloaded, the
switches are unavailable and any archive pass in progress is stopped; once it is
loaded again, Reolink Manager reloads itself on top of the new connection.

## Recording archive

Playing recordings straight from the camera is slow: they stream over the
camera's own HTTP interface, which isn't built for seeking through days of
footage. The archive keeps a local mirror instead.

Enable it in **Settings > Devices & Services > Reolink Manager > Configure** by
setting an archive folder. There is no separate on/off switch: the archive runs
when a folder is set, and is off when it's left empty. The options are:

| Option | Meaning |
| -- | -- |
| Archive folder | Absolute path, e.g. `/media/reolink` or a folder on an external disk such as `/media/usb/reolink`. Leave empty to disable the archive. Its **parent** must already exist, and the folder itself must be new, empty, or an existing Reolink Manager archive (see [What pruning will and won't touch](#what-pruning-will-and-wont-touch)). |
| Keep downloaded recordings for | Retention in days (default 7). |
| Maximum archive size | In GB (default 0: no limit). Past it, the oldest archived recordings are deleted, even within the retention (see [Limiting the size](#limiting-the-size)). |
| Check for new recordings every | Interval in hours (default 6). |
| Stream to download | `main` (full resolution, large) or `sub` (low resolution, much smaller). |
| Sync immediately when these clear | Optional list of `binary_sensor` entities - typically this camera's own person/animal/vehicle sensors from the Reolink integration. |
| Wait this long after they clear (seconds) | Settle delay before that immediate sync runs (default 60s). |

A pass runs 5 minutes after startup and then on the configured interval; the
`reolink_manager.sync_recordings` service starts one immediately. **Note that
saving the options reloads the entry, which restarts that 5-minute timer** - so
repeatedly tweaking settings can keep postponing the first catch-up. Call the
service if you don't want to wait.

Every periodic (or service-started) pass re-checks the whole retention window,
not just what's new since last time: it lists what the camera holds and
downloads whatever isn't on disk yet, then prunes. So a freshly configured
archive catches up on the last N days on its own.

### Reading the logs

A pass that changed something logs one INFO summary:

```
Archiving 34 recording(s) (1.12 GiB) for E1 Zoom - Salon (channel 0)
Archive pass finished in 96s: 34 downloaded, 0 failed, 12 already archived, 5 pruned (older than 2026-08-29)
```

A pass that found nothing new stays silent at INFO. For the full picture -
per-day listing results, each archived file, and the debounce countdown when a
detection sensor clears - turn on debug:

```yaml
logger:
  logs:
    custom_components.reolink_manager: debug
```

### Keeping an eye on it

With an archive folder set, the camera's device page gets three diagnostic
sensors:

| Sensor | Meaning |
| -- | -- |
| Last complete archive pass | When a pass last went to its end, with the camera and the disk available throughout. If it gets older than your interval, something is wrong. |
| Recordings not archived | How many recordings failed to download and are still to be retried. |
| Archive size | Space used by the archived recordings. |

They keep their last value when the camera or the disk goes away, and across
restarts (if Home Assistant starts while the camera is offline, they are
unavailable until the Reolink integration connects to it). Three problems that
need you also show up under **Settings > System > Repairs**, and go away by
themselves once solved: the archive folder is unavailable (disk not
mounted...), the disk is full or read-only, or the camera has no HTTP access.

### Syncing right after a detection

The periodic interval alone means a new recording can sit unarchived for up to
that whole interval. To pick it up sooner, pick the detection sensors under
**"Sync immediately when these clear"** - e.g.
`binary_sensor.e1_zoom_bureau_animal_domestique`. This is additional to the
periodic schedule, not a replacement for it. Such a detection-triggered sync
only lists *today's* recordings (and yesterday's too during the first hour
after midnight) and doesn't prune: the recording that just finished is
recent, and re-listing the whole retention window on every detection would
cost one camera request per day of retention and per channel each time.

The trigger fires on the sensor's 1 -> 0 transition (detected -> clear), not on
0 -> 1, because the recording isn't finished - and so isn't listed by the
camera yet - until the detection *ends*. Even then, the camera needs a moment
to close and finalize the file, which is what the settle delay is for: it's
the wait between the sensor clearing and the sync actually starting. If the
delay is too short, the sync simply won't find the file yet and it gets picked
up by the next periodic or triggered sync instead - nothing is lost, but if
it happens often, increase the delay.

All watched entities share a single debounce: if a second one clears while the
first is still waiting out its delay (e.g. "person" and "animal" both fire a
few seconds apart for one event), the wait restarts from the second instead of
firing twice. A sensor that starts up as `unknown`/`unavailable` and settles to
`off` doesn't trigger anything - only settling *from `on`* counts, since
nothing was actually just detected in the other case.

A detection that ends while an archive pass is already running is not lost: a
short pass over today's recordings runs as soon as the current one finishes.

Layout on disk:

```
<archive folder>/
  .reolink_manager_archive          <- marker file, see below
  front_door/
    2026-09-01/
      143005-143100_Motion_Animal_Person.mp4
```

Each channel has its own folder, named after the camera. When several channels
share a name - both lenses of a dual lens camera do - the first keeps the plain
name and the others get their channel number appended (`front_door_ch1`).

Triggers are listed in the same order Reolink's own recording browser shows
them (`Motion Animal Person`), so an archived filename reads like the entry it
came from.

Names are derived from each recording's own start/end time and triggers. Only
the day folder and the times decide whether a recording is already archived:
the camera doesn't always report the same triggers for the same recording.
Downloads land on a `.part` file and are
renamed only once complete and size-checked, so an interrupted run never leaves
a truncated file that looks finished. A download the camera does not start
within 60 s, that stalls for 60 s between two chunks, or that takes more than
3 hours in total is abandoned (its `.part` file deleted) and retried on the
next pass, so one stuck recording can't block the archive.

A pass is cut short, with one ERROR, when going on is pointless: the camera
did not answer three times in a row, or the disk is full or read-only.
Expired recordings are still pruned, and the next pass picks up the rest.

### What pruning will and won't touch

The retention and the maximum size delete **archived copies only**. Nothing is
ever deleted from the camera. Because the archive folder is a path you supply - quite possibly an
external disk holding other data - the archive is deliberately careful about
where it writes and what it deletes.

The `.reolink_manager_archive` marker file is only ever written into a folder
that the archive has just created or that is **empty**. A folder that already
holds files but no marker is refused - by the options form, and again by every
pass, which then logs an ERROR and does nothing (no download, no pruning). So
point the archive at a dedicated sub-folder (`/media/usb/reolink`), not at the
root of a disk: a freshly formatted ext4 disk already holds `lost+found`.

Only the archive folder itself is ever created, never its parents. If the disk
it lives on is unmounted, its mount point is still there but the folder is
not: every pass then logs an ERROR and stops, instead of rebuilding the tree
(and downloading gigabytes) on the system disk underneath the mount point. A
disk that disappears in the middle of a pass aborts that pass the same way.

Pruning itself:

* refuses to run at all unless the marker file is present at the root, so it
  can only act on a tree this integration created;
* only descends into `<camera>/<YYYY-MM-DD>/` directories whose name really
  parses as a date;
* only deletes `.mp4` files and interrupted `.part` downloads, leaving every
  other file alone;
* removes an emptied date directory, but gives up silently if it still holds
  anything else.

Ages come from the date directory (the recording's start date), not file
mtimes, which would reflect download time instead.

### Limiting the size

With a maximum size, the archive holds the most recent recordings that fit,
all channels together, and never anything older than the retention. When a new
recording doesn't fit, the oldest archived ones are deleted to make room.
Recordings still on the camera but too old to fit are not downloaded.

- The limit covers this archive only, not the rest of the disk. Set it below
  the disk's capacity, and remember that each Reolink Manager entry has its own.
- The new recording is completely downloaded before older ones are deleted, so
  the archive can briefly exceed the limit by one recording.
- Downloads run most recent first instead of oldest first.

### First run

The first pass downloads the whole retention window, which on a busy camera at
`main` resolution can be tens of gigabytes over a slow HTTP interface. Downloads
run strictly one at a time (they share the camera's single connection) and
oldest-first, so an interrupted run makes deterministic progress. The planned
count and total size are logged at INFO before it starts - worth watching the
log on the first pass, and worth considering `sub` if you only need a quick
visual record.

## Requirements

- The official **Reolink** integration, already set up and connected to your
  camera or NVR.
- Your camera/firmware must support `GetRecV20`/`SetRecV20` and must report a
  per-trigger schedule table. If it doesn't, or only exposes trigger types you
  don't care about, no switches (or fewer than expected) are created - check
  the `custom_components.reolink_manager` debug log.
- For the archive: HTTP or HTTPS enabled on the camera (recordings can't be
  downloaded from a camera that only speaks Reolink's own Baichuan protocol),
  enough free space for the retention window, and a path Home
  Assistant can write to (inside a container, the disk has to be mounted into
  it).

## Installation

1. Copy `custom_components/reolink_manager` into your Home Assistant
   `config/custom_components/` directory (or install via HACS as a custom
   repository).
2. Restart Home Assistant.
3. Settings > Devices & Services > Add Integration > **Reolink Manager**, and
   pick the Reolink entry to manage.
4. Optionally **Configure** it to enable the recording archive.

## Multiple cameras

Already supported, no extra setup beyond repeating the steps above: add one
Reolink Manager entry per Reolink integration entry (entries already managed
aren't offered again in the picker), and each entry runs its own switches,
archive, and triggers independently. Two cameras means two Reolink Manager
entries, each pointed at its own Reolink entry and, if you want the archive,
its own folder and its own detection sensors selected in "Sync immediately
when these clear."

An NVR whose channels all live under a single Reolink entry is handled by that
one Reolink Manager entry instead - switches and the archive both iterate over
every channel it exposes.

## Reporting a problem

On **Settings > Devices & services > Reolink Manager**, open the menu of the
entry and choose **Download diagnostics**, then attach the file to your
[issue](https://github.com/Gamso/reolink_manager/issues). It holds the versions,
the camera model and firmware, a summary of the recording schedules, your
archive options and the outcome of the last pass. It never holds passwords,
network addresses, the camera's UID or MAC address, or the names of your cameras
and entities. The path of the archive folder is included.

## Development

See [`.devcontainer/README.md`](.devcontainer/README.md) for the VS Code
devcontainer setup. The automated tests (`pytest`, see `requirements_test.txt`)
run the integration inside a test Home Assistant against a faked official
Reolink entry; CI also runs flake8, hassfest and the HACS validation. There is
no simulated camera, so manual end-to-end testing needs a real Reolink camera
or NVR reachable from the container.

## License

[MIT](LICENSE)
