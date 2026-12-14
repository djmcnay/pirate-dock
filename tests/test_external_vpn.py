#!/usr/bin/env python3
"""External-VPN mode tests for scripts/server.py.

Output: TAP-style lines + __TEST_RESULT__ JSON summary, plain python (no pytest).
No external command is ever run: nordvpn is monkeypatched, and the egress probe
is replaced at urllib.request.urlopen.

server.py imports FastAPI/pydantic/httpx at module scope. A test machine (unlike
the container) may not have them, or may have a mismatched site-packages, so
minimal stand-ins are installed when those imports fail. They only satisfy the
import and decorator plumbing: every function under test is the real code from
scripts/server.py.
"""

import asyncio
import datetime
import importlib.util
import json
import os
import sys
import tempfile
import types
import urllib.error
import urllib.request
from pathlib import Path

# ── Helpers ──────────────────────────────────────────────────────────────────

passed = 0
failed = 0
details = []


def ok(name: str, msg: str = ""):
    global passed
    passed += 1
    tag = f"ok {len(details) + 1} - {name}"
    if msg:
        tag += f"  # {msg}"
    print(tag)
    details.append({"test": name, "status": "pass", "msg": msg})


def not_ok(name: str, msg: str = ""):
    global failed
    failed += 1
    tag = f"not ok {len(details) + 1} - {name}"
    if msg:
        tag += f"  # {msg}"
    print(tag)
    details.append({"test": name, "status": "fail", "msg": msg})


def check(name: str, condition: bool, msg: str = ""):
    if condition:
        ok(name, msg)
    else:
        not_ok(name, msg)


def forbidden_nordvpn(srv):
    """Replace _nordvpn with a trap; returns (original, calls)."""
    calls = []
    original = srv._nordvpn

    def trap(*args, **kwargs):
        calls.append(args)
        raise AssertionError("nordvpn must not be executed in external-vpn mode")

    srv._nordvpn = trap
    return original, calls


class FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ── Dependency stand-ins (only used if the real packages cannot import) ──────

def install_dep_stubs():
    class HTTPException(Exception):
        def __init__(self, status_code=500, detail=None):
            self.status_code = status_code
            self.detail = detail
            super().__init__(detail)

    class FastAPI:
        def __init__(self, *args, **kwargs):
            pass

        def _register(self, *args, **kwargs):
            return lambda func: func

        get = post = put = patch = delete = _register

    class BaseModel:
        def __init__(self, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

    def field(default=None, **kwargs):
        return default

    fastapi_mod = types.ModuleType("fastapi")
    fastapi_mod.FastAPI = FastAPI
    fastapi_mod.HTTPException = HTTPException

    pydantic_mod = types.ModuleType("pydantic")
    pydantic_mod.BaseModel = BaseModel
    pydantic_mod.Field = field

    httpx_mod = types.ModuleType("httpx")
    httpx_mod.AsyncClient = object
    httpx_mod.HTTPError = Exception
    httpx_mod.TimeoutException = Exception
    httpx_mod.ConnectError = Exception
    httpx_mod.get = lambda *args, **kwargs: None

    sys.modules["fastapi"] = fastapi_mod
    sys.modules["pydantic"] = pydantic_mod
    sys.modules["httpx"] = httpx_mod
    print("# note: fastapi/pydantic/httpx unavailable, using import stand-ins")


def load_server():
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    try:
        import fastapi  # noqa: F401
        import pydantic  # noqa: F401
        import httpx  # noqa: F401
    except Exception:
        install_dep_stubs()
    sys.path.insert(0, str(scripts_dir))
    spec = importlib.util.spec_from_file_location(
        "pirate_server", scripts_dir / "server.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# server.py creates its state directory at import time; point that at a temp
# directory so the tests never write to /root or the real data directory.
os.environ["XDG_DATA_HOME"] = tempfile.mkdtemp(prefix="pirate-dock-test-")
srv = load_server()
ORIGINAL_EXTERNAL_VPN = srv.EXTERNAL_VPN


# ── Tests ────────────────────────────────────────────────────────────────────

def test_00_default_is_false():
    """Module default: with EXTERNAL_VPN unset, the import yields False."""
    saved_env = os.environ.pop("EXTERNAL_VPN", None)
    saved_module = sys.modules.get("pirate_server")
    try:
        fresh = load_server()
        value = fresh.EXTERNAL_VPN
    finally:
        if saved_env is not None:
            os.environ["EXTERNAL_VPN"] = saved_env
        if saved_module is not None:
            sys.modules["pirate_server"] = saved_module

    check("default_external_vpn_false", value is False, f"EXTERNAL_VPN={value!r}")


def test_01_external_probe_success():
    """External mode: egress probe supplies ip/country, nordvpn is untouched."""
    srv.EXTERNAL_VPN = True
    original_urlopen = urllib.request.urlopen
    original_nordvpn, calls = forbidden_nordvpn(srv)
    seen = {}

    def fake_urlopen(url, timeout=None):
        seen["url"] = url
        seen["timeout"] = timeout
        return FakeResponse(b'{"ip": "203.0.113.7", "country": "NL"}')

    urllib.request.urlopen = fake_urlopen
    try:
        status = srv.vpn_status()
    finally:
        urllib.request.urlopen = original_urlopen
        srv._nordvpn = original_nordvpn

    check("external_probe_endpoint", seen.get("url") == "https://ipinfo.io/json",
          str(seen.get("url")))
    check("external_probe_timeout", seen.get("timeout") == 5,
          f"timeout={seen.get('timeout')}")
    check("external_status_connected", status.get("connected") is True,
          str(status))
    check("external_status_ip", status.get("ip") == "203.0.113.7",
          str(status.get("ip")))
    check("external_status_country", status.get("country") == "NL",
          str(status.get("country")))
    check("external_status_raw", "external vpn (gluetun)" in status.get("raw", ""),
          status.get("raw", ""))
    check("external_status_no_nordvpn", not calls, f"nordvpn calls={calls}")


def test_02_external_probe_failure():
    """External mode: a failing probe reports disconnected, with the error."""
    srv.EXTERNAL_VPN = True
    original_urlopen = urllib.request.urlopen
    original_nordvpn, calls = forbidden_nordvpn(srv)

    def failing_urlopen(url, timeout=None):
        raise urllib.error.URLError("no route to host")

    urllib.request.urlopen = failing_urlopen
    try:
        status = srv.vpn_status()
    finally:
        urllib.request.urlopen = original_urlopen
        srv._nordvpn = original_nordvpn

    raw = status.get("raw", "")
    check("external_failure_connected", status.get("connected") is False,
          str(status))
    check("external_failure_ip_empty", status.get("ip") == "",
          str(status.get("ip")))
    check("external_failure_country_empty", status.get("country") == "",
          str(status.get("country")))
    check("external_failure_raw", "egress probe failed" in raw, raw)
    check("external_failure_no_nordvpn", not calls, f"nordvpn calls={calls}")


def test_03_external_endpoints_disabled():
    """External mode: /vpn/connect and /vpn/disconnect raise 409, no nordvpn."""
    srv.EXTERNAL_VPN = True
    original_nordvpn, calls = forbidden_nordvpn(srv)
    request = types.SimpleNamespace(server=None, country="South_Africa")

    results = {}
    try:
        for name, coro in (
            ("connect", srv.vpn_connect(request)),
            ("disconnect", srv.vpn_disconnect()),
        ):
            try:
                asyncio.run(coro)
                results[name] = None
            except srv.HTTPException as exc:
                results[name] = exc
    finally:
        srv._nordvpn = original_nordvpn

    for name in ("connect", "disconnect"):
        exc = results.get(name)
        status_code = getattr(exc, "status_code", None)
        detail = getattr(exc, "detail", "")
        check(f"external_{name}_409", status_code == 409,
              f"status_code={status_code}")
        check(f"external_{name}_detail", "gluetun" in str(detail), str(detail))
    check("external_endpoints_no_nordvpn", not calls, f"nordvpn calls={calls}")


def test_04_local_status_unchanged():
    """Normal mode: vpn_status still parses nordvpn status output."""
    srv.EXTERNAL_VPN = False
    original_nordvpn = srv._nordvpn
    srv._nordvpn = lambda *args: (
        "Status: Connected\n"
        "Hostname: nl1.nordvpn.com\n"
        "IP: 185.93.1.2\n"
        "Country: Netherlands"
    )
    try:
        status = srv.vpn_status()
    finally:
        srv._nordvpn = original_nordvpn

    check("local_status_connected", status.get("connected") is True, str(status))
    check("local_status_ip", status.get("ip") == "185.93.1.2",
          str(status.get("ip")))
    check("local_status_country", status.get("country") == "Netherlands",
          str(status.get("country")))


# ── Runner ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print(f"# external-vpn tests - {datetime.datetime.now().isoformat()}")

    for test in (
        test_00_default_is_false,
        test_01_external_probe_success,
        test_02_external_probe_failure,
        test_03_external_endpoints_disabled,
        test_04_local_status_unchanged,
    ):
        try:
            test()
        except Exception as exc:
            not_ok(test.__name__, f"unexpected error: {type(exc).__name__}: {exc}")
        finally:
            srv.EXTERNAL_VPN = ORIGINAL_EXTERNAL_VPN

    total = passed + failed
    print(f"\n# {passed}/{total} passed, {failed} failed")
    print(f"1..{total}")

    result = {
        "suite": "external-vpn",
        "passed": passed,
        "failed": failed,
        "total": total,
        "details": details,
    }
    print(f"__TEST_RESULT__:{json.dumps(result)}")

    sys.exit(1 if failed > 0 else 0)
