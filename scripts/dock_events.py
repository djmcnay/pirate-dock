"""dock_events: atomic JSONL ledger emitter and Jellyfin scan poll helper."""
from __future__ import annotations

import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

DEFAULT_EVENTS_FILE = str(Path.home() / ".local" / "state" / "dock-events.jsonl")
ENVELOPE_KEYS = ("v", "ts", "event", "key", "job_id", "infohash", "actor", "item")
_BTIH_RE = re.compile(r"xt=urn:(?:btih|btmh):([A-Za-z0-9]+)", re.I)


def events_file_path(override: str | Path | None = None) -> Path:
    val = str(override or os.environ.get("DOCK_EVENTS_FILE") or "").strip()
    return Path(val or DEFAULT_EVENTS_FILE).expanduser()


def is_dry_run(explicit: bool | None = None, argv: Sequence[str] | None = None) -> bool:
    if explicit is not None:
        return bool(explicit)
    if os.environ.get("DOCK_DRY_RUN", "").strip().lower() in ("1", "true", "yes"):
        return True
    return "--dry-run" in (sys.argv[1:] if argv is None else argv)


def extract_magnet_metadata(magnet: str) -> dict[str, str | None]:
    m = _BTIH_RE.search(magnet or "")
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(magnet or "").query)
    dn = qs.get("dn", [None])[0]
    return {"infohash": m.group(1).lower() if m else None, "dn": urllib.parse.unquote_plus(dn.strip()) if dn and dn.strip() else None}


def _pack_line(rec: dict[str, Any]) -> bytes:
    raw = (json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    if len(raw) < 4096:
        return raw
    rec = dict(rec)
    for k in ("detail", "reason", "evidence"):
        if isinstance(rec.get(k), str) and len(rec[k]) > 200:
            rec[k] = rec[k][:197] + "..."
    for k in ("files", "dest"):
        while isinstance(rec.get(k), list) and rec[k] and len((json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")) >= 4096:
            rec[k] = rec[k][:-1]
    for k, v in list(rec.items()):
        if k not in ENVELOPE_KEYS and isinstance(v, str) and len(v) > 64:
            rec[k] = v[:61] + "..."
    for k in [k for k in list(rec.keys()) if k not in ENVELOPE_KEYS]:
        if len((json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")) < 4096:
            break
        rec.pop(k, None)
    for k in ("item", "key", "actor", "job_id", "infohash"):
        if len((json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")) < 4096:
            break
        if isinstance(rec.get(k), str) and len(rec[k]) > 256:
            rec[k] = rec[k][:253] + "..."
    return (json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def emit(event: str, **fields: Any) -> dict[str, Any] | None:
    try:
        dry, ev_file = fields.pop("dry_run", None), fields.pop("events_file", None)
        if is_dry_run(explicit=dry):
            return None
        raw_key, raw_item = fields.pop("key", None), fields.pop("item", None)
        base = os.path.basename(str(raw_key if raw_key is not None else (raw_item or "")).rstrip("/"))
        key_val = base if base else None
        item_val = str(raw_item if raw_item is not None else (key_val or "")) or None
        job_id = fields.pop("job_id") if "job_id" in fields else (os.environ.get("DOCK_JOB_ID") or None)
        infohash = fields.pop("infohash") if "infohash" in fields else (os.environ.get("DOCK_INFOHASH") or None)
        actor = fields.pop("actor", None) or f"{os.path.basename(sys.argv[0] if sys.argv and sys.argv[0] else 'python')}:{os.getpid()}"
        ts_in = fields.pop("ts", None)
        ts = ts_in if isinstance(ts_in, str) and ts_in.endswith("Z") else datetime.fromtimestamp(float(ts_in), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(ts_in, (int, float)) else datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec: dict[str, Any] = {"v": int(fields.pop("v", 1)), "ts": ts, "event": str(event), "key": key_val, "job_id": job_id, "infohash": infohash, "actor": str(actor), "item": item_val}
        rec.update({k: v for k, v in fields.items() if k not in ENVELOPE_KEYS})
        payload, path = _pack_line(rec), events_file_path(ev_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        return rec
    except Exception as exc:
        try:
            sys.stderr.write(f"[dock_events] {exc}\n")
        except Exception:
            pass
        return None


def _parse_iso(ts: Any) -> float | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], ts.strip().replace("Z", "+00:00"))
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _match_item(target: Path, items: list[dict[str, Any]]) -> dict[str, Any] | None:
    t_str, t_name = str(target).rstrip("/"), target.name
    for it in items:
        if not isinstance(it, dict):
            continue
        paths = [str(it.get("Path") or "").rstrip("/")] + [str(m.get("Path") or "").rstrip("/") for m in (it.get("MediaSources") or []) if isinstance(m, dict)]
        if any(p and (p == t_str or p.startswith(t_str + "/") or t_str.startswith(p + "/")) for p in paths):
            return it
    return next((it for it in items if isinstance(it, dict) and Path(str(it.get("Path") or "")).name == t_name), None)


def refresh_and_verify_scan(
    *, key: str | None, item: str | None = None, fired_by: str, target: str | Path, noop: bool = False,
    auth_header: str | None = None, jellyfin_base: str = "http://localhost:8096",
    targets_to_verify: Iterable[str | Path] | None = None, http_fn: Callable[[str, str], tuple[int, Any]] | None = None,
    clock: Callable[[], float] = time.time, sleeper: Callable[[float], None] = time.sleep,
    poll_timeout: float = 120.0, poll_interval: float = 1.0, dry_run: bool | None = None,
    job_id: str | None = None, infohash: str | None = None, actor: str | None = None,
    events_file: str | Path | None = None, log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    common: dict[str, Any] = {"key": key, "item": item or key, "dry_run": dry_run, "events_file": events_file}
    for k, v in (("job_id", job_id), ("infohash", infohash), ("actor", actor)):
        if v is not None:
            common[k] = v
    if http_fn is None:
        if not auth_header:
            if log_fn:
                log_fn("  (skipping library scan — no auth)")
            emit("scan_requested", fired_by=fired_by, http_status=None, target=str(target), noop=bool(noop), **common)
            emit("scan_done", seconds=None, indexed=None, evidence="accepted-unconfirmed", noop=bool(noop), **common)
            return {"http_status": None, "seconds": None, "indexed": None, "evidence": "accepted-unconfirmed", "noop": bool(noop)}
        base = jellyfin_base.rstrip("/")
        def _http(method: str, path: str) -> tuple[int, Any]:
            req = urllib.request.Request(f"{base}{path}", method=method, headers={"Authorization": auth_header})
            with urllib.request.urlopen(req, timeout=30) as r:
                b = r.read()
                return getattr(r, "status", 200), (json.loads(b.decode("utf-8", errors="replace")) if b else None)
        http_fn = _http

    prior_end = None
    try:
        st_pre, t_pre = http_fn("GET", "/ScheduledTasks")
        task_pre = next((t for t in (t_pre or []) if isinstance(t, dict) and (t.get("Name") == "Scan Media Library" or t.get("Key") == "RefreshLibrary")), None) if st_pre == 200 else None
        prior_end = _parse_iso((task_pre.get("LastExecutionResult") or {}).get("EndTimeUtc")) if task_pre else None
    except Exception:
        pass

    http_status: int | None = None
    try:
        st_code, _ = http_fn("POST", "/Library/Refresh")
        http_status = int(st_code) if st_code is not None else 204
        if log_fn:
            log_fn(f"  library scan triggered: HTTP {http_status}")
    except urllib.error.HTTPError as e:
        http_status = int(e.code)
        if log_fn:
            log_fn(f"  library scan FAILED: HTTP {http_status}")
    except Exception as e:
        if log_fn:
            log_fn(f"  library scan FAILED: {e}")

    emit("scan_requested", fired_by=fired_by, http_status=http_status, target=str(target), noop=bool(noop), **common)
    if http_status is None or http_status >= 400:
        emit("scan_done", seconds=None, indexed=None, evidence="accepted-unconfirmed", noop=bool(noop), **common)
        return {"http_status": http_status, "seconds": None, "indexed": None, "evidence": "accepted-unconfirmed", "noop": bool(noop)}

    start_ts, saw_run, done, polled = clock(), False, False, False
    while True:
        elapsed = clock() - start_ts
        try:
            st_p, t_data = http_fn("GET", "/ScheduledTasks")
        except Exception:
            break
        task = next((t for t in (t_data or []) if isinstance(t, dict) and (t.get("Name") == "Scan Media Library" or t.get("Key") == "RefreshLibrary")), None) if st_p == 200 and isinstance(t_data, list) else None
        if task is None:
            break
        polled = True
        end_ep = _parse_iso((task.get("LastExecutionResult") or {}).get("EndTimeUtc"))
        if str(task.get("State") or "") in ("Running", "Cancelling"):
            saw_run = True
        elif saw_run or (end_ep is not None and (prior_end is None or end_ep > prior_end)) or elapsed >= poll_interval:
            done = True
            break
        if elapsed >= poll_timeout:
            break
        sleeper(poll_interval)

    if not polled or not done:
        secs = round(max(0.0, clock() - start_ts), 3) if polled else None
        emit("scan_done", seconds=secs, indexed=None, evidence="accepted-unconfirmed", noop=bool(noop), **common)
        return {"http_status": http_status, "seconds": secs, "indexed": None, "evidence": "accepted-unconfirmed", "noop": bool(noop)}

    duration = round(max(0.0, clock() - start_ts), 3)
    check_paths = [Path(p) for p in (targets_to_verify or [target])] or [Path(str(target))]
    items_list = None
    try:
        st_i, i_data = http_fn("GET", "/Items?Recursive=true&Fields=Path,MediaSources")
        if st_i == 200 and isinstance(i_data, dict) and isinstance(i_data.get("Items"), list):
            items_list = i_data["Items"]
    except Exception:
        pass

    ids: list[str] = []
    for cp in check_paths:
        m = _match_item(cp, items_list) if items_list is not None else None
        if m is None:
            try:
                st_q, q_d = http_fn("GET", f"/Items?Recursive=true&Fields=Path,MediaSources&SearchTerm={urllib.parse.quote(cp.stem or cp.name)}")
                if st_q == 200 and isinstance(q_d, dict) and isinstance(q_d.get("Items"), list):
                    m = _match_item(cp, q_d["Items"])
            except Exception:
                pass
        if m and m.get("Id"):
            ids.append(str(m["Id"]))

    if len(ids) == len(check_paths) and ids:
        ev_str = f"item:{ids[0]}" if len(ids) == 1 else f"items:{','.join(ids)}"
        emit("scan_done", seconds=duration, indexed=True, evidence=ev_str, noop=bool(noop), **common)
        return {"http_status": http_status, "seconds": duration, "indexed": True, "evidence": ev_str, "noop": bool(noop)}

    emit("scan_done", seconds=duration, indexed=None, evidence="accepted-unconfirmed", noop=bool(noop), **common)
    return {"http_status": http_status, "seconds": duration, "indexed": None, "evidence": "accepted-unconfirmed", "noop": bool(noop)}
