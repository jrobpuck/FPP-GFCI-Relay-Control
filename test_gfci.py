"""Run: python test_gfci.py  (no framework; asserts fail loudly)."""
import datetime
import importlib
import json
import logging
import os
import tempfile
import time

import callbacks
import gfci_common as gc
import relay_daemon

log = logging.getLogger("t")
now = datetime.datetime.now()
M = datetime.timedelta(minutes=1)
paths = []


def occ(name, start, end, **kw):
    """One item of FPP's GET /api/fppd/schedule/range response."""
    item = {"playlist": name, "enabled": 1, "overridden": False,
            "startTime": int(start.timestamp()), "endTime": int(end.timestamp())}
    item.update(kw)
    return item


def schedule(*items):
    """Stub FPP: the schedule is exactly these resolved occurrences."""
    gc._occurrence_cache["ts"] = 0  # defeat the 10 s cache between cases
    gc.fpp_get_json = lambda cfg, path: (paths.append(path) or {"schedule": {"entries": [], "items": list(items)}})


idle = lambda cfg: {"current_playlist": {"playlist": ""}}
gc.current_status = idle
armed = lambda cfg: relay_daemon.compute_desired_armed(cfg, log)
LEAD_LAG = {"arm_lead_seconds": 300, "disarm_lag_seconds": 300}

# FPP's own expansion is what we read (sun times / holiday dates / repeats are FPP's job)
schedule(occ("Show", now + 4 * M, now + 40 * M))
assert armed(LEAD_LAG) is True and "/api/fppd/schedule/range?start=" in paths[-1]
assert armed({}) is False                                    # no lead: not yet
schedule(occ("Show", now - 40 * M, now - 4 * M))
assert armed(LEAD_LAG) is True and armed({}) is False        # lag keeps it on after the end
schedule(occ("Show", now + 30 * M, now + 40 * M))
assert armed(LEAD_LAG) is False                              # outside the lead window
schedule(occ("Show", now + 4 * M, now + 40 * M, overridden=True),
         {"enabled": 1, "startTime": int(now.timestamp()) - 60, "endTime": int(now.timestamp()) + 60})  # + a command
assert armed(LEAD_LAG) is False, "overridden occurrences and commands must not arm"

# playlists we don't watch don't arm
schedule(occ("Other", now - 5 * M, now + 5 * M))
assert armed({"watched_playlists": ["Show"]}) is False and armed({}) is True

# window reported to the website: this playlist's occurrence covering now, raw times
schedule(occ("Show", now - 5 * M, now + 5 * M), occ("Later", now + 3 * 60 * M, now + 4 * 60 * M))
start, end = gc.find_scheduled_window({}, "Show")
assert start < now < end and gc.find_scheduled_window({}, "Later") is None

# next show: soonest FUTURE start, ignoring the one already running
assert gc.find_next_scheduled_show({})[0] == "Later"

# a failed schedule read is not "armed", not "nothing scheduled", and not "nothing upcoming"
posted = []
gc.report_next_show = lambda *a: posted.append(a)


def boom(cfg, path):
    raise OSError("down")


gc._occurrence_cache["ts"] = 0
gc.fpp_get_json = boom
relay_daemon.report_upcoming_show({}, log)
assert posted == [], "fetch failure cleared the website's upcoming show"
assert armed({}) is False  # (player idle) - and no exception

# callbacks.py: queue and exit - NO network I/O (fppd blocks on this process)
gc.EVENTS_PATH = os.path.join(tempfile.mkdtemp(), "events.queue")


def no_network(*a, **k):
    raise AssertionError("callbacks.py must not touch the network")


for fn in ("arm_board", "disarm_board", "_post_website", "fpp_get_json", "find_scheduled_window",
           "report_website_status", "_get_json"):
    setattr(gc, fn, no_network)
play = lambda action, name, **entry: callbacks.handle_playlist(log, json.dumps(
    {"Action": action, "name": name, "currentEntry": entry}))
play("query_next", "Show")  # fires constantly; not queued
assert gc.drain_events() == []
play("start", "Show")
play("playing", "Show", note="Jingle", mediaName="j.mp3")
play("stop", "Show")
queued = gc.drain_events()
assert [e["action"] for e in queued] == ["start", "playing", "stop"]  # order kept
assert queued[1]["note"] == "Jingle" and queued[1]["media"] == "j.mp3"

# a backlog from a long-dead daemon is dropped, not replayed
play("playing", "Show", note="old")
with open(gc.EVENTS_PATH) as f:
    old = json.loads(f.readline())
old["ts"] -= gc.EVENT_MAX_AGE_SECONDS + 10
with open(gc.EVENTS_PATH, "w") as f:
    f.write(json.dumps(old) + "\n")
assert gc.drain_events() == []

# daemon side: arms on start, ignores idle (empty-name) events, newest state wins
importlib.reload(gc)
gc.EVENTS_PATH = os.path.join(tempfile.mkdtemp(), "events.queue")
arms, reported_to_site, site_ok = [], [], [True]
gc.arm_board = lambda cfg, logger: arms.append(1)
gc.find_scheduled_window = lambda *a: None
gc.report_website_status = lambda cfg, logger, song, status, *a: (reported_to_site.append((song, status)) or site_ok[0])
WCFG = {"watched_playlists": [], "website": {"enabled": True}}


def feed(*evs):
    for action, name, note in evs:
        gc.queue_event({"action": action, "name": name, "note": note, "media": ""})
    relay_daemon.handle_queued_events(WCFG, log)


feed(("playing", "", ""))  # stray idle "playing"
assert reported_to_site == [] and arms == []
feed(("start", "Show", ""), ("playing", "Show", "Jingle"))
assert arms == [1] and reported_to_site == [("Jingle", "playing")]
# a "stopped" must never overtake the "playing" fired before it, nor lose to an older one
feed(("playing", "Show", "Song B"), ("stop", "Show", ""))
assert reported_to_site[-1] == ("", "stopped")
feed(("stop", "Show", ""), ("playing", "Show", "Song C"))
assert reported_to_site[-1] == ("Song C", "playing")
# failed POST stays pending and is retried on the next poll
site_ok[0] = False
feed(("playing", "Show", "Song D"))
assert relay_daemon._pending_site == ("Song D", "Show")
site_ok[0] = True
relay_daemon.flush_site(WCFG, log)
assert relay_daemon._pending_site is None and reported_to_site[-1] == ("Song D", "playing")

# --- stuck "playing": real report_website_status, file-backed state, stubbed POST ---
importlib.reload(gc)  # undo the stubs above
gc.LAST_REPORT_PATH = os.path.join(tempfile.mkdtemp(), "last.json")
sent, up = [], [True]
gc._post_website = lambda cfg, logger, f: (sent.append(f) or up[0])
CFG = {"website": {"enabled": True}}

gc.report_website_status(CFG, log, "Song", "playing")
gc.report_website_status(CFG, log, "Song", "playing")  # FPP's start+playing double event
assert len(sent) == 1, "duplicate start+playing should post once"

gc.clear_stale_playing(CFG, log, time.time())  # 'playing' reported <5s ago: could be a new show
assert len(sent) == 1
last = gc._load_last_report()
last["ts"] -= 60
gc._save_last_report(last)

up[0] = False  # network down when the stale 'playing' gets cleared
gc.clear_stale_playing(CFG, log, time.time())
assert sent[-1]["status"] == "stopped" and gc._load_last_report()["status"] == "playing"
up[0] = True  # next poll retries and succeeds
gc.clear_stale_playing(CFG, log, time.time())
assert gc._load_last_report()["status"] == "stopped"
n = len(sent)
gc.clear_stale_playing(CFG, log, time.time())  # already stopped: nothing to do
assert len(sent) == n

# --- energy: spec example, cached for the TTL, last good value survives a dead board ---
gc.ENERGY_CACHE_PATH = os.path.join(tempfile.mkdtemp(), "energy.json")
board = {"rateCents": 13.20,
         "current": {"year": 2026, "month": 10, "totalWh": 18452.37, "circuits": []},
         "history": [{"year": 2026, "month": 9, "totalWh": 40211.50, "circuits": []}]}
fetches = []
gc._get_json = lambda url, timeout: (fetches.append(url) or board)
ECFG = {"board_host": "b", "website": {"enabled": True}}
sent.clear()

gc.report_energy(ECFG, log)
gc.report_energy(ECFG, log)  # inside the 60s TTL: no refetch, nothing changed, no repost
assert len(fetches) == 1 and len(sent) == 1
assert sent[0]["energyMonthCost"] == 2.44 and sent[0]["energyTotalCost"] == 7.74
assert sent[0]["energyMonth"] == "2026-10" and sent[0]["energyTotalWh"] == 58663.87


def board_down(url, timeout):
    raise OSError("down")


gc._get_json = board_down
with open(gc.ENERGY_CACHE_PATH) as f:
    cache = json.load(f)
cache["tried"] -= 120  # TTL expired
with open(gc.ENERGY_CACHE_PATH, "w") as f:
    json.dump(cache, f)
assert gc.energy_history(ECFG, log) == board, "dead board must fall back to the cached totals"
print("ok")
