# dock-report, increment 1: spec for implementation

Author: Captain Flint. Reviewers whose constraints this encodes: Araminta (kanban
t_48ab905b) and Gemini Aragon (opencode plan mode). David's direction: endpoints, tests,
deterministic, coding by Gemini Aragon only.

Scope of this increment: the ship's dock on bouldersway, with `--host` as a parameter so
Araminta's dock can be added later without a rewrite. Read-only against the ship: no
writes, no docker, no container rebuild. The dock is under David's hold.

## Files

Create exactly two tracked files in this worktree, and nothing else:

- `scripts/dock_state.py`: the collector and the pure reconciler. No printing, no argparse.
- `scripts/dock-report.py`: the CLI. Argparse, renders table or JSON, exit codes.

Add `tests/test_dock_report.py`. Do not modify `dock-status.py`, `SKILL.md`, `server.py`,
`docker-compose.yml`, or anything else. Do not run `git commit` or `git push`.

## Collection, one ssh pass

Defaults: host `bouldersway` (alias `ssh bouldersway@100.92.121.38` when no ssh alias
exists), dock base `http://127.0.0.1:9876`, library root `/srv/jellyfin/media`, downloads
root `/srv/jellyfin/pirate-dock/downloads`.

Collect in a single remote command and return one JSON document: `/status`, `/queue`,
`/downloads/status-jobs`, `/downloads/list`, `/downloads/active`, plus a `find` output of
`path, type, size, mtime` for the two roots, two levels deep for the library and full depth
for the downloads root.

Secrets: `/queue` and `/downloads/status-jobs` can carry `rpc_secret`. Strip any key
matching `secret|token|password|apikey` in the collector before it is returned or logged.
Nothing that looks like a credential may appear in output, error text or test fixtures.

## Reconciler, pure functions over collected data

Inputs: the collected dict plus an optional events ledger (JSONL, read only, may be
absent), plus `now` injected by the caller. No wall clock inside.

1. `inflight`: a `/queue` job with status `downloading`, or a name starting `[METADATA]`.
2. `complete_size_matched`: a start event with `expected.size` equal to the payload bytes on
   disk, and no `.aria2` control file in that payload directory.
3. `complete_unverified`: no control file and not in the queue, but no matching start event.
   Never call this complete on its own; label it `complete (unverified)`.
4. `lost`: a start event with no queue job, no payload on disk and no promote event. A start
   event younger than 10 minutes is `starting`, not lost.
5. `verified`: an event with per-file `cmp` verdicts.
6. `promoted`: an event with an exact `dest` path present on disk with matching byte size.
   Match by recorded path, never by name: promotes rename into `Title (Year)/`. If no dest is
   recorded, render `unknown`, never `not promoted`.
7. `dead_weight`: dot-prefixed regular files under either root older than 60 minutes, empty
   directories older than 7 days, and aria2 log bytes in the downloads root. Do not invent a
   `gid` field: it does not exist in status-jobs.
8. `scanned`: the scan is the last step of a transfer (David, 2026-12-13). A promote event
   with no `scan` event after it, or with a scan event whose item verification failed, must
   render as `promoted, unscanned` and never as available to watch. See
   `SPEC-scan-watchdog.md` for the mechanism that fires the scan; this report only has to
   tell the truth about whether it happened.


Trust order for "tracked": ledger start event with expected name and size, then live
`/queue`, then `.aria2` control file on disk, then status-jobs. Status jobs contributes
launch times and dead-weight rows only.

## CLI

- Default output: table, sections `env`, `inflight`, `finished`, `promoted`, `dead weight`,
  `lost`. Columns fixed, one byte-formatting rule, stable sort keys, times in Europe/London
  `hh:mm` for today and `dd Mmm hh:mm` otherwise.
- `--json`: one object with `schema_version`, ISO-8601 UTC timestamps, no prose.
- `--section NAME` for one block. `--host`, `--library-root`, `--downloads-root`,
  `--events FILE`, `--now ISO8601`, `--timeout`.
- Exit 0 clean; exit 2 if the dock is unreachable or `/status` reports the tunnel down.
- Reuse the in-flight column order David already agreed for `dock-status.py`
  (`ITEM | STATE | % | SIZE | DL | PEERS | HEALTH | TIME`); do not invent a second one.

## Tests

pytest, stdlib only, no network, no docker. Fixture JSON captured from the live ship once,
with secrets stripped, committed under `tests/fixtures/`. Cover: each rule above, including
the 2026-12-13 sequence (start 07:41, paused 08:14, restarted 08:17, purged 09:10, restarted
16:45, complete 17:48, promoted 17:53) rendering as one history, and the purge rendering as
`lost`, not complete. Structural assertions on the JSON plus narrow formatting tests; no
full-table golden file. One live smoke test marked `live`, skipped by default.
