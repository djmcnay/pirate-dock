# Increment 2, spec: the scan is the last step of every transfer

David, 2026-12-13: "I think it is important that the scan is always the final step of a
transfer" and "I don't want to have to wait 12 hours between a download I've asked for
downloading and being available to watch."

Tonight the card was copied, verified and reported done at 17:53, and Jellyfin did not know
about it until a scan was forced at 18:40. The scheduled scan is every 12 hours. Prose in a
skill is not a guarantee. This increment makes it mechanical.

## Shape

One script, `scripts/jellyfin-scan-watch.py`, in the dock repo, plus tests. It runs on
araminta from cron over ssh, so nothing has to be installed on the ship and no root is
needed:

    ssh bouldersway@100.92.121.38 python3 /home/bouldersway/GitHub/pirate-dock/scripts/jellyfin-scan-watch.py

It is deterministic: the same library state and the same Jellyfin task state give the same
decision. No LLM, no judgement.

## Decision rule

1. Find the newest media file mtime under the library root (`/srv/jellyfin/media`).
2. Ask Jellyfin for the last completion time of the `Scan Media Library` scheduled task.
   Fall back to a local state file if the API cannot answer, and say which source was used.
3. If newest media mtime is older than the last scan completion plus a 120 second grace, do
   nothing: silence, exit 0. That is the common case on a quiet night.
4. Otherwise POST `/Library/Refresh`, poll the task until it leaves the running state or a
   stated timeout (900 s) passes, then verify by asking the API for the newest files as
   items. Item lookup failures are reported, never swallowed.

## Reporting

Cron contract: empty stdout and exit 0 means nothing happened. Anything to say is printed as
one short block that the cron delivers verbatim: what was newer than what, the refresh status,
the scan duration, and per new file whether the server now carries it, with item ids. Exit 2
if the refresh could not be fired or the scan did not finish in time.

## Constraints

- Read-only on the filesystem. One POST to Jellyfin. No docker, no dock endpoints, no writes
  to the media tree, and it must not run while a promotion copy is in flight: skip any file
  modified in the last 120 seconds.
- Credentials: reuse the repo's `jellyfin_auth()` in `promote-to-media.py`; never print, log
  or return the token or the password. Strip `Token=` from anything echoed on failure.
- The dock is under David's hold: no container work of any kind.

## Tests

pytest, stdlib, no network. Cases: nothing newer than the last scan (silent), newer file
inside the grace window (silent), newer file outside it (refresh fired, task polled), refresh
rejected (exit 2), scan times out (exit 2), API unreachable (falls back to the state file,
says so), newest file is a dot-prefixed temp (ignored, and covered by the prune job). Clock
and HTTP both injected.

## Wiring

Cron on araminta, every 10 minutes, script mode, no agent, delivering to David's Telegram only
when it acts. It does not replace `promote-to-media.py` firing its own scan at the end of a
promote: that stays the fast path, and this is the net underneath it for hand copies and for
anything the promote script misses.
