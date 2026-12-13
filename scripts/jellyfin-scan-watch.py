#!/usr/bin/env python3
"""jellyfin-scan-watch: deterministic Jellyfin library scan watchdog.

Runs on bouldersway (or from araminta over ssh via --remote):
  python3 scripts/jellyfin-scan-watch.py
  python3 scripts/jellyfin-scan-watch.py --force
  python3 scripts/jellyfin-scan-watch.py --remote bouldersway@100.92.121.38 [--force]

Decision rule:
  1. Find the newest non-dot media file mtime under /srv/jellyfin/media
     (skipping any file modified in the last 120s so in-flight copies are ignored).
  2. Ask Jellyfin GET /ScheduledTasks for the last completion time of
     "Scan Media Library". Fall back to local state file if the API cannot answer,
     and report which source was used.
  3. If newest media mtime <= last scan completion + 120s grace (and not --force):
     silent exit 0.
  4. Otherwise POST /Library/Refresh, poll GET /ScheduledTasks until the scan task
     leaves the running state or 900s pass, then verify the newest files via
     GET /Items and print one concise report block. Exit 2 if refresh fails or
     the scan does not finish in time.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

LIBRARY_ROOT = Path("/srv/jellyfin/media")
JELLYFIN_BASE = "http://127.0.0.1:8096"
STATE_FILE = Path.home() / ".local" / "state" / "jellyfin-scan-watch.json"


def _default_promote_script() -> Path:
    try:
        local = Path(__file__).resolve().parent / "promote-to-media.py"
        if local.exists():
            return local
    except NameError:
        pass
    for candidate in (
        Path("/home/bouldersway/GitHub/pirate-dock/scripts/promote-to-media.py"),
        Path.home() / "GitHub" / "pirate-dock" / "scripts" / "promote-to-media.py",
        Path.home() / "Documents" / "GitHub" / "pirate-dock" / "scripts" / "promote-to-media.py",
    ):
        if candidate.exists():
            return candidate
    return Path("/home/bouldersway/GitHub/pirate-dock/scripts/promote-to-media.py")


PROMOTE_SCRIPT = _default_promote_script()

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".webm", ".mov", ".wmv", ".ts", ".m4v"}
GRACE_SECONDS = 120
IN_FLIGHT_SECONDS = 120
SCAN_TIMEOUT_SECONDS = 900
POLL_INTERVAL_SECONDS = 2.0
TASK_NAME = "Scan Media Library"
TASK_KEY = "RefreshLibrary"

_TOKEN_RE = re.compile(r'(?i)(Token\s*=\s*"?)[^"\s,;)]+("?)')
_PW_RE = re.compile(r'(?i)("Pw"\s*:\s*")[^"]*(")')


def redact(text: object) -> str:
    """Strip any Token= or password value from error/log text."""
    s = str(text)
    s = _TOKEN_RE.sub(r"\1<redacted>\2", s)
    s = _PW_RE.sub(r"\1<redacted>\2", s)
    return s


def load_auth_header(
    promote_script: Path = PROMOTE_SCRIPT,
    base_url: str = JELLYFIN_BASE,
) -> str:
    """Import promote-to-media.py by path and call its jellyfin_auth().

    Never prints, logs, or returns the raw token or password to callers that
    emit output; errors have Token= stripped.
    """
    spec = importlib.util.spec_from_file_location("_promote_to_media", str(promote_script))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load auth helper from {promote_script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if base_url:
        setattr(mod, "JELLYFIN", base_url.rstrip("/"))
    ah = mod.jellyfin_auth()
    if not ah or not isinstance(ah, str):
        raise RuntimeError("jellyfin_auth() returned no header")
    return ah


def default_http(
    method: str,
    path: str,
    auth_header: str,
    base_url: str = JELLYFIN_BASE,
    timeout: float = 30.0,
) -> tuple[int, object]:
    """Perform an HTTP request against Jellyfin and return (status_code, parsed_json_or_None)."""
    url = f"{base_url.rstrip('/')}{path}"
    req = urllib.request.Request(url, method=method, headers={"Authorization": auth_header})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read()
            if not raw:
                return status, None
            return status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} on {method} {path}: {redact(e.reason)}") from None
    except Exception as e:
        raise RuntimeError(f"{method} {path} failed: {redact(e)}") from None


def is_dot_path(path: Path, root: Path) -> bool:
    """Return True if the file or any relative path component starts with '.'."""
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        rel_parts = path.parts
    return any(part.startswith(".") for part in rel_parts)


def find_media_files(
    library_root: Path = LIBRARY_ROOT,
    now: float | None = None,
    in_flight_window: float = IN_FLIGHT_SECONDS,
    exts: Iterable[str] = VIDEO_EXTS,
) -> list[tuple[float, Path]]:
    """Return sorted (mtime, Path) for non-dot media files under library_root.

    Skips any file modified within the last `in_flight_window` seconds so a
    promotion copy in flight is never scanned mid-write.
    """
    if not library_root.exists():
        return []
    ext_set = {e.lower() for e in exts}
    found: list[tuple[float, Path]] = []
    for dirpath, dirnames, filenames in os.walk(library_root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        base = Path(dirpath)
        if is_dot_path(base, library_root):
            continue
        for fname in filenames:
            if fname.startswith("."):
                continue
            p = base / fname
            if p.suffix.lower() not in ext_set:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if not os.path.isfile(p):
                continue
            if now is not None and in_flight_window > 0 and (now - st.st_mtime) < in_flight_window:
                continue
            found.append((st.st_mtime, p))
    found.sort(key=lambda item: (item[0], str(item[1])))
    return found


def parse_iso_utc(ts: str) -> float:
    """Parse Jellyfin ISO-8601 UTC timestamp (with up to 7 fractional digits) to epoch seconds."""
    s = ts.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?([+-]\d{2}:\d{2})?$", s)
    if m:
        head, frac, tz = m.group(1), m.group(2) or "", m.group(3) or "+00:00"
        frac6 = (frac + "000000")[:6]
        s = f"{head}.{frac6}{tz}"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def fmt_ts(epoch: float | None) -> str:
    if epoch is None:
        return "never"
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def read_state_last_scan(state_file: Path = STATE_FILE) -> float | None:
    try:
        if state_file.exists():
            data = json.loads(state_file.read_text(encoding="utf-8"))
            val = data.get("last_scan_end_epoch")
            if isinstance(val, (int, float)):
                return float(val)
            iso = data.get("last_scan_end_utc")
            if isinstance(iso, str) and iso:
                return parse_iso_utc(iso)
    except Exception:
        return None
    return None


def write_state_last_scan(epoch: float, state_file: Path = STATE_FILE) -> None:
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "last_scan_end_epoch": float(epoch),
            "last_scan_end_utc": fmt_ts(epoch),
        }
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(state_file)
    except OSError:
        pass


def find_scan_task(tasks: object) -> dict | None:
    if not isinstance(tasks, list):
        return None
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if t.get("Name") == TASK_NAME or t.get("Key") == TASK_KEY:
            return t
    return None


def get_last_scan_info(
    http_fn: Callable[[str, str], tuple[int, object]],
    state_file: Path = STATE_FILE,
) -> tuple[float | None, str, dict | None]:
    """Return (last_scan_epoch, source_description, task_dict_or_None).

    Tries GET /ScheduledTasks first; if the API fails or has no timestamp,
    falls back to the local state file and labels which source was used.
    """
    try:
        _status, data = http_fn("GET", "/ScheduledTasks")
        task = find_scan_task(data)
        if task is not None:
            last = task.get("LastExecutionResult") or {}
            end_utc = last.get("EndTimeUtc")
            if isinstance(end_utc, str) and end_utc.strip():
                epoch = parse_iso_utc(end_utc)
                write_state_last_scan(epoch, state_file=state_file)
                return epoch, "Jellyfin API (GET /ScheduledTasks)", task
        fallback = read_state_last_scan(state_file)
        if fallback is not None:
            return fallback, f"state file ({state_file}; task had no EndTimeUtc)", task
        return None, "Jellyfin API (no prior scan recorded)", task
    except Exception as e:
        err = redact(e)
        fallback = read_state_last_scan(state_file)
        if fallback is not None:
            return fallback, f"state file fallback ({state_file}; API error: {err})", None
        return None, f"state file fallback (none available; API error: {err})", None


def match_item_for_file(file_path: Path, items: list[dict]) -> dict | None:
    """Match a library file path against Jellyfin /Items records (Path or MediaSources)."""
    target = str(file_path)
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("Path") == target:
            return item
        for ms in item.get("MediaSources") or []:
            if isinstance(ms, dict) and ms.get("Path") == target:
                return item
    # Secondary match: parent folder or exact filename match if paths were remapped
    for item in items:
        if not isinstance(item, dict):
            continue
        ipath = item.get("Path")
        if isinstance(ipath, str) and Path(ipath).name == file_path.name:
            return item
    return None


def verify_files_in_jellyfin(
    files: list[Path],
    http_fn: Callable[[str, str], tuple[int, object]],
) -> list[tuple[Path, str | None, str]]:
    """Verify each file in `files` via GET /Items.

    Returns list of (file_path, item_id_or_None, status_detail).
    """
    results: list[tuple[Path, str | None, str]] = []
    if not files:
        return results

    all_items: list[dict] | None = None
    bulk_error: str | None = None
    try:
        _status, data = http_fn("GET", "/Items?Recursive=true&Fields=Path,MediaSources")
        if isinstance(data, dict) and isinstance(data.get("Items"), list):
            all_items = data["Items"]
        else:
            bulk_error = "unexpected /Items payload"
    except Exception as e:
        bulk_error = redact(e)

    for fpath in files:
        if all_items is not None:
            matched = match_item_for_file(fpath, all_items)
            if matched and matched.get("Id"):
                iid = str(matched["Id"])
                name = matched.get("Name") or fpath.stem
                results.append((fpath, iid, f"verified (item id={iid}, name={name!r})"))
                continue

        # Per-file targeted query fallback / verification
        term = urllib.parse.quote(fpath.stem)
        try:
            _st, sdata = http_fn(
                "GET",
                f"/Items?Recursive=true&Fields=Path,MediaSources&SearchTerm={term}",
            )
            sitems = sdata.get("Items", []) if isinstance(sdata, dict) else []
            matched = match_item_for_file(fpath, sitems) if isinstance(sitems, list) else None
            if matched and matched.get("Id"):
                iid = str(matched["Id"])
                name = matched.get("Name") or fpath.stem
                results.append((fpath, iid, f"verified (item id={iid}, name={name!r})"))
            else:
                if bulk_error:
                    results.append((fpath, None, f"MISSING (lookup error: {bulk_error})"))
                else:
                    results.append((fpath, None, "MISSING (not indexed in Jellyfin /Items)"))
        except Exception as e:
            results.append((fpath, None, f"MISSING (lookup error: {redact(e)})"))

    return results


def select_files_to_verify(
    media_files: list[tuple[float, Path]],
    last_scan_epoch: float | None,
    grace_seconds: float = GRACE_SECONDS,
    max_newest: int = 5,
) -> list[tuple[float, Path]]:
    """Pick the files newer than the last scan (or the newest folder/files on --force)."""
    if not media_files:
        return []
    if last_scan_epoch is not None:
        cutoff = last_scan_epoch + grace_seconds
        newer = [item for item in media_files if item[0] > cutoff]
        if newer:
            return newer
    # When forced (or no prior scan), verify all files in the newest file's parent directory
    # (e.g. both Main Card and Prelims of the newest event) or up to max_newest newest files.
    newest_mtime, newest_path = media_files[-1]
    same_parent = [item for item in media_files if item[1].parent == newest_path.parent]
    if same_parent:
        return same_parent[-max_newest:]
    return media_files[-max_newest:]


def run_watchdog(
    library_root: Path = LIBRARY_ROOT,
    state_file: Path = STATE_FILE,
    force: bool = False,
    clock: Callable[[], float] = time.time,
    sleeper: Callable[[float], None] = time.sleep,
    http_fn: Callable[[str, str], tuple[int, object]] | None = None,
    auth_fn: Callable[[], str] | None = None,
    grace_seconds: float = GRACE_SECONDS,
    in_flight_seconds: float = IN_FLIGHT_SECONDS,
    scan_timeout_seconds: float = SCAN_TIMEOUT_SECONDS,
    poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
) -> tuple[int, str]:
    """Run one deterministic scan-watchdog check.

    Returns (exit_code, output_text).
    When nothing needs to be done, returns (0, "").
    """
    now = clock()
    media = find_media_files(
        library_root=library_root,
        now=now,
        in_flight_window=in_flight_seconds,
    )
    if not media and not force:
        return 0, ""

    newest_mtime, newest_path = media[-1] if media else (None, None)

    if http_fn is None:
        auth_loader = auth_fn or load_auth_header
        try:
            ah = auth_loader()
        except Exception as e:
            ah_err = redact(e)

            def _failing_http(method: str, path: str) -> tuple[int, object]:
                raise RuntimeError(f"auth unavailable: {ah_err}")

            http_fn = _failing_http
        else:
            http_fn = lambda method, path: default_http(method, path, ah)

    last_scan_epoch, scan_source, _initial_task = get_last_scan_info(http_fn, state_file=state_file)
    used_fallback = "fallback" in scan_source.lower() or "state file" in scan_source.lower()

    needs_scan = force
    reason = "--force requested" if force else ""
    if not needs_scan and newest_mtime is not None:
        if last_scan_epoch is None:
            needs_scan = True
            reason = f"no previous scan timestamp ({scan_source})"
        elif newest_mtime > (last_scan_epoch + grace_seconds):
            delta = int(newest_mtime - last_scan_epoch)
            needs_scan = True
            reason = f"newest media is {delta}s newer than last scan (> {int(grace_seconds)}s grace)"

    if not needs_scan:
        if used_fallback:
            try:
                rel = newest_path.relative_to(library_root) if newest_path else Path("(none)")
            except ValueError:
                rel = newest_path or Path("(none)")
            lines = [
                "jellyfin-scan-watch: no scan needed (state file fallback used)",
                f"  scan source : {scan_source}",
                f"  last scan   : {fmt_ts(last_scan_epoch)}",
                f"  newest media: {rel} ({fmt_ts(newest_mtime)})",
            ]
            return 0, "\n".join(lines)
        return 0, ""

    try:
        rel_newest = newest_path.relative_to(library_root) if newest_path else Path("(none)")
    except ValueError:
        rel_newest = newest_path or Path("(none)")

    lines: list[str] = [
        f"jellyfin-scan-watch: action triggered ({reason})",
        f"  scan source : {scan_source}",
        f"  last scan   : {fmt_ts(last_scan_epoch)}",
        f"  newest media: {rel_newest} ({fmt_ts(newest_mtime)})",
    ]

    # Fire POST /Library/Refresh
    try:
        post_status, _ = http_fn("POST", "/Library/Refresh")
        if post_status and int(post_status) >= 400:
            lines.append(f"  refresh     : FAILED (HTTP {post_status})")
            return 2, "\n".join(lines)
        lines.append(f"  refresh     : POST /Library/Refresh HTTP {post_status or 204}")
    except Exception as e:
        lines.append(f"  refresh     : FAILED ({redact(e)})")
        return 2, "\n".join(lines)

    # Poll GET /ScheduledTasks until Scan Media Library leaves Running/Cancelling or timeout
    start_poll = clock()
    saw_running = False
    completed_task: dict | None = None
    timed_out = False
    poll_error: str | None = None

    while True:
        elapsed = clock() - start_poll
        try:
            _st, tasks_data = http_fn("GET", "/ScheduledTasks")
            task = find_scan_task(tasks_data)
        except Exception as e:
            poll_error = redact(e)
            task = None

        if task is not None:
            state = str(task.get("State") or "")
            last_res = task.get("LastExecutionResult") or {}
            end_str = last_res.get("EndTimeUtc")
            end_epoch = parse_iso_utc(end_str) if isinstance(end_str, str) and end_str else None

            if state in ("Running", "Cancelling"):
                saw_running = True
            else:
                # Task is Idle: if we saw it running, or its EndTimeUtc advanced past last_scan_epoch,
                # or at least one poll interval passed cleanly, it has finished.
                if saw_running or (
                    end_epoch is not None
                    and (last_scan_epoch is None or end_epoch > last_scan_epoch)
                ) or elapsed >= poll_interval_seconds:
                    completed_task = task
                    if end_epoch is not None:
                        write_state_last_scan(end_epoch, state_file=state_file)
                    else:
                        write_state_last_scan(clock(), state_file=state_file)
                    break

        if elapsed >= scan_timeout_seconds:
            timed_out = True
            break

        sleeper(poll_interval_seconds)

    duration = clock() - start_poll
    if timed_out or completed_task is None:
        detail = f"timed out after {duration:.1f}s"
        if poll_error:
            detail += f" (last error: {poll_error})"
        lines.append(f"  scan status : TIMEOUT ({detail})")
        return 2, "\n".join(lines)

    lines.append(f"  scan status : completed in {duration:.1f}s")

    targets = select_files_to_verify(media, last_scan_epoch, grace_seconds=grace_seconds)
    verifications = verify_files_in_jellyfin([p for _, p in targets], http_fn)
    for fpath, _iid, vdetail in verifications:
        try:
            rel_f = fpath.relative_to(library_root)
        except ValueError:
            rel_f = fpath
        lines.append(f"  item check  : {rel_f} -> {vdetail}")

    return 0, "\n".join(lines)


def run_remote(remote_host: str, force: bool = False) -> int:
    """Execute this script on `remote_host` over ssh by streaming source to python3 -."""
    script_bytes = Path(__file__).read_bytes()
    remote_args = ["python3", "-"]
    if force:
        remote_args.append("--force")
    cmd = ["ssh", "-o", "BatchMode=yes", remote_host, " ".join(remote_args)]
    proc = subprocess.run(cmd, input=script_bytes, capture_output=True)
    if proc.stdout:
        sys.stdout.buffer.write(proc.stdout)
        sys.stdout.buffer.flush()
    if proc.stderr:
        sys.stderr.buffer.write(redact(proc.stderr.decode("utf-8", errors="replace")).encode("utf-8"))
        sys.stderr.buffer.flush()
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic Jellyfin media scan watchdog."
    )
    parser.add_argument(
        "--remote",
        metavar="USER@HOST",
        help="Run the watchdog on USER@HOST over ssh.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force POST /Library/Refresh and item verification even if nothing is newer.",
    )
    parser.add_argument(
        "--library-root",
        type=Path,
        default=LIBRARY_ROOT,
        help="Override media library root (default: /srv/jellyfin/media).",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=STATE_FILE,
        help="Override fallback state file path.",
    )
    args = parser.parse_args(argv)

    if args.remote:
        return run_remote(args.remote, force=args.force)

    code, output = run_watchdog(
        library_root=args.library_root,
        state_file=args.state_file,
        force=args.force,
    )
    if output:
        print(output, flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
