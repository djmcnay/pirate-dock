"""Offline unit tests for scripts/jellyfin-scan-watch.py.

Stdlib + pytest only, no network, clock and HTTP injected.
Covers:
  - nothing newer than the last scan (silent, exit 0)
  - newer file inside the 120s grace window (silent, exit 0)
  - in-flight file modified in the last 120s skipped
  - newer file outside the grace window (refresh fired, task polled, items verified)
  - refresh rejected / fails (exit 2, Token= stripped from error output)
  - scan times out after 900s (exit 2)
  - API unreachable (falls back to state file and says so)
  - newest file is a dot-prefixed temp file (ignored)
  - credentials redaction (never leaks Token= or Pw)
"""
from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "jellyfin-scan-watch.py"
spec = importlib.util.spec_from_file_location("jellyfin_scan_watch", SCRIPT)
assert spec and spec.loader
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


class FakeClock:
    def __init__(self, initial: float = 1_800_000_000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += float(seconds)


def iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def make_media(path: Path, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
    os.utime(path, (mtime, mtime))
    return path


def task_payload(end_epoch: float, state: str = "Idle") -> list[dict]:
    return [
        {
            "Name": "Scan Media Library",
            "Key": "RefreshLibrary",
            "Id": "task-scan-1",
            "State": state,
            "LastExecutionResult": {
                "StartTimeUtc": iso_utc(end_epoch - 15),
                "EndTimeUtc": iso_utc(end_epoch),
                "Status": "Completed",
            },
        }
    ]


def test_silent_when_nothing_newer_than_last_scan(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    # Media file at t=1_800_000_000, scan completed at t=1_800_005_000
    make_media(lib / "movies" / "Film (2026)" / "Film (2026) - Feature.mkv", 1_800_000_000.0)
    calls: list[tuple[str, str]] = []

    def fake_http(method: str, path: str) -> tuple[int, object]:
        calls.append((method, path))
        if method == "GET" and path == "/ScheduledTasks":
            return 200, task_payload(1_800_005_000.0)
        raise AssertionError(f"unexpected call: {method} {path}")

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=fake_http,
    )

    assert code == 0
    assert out == ""
    assert calls == [("GET", "/ScheduledTasks")]


def test_silent_when_newer_file_within_grace_window(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    last_scan = 1_800_005_000.0
    # 90s after last scan -> within the 120s grace window
    make_media(lib / "events" / "UFC 335 (2026)" / "UFC 335 - Main Card.mkv", last_scan + 90.0)
    calls: list[tuple[str, str]] = []

    def fake_http(method: str, path: str) -> tuple[int, object]:
        calls.append((method, path))
        if method == "GET" and path == "/ScheduledTasks":
            return 200, task_payload(last_scan)
        raise AssertionError(f"unexpected call: {method} {path}")

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=fake_http,
    )

    assert code == 0
    assert out == ""
    assert calls == [("GET", "/ScheduledTasks")]


def test_in_flight_file_modified_within_120s_is_skipped(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    last_scan = 1_800_005_000.0
    # Old settled file before scan
    make_media(lib / "movies" / "Old (2020)" / "Old.mkv", 1_800_000_000.0)
    # In-flight file modified 30s ago (< 120s in-flight guard)
    make_media(lib / "movies" / "New (2026)" / "New.mkv", clock.now - 30.0)

    def fake_http(method: str, path: str) -> tuple[int, object]:
        if method == "GET" and path == "/ScheduledTasks":
            return 200, task_payload(last_scan)
        raise AssertionError(f"unexpected call: {method} {path}")

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=fake_http,
    )

    assert code == 0
    assert out == ""


def test_dot_prefixed_temp_file_ignored(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    last_scan = 1_800_005_000.0
    make_media(lib / "movies" / "Settled (2025)" / "Settled.mkv", 1_800_000_000.0)
    # Dot-prefixed temp file from promote-to-media (.part_<pid>_...) and hidden dir
    make_media(lib / "movies" / "Settled (2025)" / ".part_1234_New.mkv", last_scan + 500.0)
    make_media(lib / ".staging" / "Hidden.mkv", last_scan + 500.0)
    calls: list[tuple[str, str]] = []

    def fake_http(method: str, path: str) -> tuple[int, object]:
        calls.append((method, path))
        if method == "GET" and path == "/ScheduledTasks":
            return 200, task_payload(last_scan)
        raise AssertionError(f"must not refresh for dot-files: {method} {path}")

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=fake_http,
    )

    assert code == 0
    assert out == ""
    assert calls == [("GET", "/ScheduledTasks")]


def test_refresh_fired_polled_and_items_verified(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    last_scan = 1_800_000_000.0
    f1 = make_media(
        lib / "events" / "UFC 335 (2026)" / "UFC 335 (2026) - Prelims.mkv",
        last_scan + 600.0,
    )
    f2 = make_media(
        lib / "events" / "UFC 335 (2026)" / "UFC 335 (2026) - Main Card.mkv",
        last_scan + 610.0,
    )

    calls: list[tuple[str, str]] = []
    poll_count = 0

    def fake_http(method: str, path: str) -> tuple[int, object]:
        nonlocal poll_count
        calls.append((method, path))
        if method == "GET" and path == "/ScheduledTasks":
            poll_count += 1
            if poll_count == 1:
                return 200, task_payload(last_scan, state="Idle")
            if poll_count in (2, 3):
                return 200, task_payload(last_scan, state="Running")
            return 200, task_payload(clock.now, state="Idle")
        if method == "POST" and path == "/Library/Refresh":
            return 204, None
        if method == "GET" and path.startswith("/Items"):
            return 200, {
                "Items": [
                    {
                        "Id": "dab4d9fc820e1b0c12a52d04f0eaa4c4",
                        "Name": "UFC 335: Oliveira vs. Lopes",
                        "Path": str(f2),
                        "MediaSources": [
                            {"Path": str(f2)},
                            {"Path": str(f1)},
                        ],
                    }
                ]
            }
        raise AssertionError(f"unexpected call: {method} {path}")

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=fake_http,
    )

    assert code == 0
    assert ("POST", "/Library/Refresh") in calls
    assert "POST /Library/Refresh HTTP 204" in out
    assert "completed in 4.0s" in out
    assert "dab4d9fc820e1b0c12a52d04f0eaa4c4" in out
    assert "UFC 335 (2026) - Main Card.mkv" in out
    assert "UFC 335 (2026) - Prelims.mkv" in out


def test_refresh_rejected_exits_2_and_strips_token(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    last_scan = 1_800_000_000.0
    make_media(lib / "movies" / "New (2026)" / "New.mkv", last_scan + 500.0)

    def fake_http(method: str, path: str) -> tuple[int, object]:
        if method == "GET" and path == "/ScheduledTasks":
            return 200, task_payload(last_scan)
        if method == "POST" and path == "/Library/Refresh":
            raise RuntimeError(
                'HTTP 401 Unauthorized for Token="supersecret12345" and "Pw": "fake-password-for-test"'
            )
        raise AssertionError(f"unexpected call: {method} {path}")

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=fake_http,
    )

    assert code == 2
    assert "refresh     : FAILED" in out
    assert "supersecret12345" not in out
    assert "fake-password-for-test" not in out
    assert "Token=" in out and "<redacted>" in out


def test_scan_timeout_exits_2(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    last_scan = 1_800_000_000.0
    make_media(lib / "movies" / "New (2026)" / "New.mkv", last_scan + 500.0)

    poll_calls = 0

    def fake_http(method: str, path: str) -> tuple[int, object]:
        nonlocal poll_calls
        if method == "GET" and path == "/ScheduledTasks":
            poll_calls += 1
            if poll_calls == 1:
                return 200, task_payload(last_scan, state="Idle")
            return 200, task_payload(last_scan, state="Running")
        if method == "POST" and path == "/Library/Refresh":
            return 204, None
        raise AssertionError(f"unexpected call: {method} {path}")

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=fake_http,
        scan_timeout_seconds=900,
        poll_interval_seconds=30,
    )

    assert code == 2
    assert "TIMEOUT" in out
    assert "900.0s" in out


def test_api_unreachable_falls_back_to_state_file_and_reports_source(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    last_scan = 1_800_005_000.0
    # Seed state file with a recent scan timestamp so media is older than state file
    watch.write_state_last_scan(last_scan, state_file=state_file)
    make_media(lib / "movies" / "Settled (2025)" / "Settled.mkv", 1_800_000_000.0)

    def unreachable_http(method: str, path: str) -> tuple[int, object]:
        raise RuntimeError('Connection refused (Token="secret999")')

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=unreachable_http,
    )

    assert code == 0
    assert "state file fallback" in out
    assert str(state_file) in out
    assert "secret999" not in out


def test_api_unreachable_with_newer_media_attempts_refresh_and_exits_2(tmp_path: Path) -> None:
    clock = FakeClock(1_800_010_000.0)
    lib = tmp_path / "media"
    state_file = tmp_path / "state.json"
    last_scan = 1_800_000_000.0
    watch.write_state_last_scan(last_scan, state_file=state_file)
    make_media(lib / "movies" / "BrandNew (2026)" / "BrandNew.mkv", last_scan + 500.0)

    def unreachable_http(method: str, path: str) -> tuple[int, object]:
        raise RuntimeError("Connection refused to 127.0.0.1:8096")

    code, out = watch.run_watchdog(
        library_root=lib,
        state_file=state_file,
        clock=clock,
        sleeper=clock.sleep,
        http_fn=unreachable_http,
    )

    assert code == 2
    assert "state file fallback" in out
    assert "refresh     : FAILED" in out
