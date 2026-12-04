# Website API: what the FPP plugin sends

The FPP plugin (running on the Pi) pushes show status and energy cost to one
endpoint on the website. This document is everything the website needs to
implement. The plugin only ever sends; the website never calls the Pi.

## Request

- `POST <website url>` (currently `https://lightingupleo.com/scripts/updateData.php`)
- `Content-Type: application/x-www-form-urlencoded`, so PHP fills `$_POST`.
- Every request includes `apiKey`. Reject a missing or wrong key with `401`/`403`
  (compare in constant time). Use HTTPS only, because the key is in the body.
- **Respond `200` with a fast, tiny body (e.g. `ok`) in under 2 seconds.** The
  plugin times out at 2 s and treats a timeout, any non-2xx, or a redirect to a
  login page as failure, then **retries** (so a request that was processed but
  timed out will arrive again). Do not redirect.

## The key rule: partial updates

There are three kinds of message. Each one carries **only its own fields**, and
the three are sent independently, interleaved, at different times. **Update
only the fields present in the request; leave everything else untouched.**

An empty string is a real value meaning "cleared". Test with
`array_key_exists('song', $_POST)`, **not** `isset()` or `empty()`. Otherwise
"show ended" can never clear the song.

## Message 1: Now playing

Sent when a song starts and when playback stops.

| Field | Value |
|---|---|
| `song` | The per-song note set in the FPP playlist editor, or the media filename (e.g. `Wizards in Winter.mp3`) if no note. `""` when stopped. |
| `status` | `playing` or `stopped` (those two only). |
| `scheduledStart` | Start of the Scheduler entry driving this playlist, `2026-10-17T18:00:00`. `""` if it was started manually / nothing scheduled. |
| `scheduledEnd` | Same format, its end. `""` as above. |

All four are always sent together in this message. On `stopped` the other three
are `""`.

## Message 2: Next scheduled show

Sent when the soonest upcoming scheduled show changes (and once when the
plugin's daemon restarts).

| Field | Value |
|---|---|
| `nextPlaylist` | Name of the next scheduled playlist. `""` if none in the next 8 days. |
| `nextScheduledStart` | `2026-10-18T18:00:00`, or `""`. |
| `nextScheduledEnd` | `2026-10-18T18:30:00`, or `""`. |

This never includes the show that is currently playing. When a show starts, the
next message names the one after it.

## Message 3: Energy usage and cost

Sent at most about once a minute, and only when a value changed (so nothing
arrives while the lights are idle).

| Field | Value |
|---|---|
| `energyRateCents` | Electricity rate in cents per kWh, e.g. `13.2`. |
| `energyMonth` | The month the "Month" figures cover, `2026-10`. |
| `energyMonthWh` | Watt-hours used so far this month. |
| `energyMonthCost` | Dollars so far this month (2 decimals). |
| `energyTotalWh` | Watt-hours across every month the board stores. |
| `energyTotalCost` | Dollars across every month the board stores (2 decimals). |

Notes on these numbers:
- Cost is `Wh / 1000 * rateCents / 100`, computed by the plugin; just store and
  display it.
- All months are priced at **today's** rate (the board doesn't record the rate
  each month was billed at).
- "Total" is **not lifetime**: the board keeps the current month plus the last
  24, so `energyTotalWh` can drop when an old month ages out. If a true lifetime
  figure is wanted, the website must accumulate it itself, e.g. by keeping a row
  per `energyMonth` and overwriting that month's `energyMonthWh`/`energyMonthCost`.
- `energyMonthWh` resets when `energyMonth` changes, which is expected.

## Things to handle

- **Times have no timezone.** `scheduledStart`/`scheduledEnd`/`next*` are the
  Pi's local wall-clock time. Store and display them as-is; don't convert from UTC.
- **Treat every string as untrusted.** `song` is free text typed in the FPP
  editor (or a filename); HTML-escape it on output and use prepared statements.
- **Idempotent, last-write-wins.** Retries can repeat a message; applying it
  twice must be harmless.
- **No heartbeat.** The plugin only sends on a change. The website cannot tell
  "Pi offline" from "idle" and cannot tell whether a `playing` is stale. Record a
  server-side `updated_at` per message kind so the page can show "last updated"
  or grey out `playing` after, say, 15 minutes with no update. (The plugin
  corrects a stuck `playing` within about 30 s of FPP going idle, but only if the
  Pi can reach the site.)
- **Storage shape.** One current-status record is enough for messages 1 and 2
  (columns for each field above). Message 3 needs either columns on the same
  record or a small per-month table if history is wanted.

## Minimal handler sketch (PHP)

```php
<?php
if (!hash_equals(API_KEY, $_POST['apiKey'] ?? '')) { http_response_code(401); exit; }

$map = [               // POST field => column; only fields actually sent are written
  'song' => 'song', 'status' => 'status',
  'scheduledStart' => 'scheduled_start', 'scheduledEnd' => 'scheduled_end',
  'nextPlaylist' => 'next_playlist',
  'nextScheduledStart' => 'next_start', 'nextScheduledEnd' => 'next_end',
  'energyRateCents' => 'energy_rate_cents', 'energyMonth' => 'energy_month',
  'energyMonthWh' => 'energy_month_wh', 'energyMonthCost' => 'energy_month_cost',
  'energyTotalWh' => 'energy_total_wh', 'energyTotalCost' => 'energy_total_cost',
];
$set = []; $vals = [];
foreach ($map as $field => $col) {
  if (array_key_exists($field, $_POST)) { $set[] = "$col = ?"; $vals[] = $_POST[$field]; }
}
if ($set) {
  $set[] = 'updated_at = NOW()';
  $pdo->prepare('UPDATE show_status SET ' . implode(', ', $set) . ' WHERE id = 1')->execute($vals);
}
echo 'ok';
```
