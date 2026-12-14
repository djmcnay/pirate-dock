#!/usr/bin/env python3
"""CLI for dock-report (increment 1).

Collects ship dock state in one SSH pass, reconciles it against an optional
events ledger and injected ``now``, and renders either a fixed-column table
(default) or a single JSON object (``--json``).

Exit codes:
  0  clean (dock reachable and VPN tunnel up)
  2  dock unreachable or /status reports the tunnel down
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import dock_state  # noqa: E402

LONDON_TZ = ZoneInfo("Europe/London")

SECTION_NAMES = (
    "env",
    "inflight",
    "finished",
    "promoted",
    "dead weight",
    "lost",
)

SECTION_ALIASES = {
    "env": "env",
    "inflight": "inflight",
    "in-flight": "inflight",
    "in_flight": "inflight",
    "finished": "finished",
    "promoted": "promoted",
    "dead weight": "dead weight",
    "dead_weight": "dead weight",
    "dead-weight": "dead weight",
    "deadweight": "dead weight",
    "lost": "lost",
}

INFLIGHT_HEADER = ("ITEM", "STATE", "%", "SIZE", "DL", "PEERS", "HEALTH", "TIME")
MAX_SECTION_ROWS = 20


def _cap_section_rows(rows: Sequence[Mapping[str, Any]], limit: int = MAX_SECTION_ROWS) -> tuple[list[Mapping[str, Any]], int]:
    """Return at most ``limit`` mapping rows and the remaining count beyond the cap."""
    valid = [r for r in rows if isinstance(r, Mapping)]
    if len(valid) <= limit:
        return valid, 0
    return valid[:limit], len(valid) - limit


def format_bytes(value: int | float | None) -> str:
    """Single byte-formatting rule across all sections."""
    if value is None or isinstance(value, bool):
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(num) < 1024.0:
            return f"{int(num)} B" if unit == "B" else f"{num:,.1f} {unit}"
        num /= 1024.0
    return f"{num:,.1f} TiB"


def format_speed(bps: int | float | None) -> str:
    """Format download rate in bytes/s using the single byte-formatting rule."""
    if bps is None or isinstance(bps, bool):
        return "—"
    try:
        val = int(bps)
    except (TypeError, ValueError):
        return "—"
    if val <= 0:
        return "idle"
    return f"{format_bytes(val)}/s"


def format_london_time(
    ts: float | int | str | None,
    now: float | int | str | datetime,
) -> str:
    """Render timestamp in Europe/London: 'hh:mm' for today and 'dd Mmm hh:mm' otherwise."""
    epoch = dock_state.parse_timestamp(ts)
    now_epoch = dock_state.parse_timestamp(now)
    if epoch is None or now_epoch is None:
        return "—"
    dt_local = datetime.fromtimestamp(epoch, tz=LONDON_TZ)
    now_local = datetime.fromtimestamp(now_epoch, tz=LONDON_TZ)
    if dt_local.date() == now_local.date():
        return dt_local.strftime("%H:%M")
    return dt_local.strftime("%d %b %H:%M")


def normalize_section_name(name: str) -> str:
    key = name.strip().lower()
    if key not in SECTION_ALIASES:
        valid = ", ".join(SECTION_NAMES)
        raise ValueError(f"Unknown section {name!r}; expected one of: {valid}")
    return SECTION_ALIASES[key]


def _render_env_section(state: Mapping[str, Any], now_epoch: float) -> list[str]:
    env = state.get("env") if isinstance(state.get("env"), Mapping) else {}
    host = env.get("host") or dock_state.DEFAULT_HOST
    reachable = bool(env.get("reachable"))
    tunnel_up = bool(env.get("tunnel_up"))
    country = env.get("vpn_country") or "—"
    server = env.get("vpn_server") or "—"
    ip = env.get("vpn_ip") or "—"
    uptime = env.get("vpn_uptime") or "—"
    jackett = "up" if env.get("jackett_up") else "DOWN"
    tunnel_str = f"up ({country}, {server}, {ip}, up {uptime})" if tunnel_up else "DOWN"
    reach_str = "reachable" if reachable else "UNREACHABLE"
    now_str = format_london_time(now_epoch, now_epoch)

    lines = [
        "== env ==",
        f"{'HOST':<16} {'DOCK':<14} {'TUNNEL':<42} {'JACKETT':<8} {'NOW':<12}",
        "─" * 96,
        f"{str(host):<16} {reach_str:<14} {tunnel_str[:42]:<42} {jackett:<8} {now_str:<12}",
    ]
    if env.get("error"):
        lines.append(f"ERROR: {env['error']}")
    return lines


def _render_inflight_section(state: Mapping[str, Any], now_epoch: float) -> list[str]:
    rows = state.get("inflight") if isinstance(state.get("inflight"), Sequence) else []
    fmt = "%-38s %-11s %5s %10s %12s %7s %-11s %-12s"
    lines = [
        "== inflight ==",
        fmt % INFLIGHT_HEADER,
        "─" * 113,
    ]
    visible, overflow = _cap_section_rows(rows)
    if not visible:
        lines.append("(none)")
        return lines

    for item in visible:
        name = str(item.get("name") or "—")[:38]
        st = str(item.get("state") or "—")[:11]
        pct_val = item.get("pct")
        pct_str = "—" if pct_val is None else f"{float(pct_val):.1f}"
        size_str = format_bytes(item.get("size_bytes"))
        dl_str = format_speed(item.get("download_speed")) if item.get("telemetry_available") else "—"
        peers_val = item.get("peers")
        peers_str = "—" if peers_val is None else str(peers_val)
        health_str = str(item.get("health") or "—")[:11]
        started = item.get("started_at_epoch") if item.get("started_at_epoch") is not None else item.get("started_at")
        time_str = format_london_time(started, now_epoch)
        lines.append(fmt % (name, st, pct_str, size_str, dl_str, peers_str, health_str, time_str))
    if overflow > 0:
        lines.append(f"{overflow} more row(s) not shown")
    return lines


def _render_finished_section(state: Mapping[str, Any], now_epoch: float) -> list[str]:
    rows = state.get("finished") if isinstance(state.get("finished"), Sequence) else []
    fmt = "%-38s %-24s %10s %-10s %-12s"
    lines = [
        "== finished ==",
        fmt % ("ITEM", "STATE", "SIZE", "CMP", "TIME"),
        "─" * 98,
    ]
    visible, overflow = _cap_section_rows(rows)
    if not visible:
        lines.append("(none)")
        return lines

    for item in visible:
        name = str(item.get("name") or "—")[:38]
        display_state = str(item.get("display_state") or item.get("state") or "—")[:24]
        size_str = format_bytes(item.get("size_bytes"))
        verdicts = item.get("cmp_verdicts") or []
        if verdicts:
            ok_count = sum(1 for v in verdicts if isinstance(v, Mapping) and v.get("ok"))
            cmp_str = f"{ok_count}/{len(verdicts)} ok"
        elif item.get("verified"):
            cmp_str = "verified"
        else:
            cmp_str = "—"
        time_str = format_london_time(item.get("completed_at"), now_epoch)
        lines.append(fmt % (name, display_state, size_str, cmp_str[:10], time_str))
    if overflow > 0:
        lines.append(f"{overflow} more row(s) not shown")
    return lines


def _render_promoted_section(state: Mapping[str, Any], now_epoch: float) -> list[str]:
    rows = state.get("promoted") if isinstance(state.get("promoted"), Sequence) else []
    promo_summary = state.get("promoted_summary") if isinstance(state.get("promoted_summary"), Mapping) else {}
    older_count = int(promo_summary.get("unledgered_older_count") or 0)
    fmt = "%-30s %-24s %10s %-36s %-12s"
    lines = [
        "== promoted ==",
        fmt % ("ITEM", "STATE", "SIZE", "DEST", "TIME"),
        "─" * 116,
    ]
    visible, overflow = _cap_section_rows(rows)
    if not visible and older_count == 0:
        lines.append("(none)")
        return lines

    for item in visible:
        name = str(item.get("name") or "—")[:30]
        st = str(item.get("display_state") or item.get("state") or "unknown")[:24]
        sz = item.get("actual_size") if item.get("actual_size") is not None else item.get("expected_size")
        size_str = format_bytes(sz)
        dest = str(item.get("dest") or "unknown")
        if len(dest) > 36:
            dest = "..." + dest[-33:]
        time_str = format_london_time(item.get("promoted_at"), now_epoch)
        lines.append(fmt % (name, st, size_str, dest, time_str))
    if overflow > 0:
        lines.append(f"{overflow} more row(s) not shown")
    if older_count > 0:
        lines.append(f"{older_count} older files with no ledger record, not shown")
    return lines


def _render_dead_weight_section(state: Mapping[str, Any], now_epoch: float) -> list[str]:
    dw = state.get("dead_weight") if isinstance(state.get("dead_weight"), Mapping) else {}
    rows = dw.get("rows") if isinstance(dw.get("rows"), Sequence) else []
    log_bytes = int(dw.get("aria2_log_bytes") or 0)
    log_count = int(dw.get("aria2_log_count") or 0)

    fmt = "%-12s %-10s %10s %-44s %-12s"
    lines = [
        "== dead weight ==",
        f"aria2 logs: {format_bytes(log_bytes)} ({log_count} file(s))",
        fmt % ("KIND", "ROOT", "SIZE", "PATH", "MTIME"),
        "─" * 92,
    ]
    visible, overflow = _cap_section_rows(rows)
    if not visible:
        lines.append("(none)")
        return lines

    for item in visible:
        kind = str(item.get("kind") or "—")[:12]
        root = str(item.get("root") or "—")[:10]
        size_str = format_bytes(item.get("size_bytes"))
        path = str(item.get("path") or "—")
        if len(path) > 44:
            path = "..." + path[-41:]
        mtime_str = format_london_time(item.get("mtime"), now_epoch)
        lines.append(fmt % (kind, root, size_str, path, mtime_str))
    if overflow > 0:
        lines.append(f"{overflow} more row(s) not shown")
    return lines


def _render_lost_section(state: Mapping[str, Any], now_epoch: float) -> list[str]:
    rows = state.get("lost") if isinstance(state.get("lost"), Sequence) else []
    fmt = "%-38s %-10s %-10s %10s %-12s %-12s"
    lines = [
        "== lost ==",
        fmt % ("ITEM", "STATE", "REASON", "EXPECTED", "STARTED", "LOST"),
        "─" * 97,
    ]
    visible, overflow = _cap_section_rows(rows)
    if not visible:
        lines.append("(none)")
        return lines

    for item in visible:
        name = str(item.get("name") or "—")[:38]
        st = str(item.get("state") or "lost")[:10]
        reason = str(item.get("reason") or "—")[:10]
        exp_str = format_bytes(item.get("expected_size"))
        started_str = format_london_time(item.get("started_at"), now_epoch)
        lost_str = format_london_time(item.get("lost_at"), now_epoch)
        lines.append(fmt % (name, st, reason, exp_str, started_str, lost_str))
    if overflow > 0:
        lines.append(f"{overflow} more row(s) not shown")
    return lines


SECTION_RENDERERS = {
    "env": _render_env_section,
    "inflight": _render_inflight_section,
    "finished": _render_finished_section,
    "promoted": _render_promoted_section,
    "dead weight": _render_dead_weight_section,
    "lost": _render_lost_section,
}


def render_table(
    state: Mapping[str, Any],
    *,
    section: str | None = None,
    now: float | int | str | datetime | None = None,
) -> str:
    """Render all sections (or one requested section) as a deterministic table."""
    now_val = now if now is not None else state.get("generated_at")
    now_epoch = dock_state.parse_timestamp(now_val)
    if now_epoch is None:
        now_epoch = 0.0

    if section is not None:
        canonical = normalize_section_name(section)
        sections_to_render = (canonical,)
    else:
        sections_to_render = SECTION_NAMES

    blocks: list[str] = []
    for sec in sections_to_render:
        renderer = SECTION_RENDERERS[sec]
        blocks.append("\n".join(renderer(state, now_epoch)))
    return "\n\n".join(blocks)


def render_json(
    state: Mapping[str, Any],
    *,
    section: str | None = None,
) -> str:
    """Render one JSON object with schema_version, ISO-8601 UTC timestamps, no prose."""
    clean = dock_state.strip_secrets(dict(state))
    if section is not None:
        canonical = normalize_section_name(section)
        json_key = "dead_weight" if canonical == "dead weight" else canonical
        payload: dict[str, Any] = {
            "schema_version": clean.get("schema_version", 1),
            "generated_at": clean.get("generated_at"),
            json_key: clean.get(json_key),
        }
        if canonical == "promoted" and "promoted_summary" in clean:
            payload["promoted_summary"] = clean["promoted_summary"]
        return json.dumps(payload, sort_keys=True)
    return json.dumps(clean, sort_keys=True)


def exit_code_for_state(state: Mapping[str, Any]) -> int:
    """Exit 0 clean; exit 2 if the dock is unreachable or /status reports the tunnel down."""
    env = state.get("env") if isinstance(state.get("env"), Mapping) else {}
    if not env.get("reachable") or not env.get("tunnel_up"):
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dock-report.py",
        description="Read-only pirate-dock state collector and reconciler.",
    )
    parser.add_argument(
        "--host",
        default=dock_state.DEFAULT_HOST,
        help=f"Remote SSH host or alias (default: {dock_state.DEFAULT_HOST})",
    )
    parser.add_argument(
        "--dock-base",
        default=dock_state.DEFAULT_DOCK_BASE,
        help=f"Dock HTTP base URL on the remote host (default: {dock_state.DEFAULT_DOCK_BASE})",
    )
    parser.add_argument(
        "--library-root",
        default=dock_state.DEFAULT_LIBRARY_ROOT,
        help=f"Library root path (default: {dock_state.DEFAULT_LIBRARY_ROOT})",
    )
    parser.add_argument(
        "--downloads-root",
        default=dock_state.DEFAULT_DOWNLOADS_ROOT,
        help=f"Downloads root path (default: {dock_state.DEFAULT_DOWNLOADS_ROOT})",
    )
    parser.add_argument(
        "--events",
        default=None,
        metavar="FILE",
        help="Optional local JSONL events ledger path to merge with remote events",
    )
    parser.add_argument(
        "--events-remote",
        default=dock_state.DEFAULT_EVENTS_REMOTE_PATH,
        metavar="PATH",
        help=f"Remote JSONL events ledger path on host (default: {dock_state.DEFAULT_EVENTS_REMOTE_PATH})",
    )
    parser.add_argument(
        "--now",
        default=None,
        metavar="ISO8601",
        help="Injected reference timestamp in ISO-8601 (defaults to current UTC time)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=dock_state.DEFAULT_TIMEOUT,
        help=f"SSH/HTTP timeout in seconds (default: {dock_state.DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--unledgered-since",
        type=float,
        default=dock_state.DEFAULT_UNLEDGERED_SINCE_DAYS,
        metavar="DAYS",
        help=(
            "Include unledgered library media files newer than DAYS days "
            f"(default: {dock_state.DEFAULT_UNLEDGERED_SINCE_DAYS})"
        ),
    )
    parser.add_argument(
        "--section",
        default=None,
        metavar="NAME",
        help="Render only one section: env, inflight, finished, promoted, 'dead weight', lost",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output one JSON object with schema_version and ISO-8601 UTC timestamps",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    collector=dock_state.collect_remote,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.section is not None:
        try:
            normalize_section_name(args.section)
        except ValueError as exc:
            parser.error(str(exc))

    now_ts = (
        dock_state.parse_timestamp(args.now)
        if args.now is not None
        else datetime.now(tz=timezone.utc).timestamp()
    )
    if now_ts is None:
        parser.error(f"Invalid --now timestamp: {args.now!r}")

    collect_kwargs: dict[str, Any] = {
        "host": args.host,
        "dock_base": args.dock_base,
        "library_root": args.library_root,
        "downloads_root": args.downloads_root,
        "timeout": args.timeout,
    }
    if collector is dock_state.collect_remote:
        collect_kwargs["events_remote"] = args.events_remote
        collect_kwargs["events_path"] = args.events_remote
    else:
        import inspect

        try:
            sig = inspect.signature(collector)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "events_remote" in params or accepts_var_kw:
                collect_kwargs["events_remote"] = args.events_remote
            if "events_path" in params:
                collect_kwargs["events_path"] = args.events_remote
        except (TypeError, ValueError):
            pass
    collected = collector(**collect_kwargs)
    state = dock_state.reconcile(
        collected,
        events=args.events,
        now=now_ts,
        unledgered_since_days=args.unledgered_since,
    )

    if args.as_json:
        print(render_json(state, section=args.section))
    else:
        print(render_table(state, section=args.section, now=now_ts))

    return exit_code_for_state(state)


if __name__ == "__main__":
    raise SystemExit(main())
