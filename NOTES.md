# FPP v10 Plugin API - Research Notes

This supersedes the earlier `FPP_V10_NOTES.md` draft (written before any of
this was verified against source). Everything below was confirmed by
reading `FalconChristmas/fpp` @ `master` directly (`src/Plugins.cpp`,
`src/playlist/Playlist.cpp`, `scripts/eventScript`, `www/api/openapi.json`)
and the current `fpp-plugin-Template` repo, on 2026-08-05. Original
open questions are answered inline.

## Scheduled shows were invisible to the poll loop (2026-12-04)

Symptom: the poll log never showed a playlist as scheduled, and the outlets only
came on once the playlist actually started (via `currently_playing`), i.e.
arm_lead_seconds did nothing. Confirmed against the user's real `/api/schedule`
(replayed through the old parser): 

- `day` can be a custom day-of-week BITMASK, not just FPP's 0-15 codes: the four
  regular December entries have `day` 75776 / 70656 / 82432 / 65792 =
  `INX_DAY_MASK` (0x10000) + Mon+Wed / Tue+Thu / Sun+Fri / Sat
  (`ScheduleEntry.h`: SUN 0x4000, MON 0x2000, TUE 0x1000, WED 0x0800, THU 0x0400,
  FRI 0x0200, SAT 0x0100). `_day_code_matches` returned False for any code
  >15, so every regular night was never "scheduled".
- `endTime` can be `"24:00:00"` (end of day); `strptime("%H:%M:%S")` raised, the
  entry was skipped with a warning every poll (Dec 24/25/31).
- (Also possible in FPP, not in this user's schedule: symbolic `"SunSet"`
  times + offsets, holiday names for dates, repeats, odd/even days.)

My first diagnosis here was sunrise/sunset and holiday dates - wrong for this
schedule, right about the class of bug: any hand-rolled reading of schedule.json
will miss something FPP's UI can produce.

Fix: stop interpreting the schedule at all. `gc.schedule_occurrences()` asks FPP
for its own resolved occurrences - `GET /api/fppd/schedule/range?start=&end=`
(epoch seconds, FPP 10.0+; response `{"schedule": {"items": [{"playlist",
"startTime", "endTime", "enabled", "overridden", ...}]}}`) - for yesterday
through +8 days, skipping commands, disabled, and `overridden` occurrences,
cached 10 s. Armed-by-schedule, the website's scheduled window, and the next-show
report all read that one list; the day-code / strptime logic
(`_day_code_matches`, `_matching_window`, `_next_occurrence`, ...) is deleted, and
the earlier "day codes 0-15" notes below are history. Unreachable FPP or an
unexpected shape raises, so "couldn't read" stays distinct from "nothing
scheduled". The poll log line now includes `next='<playlist>' @ MM-DD HH:MM`
so a scheduled show is visible in the log.

## callbacks.py must not block fppd: event queue (2026-10-18)

fppd runs a script plugin's callback synchronously and starts a song's
sequence output only after it returns (`PlaylistCallback::run`, `waitpid`).
`callbacks.py` did a website POST (~1.2 s), a localhost `/api/schedule`
lookup, and on playlist start an arm POST to the relay board (3 s timeout
when the board is unreachable) - every song change therefore logged
"Sequence playback cannot keep up with the media; skipping frames", ~40 ms
after the callback returned (FPP 10.2, Pi 5; vcgencmd throttled 0x0, light
output, so not load).

Now `callbacks.py` only appends one JSON line (`action`, playlist `name`,
per-song `note`, `media`, `ts`) to `plugindata/.../events.queue` via
`gc.queue_event()` and exits - no network, no config read, no decisions, and
nothing on stdout. `relay_daemon.py` drains the queue every second in the
poll loop's sleep (`handle_queued_events`): arms on a matching "start", and
keeps only the NEWEST song/stop as the pending website state
(`flush_site`), retried each poll until the POST succeeds. One consumer +
newest-wins is what keeps a "stopped" from overtaking an earlier "playing".
Events older than 5 min (daemon was down) are dropped; arm/disarm still come
from the poll loop regardless. Every HTTP call is also capped at 2 s
(`gc._timeout`), whatever `http_timeout_seconds` says. A rejected design:
a detached `Popen(start_new_session=True)` worker per event - works, but
parallel workers race, so ordering would need extra machinery.

Verify on the Pi: the `[callbacks] queued ... (N ms)` lines in the plugin log
and no "skipping ahead" lines in fppd's log across several song changes.

## Energy cost to the website (2026-10-18)

The mainboard already serves `GET /api/energy/history` (`rateCents`,
`current.totalWh`, up to 24 `history[].totalWh`; no cost field, no auth). The
daemon (`gc.report_energy()`, once per poll) fetches it at most every 60 s,
keeps the last good response in `plugindata/.../energy_cache.json`, and POSTs
to the website only when a value changes (own fields, own throttle - same
pattern as `report_next_show`):
`energyRateCents`, `energyMonth` (YYYY-MM), `energyMonthWh`, `energyMonthCost`,
`energyTotalWh`, `energyTotalCost`. Cost = `Wh / 1000 * rateCents / 100`; total
= current month + every stored month, all priced at today's rate (the board
stores no per-month rate). The cache is also what gets reported while the board
is off, and a failed attempt counts toward the 60 s TTL so a dead board costs
one HTTP timeout a minute rather than one per poll. Skipped: the optional
`/api/events` SSE stream (needs a long-lived connection for something the
cached poll already gives within a minute).

## Website stuck on "playing" after a show ended (2026-10-17)

From the Pi's log: last POST was `playing` (scheduledEnd 18:30) at 18:28:10;
fppd restarted at 18:31:04 and no `stopped` POST ever followed, then the Pi
lost its network (`Errno 101`). `callbacks.py` is one process per event and
never retries, so one lost stop event (fppd restart, failed POST) left the
site on "now playing" indefinitely.

Fix: "what the site was last told" is now persisted in
`plugindata/.../website_last.json` (written only after a successful POST)
instead of module state, and `relay_daemon.py` calls
`gc.clear_stale_playing()` every poll: if FPP is idle but the last report says
"playing", it posts `stopped`, retrying each poll until it succeeds. The 5 s
guard in it avoids clobbering a show that started just after the idle reading.
Bonus: the file-backed throttle finally dedupes FPP's start+playing pair
across processes (the old in-memory one never could).

Also: `notify.py` now logs when an alert is dropped because ntfy is disabled or
has no topic URL (the same log showed "board is not confirmed on" but no
`ntfy alert sent`, i.e. nothing was texted).

## Re-verified against FPP master after an FPP update (2026-10-15)

Re-read `Plugins.cpp`, `eventScript`, `Playlist.cpp`, `PlaylistEntry*.cpp`,
`httpAPI.cpp`, `ScheduleEntry.h`, `openapi.json`: every surface this plugin
uses is unchanged (`callbacks` discovery + `--type playlist --data`,
`currentEntry.note`/`mediaName`, `current_playlist.playlist`, `/api/schedule`
shape + day codes 0-15, `/api/playlists`, `/api/fppd/status`). Behavior
changes worth knowing:
- `callbacks --list` now has a 10 s limit before fppd skips the plugin
  (ours answers instantly).
- `"start"` is now immediately followed by `"playing"` for item 0, so the
  website gets two identical POSTs per show start. Harmless; each callback is
  its own process so there is no cross-event throttle.
- FPP fixed a stray `"playing"` fired right after `"stop"` at show end. Older
  builds sent it with an empty playlist name; with no watched playlists `""`
  matches everything, so the site was left showing "playing". callbacks.py now
  ignores start/playing events with an empty name.

Also fixed in the unreleased upcoming-show reporter: a failed `/api/schedule`
fetch returned `None`, which the daemon reported as "nothing upcoming" and
cleared the site, then re-posted next poll (flip-flop). The fetch error now
propagates and the daemon skips that poll. Every website POST is logged
(`website POST {...}`, API key excluded) so what the site was sent is visible
in `plugin-gfci-relay-control.log`.

## Website reporting for upcoming (not-yet-started) shows (2026-08-16)

Wanted: the website to know about a show before it starts, not just once
it's playing. Nothing fires an event for that - fppd's plugin callback
only fires once playback actually begins - so this has to be
`relay_daemon.py`'s poll loop, the only thing that looks ahead at
`/api/schedule` at all. This reintroduces relay_daemon.py as a second
website-reporting source alongside `callbacks.py`, which the two previous
entries below deliberately avoided - resolved by making the two report
completely disjoint fields (`nextPlaylist`/`nextScheduledStart`/
`nextScheduledEnd` vs. `song`/`status`/`scheduledStart`/`scheduledEnd`),
each with its own throttle state (`_last_next_reported` vs.
`_last_reported`) and its own POST, so neither can clobber the other.

`gfci_common.find_next_scheduled_show(cfg, logger)` scans every
`/api/schedule` entry via a new `_next_occurrence(entry, after,
horizon_days=8)` (separate from `_matching_window()` - that one answers
"is this active right now", this one answers "when does this next start",
which needs to scan forward day-by-day rather than just check
yesterday/today) and returns the entry with the soonest future start -
explicitly excluding whatever's currently active, so it only ever names
something genuinely upcoming. `horizon_days=8` is the minimum that
guarantees a hit for every day-code including `OddDay`/`EvenDay` (day
codes 14/15), which need 2 days' worst case, comfortably inside 8.

`relay_daemon.py`'s `report_upcoming_show()` calls this every poll cycle
(the "fixed interval" the user asked for - report_next_show()'s own
throttle keeps it to one real POST per actual change, not one per poll)
and reports `(None, None, None)` when nothing's upcoming, clearing any
previously-reported show once it starts or is removed from the schedule.

## Website reporting also sends the scheduled start/end (2026-08-16)

Wanted: report the scheduled playlist's start/end time to the website
too, when one applies. `gfci_common.schedule_entry_active()` (used by
relay_daemon.py's arm/disarm decision) only ever returned a bool -
refactored its window-matching logic into `_matching_window()`, returning
the entry's actual `(start_dt, end_dt)` (not expanded by
arm_lead_seconds/disarm_lag_seconds - those change when relays energize,
not the show's advertised time), with `schedule_entry_active()` now a
thin `is not None` wrapper around it so its existing behavior/callers are
unaffected.

Added `gfci_common.find_scheduled_window(cfg, playlist_name, logger)` on
top of that: fetches `/api/schedule` and returns whichever entry matching
`playlist_name` is active right now, or `None` if this playlist isn't
currently being driven by a Scheduler entry at all (started manually, via
a Command/Event, ...) - `report_website_status()` sends `""` for both
`scheduledStart`/`scheduledEnd` in that case.

Called from `callbacks.py`, not `relay_daemon.py` - same reasoning as the
per-song note below: keeping exactly one source reporting website status
avoids two pollers/callbacks racing to set the same throttled fields.
`callbacks.py` already looks up the schedule for nothing else, so this
costs one extra `/api/schedule` fetch per song-change event (a few times
an hour during a show, not a poll-loop, so not a real cost).

## Website reporting moved from relay_daemon.py to callbacks.py, to carry the per-song note (2026-08-15)

Wanted: report a playlist entry's user-set "note" (the per-song label set
in the FPP playlist editor) to the website, not just the raw mp3 filename.
Traced where "note" actually lives: `PlaylistEntryBase::GetConfig()` sets
`result["note"] = m_note`, and `Playlist::GetCurrentEntry()` (called from
`Playlist::GetInfo()` as `result["currentEntry"]`) returns exactly that
entry's `GetConfig()`. `/api/fppd/status` - what `relay_daemon.py` polls
for arm/disarm - is built from the *different* `Playlist::GetCurrentStatus()`
method, which sets flat fields (`current_song`, `current_sequence`, etc.)
and does not include `note` anywhere. So polling can never see it.

The plugin-callback JSON payload `callbacks.py` receives, however, *is*
`Playlist::GetInfo()`'s output (`PluginManager::playlistCallback(GetInfo(),
action, ...)` - confirmed at every call site in `Playlist.cpp`) - it
already carries `currentEntry.note`. Also useful: fppd fires the
`"playing"` action on every song change *within* a playlist, not just once
at playlist start (multiple call sites in `Playlist.cpp` tied to advancing
to a new section item) - so `callbacks.py` naturally gets one event per
song, which is exactly the granularity website reporting needs.

Moved `report_website_status()` calls out of `relay_daemon.py`'s poll loop
entirely and into `callbacks.py`'s `handle_playlist()`: reports
`currentEntry.note` (falling back to `mediaName`/`mediaFilename` when no
note is set) on `"start"`/`"playing"`, and an empty/`"stopped"` report on
`"stop"`. Deliberately not left running in both places - `relay_daemon.py`
only ever had the raw filename available, so both sources reporting on the
same throttled field would have flip-flopped the website between the
accurate label and the worse one every poll interval.

## Plugin Manager "Update" never actually restarted the daemon (found 2026-08-15)

"Update" in the FPP UI correctly recognized new commits were available and
pulled them (confirmed via `scripts/upgrade_plugin`'s server-side `git
fetch`/pull, which self-heals a dirty tree from our own `chmod +x` calls
via `git config core.fileMode false` + a `reset --hard`/`clean -fd`
recovery path if a plain pull fails - see that script's own
"bug-upgrade-silent-noop" comment), but `relay_daemon.py` kept running the
pre-update code regardless. Only a full Uninstall+reinstall fixed it.

Root cause: since this plugin ships no `scripts/fpp_upgrade.sh`,
`upgrade_plugin` falls back to re-running `scripts/fpp_install.sh` after
every pull (confirmed from that script's `post_pull_script` resolution
order). `fpp_install.sh` ended with `systemctl enable --now
gfci-relay-daemon` - but `--now` only *starts* a unit that isn't already
running; on an update, the unit is already active, so it's a no-op there.
`relay_daemon.py` is a long-running process (not re-executed per request
like the PHP pages or `callbacks.py`), so the already-running instance just
kept its old code loaded in memory even though the file on disk was
current. A full Uninstall stops the service explicitly before deleting the
directory, and reinstall starts it fresh - which is why only that combination
ever actually picked up new code.

Fixed: `enable` (register for boot) followed by an unconditional `restart`
(stop-if-running, then start) instead of `enable --now`, so every install
*and* every update leaves a freshly-started process regardless of whether
one was already running.

## Website integration reported the playlist name, not the song (found 2026-08-15)

`relay_daemon.py` was passing `current_playlist_name()`'s result (the
*playlist*, e.g. "Main Show") into `report_website_status()`'s `song`
parameter. `Playlist::GetCurrentStatus()` (see below) actually exposes the
playing media/song's filename as a separate top-level `current_song` field,
sibling to `current_playlist`, not nested under it. `gfci_common.py`'s
single-status-fetch helper was split into `current_status(cfg)` (the raw
`GET /api/fppd/status` response) plus two small extractors -
`current_playlist_name(status)` for arm/disarm matching and
`current_song_name(status)` for what actually gets reported to the
website - both pulled from one fetch rather than two.

## config.json wiped on every plugin update (found 2026-08-10)

`board_host` (and everything else in `config.json`) came back empty after
what should have been an unrelated code update, breaking arm/disarm
entirely (`board_host not configured, cannot arm/disarm relays` in the
log). Root cause: `config.json`/`state.json`/`trips.json` were living
inside the plugin's own directory
(`/home/fpp/media/plugins/gfci-relay-control/`), and per
`PLUGIN_GUIDELINES.md`'s install lifecycle, `scripts/uninstall_plugin` runs
`fpp_uninstall.sh` and then **unconditionally deletes the whole plugin
directory** - which is exactly what happens on every Plugin Manager
update/reinstall, not just a real uninstall. Every push to this repo that
reached the Pi via Plugin Manager was silently destroying the user's
settings.

Fixed by moving all three files to
`<mediadir>/plugindata/gfci-relay-control/` - the location
`PLUGIN_GUIDELINES.md` documents as surviving exactly this
(`gfci_common.py`'s `DATA_DIR`, `gfci_paths.php`'s `gfci_data_dir()`, both
independently computing the same path from `$MEDIADIR`/`getenv('MEDIADIR')`
so there's one place per language, not one per file). `scripts/
fpp_install.sh` migrates any files still sitting in the old plugin-dir
location on first run after this fix (one-time, only fires if the
directory hasn't already been wiped by a reinstall since); `scripts/
fpp_uninstall.sh` deliberately does *not* remove `plugindata/` - that's the
whole point of moving it there, since uninstall normally precedes a
reinstall. This also happens to be a cleaner permission story: the daemon
(systemd, `User=fpp`) and the web pages (also `fpp`, normally) each create
these files themselves as `fpp` on first actual use now, rather than
`fpp_install.sh` pre-seeding a file that might run as root depending on how
the install was triggered - see the entry below for how that class of bug
showed up before this fix existed.

## The old design's `addHookFunction()` / `fpp-plugin.php` does not exist

There is no `addHookFunction()` API and no `PlaylistStarted`/`PlaylistFinished`
hook-name convention anywhere in current FPP. That was never the real
mechanism - not "removed in v10", just not a thing. The real mechanism,
unchanged in shape for a long time and still current in the v10 master
branch, is a **`callbacks` script** in the plugin's root directory:

- File must be named `callbacks` or `callbacks.{sh,pl,php,py}` - fppd's
  `PluginManager::loadUserPlugin()` (`src/Plugins.cpp`) looks for exactly
  that name.
- On load, fppd runs `${FPPDIR}/scripts/eventScript <callbacks-file> --list`
  and reads a comma-separated list of supported event types from stdout
  (we return `playlist,lifecycle`).
- `eventScript` (`scripts/eventScript`) is a tiny dispatcher: it picks the
  interpreter by the callback file's extension (`.py` → `python3`, `.php` →
  `php`, etc.) and `exec`s it with the remaining args - so `callbacks.py`
  receives plain argv, no special FPP-side runtime.
- On a playlist event, fppd runs:
  `eventScript <callbacks-file> --type playlist --data '<json>'`
  The JSON is `Playlist::GetInfo()`'s output (`name`, `desc`, `repeat`,
  `loop`, `loopCount`, `random`, `blankAtEnd`, `size`, `currentEntry`,
  `currentState`) plus `Action` (one of `start`, `playing`, `stop`,
  `query_next` - confirmed from every `PluginManager::playlistCallback()`
  call site in `src/playlist/Playlist.cpp`), `Section`, `Item`.
- On lifecycle events (plugin load/unload, i.e. fppd start/stop):
  `eventScript <callbacks-file> --type lifecycle <startup|shutdown>`.

`callbacks.py` in this repo implements exactly this contract.

## `plugin.json` vs `pluginInfo.json`

Confirmed: `pluginInfo.json` + `versions[]` (with `minFPPVersion`/
`maxFPPVersion`/`branch`/`sha`) is the current format, used by the
git-clone-based Plugin Manager. Since this plugin is installed manually
(`install.sh` copies files in directly, no git-clone-on-install), the
`versions[]`/`srcURL` fields in `pluginInfo.json` are never actually read by
FPP for this plugin - they're kept only as human-readable metadata and for
forward-compatibility if this ever moves to Plugin Manager distribution
later.

## `/api/schedule` and `/api/playlists` response shapes (confirmed via `www/api/openapi.json`)

Two *different* pairs of endpoints share similar-looking names - easy to
confuse:

- `/api/fppd/schedule`, `/api/fppd/playlists` - fppd's own internal API
  (historically port 32322, now proxied). `playlists` here means "the
  playlist(s) currently playing", not the full list. **Do not use these** -
  `PLUGIN_GUIDELINES.md` explicitly says never to call fppd's internal port
  directly; use the public, documented API instead.
- `/api/schedule` (public, what this plugin uses) - returns a bare JSON
  array of the full schedule config (`config/schedule.json`), one object
  per entry:
  ```json
  {
    "day": 7, "enabled": 0, "startDate": "2014-01-01", "endDate": "2099-12-31",
    "startTime": "17:00:00", "endTime": "23:00:00", "playlist": "Main Show",
    "repeat": 1, "stopType": 0
  }
  ```
- `/api/playlists` (public, what this plugin uses) - returns a bare JSON
  array of playlist name strings: `["Playlist_1", "Playlist_2", ...]`.

`day` codes, confirmed from `src/ScheduleEntry.h`:
`0`=Sunday ... `6`=Saturday, `7`=Everyday, `8`=Weekdays, `9`=Weekend,
`10`=Mon/Wed/Fri, `11`=Tue/Thu, `12`=Sun-Thu, `13`=Fri/Sat, `14`=OddDay,
`15`=EvenDay. `gfci_common.py`'s `_day_code_matches()` implements all of
these.

## Board webhook contract (confirmed from firmware `FppClient.cpp`)

The relay board POSTs `{"circuit": <int>, "name": "<string>"}` to
`/plugin/gfci-relay-control/receive_trip.php` with a ~2s client timeout.
`receive_trip.php` only records the trip for the Status page now - it does
not send a notification (the board's own firmware notifier already does
that) and never has stopped playback itself (the board's firmware currently
calls `/api/playlists/stop` directly in `FppClient::notifyTrip()` - that is
a firmware change, out of scope for this repo; see NOTES.md's "Alert
redesign" entry below).

## Alert redesign (after first live use)

Originally this plugin also sent an SMS/push on every GFCI trip
(`notify_trip()` in `notify.py`, called from `receive_trip.php`). Removed:
the relay board's own firmware already has an SMTP notifier for trips
(`Notifier.cpp` / `/api/notify/config` in the firmware), so FPP sending a
second alert for the same event was redundant. `notify.py` is now a
generic `send_alert(cfg, logger, message)` used for exactly one thing: the
board-health check below. Kept it importable directly by `relay_daemon.py`
(no more `receive_trip.php` shelling out to it) and still runnable
stand-alone (`python3 notify.py --message "..."`) to test configured
credentials.

Simplified further afterward to ntfy-only, dropping Twilio/Pushover
entirely (unused, more settings-page surface than the one alert needed).
`send_ntfy()`/`send_alert()` now return `(ok, detail)` instead of just
logging, so `content.php`'s "Send Test Alert" button can shell out to
`notify.py` and show the real failure reason inline - useful since the
board-health alert only fires on an actual board-not-responding condition,
which isn't something to wait around for just to confirm ntfy delivery
works. Old `config.json` files with leftover `twilio`/`pushover` keys are
harmless - nothing reads them anymore.

Whether the board's firmware should still call `/api/playlists/stop` on a
trip is a firmware question (`FppClient.cpp`, a different project -
`GFCI Mainboard`), not something this repo controls.

## Board-armed health check (added after first live use)

`relay_daemon.py` now confirms the board actually reports itself armed
whenever a show needs it (`gfci_common.board_confirmed_armed()`: GET
`/api/circuits`, require every entry's `online` and `relay` both true) -
not just that the last `POST /api/show/start` returned 2xx. This is what
catches the board going unreachable, or a relay not actually energizing,
sometime after the daemon believed it had armed - including during the
`arm_lead_seconds` window before a show, which is exactly the case that
prompted this (relays were expected 5 minutes early and didn't confirm).
One alert per incident (cleared once confirmed healthy again, or once the
show no longer needs the relays armed), to avoid repeating every poll.

## `armed` never went true / lead didn't fire (found on second live test)

`compute_desired_armed()` only ever asked "does `/api/schedule` predict a
show right now" - it never checked whether FPP was actually playing
anything. A playlist/sequence started manually (or via an FPP Command or
Event, or any path that isn't a configured Scheduler entry) has no
`/api/schedule` entry at all, so the daemon stayed at `armed: false` in
`state.json` the entire time even while `callbacks.py`'s separate
start-triggered hook correctly turned the relays on - looking from the
Status page like the daemon was permanently stuck disarmed.

Fixed by adding a second, independent signal: `GET /api/fppd/status`
(`gfci_common.current_playlist_name()`), which reports what FPP is
*actually* playing right now regardless of how it started.
`compute_desired_armed()` now returns true if *either* the schedule
predicts a matching show *or* FPP is actually playing a matching one; only
returns `None` (meaning: don't change the current armed state) if both
`/api/schedule` and `/api/fppd/status` were unreachable this poll, so a
transient API hiccup can't flip an already-armed show back off.

Important consequence: `arm_lead_seconds`/`disarm_lag_seconds` can only
ever come from the `/api/schedule` branch - there is no "5 minutes before"
for a start FPP didn't know about in advance. Testing lead/lag requires an
actual FPP Scheduler entry (Status/Control -> Scheduler) with a real future
start time, not a manually-started playlist/sequence. `relay_daemon.py`
now logs `schedule_active`/`currently_playing` (and the lead/lag values it
read) on every poll specifically so this is diagnosable from
`plugin-gfci-relay-control.log` without guessing.

`/api/fppd/status` traces directly to real code: `PlayerResource::
GetCurrentStatus()` -> `GetCurrentFPPDStatus()` (`httpAPI.cpp`) ->
`Playlist::GetCurrentStatus()`, which sets `current_playlist.playlist` to
`""` when idle or the playing playlist's name otherwise. This originally
used `/api/player/status` instead, on the assumption it was an alias (same
openapi.json description text, similarly-named) - that was never actually
confirmed against a controller, and manual-playback testing showed it
wasn't being detected, consistent with that endpoint either not existing
or returning a different shape. Switched to the one actually traced.
Also worth correcting from earlier notes: the "never call fppd's internal
port :32322 directly" guideline is about the raw TCP port, not about
avoiding URL paths that happen to contain `fppd` - `/api/fppd/status` is a
normal documented HTTP path over the standard web port.

## Arm lead / disarm lag (added after first live install)

`schedule_entry_active()` in `gfci_common.py` expands each schedule entry's
window by `arm_lead_seconds` before `startTime` and `disarm_lag_seconds`
after `endTime`, computed as full datetimes (not time-of-day arithmetic) so
overnight shows and a lead pulling the window into the previous day both
fall out of the same code path. Precision is bounded by
`poll_interval_seconds`, since `relay_daemon.py` only re-evaluates the
window on each poll.

`callbacks.py`'s fast-path used to disarm immediately on a playlist "stop"
event; that's now removed, since it would race `relay_daemon.py`'s
lag-respecting disarm and cut it short. Arm-on-"start" is unaffected -
lead time doesn't apply there anyway, since a "start" event fires after the
show has already begun.

## Settings page not persisting (found on first live install)

First real install (via Plugin Manager, after the srcURL fix below) showed
`content.php` accepting the form but not persisting `board_host` or
`watched_playlists`. Two independent bugs, both fixed:

1. `scripts/fpp_install.sh` created `config.json` under whatever user ran
   the install (Plugin Manager needs root for the systemd unit), while
   `content.php` writes as the FPP web server's user (normally `fpp`) - a
   root-owned mode-644 file is readable but not writable by that user, so
   `file_put_contents()` failed silently (return value was never checked).
   Fixed by explicitly `chown fpp:fpp` + `chmod 664`-ing `config.json`,
   `state.json`, `trips.json` at the end of install, and by having
   `content.php` check the write's return value and surface a real error
   instead of reporting success regardless.
2. The playlist `<select>` was populated only from a live
   `GET /api/playlists` call. If that call failed (e.g. `allow_url_fopen`
   disabled, in which case `file_get_contents('http://...')` fails
   silently), the list rendered with zero `<option>`s, so a previously
   saved `watched_playlists` selection had nothing to render as "selected"
   - it looked unsaved even when `config.json` was correct. Fixed by
   fetching via curl (works regardless of `allow_url_fopen`) and by
   unioning the live list with whatever's already in `config.json`, so a
   saved selection is never invisible just because the live fetch failed.

## Plugin Manager install (`srcURL`)

The Plugin Manager's "paste a URL" install path does a real `git clone
<srcURL> <branch>` (`install_plugin PLUGINNAME GITURL BRANCH SHA1`) even
for a plugin that's normally installed manually - `pluginInfo.json`'s
`srcURL`/`homeURL`/`bugURL` must point at a real, pushed remote or that
clone fails outright (`ERROR: failed to clone plugin`). Filled in from this
repo's actual `origin` remote.

## Verification checklist

See the "Live-test checklist" section in [README.md](README.md) - nothing
below this point has been run against a live v10 beta 2 box yet, only
verified against source.
