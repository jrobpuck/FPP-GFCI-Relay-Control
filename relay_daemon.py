#!/usr/bin/env python3
"""
GFCI Relay Control - primary daemon.

Runs as its own systemd service (installed by scripts/fpp_install.sh),
independent of fppd's own start/stop cycle. Polls FPP's public REST API
for the configured schedule and arms/disarms the GFCI relay board's
"show" relays to match, expanded by arm_lead_seconds/disarm_lag_seconds.
This is the primary arm/disarm mechanism; the fppd-side callbacks.py
script is a faster-reacting backup only (arm-on-start; it never disarms -
see callbacks.py's docstring) - if it never fires, shows are still
protected within one poll interval.

Whenever a show requires the relays armed, this also confirms the board
actually reports itself online with relays on (not just that the last
arm command got a 2xx) and sends one alert if it doesn't. GFCI-trip
notifications are the relay board's own job (its firmware has its own
SMTP notifier); this plugin never stops a show or sends a trip alert.

Also pushes the mainboard's accumulated energy usage and cost to the website
(gc.report_energy(); fetched at most once a minute and cached).

Also reports the soonest upcoming Scheduler entry to the website on every
poll (report_upcoming_show()) - the only way the website can know about a
show before it starts, since nothing fires an event until playback
actually begins. "Currently playing" website reporting (with the per-song
note) and the fast arm-on-start come from callbacks.py's event queue
(handle_queued_events, checked every second) - the callback itself does no
network I/O because fppd blocks on it. The two website reports use different
fields so they never overwrite each other.

Deliberately stdlib-only: this process must keep working across FPP
version upgrades that change the plugin-framework internals, so it does
not touch fppd's plugin API, PHP, or any third-party package that could
disappear from a future base image.
"""
import datetime
import signal
import sys
import time

import gfci_common as gc
import notify

_running = True


def _handle_sigterm(signum, frame):
    global _running
    _running = False


def compute_desired_armed(cfg, logger):
    """Armed if EITHER FPP's schedule has a matching show right now
    (the only source that knows about arm_lead_seconds/disarm_lag_seconds,
    since only a Scheduler entry has a start time to be "before" or
    "after"), OR FPP is actually playing a matching playlist right now
    regardless of why (manually started, an FPP Command/Event, a test run,
    ...). The second check is what makes "armed" track reality for
    anything that didn't come from a Scheduler entry.

    Returns None only if BOTH checks failed to reach FPP at all, so a
    transient API hiccup doesn't flip an already-armed show back off.
    """
    now = datetime.datetime.now()
    lead = cfg.get("arm_lead_seconds", 0)
    lag = cfg.get("disarm_lag_seconds", 0)
    pad_before = datetime.timedelta(seconds=max(lead, 0))
    pad_after = datetime.timedelta(seconds=max(lag, 0))

    schedule_reachable = True
    schedule_active = False
    next_show = "none"
    try:
        shows = [o for o in gc.schedule_occurrences(cfg) if gc.playlist_matches(cfg, o[0])]
        schedule_active = any(s - pad_before <= now < e + pad_after for _, s, e in shows)
        upcoming = [o for o in shows if o[1] > now]
        if upcoming:
            name, start, _ = min(upcoming, key=lambda o: o[1])
            next_show = "%r @ %s" % (name, start.strftime("%m-%d %H:%M"))
    except Exception as e:  # noqa: BLE001 - transient network/HTTP errors are routine here
        logger.warning("Could not read the schedule: %s", e)
        schedule_reachable = False

    player_reachable = True
    currently_playing = False
    try:
        status = gc.current_status(cfg)
        playlist = gc.current_playlist_name(status)
        currently_playing = bool(playlist) and gc.playlist_matches(cfg, playlist)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not fetch /api/fppd/status: %s", e)
        player_reachable = False

    logger.info(
        "poll: schedule_active=%s currently_playing=%s next=%s (lead=%ss lag=%ss)",
        schedule_active if schedule_reachable else "unreachable",
        currently_playing if player_reachable else "unreachable",
        next_show,
        lead,
        lag,
    )

    # Website reporting (with the per-song note) happens in callbacks.py,
    # not here - see that module's docstring for why.

    if not schedule_reachable and not player_reachable:
        return None
    return schedule_active or currently_playing


def report_upcoming_show(cfg, logger):
    """Reports the soonest upcoming Scheduler entry to the website on every
    poll (throttled internally in report_next_show() to only actually POST
    when it changes) - the only way the website can know about a show
    before it starts, since nothing fires an event until playback actually
    begins. Separate from report_website_status() (called from
    callbacks.py) - different fields, so the two don't race each other.
    """
    try:
        upcoming = gc.find_next_scheduled_show(cfg)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not compute next scheduled show: %s", e)
        return
    if upcoming:
        name, start_dt, end_dt = upcoming
        gc.report_next_show(cfg, logger, name, start_dt, end_dt)
    else:
        gc.report_next_show(cfg, logger, None, None, None)


_pending_site = None  # newest (song, playlist) / ("", None)=stopped not yet on the website


def flush_site(cfg, logger):
    """POST the newest queued playlist state; stays pending (and is retried on
    the next poll) until the POST succeeds. Only the newest state is kept:
    the site shows the latest song, so a backlog collapses to its last entry
    - which is also what keeps a "stopped" from landing before an earlier
    "playing".
    """
    global _pending_site
    if not _pending_site:
        return
    if not cfg.get("website", {}).get("enabled"):
        _pending_site = None
        return
    song, name = _pending_site
    if name is None:
        ok = gc.report_website_status(cfg, logger, "", "stopped")
    else:
        window = gc.find_scheduled_window(cfg, name, logger)
        start, end = window if window else (None, None)
        ok = gc.report_website_status(cfg, logger, song, "playing", start, end)
    if ok:
        _pending_site = None


def handle_queued_events(cfg, logger):
    """Everything callbacks.py used to do inline (and block fppd on): arm the
    relays on a playlist start, and note the newest song/stop for the
    website. Runs in order from the queue file callbacks.py appends to.
    """
    global _pending_site
    events = gc.drain_events()
    for ev in events:
        name = ev.get("name", "")
        action = ev.get("action")
        matches = gc.playlist_matches(cfg, name)
        if action == "start" and matches:
            gc.arm_board(cfg, logger)  # fast path; arm_lead/lag + stop stay with the poll loop
        # `name` is "" when FPP is idle - older builds sent a stray "playing"
        # right after "stop", which with no watched playlists matches ""
        if action in ("start", "playing") and matches and name:
            _pending_site = (ev.get("note") or ev.get("media") or "", name)
        elif action == "stop":
            _pending_site = ("", None)
    if events:
        flush_site(cfg, logger)


def clear_stale_website_playing(cfg, logger):
    """If FPP is idle but the site was last told "playing" (stop event lost
    to an fppd restart or a failed POST - callbacks.py never retries),
    correct it. Retried every poll until the POST succeeds.
    """
    observed = time.time()
    try:
        idle = not gc.current_playlist_name(gc.current_status(cfg))
    except Exception:  # noqa: BLE001 - can't tell whether it's idle; leave the site alone
        return
    if idle:
        gc.clear_stale_playing(cfg, logger, observed)


def check_watched_playlists_exist(cfg, logger):
    watched = cfg.get("watched_playlists") or []
    if not watched:
        return
    try:
        playlists = gc.fpp_get_json(cfg, "/api/playlists")
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not fetch /api/playlists: %s", e)
        return
    for name in watched:
        if name not in playlists:
            logger.warning(
                "Configured watched playlist %r does not match any playlist FPP currently knows about",
                name,
            )


def main():
    signal.signal(signal.SIGTERM, _handle_sigterm)
    logger = gc.get_logger("relay_daemon")
    logger.info("GFCI relay daemon starting")

    armed = None  # unknown until first successful poll
    last_playlist_check = 0.0
    board_alert_sent = False

    while _running:
        cfg = gc.load_config()
        desired = compute_desired_armed(cfg, logger)

        if desired is not None and desired != armed:
            logger.info(
                "Desired armed state: %s -> %s (arm_lead_seconds=%s disarm_lag_seconds=%s)",
                armed,
                desired,
                cfg.get("arm_lead_seconds", 0),
                cfg.get("disarm_lag_seconds", 0),
            )
            ok = gc.arm_board(cfg, logger) if desired else gc.disarm_board(cfg, logger)
            if ok:
                armed = desired

        # Confirm the board actually reflects "armed", not just that our
        # last POST got a 2xx - this is what catches the board going
        # unreachable (or a relay not actually energizing) sometime after
        # that, including during the arm_lead_seconds window before a show.
        board_confirmed = None
        if desired:
            board_confirmed = gc.board_confirmed_armed(cfg, logger)
            if not board_confirmed and not board_alert_sent:
                logger.warning("Show requires relays armed but board is not confirmed on")
                notify.send_alert(
                    cfg,
                    logger,
                    "GFCI Relay Control: a show needs the relays armed, but the "
                    "relay board is not responding or not confirmed on.",
                )
                board_alert_sent = True
            elif board_confirmed:
                board_alert_sent = False
        else:
            board_alert_sent = False

        report_upcoming_show(cfg, logger)
        flush_site(cfg, logger)  # retry a website POST that failed earlier
        clear_stale_website_playing(cfg, logger)
        gc.report_energy(cfg, logger)

        now_ts = time.time()
        if now_ts - last_playlist_check > 300:
            check_watched_playlists_exist(cfg, logger)
            last_playlist_check = now_ts

        try:
            gc.write_state(
                {
                    "armed": armed,
                    "board_confirmed": board_confirmed,
                    "last_poll": datetime.datetime.now().isoformat(timespec="seconds"),
                }
            )
        except OSError as e:
            # state.json is informational (the Status page) only - arm/
            # disarm above already happened regardless, so a write failure
            # here should not crash the daemon into a restart loop.
            logger.warning("Could not write state.json: %s", e)

        interval = cfg.get("poll_interval_seconds", 30)
        for _ in range(int(max(interval, 1))):
            if not _running:
                break
            handle_queued_events(cfg, logger)
            time.sleep(1)

    logger.info("GFCI relay daemon stopping")


if __name__ == "__main__":
    sys.exit(main())
