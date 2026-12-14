"""Pure collector and reconciler for dock-report (increment 1).

Read-only against the ship: one SSH pass collects API endpoints and filesystem
trees; secrets are stripped before returning; pure reconciler functions classify
inflight, finished (complete_size_matched / complete_unverified / verified),
promoted, dead_weight, and lost items using an injected ``now`` timestamp and
optional events ledger.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

DEFAULT_HOST = "bouldersway"
MEDIA_EXTENSIONS = frozenset(
    {
        ".mkv",
        ".mp4",
        ".avi",
        ".m4v",
        ".mov",
        ".ts",
        ".webm",
        ".wmv",
        ".flv",
        ".mpg",
        ".mpeg",
        ".flac",
        ".mp3",
        ".m4a",
        ".ogg",
        ".opus",
        ".wav",
    }
)

DEFAULT_SSH_FALLBACK = "bouldersway@100.92.121.38"
DEFAULT_DOCK_BASE = "http://127.0.0.1:9876"
DEFAULT_LIBRARY_ROOT = "/srv/jellyfin/media"
DEFAULT_DOWNLOADS_ROOT = "/srv/jellyfin/pirate-dock/downloads"
DEFAULT_EVENTS_PATH = "~/.local/state/dock-events.jsonl"
DEFAULT_EVENTS_REMOTE_PATH = DEFAULT_EVENTS_PATH
DEFAULT_STATE_FILE_PATH = "~/.local/state/dock-autopromote.json"
DEFAULT_TIMEOUT = 25
DEFAULT_UNLEDGERED_SINCE_DAYS = 14

SECRET_KEY_RE = re.compile(r"secret|token|password|apikey", re.IGNORECASE)
SECRET_VALUE_RE = re.compile(
    r"(--rpc-secret(?:=|\s+))(\S+)"
    r"|((?:secret|token|password|apikey)\s*[:=]\s*)(\S+)",
    re.IGNORECASE,
)

ENDPOINTS = (
    ("status", "/status"),
    ("queue", "/queue"),
    ("status_jobs", "/downloads/status-jobs"),
    ("downloads_list", "/downloads/list"),
    ("downloads_active", "/downloads/active"),
)


def strip_secrets(value: Any) -> Any:
    """Recursively remove any dict key matching secret|token|password|apikey
    and scrub credential-like values in strings."""
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if SECRET_KEY_RE.search(key_str):
                continue
            cleaned[key_str] = strip_secrets(v)
        return cleaned
    if isinstance(value, list):
        return [strip_secrets(item) for item in value]
    if isinstance(value, tuple):
        return [strip_secrets(item) for item in value]
    if isinstance(value, str):
        return SECRET_VALUE_RE.sub(lambda m: (m.group(1) or m.group(3)) + "[REDACTED]", value)
    return value


def parse_timestamp(value: Any) -> float | None:
    """Parse an epoch float/int or ISO-8601 string into UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def format_iso_utc(ts: float | int | str | None) -> str | None:
    """Format a timestamp as ISO-8601 UTC (YYYY-MM-DDTHH:MM:SSZ)."""
    epoch = parse_timestamp(ts)
    if epoch is None:
        return None
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_ssh_target(
    host: str = DEFAULT_HOST,
    ssh_config_path: Path | str | None = None,
) -> str:
    """Resolve ``bouldersway`` to ``bouldersway@100.92.121.38`` when no SSH alias exists."""
    target = (host or DEFAULT_HOST).strip()
    if target != DEFAULT_HOST or "@" in target:
        return target
    cfg_paths: list[Path] = []
    if ssh_config_path is not None:
        cfg_paths.append(Path(ssh_config_path))
    else:
        cfg_paths.append(Path.home() / ".ssh" / "config")
        cfg_paths.append(Path("/etc/ssh/ssh_config"))
    alias_re = re.compile(r"^\s*Host\s+(.+)$", re.IGNORECASE)
    for cfg in cfg_paths:
        try:
            if not cfg.is_file():
                continue
            for line in cfg.read_text(errors="replace").splitlines():
                line = line.split("#", 1)[0].strip()
                m = alias_re.match(line)
                if not m:
                    continue
                patterns = m.group(1).split()
                if DEFAULT_HOST in patterns:
                    return DEFAULT_HOST
        except OSError:
            continue
    return DEFAULT_SSH_FALLBACK


def encode_remote_probe_config(
    dock_base: str = DEFAULT_DOCK_BASE,
    library_root: str = DEFAULT_LIBRARY_ROOT,
    downloads_root: str = DEFAULT_DOWNLOADS_ROOT,
    timeout: int = DEFAULT_TIMEOUT,
    events_path: str = DEFAULT_EVENTS_PATH,
    state_file_path: str = DEFAULT_STATE_FILE_PATH,
) -> str:
    """Encode the probe configuration as a single URL-safe base64 token."""
    raw = json.dumps(
        {
            "dock_base": dock_base.rstrip("/"),
            "library_root": library_root,
            "downloads_root": downloads_root,
            "timeout": max(1, int(timeout)),
            "events_path": events_path or DEFAULT_EVENTS_PATH,
            "state_file_path": state_file_path or DEFAULT_STATE_FILE_PATH,
        },
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def build_remote_probe_script(
    dock_base: str = DEFAULT_DOCK_BASE,
    library_root: str = DEFAULT_LIBRARY_ROOT,
    downloads_root: str = DEFAULT_DOWNLOADS_ROOT,
    timeout: int = DEFAULT_TIMEOUT,
    events_path: str = DEFAULT_EVENTS_PATH,
    state_file_path: str = DEFAULT_STATE_FILE_PATH,
) -> str:
    """Build the single-pass Python probe streamed over stdin to the remote ship."""
    cfg_b64 = encode_remote_probe_config(
        dock_base=dock_base,
        library_root=library_root,
        downloads_root=downloads_root,
        timeout=timeout,
        events_path=events_path,
        state_file_path=state_file_path,
    )
    return f"""import base64, json, os, re, subprocess, sys, urllib.request, urllib.error

_CFG_B64 = "{cfg_b64}"
CFG = json.loads(base64.urlsafe_b64decode(_CFG_B64.encode("ascii")).decode("utf-8"))
SECRET_RE = re.compile(r"secret|token|password|apikey", re.I)

def strip(v):
    if isinstance(v, dict):
        return {{str(k): strip(val) for k, val in v.items() if not SECRET_RE.search(str(k))}}
    if isinstance(v, list):
        return [strip(x) for x in v]
    if isinstance(v, str):
        v = re.sub(r"(--rpc-secret(?:=|\\s+))(\\S+)", r"\\1[REDACTED]", v, flags=re.I)
        v = re.sub(r"((?:secret|token|password|apikey)\\s*[:=]\\s*)(\\S+)", r"\\1[REDACTED]", v, flags=re.I)
        return v
    return v

def fetch(path):
    url = CFG["dock_base"] + path
    try:
        with urllib.request.urlopen(url, timeout=CFG["timeout"]) as r:
            return strip(json.loads(r.read().decode("utf-8", errors="replace")))
    except Exception as exc:
        return {{"_error": strip(str(exc))}}

def scan_find(root, max_depth=None):
    if not os.path.exists(root):
        return []
    cmd = ["find", root, "-mindepth", "1"]
    if max_depth is not None:
        cmd.extend(["-maxdepth", str(max_depth)])
    cmd.extend(["-printf", "%p\\t%y\\t%s\\t%T@\\n"])
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    rows = []
    if r.returncode == 0 and r.stdout:
        for line in r.stdout.splitlines():
            parts = line.split("\\t")
            if len(parts) != 4:
                continue
            p, ftype, sz, mt = parts
            try:
                size_v = int(sz)
            except ValueError:
                size_v = 0
            try:
                mtime_v = float(mt)
            except ValueError:
                mtime_v = 0.0
            rows.append({{"path": p, "type": ftype, "size": size_v, "mtime": mtime_v}})
        return rows
    # Fallback to os.walk if find -printf is unavailable
    base_depth = root.rstrip("/").count("/")
    for dirpath, dirnames, filenames in os.walk(root):
        depth = dirpath.rstrip("/").count("/") - base_depth
        if max_depth is not None and depth >= max_depth:
            dirnames[:] = []
        for d in list(dirnames):
            full = os.path.join(dirpath, d)
            d_depth = full.rstrip("/").count("/") - base_depth
            if max_depth is not None and d_depth > max_depth:
                continue
            try:
                st = os.lstat(full)
                rows.append({{"path": full, "type": "d", "size": int(st.st_size), "mtime": float(st.st_mtime)}})
            except OSError:
                pass
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            f_depth = full.rstrip("/").count("/") - base_depth
            if max_depth is not None and f_depth > max_depth:
                continue
            try:
                st = os.lstat(full)
                rows.append({{"path": full, "type": "f", "size": int(st.st_size), "mtime": float(st.st_mtime)}})
            except OSError:
                pass
    return rows

def scan_empty_dirs(root):
    if not os.path.exists(root):
        return []
    cmd = ["find", root, "-mindepth", "1", "-type", "d", "-empty", "-printf", "%p\\t%y\\t%s\\t%T@\\n"]
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    rows = []
    if r.returncode == 0:
        for line in (r.stdout or "").splitlines():
            parts = line.split("\\t")
            if len(parts) != 4:
                continue
            p, ftype, sz, mt = parts
            try:
                size_v = int(sz)
            except ValueError:
                size_v = 0
            try:
                mtime_v = float(mt)
            except ValueError:
                mtime_v = 0.0
            rows.append({{"path": p, "type": ftype, "size": size_v, "mtime": mtime_v}})
        return rows
    for dirpath, dirnames, filenames in os.walk(root):
        if dirpath.rstrip("/") == root.rstrip("/"):
            continue
        if not dirnames and not filenames:
            try:
                st = os.lstat(dirpath)
                rows.append({{"path": dirpath, "type": "d", "size": int(st.st_size), "mtime": float(st.st_mtime)}})
            except OSError:
                pass
    return rows

def load_jsonl(path_str):
    if not path_str:
        return []
    p = os.path.expanduser(path_str)
    if not os.path.isfile(p):
        return []
    rows = []
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        rows.append(strip(obj))
                except Exception:
                    continue
    except OSError:
        return []
    return rows

def load_json_dict(path_str):
    if not path_str:
        return {{}}
    p = os.path.expanduser(path_str)
    if not os.path.isfile(p):
        return {{}}
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            obj = json.load(fh)
            return strip(obj) if isinstance(obj, dict) else {{}}
    except Exception:
        return {{}}

doc = {{
    "host": CFG.get("host"),
    "dock_base": CFG["dock_base"],
    "library_root": CFG["library_root"],
    "downloads_root": CFG["downloads_root"],
    "status": fetch("/status"),
    "queue": fetch("/queue"),
    "status_jobs": fetch("/downloads/status-jobs"),
    "downloads_list": fetch("/downloads/list"),
    "downloads_active": fetch("/downloads/active"),
    "events": load_jsonl(CFG.get("events_path", "{DEFAULT_EVENTS_PATH}")),
    "state_file": load_json_dict(CFG.get("state_file_path", "{DEFAULT_STATE_FILE_PATH}")),
    "find": {{
        "library": scan_find(CFG["library_root"], max_depth=None),
        "downloads": scan_find(CFG["downloads_root"], max_depth=None),
        "empty_dirs": {{
            "library": scan_empty_dirs(CFG["library_root"]),
            "downloads": scan_empty_dirs(CFG["downloads_root"]),
        }},
    }},
}}
print(json.dumps(strip(doc), sort_keys=True))
"""


def collect_remote(
    host: str = DEFAULT_HOST,
    dock_base: str = DEFAULT_DOCK_BASE,
    library_root: str = DEFAULT_LIBRARY_ROOT,
    downloads_root: str = DEFAULT_DOWNLOADS_ROOT,
    timeout: int = DEFAULT_TIMEOUT,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ssh_config_path: Path | str | None = None,
    events_path: str | None = None,
    events_remote: str | None = None,
    state_file_path: str | None = None,
) -> dict[str, Any]:
    """Collect all endpoints and filesystem trees in a single remote SSH command."""
    target = resolve_ssh_target(host, ssh_config_path=ssh_config_path)
    ev_path = events_remote or events_path or DEFAULT_EVENTS_REMOTE_PATH
    st_path = state_file_path or DEFAULT_STATE_FILE_PATH
    cfg_b64 = encode_remote_probe_config(
        dock_base=dock_base,
        library_root=library_root,
        downloads_root=downloads_root,
        timeout=timeout,
        events_path=ev_path,
        state_file_path=st_path,
    )
    script = build_remote_probe_script(
        dock_base=dock_base,
        library_root=library_root,
        downloads_root=downloads_root,
        timeout=timeout,
        events_path=ev_path,
        state_file_path=st_path,
    )
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={max(1, int(timeout))}",
        target,
        "python3",
        "-",
        cfg_b64,
    ]
    try:
        proc = runner(
            cmd,
            input=script,
            capture_output=True,
            text=True,
            timeout=max(1, int(timeout)) + 5,
            check=False,
        )
    except Exception as exc:
        return strip_secrets(
            {
                "host": host,
                "ssh_target": target,
                "dock_base": dock_base,
                "library_root": library_root,
                "downloads_root": downloads_root,
                "_error": str(exc),
                "status": {"_error": str(exc)},
                "queue": {"jobs": [], "total": 0},
                "status_jobs": {"jobs": {}},
                "downloads_list": {"downloads": []},
                "downloads_active": {"processes": "none", "tracked_pids": [], "job_logs": []},
                "events": [],
                "find": {"library": [], "downloads": [], "empty_dirs": {"library": [], "downloads": []}},
            }
        )

    if proc.returncode != 0 or not (proc.stdout or "").strip():
        err_msg = (proc.stderr or proc.stdout or f"ssh exited {proc.returncode}").strip()
        return strip_secrets(
            {
                "host": host,
                "ssh_target": target,
                "dock_base": dock_base,
                "library_root": library_root,
                "downloads_root": downloads_root,
                "_error": err_msg,
                "status": {"_error": err_msg},
                "queue": {"jobs": [], "total": 0},
                "status_jobs": {"jobs": {}},
                "downloads_list": {"downloads": []},
                "downloads_active": {"processes": "none", "tracked_pids": [], "job_logs": []},
                "events": [],
                "find": {"library": [], "downloads": [], "empty_dirs": {"library": [], "downloads": []}},
            }
        )

    try:
        parsed = json.loads(proc.stdout)
        if not isinstance(parsed, dict):
            raise ValueError("Collector payload is not a JSON object")
    except Exception as exc:
        return strip_secrets(
            {
                "host": host,
                "ssh_target": target,
                "dock_base": dock_base,
                "library_root": library_root,
                "downloads_root": downloads_root,
                "_error": f"invalid collector JSON: {exc}",
                "status": {"_error": f"invalid collector JSON: {exc}"},
                "queue": {"jobs": [], "total": 0},
                "status_jobs": {"jobs": {}},
                "downloads_list": {"downloads": []},
                "downloads_active": {"processes": "none", "tracked_pids": [], "job_logs": []},
                "events": [],
                "find": {"library": [], "downloads": [], "empty_dirs": {"library": [], "downloads": []}},
            }
        )

    parsed["host"] = host
    parsed["ssh_target"] = target
    parsed.setdefault("dock_base", dock_base)
    parsed.setdefault("library_root", library_root)
    parsed.setdefault("downloads_root", downloads_root)
    parsed["events"] = load_events_ledger(parsed.get("events"))
    return strip_secrets(parsed)


def load_events_ledger(events_source: Path | str | Iterable[str | Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Load an optional JSONL events ledger (read-only; returns [] if absent)."""
    if events_source is None:
        return []
    if isinstance(events_source, (str, Path)):
        path = Path(str(events_source)).expanduser()
        if not path.is_file():
            return []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    out.append(strip_secrets(obj))
            except json.JSONDecodeError:
                continue
        return out
    out = []
    for entry in events_source:
        if isinstance(entry, Mapping):
            out.append(strip_secrets(dict(entry)))
        elif isinstance(entry, str):
            text = entry.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    out.append(strip_secrets(obj))
            except json.JSONDecodeError:
                continue
    return out


def load_state_file(state_source: Path | str | Mapping[str, Any] | Iterable[str] | None) -> dict[str, dict[str, Any]]:
    """Load an optional dock-autopromote.json state file or mapping (returns {} if absent)."""
    if state_source is None:
        return {}
    raw_map: Mapping[str, Any] | None = None
    if isinstance(state_source, (str, Path)):
        path = Path(str(state_source)).expanduser()
        if not path.is_file():
            return {}
        try:
            obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(obj, Mapping):
                raw_map = strip_secrets(obj)
        except Exception:
            return {}
    elif isinstance(state_source, Mapping):
        raw_map = strip_secrets(dict(state_source))
    elif isinstance(state_source, Iterable):
        out_iter: dict[str, dict[str, Any]] = {}
        for k in state_source:
            ks = str(k or "").strip()
            if ks:
                out_iter[ks] = {}
        return out_iter
    if not raw_map:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw_map.items():
        ks = str(k or "").strip()
        if not ks:
            continue
        out[ks] = dict(v) if isinstance(v, Mapping) else {"stage": str(v)}
    return out


def _normalize_rel_path(path_str: str, root: str) -> str:
    """Return path relative to root, or empty string if outside root or equal to root."""
    root_clean = root.rstrip("/")
    path_clean = path_str.rstrip("/")
    if not path_clean or path_clean == root_clean:
        return ""
    prefix = root_clean + "/"
    if path_clean.startswith(prefix):
        return path_clean[len(prefix):]
    return ""


def _normalize_queue_name(raw: Any, downloads_root: str = DEFAULT_DOWNLOADS_ROOT) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw.strip()
    for pfx in (downloads_root.rstrip("/") + "/", "/downloads/", "downloads/"):
        if text.startswith(pfx):
            text = text[len(pfx):]
    return text.strip("/")


def _clean_metadata_prefix(name: str) -> str:
    out = name.strip()
    while out.startswith("[METADATA]"):
        out = out[len("[METADATA]"):].strip()
    return out


def _event_type(ev: Mapping[str, Any]) -> str:
    raw = ev.get("event") or ev.get("type") or ev.get("action") or ev.get("stage") or ""
    return str(raw).strip().lower()


def _event_ts(ev: Mapping[str, Any]) -> float | None:
    for key in ("ts", "timestamp", "at", "time", "started_at", "created_at"):
        if key in ev and ev[key] is not None:
            parsed = parse_timestamp(ev[key])
            if parsed is not None:
                return parsed
    return None


def _event_name_and_size(ev: Mapping[str, Any]) -> tuple[str, int | None]:
    expected = ev.get("expected")
    exp_name = ""
    exp_size: int | None = None
    if isinstance(expected, Mapping):
        if expected.get("name"):
            exp_name = str(expected["name"]).strip()
        if expected.get("size") is not None:
            try:
                exp_size = int(expected["size"])
            except (TypeError, ValueError):
                exp_size = None
    name = (
        exp_name
        or str(ev.get("name") or ev.get("item") or ev.get("key") or ev.get("title") or ev.get("release") or "").strip()
    )
    if exp_size is None:
        for k in ("expected_size", "size", "bytes"):
            if ev.get(k) is not None:
                try:
                    exp_size = int(ev[k])
                    break
                except (TypeError, ValueError):
                    pass
    return name, exp_size


def _event_key(ev: Mapping[str, Any]) -> str:
    for k in ("key", "history_id", "item_id", "name", "item", "title", "release"):
        val = ev.get(k)
        if val is not None and str(val).strip():
            return str(val).strip()
    expected = ev.get("expected")
    if isinstance(expected, Mapping) and expected.get("name"):
        return str(expected["name"]).strip()
    return ""


def _expand_promote_dests(ev: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Normalize promote/promoted events so each destination is a single string path."""
    etype = _event_type(ev)
    base = dict(ev)
    if etype not in ("promote", "promoted"):
        if isinstance(base.get("dest"), str):
            base["dest"] = base["dest"].strip().rstrip("/") or None
        return [base]

    dest_raw = base.get("dest")
    if dest_raw is None and isinstance(base.get("promoted"), Mapping):
        dest_raw = base["promoted"].get("dest")

    if isinstance(dest_raw, Mapping):
        d_path = str(dest_raw.get("dest") or dest_raw.get("path") or "").strip().rstrip("/") or None
        rec = dict(base)
        rec["dest"] = d_path
        for sz_k in ("size", "bytes", "expected_size"):
            if dest_raw.get(sz_k) is not None and rec.get("size") is None:
                rec["size"] = dest_raw[sz_k]
                break
        return [rec]

    if isinstance(dest_raw, Sequence) and not isinstance(dest_raw, (str, bytes)):
        items = list(dest_raw)
        if not items:
            rec = dict(base)
            rec["dest"] = None
            return [rec]
        expanded: list[dict[str, Any]] = []
        for entry in items:
            rec = dict(base)
            if isinstance(entry, Mapping):
                d_path = str(entry.get("dest") or entry.get("path") or "").strip().rstrip("/") or None
                rec["dest"] = d_path
                for sz_k in ("size", "bytes", "expected_size"):
                    if entry.get(sz_k) is not None:
                        rec["size"] = entry[sz_k]
                        break
            else:
                rec["dest"] = str(entry or "").strip().rstrip("/") or None
            expanded.append(rec)
        return expanded

    if isinstance(dest_raw, str):
        base["dest"] = dest_raw.strip().rstrip("/") or None
    return [base]


def dedupe_ledger_rows(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Dedupe ledger rows on (key, event, dest) keeping the last ts.

    Preserves distinct episodes separated by a purge event for lifecycle restarts.
    """
    expanded: list[tuple[float, int, dict[str, Any]]] = []
    seq = 0
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        for norm in _expand_promote_dests(ev):
            ts = _event_ts(norm)
            expanded.append((ts if ts is not None else float(seq), seq, norm))
            seq += 1
    expanded.sort(key=lambda item: (item[0], item[1]))

    episode_by_key: dict[str, int] = {}
    chosen: dict[tuple[Any, ...], tuple[float, int, dict[str, Any]]] = {}

    for sort_ts, idx, ev in expanded:
        key = _event_key(ev)
        etype = _event_type(ev)
        dest_val = ev.get("dest")
        dest_str = str(dest_val).strip().rstrip("/") if isinstance(dest_val, str) and dest_val.strip() else ""
        ep_num = episode_by_key.get(key, 0)
        if etype in ("purge", "purged"):
            dedupe_k: tuple[Any, ...] = (key, ep_num, "purge", dest_str)
            episode_by_key[key] = ep_num + 1
        elif etype in ("promote", "promoted"):
            dedupe_k = (key, "promote", dest_str)
        elif etype in ("start", "started", "restart", "restarted", "pause", "paused"):
            dedupe_k = (key, ep_num, etype, dest_str)
        else:
            dedupe_k = (key, etype, dest_str)
        chosen[dedupe_k] = (sort_ts, idx, ev)

    ordered = sorted(chosen.values(), key=lambda item: (item[0], item[1]))
    return [item[2] for item in ordered]


dedupe_events = dedupe_ledger_rows


def merge_events_ledgers(
    *sources: Path | str | Iterable[str | Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Load, strip secrets from, merge, and dedupe multiple ledger sources on (key, event, dest) keeping the last ts."""
    combined: list[dict[str, Any]] = []
    for src in sources:
        if src is not None:
            combined.extend(load_events_ledger(src))
    return dedupe_ledger_rows(combined)


def _analyze_downloads_tree(
    find_downloads: Sequence[Mapping[str, Any]],
    downloads_root: str,
) -> dict[str, Any]:
    """Index top-level payload items, control files, payload byte sizes, and mtimes."""
    items: dict[str, dict[str, Any]] = {}
    top_control_files: set[str] = set()
    all_entries: list[dict[str, Any]] = []

    for raw in find_downloads:
        if not isinstance(raw, Mapping):
            continue
        path = str(raw.get("path") or "")
        ftype = str(raw.get("type") or "f")
        try:
            sz = int(raw.get("size") or 0)
        except (TypeError, ValueError):
            sz = 0
        try:
            mt = float(raw.get("mtime") or 0.0)
        except (TypeError, ValueError):
            mt = 0.0
        rel = _normalize_rel_path(path, downloads_root)
        if not rel:
            continue
        parts = rel.split("/")
        top = parts[0]
        entry = {
            "path": path,
            "rel": rel,
            "top": top,
            "depth": len(parts),
            "type": ftype,
            "size": sz,
            "mtime": mt,
            "name": parts[-1],
        }
        all_entries.append(entry)

        if len(parts) == 1 and top.endswith(".aria2") and ftype == "f":
            base_name = top[: -len(".aria2")]
            if base_name and not base_name.startswith("."):
                top_control_files.add(base_name)
            continue

        if top.startswith(".") or top.endswith(".torrent"):
            continue

        info = items.setdefault(
            top,
            {
                "name": top,
                "path": f"{downloads_root.rstrip('/')}/{top}",
                "is_dir": False,
                "payload_bytes": 0,
                "has_control": False,
                "mtime": mt,
                "files": [],
            },
        )
        if mt > info["mtime"]:
            info["mtime"] = mt

        if len(parts) == 1:
            if ftype == "d":
                info["is_dir"] = True
            elif ftype == "f":
                if not top.endswith(".aria2"):
                    info["payload_bytes"] += sz
                    info["files"].append(entry)
        else:
            info["is_dir"] = True
            if entry["name"].endswith(".aria2"):
                info["has_control"] = True
            elif ftype == "f":
                info["payload_bytes"] += sz
                info["files"].append(entry)

    for base_name in top_control_files:
        if base_name in items:
            items[base_name]["has_control"] = True

    return {
        "items": items,
        "top_control_files": top_control_files,
        "all_entries": all_entries,
    }


def _index_find_paths(
    find_rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Map exact path -> find record, plus compute aggregate file bytes under directories."""
    by_path: dict[str, dict[str, Any]] = {}
    for raw in find_rows:
        if not isinstance(raw, Mapping):
            continue
        p = str(raw.get("path") or "").rstrip("/")
        if not p:
            continue
        try:
            sz = int(raw.get("size") or 0)
        except (TypeError, ValueError):
            sz = 0
        try:
            mt = float(raw.get("mtime") or 0.0)
        except (TypeError, ValueError):
            mt = 0.0
        by_path[p] = {
            "path": p,
            "type": str(raw.get("type") or "f"),
            "size": sz,
            "mtime": mt,
        }
    return by_path


def _queue_item_top_names(qjob: Mapping[str, Any], downloads_root: str) -> list[str]:
    """Return candidate payload item names associated with a /queue job."""
    candidates: list[str] = []
    raw_name = _normalize_queue_name(qjob.get("name"), downloads_root)
    if raw_name:
        candidates.append(raw_name)
        cleaned = _clean_metadata_prefix(raw_name)
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    for f in qjob.get("files") or []:
        if not isinstance(f, Mapping):
            continue
        rel = _normalize_queue_name(f.get("path"), downloads_root)
        if not rel:
            continue
        top = rel.split("/")[0]
        if top and top not in candidates:
            candidates.append(top)
    return candidates


def _is_inflight_queue_job(qjob: Mapping[str, Any]) -> bool:
    """Rule 1: a /queue job with status 'downloading', or a name starting '[METADATA]'."""
    status = str(qjob.get("status") or "").strip().lower()
    raw_name = str(qjob.get("name") or "").strip()
    return status == "downloading" or raw_name.startswith("[METADATA]")


def _format_inflight_row(
    qjob: Mapping[str, Any],
    disk_item: Mapping[str, Any] | None,
    status_jobs_by_port: Mapping[str, Mapping[str, Any]],
    start_event: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Build an inflight item with telemetry for dock-status.py's 8-column layout."""
    raw_name = str(qjob.get("name") or "").strip()
    is_meta = raw_name.startswith("[METADATA]")
    status = str(qjob.get("status") or "downloading").strip().lower()
    telem = bool(qjob.get("telemetry_available"))
    progress = qjob.get("progress") if isinstance(qjob.get("progress"), Mapping) else {}

    downloaded = progress.get("downloaded")
    total = progress.get("total")
    percent = progress.get("percent")
    pct = round(float(percent), 1) if isinstance(percent, (int, float)) else None

    speed_raw = qjob.get("download_speed")
    speed = int(speed_raw) if isinstance(speed_raw, (int, float)) else None
    peers_raw = qjob.get("connections")
    peers = int(peers_raw) if isinstance(peers_raw, (int, float)) else None
    error = qjob.get("error")

    rpc_port = qjob.get("rpc_port")
    sj = status_jobs_by_port.get(str(rpc_port), {}) if rpc_port is not None else {}

    started_at = parse_timestamp(qjob.get("started_at"))
    if started_at is None:
        started_at = parse_timestamp(sj.get("started_at"))
    if started_at is None and start_event is not None:
        started_at = _event_ts(start_event)

    expected_size: int | None = None
    if start_event is not None:
        _, expected_size = _event_name_and_size(start_event)

    size_bytes: int | None = None
    if isinstance(total, (int, float)) and int(total) > 0:
        size_bytes = int(total)
    elif expected_size is not None and expected_size > 0:
        size_bytes = expected_size
    elif disk_item is not None:
        size_bytes = int(disk_item.get("payload_bytes") or 0)

    if status == "downloading" and telem:
        state_label = "metadata" if is_meta else "downloading"
        health = "receiving" if (speed or 0) > 0 else ("starved" if peers == 0 else "waiting")
    elif is_meta:
        state_label = "metadata"
        health = "receiving" if (speed or 0) > 0 else ("waiting" if telem else "unknown")
    else:
        state_label = "waiting"
        health = "unknown"

    return {
        "name": raw_name or (disk_item.get("name") if disk_item else "") or str(qjob.get("job_id") or "?"),
        "canonical_name": _clean_metadata_prefix(raw_name) or (disk_item.get("name") if disk_item else ""),
        "job_id": qjob.get("job_id"),
        "rpc_port": rpc_port,
        "status": status,
        "state": state_label,
        "metadata": is_meta,
        "pct": pct,
        "size_bytes": size_bytes,
        "downloaded_bytes": int(downloaded) if isinstance(downloaded, (int, float)) else None,
        "download_speed": speed,
        "peers": peers,
        "health": health,
        "started_at": format_iso_utc(started_at),
        "started_at_epoch": started_at,
        "error": str(error) if error else None,
        "telemetry_available": telem,
    }


def _reconcile_event_histories(
    events: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Group ledger events into per-item histories in chronological order.

    Deduplicates rows on (key, event, dest) keeping the last ts, treats missing
    gate events on repeat passes as normal, and supports lifecycle transitions:
    start/request -> paused -> restarted -> purged -> restarted -> complete/landed -> verified -> promoted -> retire.
    """
    histories: dict[str, dict[str, Any]] = {}
    name_to_key: dict[str, str] = {}

    deduped = dedupe_ledger_rows(events)
    indexed_events: list[tuple[float, int, Mapping[str, Any]]] = []
    for idx, ev in enumerate(deduped):
        ts = _event_ts(ev)
        indexed_events.append((ts if ts is not None else float(idx), idx, ev))
    indexed_events.sort(key=lambda item: (item[0], item[1]))

    for _, _, ev in indexed_events:
        etype = _event_type(ev)
        ts = _event_ts(ev)
        ev_name, ev_size = _event_name_and_size(ev)
        ev_id = str(ev.get("history_id") or ev.get("item_id") or ev.get("key") or "").strip()

        key = ""
        if ev_id and ev_id in histories:
            key = ev_id
        elif ev_name and ev_name in name_to_key:
            key = name_to_key[ev_name]
        elif ev_name:
            key = ev_name
        elif ev_id:
            key = ev_id
        else:
            continue

        hist = histories.setdefault(
            key,
            {
                "key": key,
                "name": ev_name or key,
                "expected_size": ev_size,
                "first_started_at": None,
                "last_started_at": None,
                "last_event_type": None,
                "last_event_at": None,
                "starts": [],
                "purges": [],
                "episodes": [],
                "timeline": [],
                "cmp_verdicts": [],
                "verified": False,
                "verified_at": None,
                "promote_events": [],
                "completed_event": None,
                "gate_events": [],
                "scan_events": [],
                "last_scan": None,
                "retired": False,
                "retired_at": None,
            },
        )
        if ev_name:
            hist["name"] = ev_name
            name_to_key[ev_name] = key
        if ev_id:
            name_to_key[ev_id] = key
        if ev_size is not None and (hist["expected_size"] is None or etype in ("start", "started", "restart", "restarted", "request", "landed", "complete", "completed")):
            hist["expected_size"] = ev_size

        step = {
            "event": etype,
            "at": format_iso_utc(ts),
            "at_epoch": ts,
        }
        if ev_size is not None:
            step["expected_size"] = ev_size
        if "dest" in ev:
            step["dest"] = ev.get("dest")
        hist["timeline"].append(step)
        hist["last_event_type"] = etype
        hist["last_event_at"] = ts

        if etype in ("start", "started", "restart", "restarted", "request"):
            if hist["first_started_at"] is None:
                hist["first_started_at"] = ts
            hist["last_started_at"] = ts
            hist["starts"].append(step)
            if not hist["episodes"] or hist["episodes"][-1].get("closed"):
                hist["episodes"].append(
                    {
                        "started_at": ts,
                        "expected_size": ev_size if ev_size is not None else hist["expected_size"],
                        "events": [step],
                        "purged_at": None,
                        "closed": False,
                        "outcome": None,
                    }
                )
            else:
                hist["episodes"][-1]["started_at"] = ts
                if ev_size is not None:
                    hist["episodes"][-1]["expected_size"] = ev_size
                hist["episodes"][-1]["events"].append(step)
        elif etype in ("pause", "paused"):
            if hist["episodes"]:
                hist["episodes"][-1]["events"].append(step)
        elif etype in ("purge", "purged"):
            hist["purges"].append(step)
            if hist["episodes"]:
                hist["episodes"][-1]["events"].append(step)
                hist["episodes"][-1]["purged_at"] = ts
                hist["episodes"][-1]["closed"] = True
                hist["episodes"][-1]["outcome"] = "lost"
            else:
                hist["episodes"].append(
                    {
                        "started_at": ts,
                        "expected_size": hist["expected_size"],
                        "events": [step],
                        "purged_at": ts,
                        "closed": True,
                        "outcome": "lost",
                    }
                )
        elif etype in ("complete", "completed", "landed"):
            hist["completed_event"] = step
            if hist["episodes"]:
                hist["episodes"][-1]["events"].append(step)
                hist["episodes"][-1]["outcome"] = "complete"
        elif etype == "gate":
            gate_step = dict(step)
            gate_step["stage"] = ev.get("stage")
            gate_step["verdict"] = ev.get("verdict")
            gate_step["detail"] = ev.get("detail")
            hist["gate_events"].append(gate_step)
            if hist["episodes"]:
                hist["episodes"][-1]["events"].append(gate_step)
        elif etype in ("verify", "verified", "cmp") or "cmp" in ev or "verdicts" in ev or "files" in ev and etype in ("verify", "verified"):
            verdicts = _extract_cmp_verdicts(ev)
            if verdicts:
                hist["cmp_verdicts"] = verdicts
                hist["verified"] = all(v.get("ok") for v in verdicts)
                hist["verified_at"] = ts
            elif str(ev.get("verdict") or "").strip().lower() in ("pass", "ok", "true"):
                hist["verified"] = True
                hist["verified_at"] = ts
            if hist["episodes"]:
                hist["episodes"][-1]["events"].append(step)
        elif etype in ("promote", "promoted"):
            hist["promote_events"].append(dict(ev))
            if hist["episodes"]:
                hist["episodes"][-1]["events"].append(step)
                hist["episodes"][-1]["closed"] = True
                hist["episodes"][-1]["outcome"] = "promoted"
        elif etype in ("scan_requested", "scan_done", "scan"):
            scan_step = dict(step)
            for sk in ("indexed", "evidence", "seconds", "http_status", "target", "noop"):
                if sk in ev:
                    scan_step[sk] = ev.get(sk)
            hist["scan_events"].append(scan_step)
            if etype in ("scan_done", "scan"):
                hist["last_scan"] = scan_step
            if hist["episodes"]:
                hist["episodes"][-1]["events"].append(scan_step)
        elif etype in ("retire", "retired"):
            hist["retired"] = True
            hist["retired_at"] = ts
            if hist["episodes"]:
                hist["episodes"][-1]["events"].append(step)
                if not hist["episodes"][-1].get("outcome"):
                    hist["episodes"][-1]["outcome"] = "retired"

        # An event may carry cmp verdicts alongside another type (e.g. event="verified" or "complete")
        if etype not in ("verify", "verified", "cmp") and ("cmp" in ev or "cmp_verdicts" in ev):
            verdicts = _extract_cmp_verdicts(ev)
            if verdicts:
                hist["cmp_verdicts"] = verdicts
                hist["verified"] = all(v.get("ok") for v in verdicts)
                hist["verified_at"] = ts

    return histories


def _extract_cmp_verdicts(ev: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract per-file cmp verdicts from an event."""
    raw = ev.get("cmp") or ev.get("cmp_verdicts") or ev.get("verdicts")
    if raw is None and _event_type(ev) in ("verify", "verified", "cmp"):
        raw = ev.get("files")
    out: list[dict[str, Any]] = []
    if isinstance(raw, Mapping):
        for path_k, verdict_v in raw.items():
            if isinstance(verdict_v, Mapping):
                v_str = str(verdict_v.get("cmp") or verdict_v.get("verdict") or verdict_v.get("status") or "").lower()
                ok = bool(verdict_v.get("ok")) if "ok" in verdict_v else v_str in ("ok", "match", "matched", "pass", "identical", "true", "0")
                out.append({"file": str(path_k), "verdict": v_str or ("ok" if ok else "mismatch"), "ok": ok})
            else:
                v_str = str(verdict_v).lower()
                ok = bool(verdict_v) if isinstance(verdict_v, bool) else v_str in ("ok", "match", "matched", "pass", "identical", "true", "0")
                out.append({"file": str(path_k), "verdict": v_str if not isinstance(verdict_v, bool) else ("ok" if ok else "mismatch"), "ok": ok})
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            f_path = str(item.get("file") or item.get("path") or item.get("name") or "")
            raw_v = item.get("cmp") if "cmp" in item else (item.get("verdict") if "verdict" in item else item.get("status"))
            if isinstance(raw_v, bool):
                ok = raw_v
                v_str = "ok" if ok else "mismatch"
            elif raw_v is not None:
                v_str = str(raw_v).lower()
                ok = bool(item["ok"]) if "ok" in item else v_str in ("ok", "match", "matched", "pass", "identical", "true", "0")
            else:
                ok = bool(item.get("ok", False))
                v_str = "ok" if ok else "mismatch"
            out.append({"file": f_path, "verdict": v_str, "ok": ok})
    return out


def _is_media_file(path_str: str) -> bool:
    """Return True if path_str is a non-dot media file."""
    base = os.path.basename(path_str.rstrip("/"))
    if not base or base.startswith("."):
        return False
    _, ext = os.path.splitext(base)
    return ext.lower() in MEDIA_EXTENSIONS


def _evaluate_promotion(
    promote_ev: Mapping[str, Any],
    hist: Mapping[str, Any] | None,
    library_index: Mapping[str, Mapping[str, Any]],
    all_library_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Rule 6: promoted is an event with an exact dest path present on disk with matching byte size.
    Match by recorded path, never by name: promotes rename into Title (Year)/.
    If no dest is recorded, render 'unknown', never 'not promoted'."""
    name = (
        str(promote_ev.get("name") or promote_ev.get("item") or promote_ev.get("key") or "")
        or (str(hist.get("name") or hist.get("key") or "") if hist else "")
    )
    key_val = str(promote_ev.get("key") or (hist.get("key") if hist else "") or name)
    ts = _event_ts(promote_ev)
    dest_raw = promote_ev.get("dest")
    if dest_raw is None and isinstance(promote_ev.get("promoted"), Mapping):
        dest_raw = promote_ev["promoted"].get("dest")

    explicit_promote_size: int | None = None
    for k in ("size", "bytes", "expected_size"):
        if promote_ev.get(k) is not None:
            try:
                explicit_promote_size = int(promote_ev[k])
                break
            except (TypeError, ValueError):
                pass
    if explicit_promote_size is None and isinstance(promote_ev.get("expected"), Mapping):
        try:
            explicit_promote_size = int(promote_ev["expected"].get("size"))
        except (TypeError, ValueError):
            explicit_promote_size = None
    expected_size = explicit_promote_size
    if expected_size is None and hist is not None and hist.get("expected_size") is not None:
        expected_size = int(hist["expected_size"])

    if dest_raw is None or (isinstance(dest_raw, str) and not dest_raw.strip()):
        return {
            "kind": "ledgered",
            "key": key_val,
            "name": name,
            "state": "unknown",
            "display_state": "unknown",
            "dest": None,
            "expected_size": expected_size,
            "actual_size": None,
            "promoted_at": format_iso_utc(ts),
            "promoted_at_epoch": ts,
            "verified": bool(hist.get("verified")) if hist else False,
        }

    dest_path = str(dest_raw).strip().rstrip("/")
    disk_entry = library_index.get(dest_path)

    if disk_entry is None:
        return {
            "kind": "ledgered",
            "key": key_val,
            "name": name,
            "state": "missing",
            "display_state": "missing",
            "dest": dest_path,
            "expected_size": expected_size,
            "actual_size": None,
            "promoted_at": format_iso_utc(ts),
            "promoted_at_epoch": ts,
            "verified": bool(hist.get("verified")) if hist else False,
        }

    if disk_entry.get("type") == "d":
        prefix = dest_path + "/"
        child_files = [
            int(r.get("size") or 0)
            for r in all_library_rows
            if isinstance(r, Mapping)
            and str(r.get("type") or "") == "f"
            and str(r.get("path") or "").startswith(prefix)
        ]
        media_child_files = [
            int(r.get("size") or 0)
            for r in all_library_rows
            if isinstance(r, Mapping)
            and str(r.get("type") or "") == "f"
            and str(r.get("path") or "").startswith(prefix)
            and _is_media_file(str(r.get("path") or ""))
        ]
        if expected_size is not None and media_child_files and sum(media_child_files) == expected_size:
            actual_size = sum(media_child_files)
        else:
            actual_size = sum(child_files) if child_files else int(disk_entry.get("size") or 0)
    else:
        actual_size = int(disk_entry.get("size") or 0)

    if explicit_promote_size is not None:
        state = "promoted" if actual_size == explicit_promote_size else "size_mismatch"
    elif expected_size is not None and actual_size == expected_size:
        state = "promoted"
    elif actual_size > 0:
        state = "promoted"
    else:
        state = "size_mismatch"

    return {
        "kind": "ledgered",
        "key": key_val,
        "name": name,
        "state": state,
        "display_state": state,
        "dest": dest_path,
        "expected_size": expected_size if explicit_promote_size is not None or actual_size == expected_size else actual_size,
        "actual_size": actual_size,
        "promoted_at": format_iso_utc(ts),
        "promoted_at_epoch": ts,
        "verified": bool(hist.get("verified")) if hist else False,
    }


def _match_pre_ledger_key(
    path_str: str,
    pre_ledger_state: Mapping[str, Mapping[str, Any]],
) -> str | None:
    """Return matching state-file key if path_str corresponds to a pre-ledger state-file entry."""
    if not pre_ledger_state:
        return None
    p_clean = path_str.rstrip("/")
    base = os.path.basename(p_clean)
    stem, _ = os.path.splitext(base)
    parent_name = os.path.basename(os.path.dirname(p_clean))
    for sf_key, sf_val in pre_ledger_state.items():
        sf_dest = str(sf_val.get("dest") or "").strip().rstrip("/") if isinstance(sf_val, Mapping) else ""
        if sf_dest and (p_clean == sf_dest or p_clean.startswith(sf_dest + "/")):
            return sf_key
        if sf_key in (p_clean, base, stem, parent_name):
            return sf_key
    return None


def _collect_unledgered_library_rows(
    find_library: Sequence[Mapping[str, Any]],
    library_root: str,
    ledgered_dests: Sequence[str],
    *,
    now_epoch: float,
    unledgered_since_days: float = DEFAULT_UNLEDGERED_SINCE_DAYS,
    pre_ledger_state: Mapping[str, Mapping[str, Any]] | None = None,
    matched_pre_ledger_keys: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Build 'unledgered' promoted rows for media files newer than the cutoff,
    and count older unledgered media files. State-file keys with no events at all
    are labelled 'pre-ledger, no events' instead of unledgered."""
    root_clean = library_root.rstrip("/")
    covered_exact: set[str] = set()
    covered_prefixes: list[str] = []
    for d in ledgered_dests:
        clean_d = d.strip().rstrip("/")
        if clean_d:
            covered_exact.add(clean_d)
            covered_prefixes.append(clean_d + "/")

    cutoff_seconds = max(0.0, float(unledgered_since_days)) * 86400.0
    cutoff_epoch = now_epoch - cutoff_seconds
    pre_map = pre_ledger_state or {}

    out: list[dict[str, Any]] = []
    older_count = 0
    for raw in find_library:
        if not isinstance(raw, Mapping):
            continue
        if str(raw.get("type") or "f") != "f":
            continue
        p = str(raw.get("path") or "").rstrip("/")
        if not p or p == root_clean:
            continue
        if not _is_media_file(p):
            continue
        if p in covered_exact or any(p.startswith(pfx) for pfx in covered_prefixes):
            continue
        try:
            sz = int(raw.get("size") or 0)
        except (TypeError, ValueError):
            sz = 0
        try:
            mt = float(raw.get("mtime") or 0.0)
        except (TypeError, ValueError):
            mt = 0.0

        matched_sf_key = _match_pre_ledger_key(p, pre_map)
        if matched_sf_key is not None:
            if matched_pre_ledger_keys is not None:
                matched_pre_ledger_keys.add(matched_sf_key)
            if mt < cutoff_epoch:
                older_count += 1
                continue
            base = os.path.basename(p)
            out.append(
                {
                    "kind": "pre-ledger",
                    "key": matched_sf_key,
                    "name": base,
                    "state": "pre-ledger, no events",
                    "display_state": "pre-ledger, no events",
                    "dest": p,
                    "expected_size": None,
                    "actual_size": sz,
                    "promoted_at": format_iso_utc(mt),
                    "promoted_at_epoch": mt,
                    "verified": False,
                    "provenance": "pre-ledger, no events",
                }
            )
            continue

        if mt < cutoff_epoch:
            older_count += 1
            continue
        base = os.path.basename(p)
        out.append(
            {
                "kind": "unledgered",
                "name": base,
                "state": "unledgered",
                "display_state": "unledgered (unverified)",
                "dest": p,
                "expected_size": None,
                "actual_size": sz,
                "promoted_at": format_iso_utc(mt),
                "promoted_at_epoch": mt,
                "verified": False,
                "provenance": "unrecorded",
            }
        )
    return out, older_count


def _compute_dead_weight(
    find_library: Sequence[Mapping[str, Any]],
    find_downloads: Sequence[Mapping[str, Any]],
    empty_library: Sequence[Mapping[str, Any]] | None,
    empty_downloads: Sequence[Mapping[str, Any]] | None,
    library_root: str,
    downloads_root: str,
    status_jobs: Mapping[str, Any],
    now_epoch: float,
) -> dict[str, Any]:
    """Rule 7: dot-prefixed regular files under either root older than 60 minutes,
    empty directories older than 7 days, and aria2 log bytes in the downloads root.
    Emptiness is decided strictly from the remote ``find -type d -empty`` results,
    never inferred from a stat listing.
    Do not invent a gid field: it does not exist in status-jobs."""
    dot_age_cutoff = 60 * 60
    empty_dir_cutoff = 7 * 86400

    dot_files: list[dict[str, Any]] = []
    empty_dirs: list[dict[str, Any]] = []
    aria2_log_bytes = 0
    aria2_log_count = 0
    downloads_prefix = downloads_root.rstrip("/") + "/"

    # Map log_file -> status_job launch record (launch times and dead-weight rows only; never invent gid)
    sj_by_log: dict[str, dict[str, Any]] = {}
    raw_jobs = status_jobs.get("jobs") if isinstance(status_jobs, Mapping) else {}
    if isinstance(raw_jobs, Mapping):
        for port_key, job_val in raw_jobs.items():
            if not isinstance(job_val, Mapping):
                continue
            log_file = str(job_val.get("log_file") or "").strip()
            record = {
                "job_id": job_val.get("job_id"),
                "pid": job_val.get("pid"),
                "rpc_port": job_val.get("rpc_port") if job_val.get("rpc_port") is not None else int(port_key) if str(port_key).isdigit() else port_key,
                "started_at": format_iso_utc(job_val.get("started_at")),
                "started_at_epoch": parse_timestamp(job_val.get("started_at")),
                "log_file": log_file or None,
                "optional_name": job_val.get("optional_name"),
            }
            if log_file:
                sj_by_log[log_file] = record
                sj_by_log[os.path.basename(log_file)] = record

    for root_label, root_path, rows, empty_rows in (
        ("library", library_root, find_library, empty_library),
        ("downloads", downloads_root, find_downloads, empty_downloads),
    ):
        root_clean = root_path.rstrip("/")
        non_empty_parents: set[str] = set()
        dir_meta_by_path: dict[str, dict[str, Any]] = {}

        for raw in rows:
            if not isinstance(raw, Mapping):
                continue
            p = str(raw.get("path") or "").rstrip("/")
            if not p or p == root_clean:
                continue
            ftype = str(raw.get("type") or "f")
            try:
                sz = int(raw.get("size") or 0)
            except (TypeError, ValueError):
                sz = 0
            try:
                mt = float(raw.get("mtime") or 0.0)
            except (TypeError, ValueError):
                mt = 0.0

            # Mark all ancestor directories under root_clean as having children
            parent = os.path.dirname(p)
            while parent and parent != root_clean and parent.startswith(root_clean + "/"):
                non_empty_parents.add(parent)
                parent = os.path.dirname(parent)

            base = os.path.basename(p)
            age_s = max(0.0, now_epoch - mt)

            if root_label == "downloads" and ftype == "f":
                rel = p[len(downloads_prefix):] if p.startswith(downloads_prefix) else base
                if re.match(r"^\.aria2-.*\.log$", base) or (base.startswith(".aria2") and base.endswith(".log")):
                    aria2_log_bytes += sz
                    aria2_log_count += 1

            if ftype == "f" and base.startswith(".") and age_s > dot_age_cutoff:
                row_item: dict[str, Any] = {
                    "kind": "dot_file",
                    "root": root_label,
                    "path": p,
                    "name": base,
                    "size_bytes": sz,
                    "mtime": format_iso_utc(mt),
                    "mtime_epoch": mt,
                    "age_seconds": int(age_s),
                }
                sj_match = sj_by_log.get(p) or sj_by_log.get(base)
                if sj_match is not None:
                    row_item["job_id"] = sj_match.get("job_id")
                    row_item["rpc_port"] = sj_match.get("rpc_port")
                    row_item["started_at"] = sj_match.get("started_at")
                dot_files.append(row_item)
            elif ftype == "d":
                dir_meta_by_path[p] = {
                    "path": p,
                    "name": base,
                    "size_bytes": sz,
                    "mtime": format_iso_utc(mt),
                    "mtime_epoch": mt,
                    "age_seconds": int(age_s),
                }

        for eraw in empty_rows or ():
            if isinstance(eraw, str):
                ep = eraw.rstrip("/")
                meta = dir_meta_by_path.get(ep)
                if meta is None:
                    continue
                sz = meta["size_bytes"]
                mt = meta["mtime_epoch"]
            elif isinstance(eraw, Mapping):
                ep = str(eraw.get("path") or "").rstrip("/")
                if not ep or ep == root_clean:
                    continue
                meta = dir_meta_by_path.get(ep)
                try:
                    sz = int(eraw.get("size") if eraw.get("size") is not None else (meta["size_bytes"] if meta else 0))
                except (TypeError, ValueError):
                    sz = 0
                try:
                    mt = float(eraw.get("mtime") if eraw.get("mtime") is not None else (meta["mtime_epoch"] if meta else 0.0))
                except (TypeError, ValueError):
                    mt = 0.0
            else:
                continue

            if not ep or ep == root_clean or ep in non_empty_parents:
                continue
            age_s = max(0.0, now_epoch - mt)
            if age_s > empty_dir_cutoff:
                empty_dirs.append(
                    {
                        "kind": "empty_dir",
                        "root": root_label,
                        "path": ep,
                        "name": os.path.basename(ep),
                        "size_bytes": sz,
                        "mtime": format_iso_utc(mt),
                        "mtime_epoch": mt,
                        "age_seconds": int(age_s),
                    }
                )

    dot_files.sort(key=lambda r: (r["root"], r["path"]))
    empty_dirs.sort(key=lambda r: (r["root"], r["path"]))

    rows_combined: list[dict[str, Any]] = list(dot_files) + list(empty_dirs)
    return {
        "dot_files": dot_files,
        "empty_dirs": empty_dirs,
        "aria2_log_bytes": aria2_log_bytes,
        "aria2_log_count": aria2_log_count,
        "rows": rows_combined,
    }


def reconcile(
    collected: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]] | Path | str | None = None,
    *,
    now: float | int | str | datetime,
    unledgered_since_days: float = DEFAULT_UNLEDGERED_SINCE_DAYS,
    state_file: Path | str | Mapping[str, Any] | Iterable[str] | None = None,
) -> dict[str, Any]:
    """Pure reconciler over collected data, optional events ledger, and injected ``now``.

    No wall clock is read inside this function.
    """
    now_epoch = parse_timestamp(now)
    if now_epoch is None:
        raise ValueError(f"Invalid injected now timestamp: {now!r}")

    clean_collected = strip_secrets(dict(collected))
    remote_events = load_events_ledger(clean_collected.get("events"))
    local_events = load_events_ledger(events)
    ledger = dedupe_ledger_rows([*remote_events, *local_events])

    raw_state_source = (
        state_file
        if state_file is not None
        else (clean_collected.get("state_file") if "state_file" in clean_collected else clean_collected.get("autopromote_state"))
    )
    autopromote_state = load_state_file(raw_state_source)

    host = str(clean_collected.get("host") or DEFAULT_HOST)
    dock_base = str(clean_collected.get("dock_base") or DEFAULT_DOCK_BASE)
    library_root = str(clean_collected.get("library_root") or DEFAULT_LIBRARY_ROOT)
    downloads_root = str(clean_collected.get("downloads_root") or DEFAULT_DOWNLOADS_ROOT)

    # ── Environment / tunnel health ──────────────────────────────
    status_doc = clean_collected.get("status")
    top_error = clean_collected.get("_error")
    status_error = status_doc.get("_error") if isinstance(status_doc, Mapping) else "missing status response"
    reachable = not bool(top_error or status_error) and isinstance(status_doc, Mapping)
    tunnel_up = bool(reachable and status_doc.get("connected") is True)
    jackett_up = bool(reachable and status_doc.get("jackett_running") is True)

    raw_nord = str(status_doc.get("raw") or "") if isinstance(status_doc, Mapping) else ""
    server_match = re.search(r"Hostname:\s*(\S+)", raw_nord)
    uptime_match = re.search(r"Uptime:\s*([^\n]+)", raw_nord)

    env_block = {
        "host": host,
        "dock_base": dock_base,
        "library_root": library_root,
        "downloads_root": downloads_root,
        "now": format_iso_utc(now_epoch),
        "reachable": reachable,
        "tunnel_up": tunnel_up,
        "vpn_country": status_doc.get("country") if isinstance(status_doc, Mapping) else None,
        "vpn_ip": status_doc.get("ip") if isinstance(status_doc, Mapping) else None,
        "vpn_server": server_match.group(1) if server_match else None,
        "vpn_uptime": uptime_match.group(1).strip() if uptime_match else None,
        "jackett_up": jackett_up,
        "error": str(top_error or status_error) if (top_error or status_error) else None,
    }

    # ── Index filesystem find results ────────────────────────────
    find_doc = clean_collected.get("find") if isinstance(clean_collected.get("find"), Mapping) else {}
    find_library = find_doc.get("library") if isinstance(find_doc.get("library"), Sequence) else []
    find_downloads = find_doc.get("downloads") if isinstance(find_doc.get("downloads"), Sequence) else []
    empty_dirs_doc = find_doc.get("empty_dirs") if isinstance(find_doc.get("empty_dirs"), Mapping) else {}
    empty_library = empty_dirs_doc.get("library") if isinstance(empty_dirs_doc.get("library"), Sequence) else []
    empty_downloads = empty_dirs_doc.get("downloads") if isinstance(empty_dirs_doc.get("downloads"), Sequence) else []

    dl_tree = _analyze_downloads_tree(find_downloads, downloads_root)
    disk_items: dict[str, dict[str, Any]] = dl_tree["items"]
    library_index = _index_find_paths(find_library)

    # ── Index status-jobs (launch times & dead-weight rows only) ─
    status_jobs_doc = clean_collected.get("status_jobs") if isinstance(clean_collected.get("status_jobs"), Mapping) else {}
    raw_sj = status_jobs_doc.get("jobs") if isinstance(status_jobs_doc.get("jobs"), Mapping) else {}
    status_jobs_by_port: dict[str, dict[str, Any]] = {}
    for k, v in raw_sj.items():
        if isinstance(v, Mapping):
            status_jobs_by_port[str(k)] = dict(v)
            if v.get("rpc_port") is not None:
                status_jobs_by_port[str(v.get("rpc_port"))] = dict(v)

    # ── Index ledger event histories ─────────────────────────────
    histories = _reconcile_event_histories(ledger)
    start_events_by_name: dict[str, dict[str, Any]] = {}
    ledger_known_keys: set[str] = set()
    for hist_k, hist in histories.items():
        ledger_known_keys.add(hist_k)
        if hist.get("name"):
            ledger_known_keys.add(str(hist["name"]))
        if hist["starts"]:
            start_events_by_name[hist["name"]] = hist
            start_events_by_name[hist_k] = hist
    for ev in ledger:
        if not isinstance(ev, Mapping):
            continue
        for k_field in ("key", "item", "name", "release", "history_id", "item_id"):
            val = ev.get(k_field)
            if val is not None and str(val).strip():
                s_val = str(val).strip()
                ledger_known_keys.add(s_val)
                ledger_known_keys.add(os.path.basename(s_val.rstrip("/")))

    pre_ledger_state: dict[str, dict[str, Any]] = {}
    for sf_key, sf_val in autopromote_state.items():
        sf_base = os.path.basename(sf_key.rstrip("/"))
        if sf_key not in ledger_known_keys and sf_base not in ledger_known_keys:
            pre_ledger_state[sf_key] = sf_val
    matched_pre_ledger_keys: set[str] = set()

    # ── Index /queue jobs ────────────────────────────────────────
    queue_doc = clean_collected.get("queue") if isinstance(clean_collected.get("queue"), Mapping) else {}
    queue_jobs_raw = queue_doc.get("jobs") if isinstance(queue_doc.get("jobs"), Sequence) else []
    queue_jobs: list[dict[str, Any]] = [dict(j) for j in queue_jobs_raw if isinstance(j, Mapping)]

    inflight_rows: list[dict[str, Any]] = []
    inflight_item_names: set[str] = set()
    all_queued_item_names: set[str] = set()

    for qjob in queue_jobs:
        candidate_names = _queue_item_top_names(qjob, downloads_root)
        for cname in candidate_names:
            all_queued_item_names.add(cname)

        if _is_inflight_queue_job(qjob):
            disk_match = None
            hist_match = None
            for cname in candidate_names:
                if disk_match is None and cname in disk_items:
                    disk_match = disk_items[cname]
                if hist_match is None and cname in start_events_by_name:
                    hist_match = start_events_by_name[cname]
                inflight_item_names.add(cname)
            start_ev = hist_match["starts"][-1] if hist_match and hist_match["starts"] else None
            row = _format_inflight_row(qjob, disk_match, status_jobs_by_port, start_ev)
            if hist_match:
                row["trust_source"] = "ledger"
                if row["size_bytes"] is None and hist_match.get("expected_size") is not None:
                    row["size_bytes"] = hist_match["expected_size"]
            else:
                row["trust_source"] = "queue"
            inflight_rows.append(row)

    # Also check items on disk that have a .aria2 control file or are in status=starting (<10m start event)
    # Wait: Rule 4 states: "A start event younger than 10 minutes is starting, not lost."
    starting_rows: list[dict[str, Any]] = []

    # ── Classify finished, promoted, lost, starting ──────────────
    finished_rows: list[dict[str, Any]] = []
    promoted_rows: list[dict[str, Any]] = []
    lost_rows: list[dict[str, Any]] = []
    history_summaries: list[dict[str, Any]] = []

    handled_disk_items: set[str] = set(inflight_item_names)

    for hist_key in sorted(histories.keys()):
        hist = histories[hist_key]
        item_name = hist["name"]
        expected_size = hist.get("expected_size")
        disk_item = disk_items.get(item_name)
        in_queue = item_name in all_queued_item_names
        is_inflight = item_name in inflight_item_names

        # Check closed purged episodes that preceded a restart:
        # "the 2026-12-13 sequence (start 07:41, paused 08:14, restarted 08:17,
        # purged 09:10, restarted 16:45, complete 17:48, promoted 17:53) rendering
        # as one history, and the purge rendering as lost, not complete."
        episodes = hist.get("episodes") or []
        for ep_idx, ep in enumerate(episodes):
            is_last_ep = ep_idx == len(episodes) - 1
            if ep.get("purged_at") is not None:
                if not is_last_ep:
                    lost_rows.append(
                        {
                            "name": item_name,
                            "state": "lost",
                            "reason": "purged",
                            "expected_size": ep.get("expected_size") if ep.get("expected_size") is not None else expected_size,
                            "started_at": format_iso_utc(ep.get("started_at")),
                            "started_at_epoch": ep.get("started_at"),
                            "lost_at": format_iso_utc(ep.get("purged_at")),
                            "lost_at_epoch": ep.get("purged_at"),
                            "episode": ep_idx + 1,
                        }
                    )

        # Evaluate promotions if any promote events exist
        has_promote_event = bool(hist["promote_events"])
        latest_promo_eval: dict[str, Any] | None = None
        if has_promote_event:
            for pev in hist["promote_events"]:
                peval = _evaluate_promotion(pev, hist, library_index, find_library)
                promoted_rows.append(peval)
                latest_promo_eval = peval

        # Evaluate current state of the item from its history + disk + queue
        has_start = bool(hist["starts"])
        last_start_ts = hist.get("last_started_at")
        last_ep = episodes[-1] if episodes else None
        last_ep_purged = bool(last_ep and last_ep.get("purged_at") is not None)

        current_outcome = "unknown"

        if is_inflight:
            current_outcome = "inflight"
            handled_disk_items.add(item_name)
        elif disk_item is not None:
            handled_disk_items.add(item_name)
            payload_bytes = int(disk_item.get("payload_bytes") or 0)
            has_control = bool(disk_item.get("has_control"))

            if not has_control and has_start and expected_size is not None and payload_bytes == expected_size:
                # Rule 2: complete_size_matched
                row_state = "verified" if hist.get("verified") else "complete_size_matched"
                label = "verified" if hist.get("verified") else "complete (size matched)"
                finished_rows.append(
                    {
                        "name": item_name,
                        "state": "complete_size_matched",
                        "display_state": label,
                        "verified": bool(hist.get("verified")),
                        "cmp_verdicts": list(hist.get("cmp_verdicts") or []),
                        "size_bytes": payload_bytes,
                        "expected_size": expected_size,
                        "started_at": format_iso_utc(hist.get("first_started_at")),
                        "completed_at": (
                            hist["completed_event"]["at"]
                            if hist.get("completed_event")
                            else format_iso_utc(disk_item.get("mtime"))
                        ),
                        "trust_source": "ledger",
                    }
                )
                current_outcome = row_state
            elif not has_control and not has_start and not in_queue:
                # Rule 3: complete_unverified
                finished_rows.append(
                    {
                        "name": item_name,
                        "state": "complete_unverified",
                        "display_state": "complete (unverified)",
                        "verified": bool(hist.get("verified")),
                        "cmp_verdicts": list(hist.get("cmp_verdicts") or []),
                        "size_bytes": payload_bytes,
                        "expected_size": None,
                        "started_at": None,
                        "completed_at": format_iso_utc(disk_item.get("mtime")),
                        "trust_source": "disk",
                    }
                )
                current_outcome = "complete_unverified"
            elif has_control:
                # Tracked via control file on disk (trust order: ledger -> queue -> .aria2 control file -> status-jobs)
                current_outcome = "incomplete_on_disk"
            else:
                # Size mismatch on disk without control file
                finished_rows.append(
                    {
                        "name": item_name,
                        "state": "size_mismatch",
                        "display_state": "size mismatch",
                        "verified": False,
                        "cmp_verdicts": list(hist.get("cmp_verdicts") or []),
                        "size_bytes": payload_bytes,
                        "expected_size": expected_size,
                        "started_at": format_iso_utc(hist.get("first_started_at")),
                        "completed_at": format_iso_utc(disk_item.get("mtime")),
                        "trust_source": "ledger",
                    }
                )
                current_outcome = "size_mismatch"
        else:
            # No payload on disk and not inflight
            if has_promote_event:
                # Item was promoted and dock copy cleared; if it also completed/verified in ledger, record in finished
                if hist.get("completed_event") or hist.get("verified"):
                    finished_rows.append(
                        {
                            "name": item_name,
                            "state": "complete_size_matched" if expected_size is not None else "verified",
                            "display_state": "verified" if hist.get("verified") else "complete (size matched)",
                            "verified": bool(hist.get("verified")),
                            "cmp_verdicts": list(hist.get("cmp_verdicts") or []),
                            "size_bytes": expected_size,
                            "expected_size": expected_size,
                            "started_at": format_iso_utc(hist.get("first_started_at")),
                            "completed_at": (
                                hist["completed_event"]["at"]
                                if hist.get("completed_event")
                                else format_iso_utc(hist.get("verified_at"))
                            ),
                            "trust_source": "ledger",
                        }
                    )
                current_outcome = latest_promo_eval["state"] if latest_promo_eval else "promoted"
            elif hist.get("verified"):
                # Rule 5: verified event with per-file cmp verdicts
                finished_rows.append(
                    {
                        "name": item_name,
                        "state": "verified",
                        "display_state": "verified",
                        "verified": True,
                        "cmp_verdicts": list(hist.get("cmp_verdicts") or []),
                        "size_bytes": expected_size,
                        "expected_size": expected_size,
                        "started_at": format_iso_utc(hist.get("first_started_at")),
                        "completed_at": format_iso_utc(hist.get("verified_at")),
                        "trust_source": "ledger",
                    }
                )
                current_outcome = "verified"
            elif hist.get("retired"):
                current_outcome = "retired"
            elif has_start and not in_queue:
                # Rule 4: a start event with no queue job, no payload on disk and no promote event.
                # A start event younger than 10 minutes is starting, not lost (unless explicitly purged).
                age_s = (now_epoch - last_start_ts) if last_start_ts is not None else float("inf")
                if not last_ep_purged and age_s < 600:
                    starting_item = {
                        "name": item_name,
                        "canonical_name": item_name,
                        "job_id": None,
                        "rpc_port": None,
                        "status": "starting",
                        "state": "starting",
                        "metadata": False,
                        "pct": None,
                        "size_bytes": expected_size,
                        "downloaded_bytes": None,
                        "download_speed": None,
                        "peers": None,
                        "health": "starting",
                        "started_at": format_iso_utc(last_start_ts),
                        "started_at_epoch": last_start_ts,
                        "error": None,
                        "telemetry_available": False,
                        "trust_source": "ledger",
                    }
                    starting_rows.append(starting_item)
                    inflight_rows.append(starting_item)
                    current_outcome = "starting"
                else:
                    lost_at_ts = last_ep.get("purged_at") if last_ep_purged and last_ep else None
                    lost_rows.append(
                        {
                            "name": item_name,
                            "state": "lost",
                            "reason": "purged" if last_ep_purged else "missing",
                            "expected_size": expected_size,
                            "started_at": format_iso_utc(last_start_ts),
                            "started_at_epoch": last_start_ts,
                            "lost_at": format_iso_utc(lost_at_ts),
                            "lost_at_epoch": lost_at_ts,
                            "episode": len(episodes) if episodes else 1,
                        }
                    )
                    current_outcome = "lost"

        history_summaries.append(
            {
                "name": item_name,
                "expected_size": expected_size,
                "first_started_at": format_iso_utc(hist.get("first_started_at")),
                "last_started_at": format_iso_utc(hist.get("last_started_at")),
                "outcome": current_outcome,
                "verified": bool(hist.get("verified")),
                "cmp_verdicts": list(hist.get("cmp_verdicts") or []),
                "episodes": [
                    {
                        "episode": i + 1,
                        "started_at": format_iso_utc(ep.get("started_at")),
                        "purged_at": format_iso_utc(ep.get("purged_at")),
                        "outcome": ep.get("outcome") or (current_outcome if i == len(episodes) - 1 else "unknown"),
                        "events": ep.get("events", []),
                    }
                    for i, ep in enumerate(episodes)
                ],
                "timeline": hist["timeline"],
            }
        )

    # ── Inspect remaining disk items with no ledger history ──────
    for item_name in sorted(disk_items.keys()):
        if item_name in handled_disk_items:
            continue
        disk_item = disk_items[item_name]
        has_control = bool(disk_item.get("has_control"))
        in_queue = item_name in all_queued_item_names
        payload_bytes = int(disk_item.get("payload_bytes") or 0)

        if not has_control and not in_queue:
            is_pre_ledger = item_name in pre_ledger_state
            if is_pre_ledger:
                matched_pre_ledger_keys.add(item_name)
            # Rule 3: complete_unverified: no control file and not in the queue,
            # but no matching start event. Never call this complete on its own;
            # label it "complete (unverified)" (or "pre-ledger, no events" if in state file).
            finished_rows.append(
                {
                    "name": item_name,
                    "state": "pre-ledger, no events" if is_pre_ledger else "complete_unverified",
                    "display_state": "pre-ledger, no events" if is_pre_ledger else "complete (unverified)",
                    "verified": False,
                    "cmp_verdicts": [],
                    "size_bytes": payload_bytes,
                    "expected_size": None,
                    "started_at": None,
                    "completed_at": format_iso_utc(disk_item.get("mtime")),
                    "trust_source": "state_file" if is_pre_ledger else "disk",
                }
            )
        elif has_control and not in_queue:
            # Orphan control file on disk with no live queue job
            inflight_rows.append(
                {
                    "name": item_name,
                    "canonical_name": item_name,
                    "job_id": None,
                    "rpc_port": None,
                    "status": "stopped",
                    "state": "waiting",
                    "metadata": False,
                    "pct": None,
                    "size_bytes": payload_bytes,
                    "downloaded_bytes": None,
                    "download_speed": None,
                    "peers": None,
                    "health": "unknown",
                    "started_at": None,
                    "started_at_epoch": None,
                    "error": None,
                    "telemetry_available": False,
                    "trust_source": "control_file",
                }
            )

    # ── Add unledgered media files in library to promoted ────────
    recorded_dests = [
        str(r["dest"])
        for r in promoted_rows
        if r.get("dest") is not None and str(r.get("dest")).strip()
    ]
    unledgered_rows, unledgered_older_count = _collect_unledgered_library_rows(
        find_library=find_library,
        library_root=library_root,
        ledgered_dests=recorded_dests,
        now_epoch=now_epoch,
        unledgered_since_days=unledgered_since_days,
        pre_ledger_state=pre_ledger_state,
        matched_pre_ledger_keys=matched_pre_ledger_keys,
    )
    promoted_rows.extend(unledgered_rows)

    # ── Add remaining state-file keys with no events at all ──────
    for sf_key in sorted(pre_ledger_state.keys()):
        if sf_key in matched_pre_ledger_keys or sf_key in inflight_item_names:
            continue
        sf_val = pre_ledger_state[sf_key]
        at_ts = parse_timestamp(sf_val.get("at") or sf_val.get("promoted_at") or sf_val.get("mtime"))
        dest_val = str(sf_val.get("dest") or "").strip().rstrip("/") or None
        sz_raw = sf_val.get("size") if sf_val.get("size") is not None else sf_val.get("bytes")
        sz_val = int(sz_raw) if isinstance(sz_raw, (int, float)) else None
        promoted_rows.append(
            {
                "kind": "pre-ledger",
                "key": sf_key,
                "name": sf_key,
                "state": "pre-ledger, no events",
                "display_state": "pre-ledger, no events",
                "dest": dest_val,
                "expected_size": sz_val,
                "actual_size": sz_val,
                "promoted_at": format_iso_utc(at_ts),
                "promoted_at_epoch": at_ts,
                "verified": False,
                "provenance": "pre-ledger, no events",
            }
        )
        history_summaries.append(
            {
                "name": sf_key,
                "expected_size": sz_val,
                "first_started_at": None,
                "last_started_at": None,
                "outcome": "pre-ledger, no events",
                "verified": False,
                "cmp_verdicts": [],
                "episodes": [],
                "timeline": [],
            }
        )

    # ── Rule 7: dead_weight ──────────────────────────────────────
    dead_weight = _compute_dead_weight(
        find_library=find_library,
        find_downloads=find_downloads,
        empty_library=empty_library,
        empty_downloads=empty_downloads,
        library_root=library_root,
        downloads_root=downloads_root,
        status_jobs=status_jobs_doc,
        now_epoch=now_epoch,
    )

    # ── Stable sorting ───────────────────────────────────────────
    inflight_rows.sort(key=lambda r: (str(r.get("name") or ""), str(r.get("job_id") or "")))
    finished_rows.sort(key=lambda r: (str(r.get("name") or ""), str(r.get("completed_at") or "")))
    promoted_rows.sort(key=lambda r: (str(r.get("name") or ""), str(r.get("dest") or ""), str(r.get("promoted_at") or "")))
    lost_rows.sort(key=lambda r: (str(r.get("name") or ""), float(r.get("started_at_epoch") or 0.0)))
    history_summaries.sort(key=lambda r: str(r.get("name") or ""))

    result = {
        "schema_version": 1,
        "generated_at": format_iso_utc(now_epoch),
        "env": env_block,
        "inflight": inflight_rows,
        "finished": finished_rows,
        "promoted": promoted_rows,
        "promoted_summary": {
            "unledgered_since_days": float(unledgered_since_days),
            "unledgered_older_count": unledgered_older_count,
        },
        "dead_weight": dead_weight,
        "lost": lost_rows,
        "histories": history_summaries,
    }
    return strip_secrets(result)
