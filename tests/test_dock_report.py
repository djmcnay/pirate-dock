"""Tests for scripts/dock_state.py and scripts/dock-report.py.

Stdlib + pytest only, no network, no docker.
Covers:
  - Module boundaries (no print/argparse in dock_state.py, no wall-clock inside reconciler)
  - Single-pass SSH collection and secret stripping (no credentials in output/errors/fixtures)
  - All 7 reconciler rules:
      1. inflight (status == downloading, or name starting [METADATA])
      2. complete_size_matched (start event expected.size == payload bytes, no .aria2 control file)
      3. complete_unverified (no control file, not in queue, no start event -> complete (unverified))
      4. lost (start event, no queue, no payload, no promote; <10m is starting, not lost)
      5. verified (per-file cmp verdicts)
      6. promoted (exact dest path on disk with matching byte size; never by name; no dest -> unknown, never not promoted)
      7. dead_weight (dot-prefixed regular files >60m, empty dirs >7d, aria2 log bytes; no invented gid in status-jobs)
  - Trust order: ledger start event -> live /queue -> .aria2 control file -> status-jobs
  - The 2026-12-13 sequence (start 07:41, paused 08:14, restarted 08:17, purged 09:10,
    restarted 16:45, complete 17:48, promoted 17:53) rendering as one history, and the
    purge rendering as lost, not complete
  - CLI: sections, fixed inflight column order (ITEM | STATE | % | SIZE | DL | PEERS | HEALTH | TIME),
    Europe/London time formatting (hh:mm today, dd Mmm hh:mm otherwise), --json schema_version,
    --section, and exit codes (0 clean, 2 unreachable or tunnel down)
  - One live smoke test marked ``live``, skipped by default.
"""
from __future__ import annotations

import ast
import copy
import importlib.util
import io
import json
import os
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCK_EVENTS_PATH = REPO_ROOT / "scripts" / "dock_events.py"
DOCK_STATE_PATH = REPO_ROOT / "scripts" / "dock_state.py"
DOCK_REPORT_PATH = REPO_ROOT / "scripts" / "dock-report.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dock_events = _load_module("dock_events", DOCK_EVENTS_PATH)
dock_state = _load_module("dock_state", DOCK_STATE_PATH)
dock_report = _load_module("dock_report", DOCK_REPORT_PATH)

def pytest_configure(config):
    config.addinivalue_line("markers", "live: live ship smoke test (skipped by default)")


# Reference timestamp: 2026-12-13 18:00:00 UTC (Europe/London is GMT+0 in December)
REF_NOW_ISO = "2026-12-13T18:00:00Z"
REF_NOW_EPOCH = dock_state.parse_timestamp(REF_NOW_ISO)
assert REF_NOW_EPOCH == 1797184800.0


@pytest.fixture
def ship_collected_fixture() -> dict[str, Any]:
    """Captured ship fixture (secrets stripped) representing a single SSH pass."""
    return {
        "host": "bouldersway",
        "dock_base": "http://127.0.0.1:9876",
        "library_root": "/srv/jellyfin/media",
        "downloads_root": "/srv/jellyfin/pirate-dock/downloads",
        "status": {
            "connected": True,
            "country": "South Africa",
            "ip": "196.240.55.12",
            "jackett_port": 9118,
            "jackett_running": True,
            "raw": (
                "Status: Connected\n"
                "Hostname: za38.nordvpn.com\n"
                "IP: 196.240.55.12\n"
                "Country: South Africa\n"
                "City: Johannesburg\n"
                "Current technology: NORDLYNX\n"
                "Current protocol: UDP\n"
                "Transfer: 1.42 GiB received, 84.10 MiB sent\n"
                "Uptime: 6 hours 18 minutes 42 seconds\n"
            ),
        },
        "queue": {
            "jobs": [
                {
                    "job_id": "11111111111111111111111111111111",
                    "rpc_port": 6800,
                    "started_at": dock_state.parse_timestamp("2026-12-13T17:15:00Z"),
                    "name": "Pressure.2026.1080p.WEBRip.x265",
                    "status": "downloading",
                    "aria2_status": "active",
                    "gid": "a1b2c3d4e5f60001",
                    "progress": {
                        "downloaded": 524288000,
                        "total": 2097152000,
                        "percent": 25.0,
                    },
                    "download_speed": 2097152,
                    "upload_speed": 0,
                    "connections": 18,
                    "error": None,
                    "error_code": None,
                    "telemetry_available": True,
                    "files": [
                        {
                            "path": "Pressure.2026.1080p.WEBRip.x265/Pressure.2026.1080p.mp4",
                            "length": 2097152000,
                            "completed": 524288000,
                        }
                    ],
                },
                {
                    "job_id": "22222222222222222222222222222222",
                    "rpc_port": 6801,
                    "started_at": dock_state.parse_timestamp("2026-12-13T17:55:00Z"),
                    "name": "[METADATA]Slow.Horses.S05E01.1080p.ATVP.WEB-DL",
                    "status": "stopped",
                    "aria2_status": "active",
                    "gid": "a1b2c3d4e5f60002",
                    "progress": {
                        "downloaded": 0,
                        "total": 0,
                        "percent": None,
                    },
                    "download_speed": 0,
                    "upload_speed": 0,
                    "connections": 3,
                    "error": None,
                    "error_code": None,
                    "telemetry_available": True,
                    "files": [],
                },
            ],
            "total": 2,
        },
        "status_jobs": {
            "jobs": {
                "6800": {
                    "job_id": "11111111111111111111111111111111",
                    "pid": 4012,
                    "started_at": dock_state.parse_timestamp("2026-12-13T17:15:00Z"),
                    "rpc_port": 6800,
                    "log_file": "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-171500-11111111.log",
                    "optional_name": None,
                },
                "6801": {
                    "job_id": "22222222222222222222222222222222",
                    "pid": 4089,
                    "started_at": dock_state.parse_timestamp("2026-12-13T17:55:00Z"),
                    "rpc_port": 6801,
                    "log_file": "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-175500-22222222.log",
                    "optional_name": None,
                },
                "6802": {
                    "job_id": "33333333333333333333333333333333",
                    "pid": 3100,
                    "started_at": dock_state.parse_timestamp("2026-12-13T07:41:00Z"),
                    "rpc_port": 6802,
                    "log_file": "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-074100-33333333.log",
                    "optional_name": None,
                },
            }
        },
        "downloads_list": {
            "downloads": [
                {
                    "name": "Pressure.2026.1080p.WEBRip.x265",
                    "size": 4096,
                    "isDir": True,
                    "modified": dock_state.parse_timestamp("2026-12-13T17:58:00Z"),
                },
                {
                    "name": "Matched.Film.2025.1080p.WEB-DL",
                    "size": 4096,
                    "isDir": True,
                    "modified": dock_state.parse_timestamp("2026-12-13T15:30:00Z"),
                },
                {
                    "name": "Legacy.Mystery.Box.2021.1080p",
                    "size": 4096,
                    "isDir": True,
                    "modified": dock_state.parse_timestamp("2026-12-12T20:15:00Z"),
                },
            ]
        },
        "downloads_active": {
            "processes": "4012 aria2c --dir=/downloads\n4089 aria2c --dir=/downloads",
            "tracked_pids": [4012, 4089],
            "job_logs": [
                {
                    "name": ".aria2-20261213-074100-33333333.log",
                    "size": 65536,
                    "modified": dock_state.parse_timestamp("2026-12-13T09:10:00Z"),
                },
                {
                    "name": ".aria2-20261213-171500-11111111.log",
                    "size": 16384,
                    "modified": dock_state.parse_timestamp("2026-12-13T17:58:00Z"),
                },
                {
                    "name": ".aria2-20261213-175500-22222222.log",
                    "size": 4096,
                    "modified": dock_state.parse_timestamp("2026-12-13T17:59:00Z"),
                },
            ],
        },
        "find": {
            "library": [
                {
                    "path": "/srv/jellyfin/media/movies",
                    "type": "d",
                    "size": 4096,
                    "mtime": dock_state.parse_timestamp("2026-12-13T17:53:00Z"),
                },
                {
                    "path": "/srv/jellyfin/media/movies/The Odyssey (2026)",
                    "type": "d",
                    "size": 4200000000,
                    "mtime": dock_state.parse_timestamp("2026-12-13T17:53:00Z"),
                },
                {
                    "path": "/srv/jellyfin/media/movies/Stale Empty Folder (2020)",
                    "type": "d",
                    "size": 4096,
                    "mtime": dock_state.parse_timestamp("2026-11-20T12:00:00Z"),
                },
                {
                    "path": "/srv/jellyfin/media/movies/.part_991_aborted.mkv",
                    "type": "f",
                    "size": 10485760,
                    "mtime": dock_state.parse_timestamp("2026-12-13T10:00:00Z"),
                },
            ],
            "downloads": [
                # Inflight payload with .aria2 control file
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/Pressure.2026.1080p.WEBRip.x265",
                    "type": "d",
                    "size": 4096,
                    "mtime": dock_state.parse_timestamp("2026-12-13T17:58:00Z"),
                },
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/Pressure.2026.1080p.WEBRip.x265/Pressure.2026.1080p.mp4",
                    "type": "f",
                    "size": 2097152000,
                    "mtime": dock_state.parse_timestamp("2026-12-13T17:58:00Z"),
                },
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/Pressure.2026.1080p.WEBRip.x265.aria2",
                    "type": "f",
                    "size": 1024,
                    "mtime": dock_state.parse_timestamp("2026-12-13T17:58:00Z"),
                },
                # Complete size-matched payload (no .aria2 control file, matches start event expected.size)
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/Matched.Film.2025.1080p.WEB-DL",
                    "type": "d",
                    "size": 4096,
                    "mtime": dock_state.parse_timestamp("2026-12-13T15:30:00Z"),
                },
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/Matched.Film.2025.1080p.WEB-DL/Matched.Film.2025.mkv",
                    "type": "f",
                    "size": 1500000000,
                    "mtime": dock_state.parse_timestamp("2026-12-13T15:30:00Z"),
                },
                # Complete unverified payload (no control file, not in queue, no start event)
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/Legacy.Mystery.Box.2021.1080p",
                    "type": "d",
                    "size": 4096,
                    "mtime": dock_state.parse_timestamp("2026-12-12T20:15:00Z"),
                },
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/Legacy.Mystery.Box.2021.1080p/mystery.mkv",
                    "type": "f",
                    "size": 900000000,
                    "mtime": dock_state.parse_timestamp("2026-12-12T20:15:00Z"),
                },
                # Dead weight: aria2 logs (one >60m old, two <60m old) and an empty directory >7d old
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-074100-33333333.log",
                    "type": "f",
                    "size": 65536,
                    "mtime": dock_state.parse_timestamp("2026-12-13T09:10:00Z"),
                },
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-171500-11111111.log",
                    "type": "f",
                    "size": 16384,
                    "mtime": dock_state.parse_timestamp("2026-12-13T17:58:00Z"),
                },
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-175500-22222222.log",
                    "type": "f",
                    "size": 4096,
                    "mtime": dock_state.parse_timestamp("2026-12-13T17:59:00Z"),
                },
                {
                    "path": "/srv/jellyfin/pirate-dock/downloads/Old.Abandoned.Empty.Dir",
                    "type": "d",
                    "size": 4096,
                    "mtime": dock_state.parse_timestamp("2026-12-01T00:00:00Z"),
                },
            ],
            "empty_dirs": {
                "library": [
                    {
                        "path": "/srv/jellyfin/media/movies/Stale Empty Folder (2020)",
                        "type": "d",
                        "size": 4096,
                        "mtime": dock_state.parse_timestamp("2026-11-20T12:00:00Z"),
                    },
                ],
                "downloads": [
                    {
                        "path": "/srv/jellyfin/pirate-dock/downloads/Old.Abandoned.Empty.Dir",
                        "type": "d",
                        "size": 4096,
                        "mtime": dock_state.parse_timestamp("2026-12-01T00:00:00Z"),
                    },
                ],
            },
        },
    }


@pytest.fixture
def events_2026_12_13_sequence() -> list[dict[str, Any]]:
    """The 2026-12-13 sequence from SPEC-dock-report.md:
    start 07:41, paused 08:14, restarted 08:17, purged 09:10,
    restarted 16:45, complete 17:48, promoted 17:53."""
    item_name = "The.Odyssey.2026.1080p.AMZN.WEB-DL.x265"
    expected_bytes = 4200000000
    return [
        {
            "event": "start",
            "ts": "2026-12-13T07:41:00Z",
            "name": item_name,
            "expected": {"name": item_name, "size": expected_bytes},
        },
        {
            "event": "paused",
            "ts": "2026-12-13T08:14:00Z",
            "name": item_name,
        },
        {
            "event": "restarted",
            "ts": "2026-12-13T08:17:00Z",
            "name": item_name,
            "expected": {"name": item_name, "size": expected_bytes},
        },
        {
            "event": "purged",
            "ts": "2026-12-13T09:10:00Z",
            "name": item_name,
        },
        {
            "event": "restarted",
            "ts": "2026-12-13T16:45:00Z",
            "name": item_name,
            "expected": {"name": item_name, "size": expected_bytes},
        },
        {
            "event": "complete",
            "ts": "2026-12-13T17:48:00Z",
            "name": item_name,
            "size": expected_bytes,
            "cmp": [
                {
                    "file": "The Odyssey (2026) - Feature.mkv",
                    "cmp": "ok",
                    "ok": True,
                }
            ],
        },
        {
            "event": "promoted",
            "ts": "2026-12-13T17:53:00Z",
            "name": item_name,
            "dest": "/srv/jellyfin/media/movies/The Odyssey (2026)",
            "size": expected_bytes,
        },
    ]


# ── Architecture & Module Constraints ────────────────────────────────────────


def test_dock_state_has_no_printing_no_argparse_and_no_wall_clock_in_reconcile():
    src = DOCK_STATE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "argparse", "dock_state.py must not import argparse"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "argparse", "dock_state.py must not import from argparse"

    # Top-level module and reconciler functions must not call print(); only the remote probe string has print()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "print", "dock_state.py must not call print()"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in ("now", "time"), (
                f"dock_state.py must not read wall clock via .{node.func.attr}()"
            )


# ── Collection & Secret Stripping ────────────────────────────────────────────


def test_collector_runs_single_ssh_pass_and_strips_all_secrets(ship_collected_fixture, tmp_path):
    ssh_calls: list[list[str]] = []
    ssh_inputs: list[str | None] = []

    raw_remote_payload = copy.deepcopy(ship_collected_fixture)
    # Inject secret-like keys at multiple nesting levels
    raw_remote_payload["status"]["api_token"] = "SHOULD_BE_STRIPPED_1"
    raw_remote_payload["status"]["jackett_apikey"] = "SHOULD_BE_STRIPPED_2"
    raw_remote_payload["queue"]["jobs"][0]["rpc_secret"] = "SHOULD_BE_STRIPPED_3"
    raw_remote_payload["status_jobs"]["jobs"]["6800"]["rpc_secret"] = "SHOULD_BE_STRIPPED_4"
    raw_remote_payload["status_jobs"]["jobs"]["6800"]["password_hash"] = "SHOULD_BE_STRIPPED_5"
    raw_remote_payload["downloads_active"]["processes"] = (
        "4012 aria2c --rpc-secret=SUPER_SECRET_VALUE --dir=/downloads"
    )

    def fake_runner(cmd, **kwargs):
        ssh_calls.append(list(cmd))
        ssh_inputs.append(kwargs.get("input"))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps(raw_remote_payload),
            stderr="",
        )

    empty_ssh_cfg = tmp_path / "empty_ssh_config"
    empty_ssh_cfg.write_text("", encoding="utf-8")

    collected = dock_state.collect_remote(
        host="bouldersway",
        runner=fake_runner,
        ssh_config_path=empty_ssh_cfg,
    )

    # Exactly ONE ssh invocation
    assert len(ssh_calls) == 1
    assert ssh_calls[0][0] == "ssh"
    assert "bouldersway@100.92.121.38" in ssh_calls[0]
    assert "-c" not in ssh_calls[0]
    assert "-" in ssh_calls[0]
    for arg in ssh_calls[0]:
        assert "'" not in arg and "{" not in arg and "}" not in arg
    assert ssh_inputs[0] is not None and "import base64" in ssh_inputs[0]

    serialized = json.dumps(collected)
    for forbidden in (
        "SHOULD_BE_STRIPPED_1",
        "SHOULD_BE_STRIPPED_2",
        "SHOULD_BE_STRIPPED_3",
        "SHOULD_BE_STRIPPED_4",
        "SHOULD_BE_STRIPPED_5",
        "SUPER_SECRET_VALUE",
        "rpc_secret",
        "api_token",
        "jackett_apikey",
        "password_hash",
    ):
        assert forbidden not in serialized


def test_collector_argv_contains_no_minus_c_and_no_single_quoted_json(ship_collected_fixture, tmp_path):
    captured_argv: list[str] = []
    captured_stdin: list[str] = []

    def fake_runner(cmd, **kwargs):
        captured_argv.extend(cmd)
        if "input" in kwargs and kwargs["input"] is not None:
            captured_stdin.append(kwargs["input"])
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps(ship_collected_fixture),
            stderr="",
        )

    empty_ssh_cfg = tmp_path / "empty_ssh_config"
    empty_ssh_cfg.write_text("", encoding="utf-8")

    dock_state.collect_remote(
        host="bouldersway@100.92.121.38",
        runner=fake_runner,
        ssh_config_path=empty_ssh_cfg,
    )

    assert "-c" not in captured_argv
    assert "python3" in captured_argv
    py_idx = captured_argv.index("python3")
    assert captured_argv[py_idx + 1] == "-"
    for token in captured_argv:
        assert "'" not in token, f"argv token must not contain single quotes: {token!r}"
        assert "{" not in token and "}" not in token, f"argv token must not contain JSON braces: {token!r}"
    assert len(captured_stdin) == 1
    assert "'{" not in captured_stdin[0] and "}'" not in captured_stdin[0]
    compile(captured_stdin[0], "<remote_probe>", "exec")


def test_resolve_ssh_target_uses_alias_when_configured(tmp_path):
    cfg = tmp_path / "ssh_config"
    cfg.write_text("Host bouldersway\n  HostName 100.92.121.38\n  User bouldersway\n", encoding="utf-8")
    assert dock_state.resolve_ssh_target("bouldersway", ssh_config_path=cfg) == "bouldersway"

    cfg_other = tmp_path / "ssh_config_other"
    cfg_other.write_text("Host araminta\n  HostName 100.65.212.67\n", encoding="utf-8")
    assert (
        dock_state.resolve_ssh_target("bouldersway", ssh_config_path=cfg_other)
        == "bouldersway@100.92.121.38"
    )
    assert dock_state.resolve_ssh_target("araminta", ssh_config_path=cfg_other) == "araminta"


# ── Reconciler Rules 1–7 ─────────────────────────────────────────────────────


def test_rule1_inflight_matches_downloading_and_metadata_prefix(ship_collected_fixture):
    state = dock_state.reconcile(ship_collected_fixture, events=[], now=REF_NOW_ISO)
    inflight = state["inflight"]

    names = [r["name"] for r in inflight]
    assert "Pressure.2026.1080p.WEBRip.x265" in names
    assert "[METADATA]Slow.Horses.S05E01.1080p.ATVP.WEB-DL" in names

    by_name = {r["name"]: r for r in inflight}
    pressure = by_name["Pressure.2026.1080p.WEBRip.x265"]
    assert pressure["state"] == "downloading"
    assert pressure["pct"] == 25.0
    assert pressure["download_speed"] == 2097152
    assert pressure["peers"] == 18
    assert pressure["health"] == "receiving"

    meta = by_name["[METADATA]Slow.Horses.S05E01.1080p.ATVP.WEB-DL"]
    assert meta["metadata"] is True
    assert meta["state"] == "metadata"


def test_rule2_and_rule3_complete_size_matched_vs_complete_unverified(ship_collected_fixture):
    events = [
        {
            "event": "start",
            "ts": "2026-12-13T14:00:00Z",
            "name": "Matched.Film.2025.1080p.WEB-DL",
            "expected": {
                "name": "Matched.Film.2025.1080p.WEB-DL",
                "size": 1500000000,
            },
        }
    ]
    state = dock_state.reconcile(ship_collected_fixture, events=events, now=REF_NOW_ISO)
    finished_by_name = {r["name"]: r for r in state["finished"]}

    # Rule 2: start event expected.size == payload bytes on disk, no .aria2 control file
    matched = finished_by_name["Matched.Film.2025.1080p.WEB-DL"]
    assert matched["state"] == "complete_size_matched"
    assert matched["size_bytes"] == 1500000000
    assert matched["expected_size"] == 1500000000
    assert matched["trust_source"] == "ledger"

    # Rule 3: no control file, not in queue, no matching start event -> complete (unverified)
    unverified = finished_by_name["Legacy.Mystery.Box.2021.1080p"]
    assert unverified["state"] == "complete_unverified"
    assert unverified["display_state"] == "complete (unverified)"
    assert unverified["display_state"] != "complete"

    # Verify table rendering never labels unverified as bare "complete"
    table_text = dock_report.render_table(state, section="finished", now=REF_NOW_ISO)
    assert "complete (unverified)" in table_text


def test_rule4_lost_vs_starting_under_10_minutes(ship_collected_fixture):
    events = [
        # Older than 10 minutes (started 4 hours ago), no queue, no payload, no promote -> lost
        {
            "event": "start",
            "ts": "2026-12-13T14:00:00Z",
            "name": "Vanished.Download.2026.1080p",
            "expected": {"name": "Vanished.Download.2026.1080p", "size": 3000000000},
        },
        # Younger than 10 minutes (started 4 minutes ago) -> starting, NOT lost
        {
            "event": "start",
            "ts": "2026-12-13T17:56:00Z",
            "name": "Fresh.Launch.2026.1080p",
            "expected": {"name": "Fresh.Launch.2026.1080p", "size": 1800000000},
        },
    ]
    state = dock_state.reconcile(ship_collected_fixture, events=events, now=REF_NOW_ISO)

    lost_names = [r["name"] for r in state["lost"]]
    assert "Vanished.Download.2026.1080p" in lost_names
    assert "Fresh.Launch.2026.1080p" not in lost_names

    inflight_by_name = {r["name"]: r for r in state["inflight"]}
    assert "Fresh.Launch.2026.1080p" in inflight_by_name
    assert inflight_by_name["Fresh.Launch.2026.1080p"]["state"] == "starting"


def test_rule5_verified_with_per_file_cmp_verdicts(ship_collected_fixture):
    events = [
        {
            "event": "start",
            "ts": "2026-12-13T14:00:00Z",
            "name": "Matched.Film.2025.1080p.WEB-DL",
            "expected": {"name": "Matched.Film.2025.1080p.WEB-DL", "size": 1500000000},
        },
        {
            "event": "verified",
            "ts": "2026-12-13T15:35:00Z",
            "name": "Matched.Film.2025.1080p.WEB-DL",
            "cmp": {
                "Matched.Film.2025.mkv": "ok",
                "Matched.Film.2025.en.srt": "ok",
            },
        },
    ]
    state = dock_state.reconcile(ship_collected_fixture, events=events, now=REF_NOW_ISO)
    finished_by_name = {r["name"]: r for r in state["finished"]}
    row = finished_by_name["Matched.Film.2025.1080p.WEB-DL"]

    assert row["verified"] is True
    assert row["display_state"] == "verified"
    assert len(row["cmp_verdicts"]) == 2
    assert all(v["ok"] is True for v in row["cmp_verdicts"])


def test_rule6_promoted_exact_dest_path_matching_and_no_dest_is_unknown(ship_collected_fixture):
    # Add another library folder that has a matching title by name, to prove we NEVER match by name
    fixture = copy.deepcopy(ship_collected_fixture)
    fixture["find"]["library"].append(
        {
            "path": "/srv/jellyfin/media/movies/Unrecorded Dest Film (2026)",
            "type": "d",
            "size": 2500000000,
            "mtime": dock_state.parse_timestamp("2026-12-13T16:00:00Z"),
        }
    )

    events = [
        # 1. Exact dest path present on disk with matching byte size -> promoted
        {
            "event": "promoted",
            "ts": "2026-12-13T17:53:00Z",
            "name": "www.UIndex.org - The.Odyssey.2026.1080p.AMZN.WEB-DL",
            "dest": "/srv/jellyfin/media/movies/The Odyssey (2026)",
            "size": 4200000000,
        },
        # 2. No dest recorded -> MUST render "unknown", NEVER "not promoted" (even if a matching title folder exists)
        {
            "event": "promoted",
            "ts": "2026-12-13T16:05:00Z",
            "name": "Unrecorded Dest Film (2026)",
            "size": 2500000000,
        },
        # 3. Recorded dest path has wrong byte size -> size_mismatch, not promoted
        {
            "event": "promoted",
            "ts": "2026-12-13T16:10:00Z",
            "name": "Wrong.Size.Promote.2026",
            "dest": "/srv/jellyfin/media/movies/The Odyssey (2026)",
            "size": 999999999,
        },
    ]

    state = dock_state.reconcile(fixture, events=events, now=REF_NOW_ISO)
    by_name = {r["name"]: r for r in state["promoted"]}

    odyssey = by_name["www.UIndex.org - The.Odyssey.2026.1080p.AMZN.WEB-DL"]
    assert odyssey["state"] == "promoted"
    assert odyssey["dest"] == "/srv/jellyfin/media/movies/The Odyssey (2026)"
    assert odyssey["actual_size"] == 4200000000

    no_dest = by_name["Unrecorded Dest Film (2026)"]
    assert no_dest["state"] == "unknown"
    assert no_dest["dest"] is None

    mismatch = by_name["Wrong.Size.Promote.2026"]
    assert mismatch["state"] == "size_mismatch"

    table = dock_report.render_table(state, section="promoted", now=REF_NOW_ISO)
    assert "unknown" in table
    assert "not promoted" not in table.lower()


def test_rule7_dead_weight_and_no_invented_gid(ship_collected_fixture):
    state = dock_state.reconcile(ship_collected_fixture, events=[], now=REF_NOW_ISO)
    dw = state["dead_weight"]

    # Total aria2 log bytes in downloads root: 65536 + 16384 + 4096 = 86016 across 3 files
    assert dw["aria2_log_bytes"] == 86016
    assert dw["aria2_log_count"] == 3

    # Dot-prefixed regular files under either root older than 60 minutes:
    # 1. /srv/jellyfin/media/movies/.part_991_aborted.mkv (10:00 UTC -> 8h old)
    # 2. /srv/jellyfin/pirate-dock/downloads/.aria2-20261213-074100-33333333.log (09:10 UTC -> 8h50m old)
    # The 17:58 and 17:59 logs are only 1-2 minutes old, so excluded from dot_files (>60m).
    dot_paths = [r["path"] for r in dw["dot_files"]]
    assert "/srv/jellyfin/media/movies/.part_991_aborted.mkv" in dot_paths
    assert "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-074100-33333333.log" in dot_paths
    assert "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-171500-11111111.log" not in dot_paths
    assert "/srv/jellyfin/pirate-dock/downloads/.aria2-20261213-175500-22222222.log" not in dot_paths

    # Empty directories older than 7 days under either root:
    empty_paths = [r["path"] for r in dw["empty_dirs"]]
    assert "/srv/jellyfin/media/movies/Stale Empty Folder (2020)" in empty_paths
    assert "/srv/jellyfin/pirate-dock/downloads/Old.Abandoned.Empty.Dir" in empty_paths
    # Non-empty directories must never appear in empty_dirs
    assert "/srv/jellyfin/media/movies" not in empty_paths

    # Status-jobs contributes launch times and dead-weight rows only; must NEVER invent a gid field
    for row in dw["rows"]:
        assert "gid" not in row
    log_row = next(
        r for r in dw["dot_files"] if r["name"] == ".aria2-20261213-074100-33333333.log"
    )
    assert log_row["rpc_port"] == 6802
    assert log_row["started_at"] == "2026-12-13T07:41:00Z"


def test_defect1_directory_with_only_deeper_files_never_reported_empty(ship_collected_fixture):
    """Regression test for Defect 1: a directory whose files are deeper than a truncated
    stat listing must NEVER be reported empty unless remote find -type d -empty says it is."""
    fixture = copy.deepcopy(ship_collected_fixture)
    # Simulate a truncated stat listing (e.g. maxdepth 2) where Bluey (2018) and UFC 334 (2026)
    # appear as directory entries with no child file entries in find.library, and are NOT in
    # find.empty_dirs.library because remote find -type d -empty knows they contain deeper files.
    fixture["find"]["library"].extend(
        [
            {
                "path": "/srv/jellyfin/media/events/UFC 334 (2026)",
                "type": "d",
                "size": 4096,
                "mtime": dock_state.parse_timestamp("2026-11-15T11:24:00Z"),
            },
            {
                "path": "/srv/jellyfin/media/kids/Bluey (2018)",
                "type": "d",
                "size": 4096,
                "mtime": dock_state.parse_timestamp("2026-09-20T20:16:00Z"),
            },
            {
                "path": "/srv/jellyfin/media/kids/Bluey (2018)/Season 01",
                "type": "d",
                "size": 4096,
                "mtime": dock_state.parse_timestamp("2026-09-20T19:00:00Z"),
            },
            {
                "path": "/srv/jellyfin/media/kids-films/The Tigger Movie (2000)",
                "type": "d",
                "size": 4096,
                "mtime": dock_state.parse_timestamp("2026-09-24T11:29:00Z"),
            },
        ]
    )

    state = dock_state.reconcile(fixture, events=[], now=REF_NOW_ISO)
    empty_paths = [r["path"] for r in state["dead_weight"]["empty_dirs"]]

    assert "/srv/jellyfin/media/events/UFC 334 (2026)" not in empty_paths
    assert "/srv/jellyfin/media/kids/Bluey (2018)" not in empty_paths
    assert "/srv/jellyfin/media/kids/Bluey (2018)/Season 01" not in empty_paths
    assert "/srv/jellyfin/media/kids-films/The Tigger Movie (2000)" not in empty_paths
    # Only the directory explicitly returned by remote find -type d -empty is reported
    assert "/srv/jellyfin/media/movies/Stale Empty Folder (2020)" in empty_paths


def test_defect2_promoted_reports_unledgered_media_files_clearly_labelled_unverified(ship_collected_fixture):
    """Regression test for Defect 2: media files present on disk with no ledger record
    are reported with kind 'unledgered', clearly labelled as unverified, while a promote
    with a recorded dest is still matched by dest only."""
    fixture = copy.deepcopy(ship_collected_fixture)
    fixture["find"]["library"].extend(
        [
            {
                "path": "/srv/jellyfin/media/events/UFC 335 (2026)",
                "type": "d",
                "size": 4096,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:49:31Z"),
            },
            {
                "path": "/srv/jellyfin/media/events/UFC 335 (2026)/UFC 335 (2026) - Main Card.mkv",
                "type": "f",
                "size": 4543613456,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:17:40Z"),
            },
            {
                "path": "/srv/jellyfin/media/events/UFC 335 (2026)/UFC 335 (2026) - Prelims.mkv",
                "type": "f",
                "size": 2633392019,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:17:29Z"),
            },
            # Non-media sidecars and dot-files must not appear as unledgered media rows
            {
                "path": "/srv/jellyfin/media/events/UFC 335 (2026)/folder.jpg",
                "type": "f",
                "size": 38599,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:17:29Z"),
            },
            # Media file inside a ledger-promoted destination directory must be covered by the ledger row
            {
                "path": "/srv/jellyfin/media/movies/The Odyssey (2026)/The Odyssey (2026) - Feature.mkv",
                "type": "f",
                "size": 4200000000,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:53:00Z"),
            },
        ]
    )

    # 1. With no ledger at all, UFC 335 files and The Odyssey file are reported as kind='unledgered'
    state_no_ledger = dock_state.reconcile(fixture, events=[], now=REF_NOW_ISO)
    unledgered = [r for r in state_no_ledger["promoted"] if r.get("kind") == "unledgered"]
    unledgered_dests = {r["dest"] for r in unledgered}
    assert "/srv/jellyfin/media/events/UFC 335 (2026)/UFC 335 (2026) - Main Card.mkv" in unledgered_dests
    assert "/srv/jellyfin/media/events/UFC 335 (2026)/UFC 335 (2026) - Prelims.mkv" in unledgered_dests
    assert "/srv/jellyfin/media/events/UFC 335 (2026)/folder.jpg" not in unledgered_dests
    assert "/srv/jellyfin/media/movies/.part_991_aborted.mkv" not in unledgered_dests

    for row in unledgered:
        assert row["kind"] == "unledgered"
        assert row["verified"] is False
        assert "unverified" in row["display_state"].lower()

    table_no_ledger = dock_report.render_table(state_no_ledger, section="promoted", now=REF_NOW_ISO)
    assert "UFC 335 (2026) - Main Card.mkv" in table_no_ledger
    assert "unledgered (unverified)" in table_no_ledger

    # 2. With a ledger promote recording dest='/srv/jellyfin/media/movies/The Odyssey (2026)',
    # that dest is matched by dest only and its child mkv is not duplicated as unledgered.
    events = [
        {
            "event": "promoted",
            "ts": "2026-12-13T17:53:00Z",
            "name": "The.Odyssey.2026.1080p",
            "dest": "/srv/jellyfin/media/movies/The Odyssey (2026)",
            "size": 4200000000,
        }
    ]
    state_with_ledger = dock_state.reconcile(fixture, events=events, now=REF_NOW_ISO)
    promo_dests = [r["dest"] for r in state_with_ledger["promoted"]]
    assert "/srv/jellyfin/media/movies/The Odyssey (2026)" in promo_dests
    assert "/srv/jellyfin/media/movies/The Odyssey (2026)/The Odyssey (2026) - Feature.mkv" not in promo_dests
    assert "/srv/jellyfin/media/events/UFC 335 (2026)/UFC 335 (2026) - Main Card.mkv" in promo_dests


def test_unledgered_cutoff_default_14_days_override_and_older_summary_line(ship_collected_fixture):
    """Unledgered rows default to media files newer than 14 days, overridable with
    --unledgered-since DAYS; older unledgered files collapse into one summary line."""
    fixture = copy.deepcopy(ship_collected_fixture)
    fixture["find"]["library"].extend(
        [
            # Today (0 days old): UFC 335 files
            {
                "path": "/srv/jellyfin/media/events/UFC 335 (2026)/UFC 335 (2026) - Main Card.mkv",
                "type": "f",
                "size": 4543613456,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:17:40Z"),
            },
            {
                "path": "/srv/jellyfin/media/events/UFC 335 (2026)/UFC 335 (2026) - Prelims.mkv",
                "type": "f",
                "size": 2633392019,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:17:29Z"),
            },
            # 10 days old (within default 14d, outside 7d)
            {
                "path": "/srv/jellyfin/media/movies/Recent.Film.2026/Recent.Film.2026.mkv",
                "type": "f",
                "size": 1900000000,
                "mtime": dock_state.parse_timestamp("2026-12-03T12:00:00Z"),
            },
            # Older library files (>14 days old, e.g. Bluey episodes)
            {
                "path": "/srv/jellyfin/media/kids/Bluey (2018)/Season 01/Bluey - S01E01.mkv",
                "type": "f",
                "size": 150000000,
                "mtime": dock_state.parse_timestamp("2026-09-20T19:00:00Z"),
            },
            {
                "path": "/srv/jellyfin/media/kids/Bluey (2018)/Season 01/Bluey - S01E02.mkv",
                "type": "f",
                "size": 152000000,
                "mtime": dock_state.parse_timestamp("2026-09-20T19:01:00Z"),
            },
        ]
    )

    # Default 14-day cutoff: 3 recent files shown, 2 older Bluey files collapsed
    state_default = dock_state.reconcile(fixture, events=[], now=REF_NOW_ISO)
    assert len(state_default["promoted"]) == 3
    assert state_default["promoted_summary"]["unledgered_since_days"] == 14.0
    assert state_default["promoted_summary"]["unledgered_older_count"] == 2

    table_default = dock_report.render_table(state_default, section="promoted", now=REF_NOW_ISO)
    assert "UFC 335 (2026) - Main Card.mkv" in table_default
    assert "UFC 335 (2026) - Prelims.mkv" in table_default
    assert "Recent.Film.2026.mkv" in table_default
    assert "Bluey - S01E01.mkv" not in table_default
    assert "2 older files with no ledger record, not shown" in table_default

    # Override --unledgered-since 7 via CLI: only the 2 UFC 335 files shown, 3 older files collapsed
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = dock_report.main(
            [
                "--section",
                "promoted",
                "--unledgered-since",
                "7",
                "--now",
                REF_NOW_ISO,
            ],
            collector=lambda **_: fixture,
        )
    assert rc == 0
    cli_table = buf.getvalue()
    assert "UFC 335 (2026) - Main Card.mkv" in cli_table
    assert "UFC 335 (2026) - Prelims.mkv" in cli_table
    assert "Recent.Film.2026.mkv" not in cli_table
    assert "3 older files with no ledger record, not shown" in cli_table


def test_section_row_cap_never_prints_more_than_20_rows(ship_collected_fixture):
    """Never print more than 20 rows in any one section; beyond that print a single
    line with the remaining count."""
    fixture = copy.deepcopy(ship_collected_fixture)
    for i in range(25):
        fixture["find"]["library"].append(
            {
                "path": f"/srv/jellyfin/media/events/Event_{i:02d}.mkv",
                "type": "f",
                "size": 100000000 + i,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:00:00Z"),
            }
        )
        fixture["find"]["library"].append(
            {
                "path": f"/srv/jellyfin/media/events/Old_Archive_{i:02d}.mkv",
                "type": "f",
                "size": 90000000 + i,
                "mtime": dock_state.parse_timestamp("2026-06-01T12:00:00Z"),
            }
        )
        fixture["find"]["downloads"].append(
            {
                "path": f"/srv/jellyfin/pirate-dock/downloads/.stale_dot_{i:02d}.tmp",
                "type": "f",
                "size": 4096,
                "mtime": dock_state.parse_timestamp("2026-12-13T08:00:00Z"),
            }
        )

    state = dock_state.reconcile(fixture, events=[], now=REF_NOW_ISO)
    assert len(state["promoted"]) == 25
    assert state["promoted_summary"]["unledgered_older_count"] == 25
    assert len(state["dead_weight"]["rows"]) > 20

    # Check promoted section capping + older summary line
    promo_table = dock_report.render_table(state, section="promoted", now=REF_NOW_ISO)
    promo_lines = promo_table.splitlines()
    # Header is 3 lines (== promoted ==, column header, separator); then 20 data rows; then 1 cap line; then 1 older summary line
    data_rows = [ln for ln in promo_lines[3:] if "Event_" in ln]
    assert len(data_rows) == 20
    assert "5 more row(s) not shown" in promo_lines
    assert "25 older files with no ledger record, not shown" in promo_lines

    # Check dead weight section capping
    dw_table = dock_report.render_table(state, section="dead weight", now=REF_NOW_ISO)
    dw_lines = dw_table.splitlines()
    # Header is 4 lines (== dead weight ==, aria2 logs, column header, separator); then 20 data rows; then 1 cap line
    dw_body = dw_lines[4:]
    assert len(dw_body) == 21
    expected_dw_remaining = len(state["dead_weight"]["rows"]) - 20
    assert dw_body[-1] == f"{expected_dw_remaining} more row(s) not shown"


# ── The 2026-12-13 Lifecycle Sequence ────────────────────────────────────────


def test_2026_12_13_sequence_renders_as_one_history_and_purge_is_lost(
    ship_collected_fixture,
    events_2026_12_13_sequence,
):
    """Cover the 2026-12-13 sequence:
    start 07:41, paused 08:14, restarted 08:17, purged 09:10,
    restarted 16:45, complete 17:48, promoted 17:53
    rendering as one history, and the purge rendering as lost, not complete."""
    state = dock_state.reconcile(
        ship_collected_fixture,
        events=events_2026_12_13_sequence,
        now=REF_NOW_ISO,
    )

    odyssey_name = "The.Odyssey.2026.1080p.AMZN.WEB-DL.x265"
    matching_histories = [h for h in state["histories"] if h["name"] == odyssey_name]
    assert len(matching_histories) == 1, "All 7 events must reconcile into a single item history"

    hist = matching_histories[0]
    assert hist["first_started_at"] == "2026-12-13T07:41:00Z"
    assert hist["last_started_at"] == "2026-12-13T16:45:00Z"
    assert hist["outcome"] == "promoted"
    assert hist["verified"] is True
    assert [step["event"] for step in hist["timeline"]] == [
        "start",
        "paused",
        "restarted",
        "purged",
        "restarted",
        "complete",
        "promoted",
    ]

    # Episode 1 (07:41 -> paused 08:14 -> restarted 08:17 -> purged 09:10) rendered as lost, never complete
    assert len(hist["episodes"]) == 2
    ep1, ep2 = hist["episodes"]
    assert ep1["outcome"] == "lost"
    assert ep1["outcome"] != "complete"
    assert ep1["purged_at"] == "2026-12-13T09:10:00Z"
    assert ep2["started_at"] == "2026-12-13T16:45:00Z"
    assert ep2["outcome"] == "promoted"

    # The purge also surfaces in state["lost"] as lost (reason: purged)
    purged_lost = [r for r in state["lost"] if r["name"] == odyssey_name]
    assert len(purged_lost) == 1
    assert purged_lost[0]["state"] == "lost"
    assert purged_lost[0]["reason"] == "purged"
    assert purged_lost[0]["lost_at"] == "2026-12-13T09:10:00Z"

    # And the final promotion at 17:53 is verified in state["promoted"]
    promoted = [r for r in state["promoted"] if r["name"] == odyssey_name]
    assert len(promoted) == 1
    assert promoted[0]["state"] == "promoted"
    assert promoted[0]["dest"] == "/srv/jellyfin/media/movies/The Odyssey (2026)"
    assert promoted[0]["promoted_at"] == "2026-12-13T17:53:00Z"


def test_purge_without_subsequent_restart_renders_as_lost_not_complete(ship_collected_fixture):
    events = [
        {
            "event": "start",
            "ts": "2026-12-13T07:41:00Z",
            "name": "Purged.Only.2026.1080p",
            "expected": {"name": "Purged.Only.2026.1080p", "size": 2000000000},
        },
        {
            "event": "paused",
            "ts": "2026-12-13T08:14:00Z",
            "name": "Purged.Only.2026.1080p",
        },
        {
            "event": "restarted",
            "ts": "2026-12-13T08:17:00Z",
            "name": "Purged.Only.2026.1080p",
        },
        {
            "event": "purged",
            "ts": "2026-12-13T09:10:00Z",
            "name": "Purged.Only.2026.1080p",
        },
    ]
    state = dock_state.reconcile(ship_collected_fixture, events=events, now=REF_NOW_ISO)

    assert not any(r["name"] == "Purged.Only.2026.1080p" for r in state["finished"])
    lost = [r for r in state["lost"] if r["name"] == "Purged.Only.2026.1080p"]
    assert len(lost) == 1
    assert lost[0]["state"] == "lost"
    assert lost[0]["reason"] == "purged"


# ── Trust Order ──────────────────────────────────────────────────────────────


def test_trust_order_ledger_then_queue_then_control_file_then_status_jobs(ship_collected_fixture):
    fixture = copy.deepcopy(ship_collected_fixture)
    # Add an item on disk with a .aria2 control file that is NOT in /queue and NOT in ledger
    fixture["find"]["downloads"].extend(
        [
            {
                "path": "/srv/jellyfin/pirate-dock/downloads/Orphan.Controlled.2026.1080p",
                "type": "d",
                "size": 4096,
                "mtime": dock_state.parse_timestamp("2026-12-13T16:00:00Z"),
            },
            {
                "path": "/srv/jellyfin/pirate-dock/downloads/Orphan.Controlled.2026.1080p/video.mkv",
                "type": "f",
                "size": 500000000,
                "mtime": dock_state.parse_timestamp("2026-12-13T16:00:00Z"),
            },
            {
                "path": "/srv/jellyfin/pirate-dock/downloads/Orphan.Controlled.2026.1080p/video.mkv.aria2",
                "type": "f",
                "size": 512,
                "mtime": dock_state.parse_timestamp("2026-12-13T16:00:00Z"),
            },
        ]
    )
    # Ledger start event provides expected size for the metadata job in /queue
    events = [
        {
            "event": "start",
            "ts": "2026-12-13T17:55:00Z",
            "name": "Slow.Horses.S05E01.1080p.ATVP.WEB-DL",
            "expected": {
                "name": "Slow.Horses.S05E01.1080p.ATVP.WEB-DL",
                "size": 3145728000,
            },
        }
    ]
    state = dock_state.reconcile(fixture, events=events, now=REF_NOW_ISO)
    inflight_by_name = {r["name"]: r for r in state["inflight"]}

    # 1. Ledger start event overrides unknown total in metadata queue job
    meta_row = inflight_by_name["[METADATA]Slow.Horses.S05E01.1080p.ATVP.WEB-DL"]
    assert meta_row["trust_source"] == "ledger"
    assert meta_row["size_bytes"] == 3145728000

    # 2. Live /queue job without ledger event uses queue
    pressure_row = inflight_by_name["Pressure.2026.1080p.WEBRip.x265"]
    assert pressure_row["trust_source"] == "queue"

    # 3. Control file on disk without ledger or queue uses control_file
    orphan_row = inflight_by_name["Orphan.Controlled.2026.1080p"]
    assert orphan_row["trust_source"] == "control_file"
    assert orphan_row["state"] == "waiting"


# ── CLI Formatting, JSON, Sections, and Exit Codes ───────────────────────────


def test_inflight_column_order_matches_dock_status_agreement(ship_collected_fixture):
    state = dock_state.reconcile(ship_collected_fixture, events=[], now=REF_NOW_ISO)
    out = dock_report.render_table(state, section="inflight", now=REF_NOW_ISO)
    lines = out.splitlines()
    assert lines[0] == "== inflight =="
    cols = lines[1].split()
    assert tuple(cols) == ("ITEM", "STATE", "%", "SIZE", "DL", "PEERS", "HEALTH", "TIME")


def test_europe_london_time_formatting_today_vs_other_day():
    # In December (GMT): 2026-12-13T17:15:00Z is today (17:15); 2026-12-12T20:15:00Z is 12 Dec 20:15
    assert dock_report.format_london_time("2026-12-13T17:15:00Z", REF_NOW_ISO) == "17:15"
    assert dock_report.format_london_time("2026-12-12T20:15:00Z", REF_NOW_ISO) == "12 Dec 20:15"

    # In July (BST = UTC+1): 2026-07-10T13:30:00Z is 14:30 local time in Europe/London
    summer_now = "2026-07-10T18:00:00Z"
    assert dock_report.format_london_time("2026-07-10T13:30:00Z", summer_now) == "14:30"
    # 2026-07-09T23:30:00Z is 2026-07-10 00:30 BST (same local calendar day in London -> hh:mm)
    assert dock_report.format_london_time("2026-07-09T23:30:00Z", summer_now) == "00:30"
    # 2026-07-09T22:30:00Z is 2026-07-09 23:30 BST (previous local calendar day -> dd Mmm hh:mm)
    assert dock_report.format_london_time("2026-07-09T22:30:00Z", summer_now) == "09 Jul 23:30"


def test_cli_default_table_has_all_six_sections_and_exit_0(
    ship_collected_fixture,
    events_2026_12_13_sequence,
    tmp_path,
):
    events_file = tmp_path / "events.jsonl"
    events_file.write_text(
        "\n".join(json.dumps(e) for e in events_2026_12_13_sequence) + "\n",
        encoding="utf-8",
    )

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = dock_report.main(
            [
                "--host",
                "bouldersway",
                "--events",
                str(events_file),
                "--now",
                REF_NOW_ISO,
            ],
            collector=lambda **_: ship_collected_fixture,
        )

    assert rc == 0
    output = buf.getvalue()
    for section in ("env", "inflight", "finished", "promoted", "dead weight", "lost"):
        assert f"== {section} ==" in output


def test_cli_json_output_has_schema_version_and_utc_iso_timestamps(
    ship_collected_fixture,
    events_2026_12_13_sequence,
    tmp_path,
):
    events_file = tmp_path / "events.jsonl"
    events_file.write_text(
        "\n".join(json.dumps(e) for e in events_2026_12_13_sequence) + "\n",
        encoding="utf-8",
    )

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = dock_report.main(
            [
                "--json",
                "--events",
                str(events_file),
                "--now",
                REF_NOW_ISO,
            ],
            collector=lambda **_: ship_collected_fixture,
        )

    assert rc == 0
    doc = json.loads(buf.getvalue())
    assert doc["schema_version"] == 1
    assert doc["generated_at"] == "2026-12-13T18:00:00Z"
    assert set(doc.keys()) >= {
        "schema_version",
        "generated_at",
        "env",
        "inflight",
        "finished",
        "promoted",
        "dead_weight",
        "lost",
        "histories",
    }


def test_cli_section_filter_and_exit_code_2_when_tunnel_down_or_unreachable(ship_collected_fixture):
    # 1. Tunnel down -> exit 2
    tunnel_down = copy.deepcopy(ship_collected_fixture)
    tunnel_down["status"]["connected"] = False

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = dock_report.main(
            ["--section", "env", "--now", REF_NOW_ISO],
            collector=lambda **_: tunnel_down,
        )
    assert rc == 2
    text = buf.getvalue()
    assert "== env ==" in text
    assert "== inflight ==" not in text

    # 2. Dock unreachable -> exit 2
    unreachable = copy.deepcopy(ship_collected_fixture)
    unreachable["_error"] = "ssh: connect to host 100.92.121.38 port 22: Connection timed out"
    unreachable["status"] = {"_error": "Connection timed out"}

    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        rc2 = dock_report.main(
            ["--json", "--now", REF_NOW_ISO],
            collector=lambda **_: unreachable,
        )
    assert rc2 == 2
    doc = json.loads(buf2.getvalue())
    assert doc["env"]["reachable"] is False
    assert doc["env"]["tunnel_up"] is False


# ── Increment 2.1: Ledger Emitter, Scan Poll, Dedupe, Pre-Ledger & Promote ───


def test_emit_writes_one_atomic_line_under_4kb_with_envelope(tmp_path, monkeypatch):
    events_file = tmp_path / "dummy-events.jsonl"
    open_flags: list[int] = []
    write_payloads: list[bytes] = []
    real_open = os.open
    real_write = os.write

    def spy_open(path, flags, mode=0o777):
        open_flags.append(flags)
        return real_open(path, flags, mode)

    def spy_write(fd, data):
        write_payloads.append(bytes(data))
        return real_write(fd, data)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "write", spy_write)

    rec = dock_events.emit(
        "promote",
        key="dummy-key-alpha",
        item="dummy-key-alpha",
        job_id="dummy-job-001",
        infohash="0123456789abcdef0123456789abcdef01234567",
        actor="dummy-actor:100",
        ts=1797180000,
        dest="/srv/jellyfin/media/movies/Dummy Alpha (2026)/Dummy Alpha (2026).mkv",
        detail="x" * 6000,
        events_file=events_file,
        dry_run=False,
    )

    assert rec is not None
    assert len(open_flags) == 1
    assert open_flags[0] & os.O_APPEND
    assert len(write_payloads) == 1
    assert len(write_payloads[0]) < 4096
    assert write_payloads[0].endswith(b"\n")

    lines = events_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    for env_key in ("v", "ts", "event", "key", "job_id", "infohash", "actor", "item"):
        assert env_key in parsed
    assert parsed["v"] == 1
    assert parsed["ts"] == "2026-12-13T16:40:00Z"
    assert parsed["ts"].endswith("Z")
    assert parsed["event"] == "promote"
    assert parsed["key"] == "dummy-key-alpha"
    assert parsed["job_id"] == "dummy-job-001"
    assert parsed["infohash"] == "0123456789abcdef0123456789abcdef01234567"
    assert parsed["actor"] == "dummy-actor:100"
    assert parsed["item"] == "dummy-key-alpha"


def test_emit_dry_run_is_silent(tmp_path, monkeypatch):
    events_file = tmp_path / "dry-run-events.jsonl"

    res1 = dock_events.emit(
        "promote",
        key="dummy-dry-1",
        events_file=events_file,
        dry_run=True,
    )
    assert res1 is None
    assert not events_file.exists()

    monkeypatch.setenv("DOCK_DRY_RUN", "1")
    res2 = dock_events.emit(
        "promote",
        key="dummy-dry-2",
        events_file=events_file,
    )
    assert res2 is None
    assert not events_file.exists()


def test_emit_swallows_exceptions_and_logs_to_stderr(tmp_path, monkeypatch, capsys):
    events_file = tmp_path / "fail-events.jsonl"

    def broken_open(*_args, **_kwargs):
        raise OSError("simulated disk write failure")

    monkeypatch.setattr(os, "open", broken_open)

    res = dock_events.emit(
        "promote",
        key="dummy-fail-key",
        events_file=events_file,
        dry_run=False,
    )
    assert res is None
    captured = capsys.readouterr()
    assert "simulated disk write failure" in captured.err


def test_scan_poll_confirmed_versus_accepted_unconfirmed(tmp_path):
    events_confirmed = tmp_path / "scan-confirmed.jsonl"
    target_path = "/srv/jellyfin/media/movies/Dummy Confirmed (2026)/Dummy Confirmed (2026).mkv"
    clock_vals = iter([100.0, 100.2, 101.5, 101.5])
    task_states = iter(
        [
            (200, [{"Key": "RefreshLibrary", "State": "Idle", "LastExecutionResult": {"EndTimeUtc": "2026-12-13T17:00:00Z"}}]),
            (200, [{"Key": "RefreshLibrary", "State": "Running", "LastExecutionResult": {"EndTimeUtc": "2026-12-13T17:00:00Z"}}]),
            (200, [{"Key": "RefreshLibrary", "State": "Idle", "LastExecutionResult": {"EndTimeUtc": "2026-12-13T17:05:00Z"}}]),
        ]
    )

    def http_confirmed(method: str, path: str):
        if method == "POST" and path == "/Library/Refresh":
            return 204, None
        if method == "GET" and path == "/ScheduledTasks":
            return next(task_states)
        if method == "GET" and path.startswith("/Items"):
            return 200, {"Items": [{"Id": "dummy-item-id-99", "Path": target_path}]}
        return 404, None

    res_ok = dock_events.refresh_and_verify_scan(
        key="dummy-confirmed-key",
        fired_by="dummy-test",
        target=target_path,
        http_fn=http_confirmed,
        clock=lambda: next(clock_vals, 102.0),
        sleeper=lambda _: None,
        events_file=events_confirmed,
        dry_run=False,
    )
    assert res_ok["indexed"] is True
    assert res_ok["evidence"] == "item:dummy-item-id-99"
    confirmed_rows = [json.loads(ln) for ln in events_confirmed.read_text(encoding="utf-8").splitlines()]
    scan_done_ok = [r for r in confirmed_rows if r["event"] == "scan_done"][-1]
    assert scan_done_ok["indexed"] is True
    assert scan_done_ok["evidence"] == "item:dummy-item-id-99"

    # Unconfirmed case: refresh accepted (204) and task finishes, but item is not found in /Items
    events_unconfirmed = tmp_path / "scan-unconfirmed.jsonl"
    clock_vals_2 = iter([200.0, 200.5, 201.5, 201.5])
    task_states_2 = iter(
        [
            (200, [{"Key": "RefreshLibrary", "State": "Idle", "LastExecutionResult": {"EndTimeUtc": "2026-12-13T17:00:00Z"}}]),
            (200, [{"Key": "RefreshLibrary", "State": "Idle", "LastExecutionResult": {"EndTimeUtc": "2026-12-13T17:06:00Z"}}]),
        ]
    )

    def http_unconfirmed(method: str, path: str):
        if method == "POST" and path == "/Library/Refresh":
            return 204, None
        if method == "GET" and path == "/ScheduledTasks":
            return next(task_states_2)
        if method == "GET" and path.startswith("/Items"):
            return 200, {"Items": []}
        return 404, None

    res_unconf = dock_events.refresh_and_verify_scan(
        key="dummy-unconfirmed-key",
        fired_by="dummy-test",
        target=target_path,
        http_fn=http_unconfirmed,
        clock=lambda: next(clock_vals_2, 202.0),
        sleeper=lambda _: None,
        events_file=events_unconfirmed,
        dry_run=False,
    )
    assert res_unconf["indexed"] is None
    assert res_unconf["evidence"] == "accepted-unconfirmed"
    unconf_rows = [json.loads(ln) for ln in events_unconfirmed.read_text(encoding="utf-8").splitlines()]
    scan_done_unconf = [r for r in unconf_rows if r["event"] == "scan_done"][-1]
    assert scan_done_unconf["indexed"] is None
    assert scan_done_unconf["evidence"] == "accepted-unconfirmed"


def test_report_dedupes_on_key_event_dest_keeping_last_ts_and_allows_missing_gate_on_repeat_pass(
    ship_collected_fixture,
):
    fixture = copy.deepcopy(ship_collected_fixture)
    dummy_dest = "/srv/jellyfin/media/movies/Dummy Repeat (2026)/Dummy Repeat (2026).mkv"
    fixture["find"]["library"].append(
        {
            "path": dummy_dest,
            "type": "f",
            "size": 777000000,
            "mtime": dock_state.parse_timestamp("2026-12-13T17:40:00Z"),
        }
    )

    # Repeat passes emit duplicate (key, event, dest) rows and omit gate on the repeat pass
    events = [
        {
            "v": 1,
            "ts": "2026-12-13T17:10:00Z",
            "event": "landed",
            "key": "Dummy.Repeat.2026.1080p",
            "item": "Dummy.Repeat.2026.1080p",
            "bytes": 777000000,
        },
        {
            "v": 1,
            "ts": "2026-12-13T17:20:00Z",
            "event": "promote",
            "key": "Dummy.Repeat.2026.1080p",
            "item": "Dummy.Repeat.2026.1080p",
            "dest": dummy_dest,
            "size": 777000000,
        },
        {
            "v": 1,
            "ts": "2026-12-13T17:45:00Z",
            "event": "promote",
            "key": "Dummy.Repeat.2026.1080p",
            "item": "Dummy.Repeat.2026.1080p",
            "dest": dummy_dest,
            "size": 777000000,
        },
        {
            "v": 1,
            "ts": "2026-12-13T17:30:00Z",
            "event": "promote",
            "key": "Dummy.Repeat.2026.1080p",
            "item": "Dummy.Repeat.2026.1080p",
            "dest": dummy_dest,
            "size": 777000000,
        },
        {
            "v": 1,
            "ts": "2026-12-13T17:46:00Z",
            "event": "verify",
            "key": "Dummy.Repeat.2026.1080p",
            "item": "Dummy.Repeat.2026.1080p",
            "files": [{"path": dummy_dest, "cmp": "ok"}],
            "verdict": "pass",
        },
    ]

    state = dock_state.reconcile(fixture, events=events, now=REF_NOW_ISO)
    matching_promos = [r for r in state["promoted"] if r.get("dest") == dummy_dest]
    assert len(matching_promos) == 1
    assert matching_promos[0]["state"] == "promoted"
    assert matching_promos[0]["promoted_at"] == "2026-12-13T17:45:00Z"
    assert matching_promos[0]["verified"] is True


def test_pre_ledger_state_file_keys_with_no_events_labelled_pre_ledger_no_events(
    ship_collected_fixture,
):
    fixture = copy.deepcopy(ship_collected_fixture)
    dummy_lib_path = "/srv/jellyfin/media/movies/Dummy PreLedger (2026)/Dummy PreLedger (2026).mkv"
    fixture["find"]["library"].append(
        {
            "path": dummy_lib_path,
            "type": "f",
            "size": 555000000,
            "mtime": dock_state.parse_timestamp("2026-12-13T16:00:00Z"),
        }
    )
    fixture["state_file"] = {
        "Dummy PreLedger (2026).mkv": {"stage": "done", "dock_cleared": True, "at": dock_state.parse_timestamp("2026-12-13T16:00:00Z")},
        "Dummy.StateOnly.Key.2026": {"stage": "done", "dock_cleared": True, "at": dock_state.parse_timestamp("2026-12-13T15:00:00Z")},
    }

    state = dock_state.reconcile(fixture, events=[], now=REF_NOW_ISO)
    by_name = {r["name"]: r for r in state["promoted"]}

    assert "Dummy PreLedger (2026).mkv" in by_name
    assert by_name["Dummy PreLedger (2026).mkv"]["state"] == "pre-ledger, no events"
    assert by_name["Dummy PreLedger (2026).mkv"]["display_state"] == "pre-ledger, no events"
    assert by_name["Dummy PreLedger (2026).mkv"]["state"] != "unledgered"

    assert "Dummy.StateOnly.Key.2026" in by_name
    assert by_name["Dummy.StateOnly.Key.2026"]["state"] == "pre-ledger, no events"
    assert by_name["Dummy.StateOnly.Key.2026"]["display_state"] == "pre-ledger, no events"

    table = dock_report.render_table(state, section="promoted", now=REF_NOW_ISO)
    assert "pre-ledger, no events" in table


def test_promote_row_with_recorded_dest_shows_as_promoted_not_unledgered_and_missing_ledger_ok(
    ship_collected_fixture,
    tmp_path,
):
    fixture = copy.deepcopy(ship_collected_fixture)
    dummy_dest = "/srv/jellyfin/media/movies/Dummy Recorded (2026)/Dummy Recorded (2026).mkv"
    fixture["find"]["library"].append(
        {
            "path": dummy_dest,
            "type": "f",
            "size": 888000000,
            "mtime": dock_state.parse_timestamp("2026-12-13T17:20:00Z"),
        }
    )

    events = [
        {
            "v": 1,
            "ts": "2026-12-13T17:21:00Z",
            "event": "promote",
            "key": "Dummy.Recorded.2026.1080p",
            "item": "Dummy.Recorded.2026.1080p",
            "dest": [{"src": "/downloads/Dummy.Recorded.2026.1080p/video.mkv", "dest": dummy_dest, "size": 888000000}],
        }
    ]

    state = dock_state.reconcile(fixture, events=events, now=REF_NOW_ISO)
    rows_for_dest = [r for r in state["promoted"] if r.get("dest") == dummy_dest]
    assert len(rows_for_dest) == 1
    assert rows_for_dest[0]["kind"] == "ledgered"
    assert rows_for_dest[0]["state"] == "promoted"
    assert rows_for_dest[0]["display_state"] == "promoted"
    assert not any(r.get("dest") == dummy_dest and r.get("state") == "unledgered" for r in state["promoted"])

    # Missing ledger file via --events is not an error
    missing_ledger = tmp_path / "does-not-exist-events.jsonl"
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = dock_report.main(
            ["--section", "promoted", "--events", str(missing_ledger), "--now", REF_NOW_ISO],
            collector=lambda **_: fixture,
        )
    assert rc == 0


# ── Increment 2.2: Remote Ledger Collection, Merge, Dedupe & Secret Stripping ──


def test_remote_ledger_events_change_row_from_unledgered_to_promoted(ship_collected_fixture):
    fixture_unledgered = copy.deepcopy(ship_collected_fixture)
    dummy_dest = "/srv/jellyfin/media/movies/Dummy Remote Ledger (2026)/Dummy Remote Ledger (2026).mkv"
    fixture_unledgered["find"]["library"].append(
        {
            "path": dummy_dest,
            "type": "f",
            "size": 910000000,
            "mtime": dock_state.parse_timestamp("2026-12-13T17:10:00Z"),
        }
    )

    # Without remote ledger events, the media file is unledgered
    state_before = dock_state.reconcile(fixture_unledgered, now=REF_NOW_ISO)
    rows_before = [r for r in state_before["promoted"] if r.get("dest") == dummy_dest]
    assert len(rows_before) == 1
    assert rows_before[0]["kind"] == "unledgered"
    assert rows_before[0]["state"] == "unledgered"

    # With remote ledger events collected in the SSH pass (and no local --events passed),
    # the row changes from unledgered to promoted
    fixture_remote = copy.deepcopy(fixture_unledgered)
    fixture_remote["events"] = [
        {
            "v": 1,
            "ts": "2026-12-13T17:12:00Z",
            "event": "promote",
            "key": "Dummy.Remote.Ledger.2026.1080p",
            "item": "Dummy.Remote.Ledger.2026.1080p",
            "dest": dummy_dest,
            "size": 910000000,
        }
    ]
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = dock_report.main(
            ["--section", "promoted", "--now", REF_NOW_ISO],
            collector=lambda **_: fixture_remote,
        )
    assert rc == 0
    state_after = dock_state.reconcile(fixture_remote, now=REF_NOW_ISO)
    rows_after = [r for r in state_after["promoted"] if r.get("dest") == dummy_dest]
    assert len(rows_after) == 1
    assert rows_after[0]["kind"] == "ledgered"
    assert rows_after[0]["state"] == "promoted"
    assert rows_after[0]["display_state"] == "promoted"
    assert "Dummy.Remote.Ledger.2026.1080p" in buf.getvalue()


def test_missing_remote_ledger_is_silent(ship_collected_fixture, tmp_path):
    missing_remote_path = str(tmp_path / "nonexistent-remote-dock-events.jsonl")
    script = dock_state.build_remote_probe_script(events_path=missing_remote_path)

    # Execute the probe's load_jsonl helper directly against a missing path
    ns: dict[str, Any] = {}
    probe_prefix = script.split("doc = {", 1)[0]
    exec(probe_prefix, ns)
    loaded = ns["load_jsonl"](missing_remote_path)
    assert loaded == []

    # Also verify collect_remote and CLI with --events-remote pointing to a missing file is silent and not an error
    captured_kwargs: dict[str, Any] = {}

    def fake_collector(**kwargs):
        captured_kwargs.update(kwargs)
        payload = copy.deepcopy(ship_collected_fixture)
        payload["events"] = []
        return payload

    buf = io.StringIO()
    err_buf = io.StringIO()
    from contextlib import redirect_stderr

    with redirect_stdout(buf), redirect_stderr(err_buf):
        rc = dock_report.main(
            [
                "--section",
                "promoted",
                "--events-remote",
                missing_remote_path,
                "--now",
                REF_NOW_ISO,
            ],
            collector=fake_collector,
        )
    assert rc == 0
    assert captured_kwargs.get("events_remote") == missing_remote_path
    assert err_buf.getvalue() == ""
    assert "ERROR" not in buf.getvalue()


def test_local_and_remote_events_merge_with_correct_dedupe(ship_collected_fixture, tmp_path):
    fixture = copy.deepcopy(ship_collected_fixture)
    dest_shared = "/srv/jellyfin/media/movies/Dummy Shared (2026)/Dummy Shared (2026).mkv"
    dest_remote_only = "/srv/jellyfin/media/movies/Dummy RemoteOnly (2026)/Dummy RemoteOnly (2026).mkv"
    dest_local_only = "/srv/jellyfin/media/movies/Dummy LocalOnly (2026)/Dummy LocalOnly (2026).mkv"
    for p, sz in ((dest_shared, 600000000), (dest_remote_only, 700000000), (dest_local_only, 800000000)):
        fixture["find"]["library"].append(
            {
                "path": p,
                "type": "f",
                "size": sz,
                "mtime": dock_state.parse_timestamp("2026-12-13T17:00:00Z"),
            }
        )

    # Remote has an earlier ts for Shared (17:10) and a newer ts for Shared2, plus RemoteOnly
    fixture["events"] = [
        {
            "v": 1,
            "ts": "2026-12-13T17:10:00Z",
            "event": "promote",
            "key": "Dummy.Shared.2026",
            "item": "Dummy.Shared.2026",
            "dest": dest_shared,
            "size": 600000000,
        },
        {
            "v": 1,
            "ts": "2026-12-13T17:50:00Z",
            "event": "promote",
            "key": "Dummy.RemoteOnly.2026",
            "item": "Dummy.RemoteOnly.2026",
            "dest": dest_remote_only,
            "size": 700000000,
        },
    ]

    # Local has a later ts for Shared (17:42), an earlier ts for RemoteOnly (17:20), plus LocalOnly
    local_events_file = tmp_path / "local-events.jsonl"
    local_rows = [
        {
            "v": 1,
            "ts": "2026-12-13T17:42:00Z",
            "event": "promote",
            "key": "Dummy.Shared.2026",
            "item": "Dummy.Shared.2026",
            "dest": dest_shared,
            "size": 600000000,
        },
        {
            "v": 1,
            "ts": "2026-12-13T17:20:00Z",
            "event": "promote",
            "key": "Dummy.RemoteOnly.2026",
            "item": "Dummy.RemoteOnly.2026",
            "dest": dest_remote_only,
            "size": 700000000,
        },
        {
            "v": 1,
            "ts": "2026-12-13T17:35:00Z",
            "event": "promote",
            "key": "Dummy.LocalOnly.2026",
            "item": "Dummy.LocalOnly.2026",
            "dest": dest_local_only,
            "size": 800000000,
        },
    ]
    local_events_file.write_text("\n".join(json.dumps(r) for r in local_rows) + "\n", encoding="utf-8")

    state = dock_state.reconcile(fixture, events=local_events_file, now=REF_NOW_ISO)
    by_dest = {r["dest"]: r for r in state["promoted"] if r.get("dest") in (dest_shared, dest_remote_only, dest_local_only)}

    assert len([r for r in state["promoted"] if r.get("dest") == dest_shared]) == 1
    assert len([r for r in state["promoted"] if r.get("dest") == dest_remote_only]) == 1
    assert len([r for r in state["promoted"] if r.get("dest") == dest_local_only]) == 1

    # Dedupe on (key, event, dest) keeps the last ts regardless of whether it came from local or remote
    assert by_dest[dest_shared]["promoted_at"] == "2026-12-13T17:42:00Z"
    assert by_dest[dest_remote_only]["promoted_at"] == "2026-12-13T17:50:00Z"
    assert by_dest[dest_local_only]["promoted_at"] == "2026-12-13T17:35:00Z"


def test_secret_looking_field_in_event_is_stripped(ship_collected_fixture, tmp_path):
    remote_ledger_file = tmp_path / "remote-events-with-secrets.jsonl"
    raw_event = {
        "v": 1,
        "ts": "2026-12-13T17:30:00Z",
        "event": "promote",
        "key": "Dummy.SecretTest.2026",
        "item": "Dummy.SecretTest.2026",
        "dest": "/srv/jellyfin/media/movies/The Odyssey (2026)",
        "size": 4200000000,
        "auth_token": "LEAKED_TOKEN_VAL_1",
        "jellyfin_apikey": "LEAKED_APIKEY_VAL_2",
        "rpc_secret": "LEAKED_SECRET_VAL_3",
        "user_password": "LEAKED_PASSWORD_VAL_4",
        "nested": {
            "X-Emby-Token": "LEAKED_NESTED_TOKEN_5",
            "safe_field": "kept_value",
        },
    }
    remote_ledger_file.write_text(json.dumps(raw_event) + "\n", encoding="utf-8")

    # 1. Verify remote probe's load_jsonl strips secret keys before emitting JSON
    script = dock_state.build_remote_probe_script(events_path=str(remote_ledger_file))
    ns: dict[str, Any] = {}
    exec(script.split("doc = {", 1)[0], ns)
    probe_events = ns["load_jsonl"](str(remote_ledger_file))
    assert len(probe_events) == 1
    for forbidden_key in ("auth_token", "jellyfin_apikey", "rpc_secret", "user_password"):
        assert forbidden_key not in probe_events[0]
    assert "X-Emby-Token" not in probe_events[0]["nested"]
    assert probe_events[0]["nested"]["safe_field"] == "kept_value"

    # 2. Verify collect_remote and reconcile strip secret fields from both remote and local events
    raw_payload = copy.deepcopy(ship_collected_fixture)
    raw_payload["events"] = [raw_event]

    def fake_runner(cmd, **_kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=json.dumps(raw_payload), stderr="")

    empty_ssh_cfg = tmp_path / "empty_ssh_config"
    empty_ssh_cfg.write_text("", encoding="utf-8")

    collected = dock_state.collect_remote(runner=fake_runner, ssh_config_path=empty_ssh_cfg)
    collected_json = json.dumps(collected)
    for leaked in (
        "LEAKED_TOKEN_VAL_1",
        "LEAKED_APIKEY_VAL_2",
        "LEAKED_SECRET_VAL_3",
        "LEAKED_PASSWORD_VAL_4",
        "LEAKED_NESTED_TOKEN_5",
        "auth_token",
        "jellyfin_apikey",
        "rpc_secret",
        "user_password",
        "X-Emby-Token",
    ):
        assert leaked not in collected_json

    state = dock_state.reconcile(collected, events=remote_ledger_file, now=REF_NOW_ISO)
    state_json = json.dumps(state)
    for leaked in (
        "LEAKED_TOKEN_VAL_1",
        "LEAKED_APIKEY_VAL_2",
        "LEAKED_SECRET_VAL_3",
        "LEAKED_PASSWORD_VAL_4",
        "LEAKED_NESTED_TOKEN_5",
    ):
        assert leaked not in state_json


# ── Live Smoke Test (skipped by default) ─────────────────────────────────────


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("DOCK_REPORT_LIVE") != "1",
    reason="live ship smoke test is skipped by default; set DOCK_REPORT_LIVE=1 to run",
)
def test_live_ship_smoke():
    collected = dock_state.collect_remote(timeout=15)
    state = dock_state.reconcile(collected, now=REF_NOW_ISO)
    assert state["schema_version"] == 1
    assert "env" in state

    # Assert that no directory that contains files appears in the dead weight section on bouldersway
    all_rows = (
        list(collected.get("find", {}).get("library", []))
        + list(collected.get("find", {}).get("downloads", []))
    )
    all_file_paths = [
        str(r.get("path") or "").rstrip("/")
        for r in all_rows
        if isinstance(r, dict) and r.get("type") == "f"
    ]
    for dw_dir in state["dead_weight"]["empty_dirs"]:
        dir_prefix = dw_dir["path"].rstrip("/") + "/"
        files_under_dir = [fp for fp in all_file_paths if fp.startswith(dir_prefix)]
        assert not files_under_dir, (
            f"Directory {dw_dir['path']!r} reported in dead_weight.empty_dirs contains files: {files_under_dir[:3]}"
        )
    empty_dir_paths = {r["path"] for r in state["dead_weight"]["empty_dirs"]}
    assert "/srv/jellyfin/media/events/UFC 334 (2026)" not in empty_dir_paths
    assert "/srv/jellyfin/media/events/UFC 335 (2026)" not in empty_dir_paths
    assert "/srv/jellyfin/media/kids/Bluey (2018)" not in empty_dir_paths
    assert "/srv/jellyfin/media/kids-films/The Tigger Movie (2000)" not in empty_dir_paths
