"""
Shared helpers for the GFCI Relay Control plugin's Python scripts
(relay_daemon.py, callbacks.py, notify.py).

Stdlib only - no external deps, so nothing here needs a pip install step
on the FPP box, and nothing here breaks across an OS/Python upgrade.
"""
import datetime
import json
import logging
import os
import time
import urllib.error
import urllib.request
import urllib.parse

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_NAME = "gfci-relay-control"

# config.json/state.json/trips.json live under <mediadir>/plugindata/, NOT
# in the plugin's own directory. A Plugin Manager update/reinstall deletes
# the whole plugin directory and re-clones it from scratch (scripts/
# uninstall_plugin runs fpp_uninstall.sh, then unconditionally removes the
# directory) - anything stored inside it is destroyed on every update.
# plugindata/ is the one location PLUGIN_GUIDELINES.md documents as
# surviving that. See NOTES.md.
MEDIA_DIR = os.environ.get("MEDIADIR", "/home/fpp/media")
DATA_DIR = os.path.join(MEDIA_DIR, "plugindata", REPO_NAME)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
TRIPS_PATH = os.path.join(DATA_DIR, "trips.json")
LAST_REPORT_PATH = os.path.join(DATA_DIR, "website_last.json")
ENERGY_CACHE_PATH = os.path.join(DATA_DIR, "energy_cache.json")
ENERGY_TTL_SECONDS = 60
EVENTS_PATH = os.path.join(DATA_DIR, "events.queue")
EVENT_MAX_AGE_SECONDS = 300

try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError as e:
    # Don't let a permissions problem here take the whole process down at
    # import time - load_config() already falls back to in-memory defaults
    # when DATA_DIR/config.json isn't there, and relay_daemon.py's write_state()
    # call is wrapped in its own try/except for the same reason.
    print("gfci_common: could not create %s: %s" % (DATA_DIR, e))

DEFAULT_CONFIG = {
    "fpp_host": "127.0.0.1",
    "board_host": "",
    "board_port": 80,
    "watched_playlists": [],
    "poll_interval_seconds": 30,
    "arm_lead_seconds": 0,
    "disarm_lag_seconds": 0,
    "http_timeout_seconds": 2,
    "notify": {
        "ntfy": {"enabled": False, "topic_url": ""},
    },
    "website": {"enabled": False, "url": "", "api_key": ""},
}


def _timeout(cfg):
    """Every HTTP call this plugin makes is capped at 2 s, whatever
    http_timeout_seconds says: an unreachable board/site must never stall
    the daemon's poll loop for long (and nothing may block fppd - see
    queue_event())."""
    return min(cfg.get("http_timeout_seconds", 2), 2)


def _deep_merge_defaults(cfg, defaults):
    for key, value in defaults.items():
        if key not in cfg:
            cfg[key] = value
        elif isinstance(value, dict) and isinstance(cfg.get(key), dict):
            _deep_merge_defaults(cfg[key], value)
    return cfg


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                on_disk = json.load(f)
            cfg = _deep_merge_defaults(on_disk, DEFAULT_CONFIG)
        except (OSError, ValueError):
            logging.getLogger("gfci").exception(
                "Failed to read %s, falling back to defaults", CONFIG_PATH
            )
    return cfg


def get_logger(name):
    logdir = os.environ.get("LOGDIR", "/home/fpp/media/logs")
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    try:
        handler = logging.FileHandler(
            os.path.join(logdir, "plugin-%s.log" % REPO_NAME)
        )
    except OSError:
        handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    )
    logger.addHandler(handler)
    return logger


def _board_url(cfg, path):
    host = cfg.get("board_host", "")
    port = cfg.get("board_port", 80)
    if not host:
        return None
    if port and int(port) != 80:
        return "http://%s:%s%s" % (host, port, path)
    return "http://%s%s" % (host, path)


def _post(url, timeout, body=b"{}"):
    req = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return 200 <= resp.status < 300


def _board_action(cfg, logger, path, verb):
    url = _board_url(cfg, path)
    if not url:
        logger.warning("board_host not configured, cannot %s relays", verb)
        return False
    timeout = _timeout(cfg)
    try:
        ok = _post(url, timeout)
        logger.info("%s relays via %s -> %s", verb, url, "ok" if ok else "non-2xx")
        return ok
    except (urllib.error.URLError, OSError) as e:
        logger.warning("%s relays via %s failed: %s", verb, url, e)
        return False


def arm_board(cfg, logger):
    return _board_action(cfg, logger, "/api/show/start", "arm")


def disarm_board(cfg, logger):
    return _board_action(cfg, logger, "/api/show/stop", "disarm")


def board_confirmed_armed(cfg, logger):
    """True only if the board is reachable AND every circuit reports both
    `online` and its relay actually on - not just that our last POST
    /api/show/start got a 2xx. A 2xx only means the board accepted the
    command; this is what lets relay_daemon.py notice the board went
    unreachable (or a relay didn't actually energize) sometime after that.
    """
    url = _board_url(cfg, "/api/circuits")
    if not url:
        return False
    timeout = _timeout(cfg)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            circuits = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        logger.warning("Could not verify board state via %s: %s", url, e)
        return False
    if not circuits:
        return False
    return all(c.get("online") and c.get("relay") for c in circuits)


def fpp_get_json(cfg, path):
    host = cfg.get("fpp_host", "127.0.0.1")
    timeout = _timeout(cfg)
    url = "http://%s%s" % (host, path)
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def current_status(cfg):
    """Raw GET /api/fppd/status response. This is a real-time signal
    independent of /api/schedule - it catches anything FPP is playing
    regardless of whether a Scheduler entry predicted it (a manually-started
    playlist, one triggered by an FPP Command/Event, a test run, ...).
    Schedule-based prediction is still what lets arm_lead_seconds/
    disarm_lag_seconds do anything, since there is no "before" for a start
    FPP didn't know about in advance.

    Uses /api/fppd/status specifically (not /api/player/status, which this
    used at first): only /api/fppd/status was actually traceable to real
    code (PlayerResource::GetCurrentStatus() -> GetCurrentFPPDStatus() ->
    Playlist::GetCurrentStatus()) - see NOTES.md. /api/player/status's
    shape was inferred by analogy from openapi.json's description text
    alone, never confirmed, and manual playback testing showed it wasn't
    being detected.

    Relevant field: current_playlist.playlist (the playlist name, used for
    arm/disarm matching via current_playlist_name() below), "" when idle.
    Note there is no per-song info here - see callbacks.py for that.
    """
    return fpp_get_json(cfg, "/api/fppd/status")


def current_playlist_name(status):
    return (status.get("current_playlist") or {}).get("playlist", "")


def playlist_matches(cfg, name):
    watched = cfg.get("watched_playlists") or []
    if not watched:
        return True
    return name in watched


# FPP schedule "day" codes (src/ScheduleEntry.h): 0=Sun..6=Sat, 7=Everyday,
# 8=Weekdays, 9=Weekend, 10=Mon/Wed/Fri, 11=Tue/Thu, 12=Sun-Thu, 13=Fri/Sat,
# 14=OddDay, 15=EvenDay.
def _day_code_matches(day_code, py_weekday, day_of_year):
    if day_code == 0:
        return py_weekday == 6
    if 1 <= day_code <= 6:
        return py_weekday == day_code - 1
    if day_code == 7:
        return True
    if day_code == 8:
        return py_weekday <= 4
    if day_code == 9:
        return py_weekday >= 5
    if day_code == 10:
        return py_weekday in (0, 2, 4)
    if day_code == 11:
        return py_weekday in (1, 3)
    if day_code == 12:
        return py_weekday in (6, 0, 1, 2, 3)
    if day_code == 13:
        return py_weekday in (4, 5)
    if day_code == 14:
        return day_of_year % 2 == 1
    if day_code == 15:
        return day_of_year % 2 == 0
    return False


def _parse_date(s):
    return datetime.datetime.strptime(s, "%Y-%m-%d").date()


def _parse_time(s):
    return datetime.datetime.strptime(s, "%H:%M:%S").time()


def _matching_window(entry, now, lead_seconds, lag_seconds, logger=None):
    """The (start_dt, end_dt) - the entry's actual configured times, NOT
    expanded by lead/lag - for whichever occurrence of this /api/schedule
    entry covers `now` once expanded by arm_lead_seconds/disarm_lag_seconds.
    None if the entry doesn't cover `now` at all (even with lead/lag).

    Works in full datetimes rather than time-of-day comparisons so a lead
    time pulling the window into the previous day, an overnight show, and a
    lag time pushing the window into the next day all fall out of the same
    logic instead of needing separate special cases.
    """
    try:
        if not entry.get("enabled"):
            return None
        start_date = _parse_date(entry["startDate"])
        end_date = _parse_date(entry["endDate"])
        start_t = _parse_time(entry["startTime"])
        end_t = _parse_time(entry["endTime"])
        day_code = int(entry["day"])
        lead = datetime.timedelta(seconds=max(lead_seconds, 0))
        lag = datetime.timedelta(seconds=max(lag_seconds, 0))

        # The entry's day-code can anchor its occurrence on "yesterday" (an
        # overnight show, or a lead time pulling the window earlier) as well
        # as "today" - check both.
        for anchor in (now.date() - datetime.timedelta(days=1), now.date()):
            if not (start_date <= anchor <= end_date):
                continue
            if not _day_code_matches(
                day_code, anchor.weekday(), anchor.timetuple().tm_yday
            ):
                continue
            start_dt = datetime.datetime.combine(anchor, start_t)
            end_dt = datetime.datetime.combine(anchor, end_t)
            if end_dt <= start_dt:
                end_dt += datetime.timedelta(days=1)  # overnight show
            if (start_dt - lead) <= now < (end_dt + lag):
                return (start_dt, end_dt)
        return None
    except (KeyError, ValueError) as e:
        if logger:
            logger.warning("Skipping unparseable schedule entry %r: %s", entry, e)
        return None


def schedule_entry_active(entry, now, lead_seconds=0, lag_seconds=0, logger=None):
    """Return True if this /api/schedule entry - expanded by arm_lead_seconds
    before its start and disarm_lag_seconds after its end - covers `now`."""
    return _matching_window(entry, now, lead_seconds, lag_seconds, logger) is not None


def find_scheduled_window(cfg, playlist_name, logger=None):
    """The (start_dt, end_dt) of whichever /api/schedule entry for
    `playlist_name` is active right now, using the entry's own configured
    times (NOT expanded by arm_lead_seconds/disarm_lag_seconds - those only
    change when relays energize, not the show's advertised time). None if
    there's no currently-active Scheduler entry for this playlist (e.g. it
    was started manually with nothing scheduled).
    """
    try:
        schedule = fpp_get_json(cfg, "/api/schedule")
    except (urllib.error.URLError, OSError, ValueError) as e:
        if logger:
            logger.warning("Could not fetch /api/schedule: %s", e)
        return None
    now = datetime.datetime.now()
    for entry in schedule:
        if entry.get("playlist", "") != playlist_name:
            continue
        window = _matching_window(entry, now, 0, 0, logger)
        if window:
            return window
    return None


def _next_occurrence(entry, after, horizon_days=8):
    """Earliest (start_dt, end_dt) for this /api/schedule entry that starts
    strictly after `after`, scanning up to horizon_days ahead (8 covers
    every day code including OddDay/EvenDay, which need 2 days to
    guarantee a hit). None if disabled, unparseable, or nothing falls in
    that window (e.g. its date range has already ended).
    """
    try:
        if not entry.get("enabled"):
            return None
        start_date = _parse_date(entry["startDate"])
        end_date = _parse_date(entry["endDate"])
        start_t = _parse_time(entry["startTime"])
        end_t = _parse_time(entry["endTime"])
        day_code = int(entry["day"])
    except (KeyError, ValueError):
        return None

    for offset in range(horizon_days + 1):
        day = after.date() + datetime.timedelta(days=offset)
        if not (start_date <= day <= end_date):
            continue
        if not _day_code_matches(day_code, day.weekday(), day.timetuple().tm_yday):
            continue
        start_dt = datetime.datetime.combine(day, start_t)
        end_dt = datetime.datetime.combine(day, end_t)
        if end_dt <= start_dt:
            end_dt += datetime.timedelta(days=1)  # overnight show
        if start_dt > after:
            return (start_dt, end_dt)
    return None


def find_next_scheduled_show(cfg):
    """(playlist_name, start_dt, end_dt) for the soonest upcoming
    /api/schedule entry across every entry, or None if nothing is coming up
    in the next 8 days. Deliberately not restricted to a single playlist,
    unlike find_scheduled_window() - this is "what's coming up next"
    regardless of what (if anything) is playing right now.

    Lets an /api/schedule fetch failure raise instead of returning None:
    "nothing upcoming" clears the website's upcoming show, and a blip in
    the fetch must not look like that (it flip-flopped the site between
    blank and the real show on every flaky poll).
    """
    schedule = fpp_get_json(cfg, "/api/schedule")
    now = datetime.datetime.now()
    best = None
    for entry in schedule:
        occurrence = _next_occurrence(entry, now)
        if occurrence and (best is None or occurrence[0] < best[1][0]):
            best = (entry.get("playlist", ""), occurrence)
    if best is None:
        return None
    name, (start_dt, end_dt) = best
    return (name, start_dt, end_dt)


def write_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def _post_website(cfg, logger, extra_fields):
    website_cfg = cfg.get("website", {})
    if not website_cfg.get("enabled"):
        return False
    url = website_cfg.get("url", "")
    api_key = website_cfg.get("api_key", "")
    if not url or not api_key:
        return False

    fields = {"apiKey": api_key}
    fields.update(extra_fields)
    body = urllib.parse.urlencode(fields).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    timeout = _timeout(cfg)

    try:
        urllib.request.urlopen(request, timeout=timeout)
        logger.info("website POST %s", extra_fields)
        return True
    except (urllib.error.URLError, OSError) as e:
        logger.warning("Could not report status to website: %s", e)
        return False


def _load_last_report():
    try:
        with open(LAST_REPORT_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_last_report(report):
    try:
        tmp = LAST_REPORT_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(report, f)
        os.replace(tmp, LAST_REPORT_PATH)
    except OSError:
        pass  # only costs a redundant POST next time


def report_website_status(cfg, logger, song, status, scheduled_start=None, scheduled_end=None):
    """scheduled_start/scheduled_end are datetimes (from find_scheduled_window())
    or None when the current playlist has no active Scheduler entry.
    Called from relay_daemon.py (fed by callbacks.py's event queue) - see NOTES.md for
    why this and report_next_show() below are two independent POSTs
    (different, non-overlapping fields) rather than one combined report.

    "What the site was last told" lives in a file, not module state:
    callbacks.py is a fresh process per event (so a memory-only throttle
    never dedupes anything - FPP sends start+playing for the same song) and
    relay_daemon.py needs to know whether the site is stuck on "playing".
    Only updated after a successful POST, so a failed one gets retried.
    Returns True when the site is now up to date, False if the POST failed.
    """
    new = {
        "song": song or "",
        "status": status,  # "playing" | "idle" | "stopped"
        "start": scheduled_start.isoformat(timespec="seconds") if scheduled_start else "",
        "end": scheduled_end.isoformat(timespec="seconds") if scheduled_end else "",
    }
    last = _load_last_report()
    if all(last.get(k) == v for k, v in new.items()):
        return True

    ok = _post_website(cfg, logger, {
        "song": new["song"],
        "status": status,
        "scheduledStart": new["start"],
        "scheduledEnd": new["end"],
    })
    if ok:
        _save_last_report(dict(new, ts=time.time()))
    return ok


def clear_stale_playing(cfg, logger, idle_observed_at):
    """Tell the site "stopped" if its last report says "playing" but FPP was
    seen idle at `idle_observed_at` (time.time()). Catches a stop event that
    never made it: fppd restarted/crashed mid-show, or the POST failed.
    A "playing" report from within 5s of the observation is left alone - it
    may have landed just after the idle reading, from a show that just began.
    """
    last = _load_last_report()
    if last.get("status") == "playing" and last.get("ts", 0) < idle_observed_at - 5:
        report_website_status(cfg, logger, "", "stopped")


_last_next_reported = {"playlist": None, "start": None, "end": None}


def report_next_show(cfg, logger, playlist_name, start_dt, end_dt):
    """Reports the soonest upcoming Scheduler entry (see
    find_next_scheduled_show()), independent of report_website_status()'s
    fields - called from relay_daemon.py's poll loop, unlike that one,
    since only polling /api/schedule ahead of time can know about something
    that hasn't started yet. playlist_name/start_dt/end_dt all None clears
    a previously-reported upcoming show (e.g. it just started, or was
    removed from the schedule).
    """
    start_iso = start_dt.isoformat(timespec="seconds") if start_dt else ""
    end_iso = end_dt.isoformat(timespec="seconds") if end_dt else ""

    if (
        _last_next_reported["playlist"] == playlist_name
        and _last_next_reported["start"] == start_iso
        and _last_next_reported["end"] == end_iso
    ):
        return

    ok = _post_website(cfg, logger, {
        "nextPlaylist": playlist_name or "",
        "nextScheduledStart": start_iso,
        "nextScheduledEnd": end_iso,
    })
    if ok:
        _last_next_reported["playlist"] = playlist_name
        _last_next_reported["start"] = start_iso
        _last_next_reported["end"] = end_iso


def _get_json(url, timeout):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def energy_history(cfg, logger):
    """The mainboard's GET /api/energy/history, fetched at most once per
    ENERGY_TTL_SECONDS. The last good response is kept in a file, so it
    survives restarts and is still what we report while the board is off
    (the board's own accumulated Wh are what's authoritative, not anything
    we'd integrate ourselves). A failed attempt also counts toward the TTL -
    otherwise an unreachable board would cost a full HTTP timeout every poll.
    None only if there has never been a successful fetch.
    """
    try:
        with open(ENERGY_CACHE_PATH, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    if time.time() - cache.get("tried", 0) < ENERGY_TTL_SECONDS:
        return cache.get("data")

    cache["tried"] = time.time()
    url = _board_url(cfg, "/api/energy/history")
    if url:
        try:
            cache["data"] = _get_json(url, _timeout(cfg))
        except (urllib.error.URLError, OSError, ValueError) as e:
            logger.warning("Could not fetch energy from %s: %s", url, e)
    try:
        tmp = ENERGY_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(tmp, ENERGY_CACHE_PATH)
    except OSError:
        pass  # only costs an extra fetch next poll
    return cache.get("data")


def _energy_fields(data):
    """Cost per the mainboard spec: totalWh / 1000 * rateCents / 100. The
    board stores no per-month rate, so every month is priced at today's."""
    rate = float(data["rateCents"])
    month_wh = float(data["current"]["totalWh"])
    all_wh = month_wh + sum(float(m["totalWh"]) for m in data.get("history", []))
    cost = lambda wh: round(wh / 1000 * rate / 100, 2)
    return {
        "energyRateCents": rate,
        "energyMonth": "%04d-%02d" % (data["current"]["year"], data["current"]["month"]),
        "energyMonthWh": round(month_wh, 2),
        "energyMonthCost": cost(month_wh),
        "energyTotalWh": round(all_wh, 2),
        "energyTotalCost": cost(all_wh),
    }


_last_energy_reported = {}


def report_energy(cfg, logger):
    """Pushes the (cached) energy totals/cost to the website - own fields and
    own throttle, like report_next_show(). Only POSTs when a value changed."""
    data = energy_history(cfg, logger)
    if not data:
        return
    try:
        fields = _energy_fields(data)
    except (KeyError, TypeError, ValueError) as e:
        logger.warning("Unexpected /api/energy/history shape: %r", e)
        return
    if fields == _last_energy_reported:
        return
    if _post_website(cfg, logger, fields):
        _last_energy_reported.clear()
        _last_energy_reported.update(fields)


def queue_event(event):
    """What callbacks.py does instead of any network I/O: append one JSON line
    and return. fppd blocks on the callback process until it exits, so even
    a 1 s POST in there showed up as skipped sequence frames after every song
    change. relay_daemon.py drains this (drain_events) and does the actual
    arming/POSTing. O_APPEND keeps one small write per event atomic.
    """
    try:
        if os.path.getsize(EVENTS_PATH) > 1_000_000:
            return  # daemon long dead; its stale-event cutoff would discard these anyway
    except OSError:
        pass
    line = json.dumps(dict(event, ts=time.time())) + "\n"
    fd = os.open(EVENTS_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def drain_events():
    """Queued events oldest-first, minus any older than EVENT_MAX_AGE_SECONDS
    (their effect is long obsolete, e.g. the daemon was down). Single
    consumer, so order is exactly the order fppd fired them.
    ponytail: a callback that opened the file just before the rename can land
    its line in the claimed file after we read it - a microsecond window, and
    the stale-playing check heals the only visible result.
    """
    work = EVENTS_PATH + ".work"
    try:
        os.replace(EVENTS_PATH, work)
    except OSError:
        return []  # nothing queued
    events = []
    cutoff = time.time() - EVENT_MAX_AGE_SECONDS
    with open(work, "r", encoding="utf-8") as f:
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("ts", 0) >= cutoff:
                events.append(ev)
    os.remove(work)
    return events
