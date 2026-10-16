"""Run: python test_gfci.py  (no framework; asserts fail loudly)."""
import datetime
import json
import logging

import callbacks
import gfci_common as gc
import relay_daemon

log = logging.getLogger("t")
now = datetime.datetime.now()
hhmm = lambda dt: dt.strftime("%H:%M:%S")


def entry(name, start, end):
    return {"day": 7, "enabled": 1, "startDate": "2020-01-01", "endDate": "2099-12-31",
            "startTime": hhmm(start), "endTime": hhmm(end), "playlist": name}


# next show: soonest FUTURE start, ignoring the one already running
gc.fpp_get_json = lambda cfg, path: [
    entry("Running", now - datetime.timedelta(minutes=5), now + datetime.timedelta(hours=1)),
    entry("Later", now + datetime.timedelta(hours=3), now + datetime.timedelta(hours=4)),
]
assert gc.find_next_scheduled_show({})[0] == "Later"

# a failed /api/schedule fetch must NOT be reported as "nothing upcoming"
posted = []
gc.report_next_show = lambda *a: posted.append(a)


def boom(cfg, path):
    raise OSError("down")


gc.fpp_get_json = boom
relay_daemon.report_upcoming_show({}, log)
assert posted == [], "fetch failure cleared the website's upcoming show"

# callbacks: idle/empty-name "playing" is ignored; a real one is reported
reported = []
gc.load_config = lambda: {"watched_playlists": []}
gc.report_website_status = lambda cfg, logger, song, status, *a: reported.append((song, status))
gc.find_scheduled_window = lambda *a: None
callbacks.handle_playlist(log, json.dumps({"Action": "playing", "name": ""}))
assert reported == []
callbacks.handle_playlist(log, json.dumps(
    {"Action": "playing", "name": "Show", "currentEntry": {"note": "Jingle", "mediaName": "j.mp3"}}))
assert reported == [("Jingle", "playing")]
callbacks.handle_playlist(log, json.dumps({"Action": "stop", "name": "Show"}))
assert reported[-1] == ("", "stopped")
print("ok")
