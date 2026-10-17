#!/usr/bin/env python3
"""
GFCI Relay Control - fppd plugin callback script.

FPP's script-plugin hook (src/Plugins.cpp): fppd finds this file by name
(`callbacks.py`), runs `scripts/eventScript <this-file> --list` once at load
for a comma-separated list of event types, then on each event runs
  scripts/eventScript <this-file> --type playlist --data '<json>'
  scripts/eventScript <this-file> --type lifecycle <startup|shutdown>
(There is no `addHookFunction()` API; this callbacks mechanism is it.)

fppd BLOCKS until this process exits, and starts a song's sequence output
only after the callback for it returns - so any slow work here shows up as
"Sequence playback cannot keep up with the media; skipping frames" after
every song change (a 1.2 s website POST = ~1.2 s of skipped frames; an
unreachable relay board = 3 s). So this script does NO network I/O and no
decisions: it appends one JSON line to a local queue (gc.queue_event) and
exits. relay_daemon.py drains the queue in order and does the relay arming
and website reporting, with retries.

What the daemon needs from each event: the action ("start" / "playing" =
a song began / "stop"), the playlist name, and the playing entry's per-song
note (currentEntry.note, from Playlist::GetCurrentEntry() ->
PlaylistEntryBase::GetConfig()) or media filename. /api/fppd/status has no
note, which is why the website gets it from here. See NOTES.md.
"""
import json
import sys
import time

import gfci_common as gc

SUPPORTED_TYPES = "playlist,lifecycle"
QUEUED_ACTIONS = ("start", "playing", "stop")  # not "query_next", which fires constantly


def handle_playlist(logger, data_arg):
    started = time.monotonic()
    try:
        data = json.loads(data_arg)
    except ValueError:
        logger.warning("Could not parse playlist callback --data payload")
        return

    action = data.get("Action", "")
    if action not in QUEUED_ACTIONS:
        return
    entry = data.get("currentEntry") or {}
    gc.queue_event({
        "action": action,
        "name": data.get("name", ""),
        "note": entry.get("note", ""),
        "media": entry.get("mediaName") or entry.get("mediaFilename") or "",
    })
    logger.info("queued %s %r (%.0f ms)", action, data.get("name", ""),
                (time.monotonic() - started) * 1000)


def handle_lifecycle(logger, lifecycle):
    logger.info("fppd %s plugin callbacks", lifecycle)


def main(argv):
    logger = gc.get_logger("callbacks")
    try:
        if "--list" in argv:
            print(SUPPORTED_TYPES)
            return 0

        if "--type" not in argv:
            return 0
        event_type = argv[argv.index("--type") + 1]

        if event_type == "playlist" and "--data" in argv:
            handle_playlist(logger, argv[argv.index("--data") + 1])
        elif event_type == "lifecycle":
            # fppd calls: callbacks --type lifecycle <startup|shutdown>
            lifecycle = argv[argv.index("--type") + 2]
            handle_lifecycle(logger, lifecycle)
    except Exception:  # noqa: BLE001 - must never make fppd's fork/waitpid unhappy
        logger.exception("Unhandled error in callbacks.py argv=%r", argv)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
