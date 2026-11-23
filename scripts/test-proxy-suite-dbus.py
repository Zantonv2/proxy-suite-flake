#!/usr/bin/env python3
"""Tests for the production proxy-suite D-Bus daemon.

The model, Pin and degraded-Test paths are plain unit tests.  The last test starts the
real daemon on a private session bus with a fake proxy-ctl and systemctl, then calls
Status, Outbounds, Test, Pin and SetTun over D-Bus.  No Clash API is involved anywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPOSITORY = Path(__file__).resolve().parent.parent
MODULE_DIR = REPOSITORY / "pkgs" / "proxy-suite-dbus"
if not (MODULE_DIR / "proxy_suite_dbus.py").exists():
    MODULE_DIR = None

try:
    import proxy_suite_dbus as daemon
except ImportError:
    if MODULE_DIR is None:
        raise
    sys.path.insert(0, str(MODULE_DIR))
    import proxy_suite_dbus as daemon


def write(path: Path, value) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) if not isinstance(value, str) else value)
    return path


def executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


class UnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = daemon.Config(
            bus="session",
            runtime_dir=str(self.root / "run"),
            proxy_ctl=str(self.root / "proxy-ctl"),
            systemctl=str(self.root / "systemctl"),
            include_tun=True,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def inventory(self, name="proxy-suite-socks", value=None):
        return write(self.root / "run" / name / "outbounds.json", value or {
            "tags": ["home", "home-1"],
            "sources": {"home": "group", "home-1": "sub:main"},
            "pinned": "home-1",
            "selection": "failover",
            "detours": {},
            "excluded": [],
            "disabled": [],
            "groups": {"home": {"strategy": "failover", "members": ["home-1"], "pinned": ""}},
            "top": ["home"],
            "priority": {},
            "url": "https://www.gstatic.com/generate_204",
        })

    def test_status_uses_proxy_ctl_json(self):
        status = {"proxy": {"available": True, "active": True}, "units": {}}
        with mock.patch.object(daemon, "run_proxy_ctl", return_value=(json.dumps(status), None)):
            payload = daemon.build_status(self.cfg)
        self.assertEqual(payload["schemaVersion"], 1)
        self.assertEqual(payload["status"], status)
        self.assertEqual(payload["source"]["command"], "proxy-ctl status --json")
        self.assertNotIn("error", payload)

    def test_status_reports_a_missing_proxy_ctl(self):
        with mock.patch.object(daemon, "run_proxy_ctl", return_value=(None, "proxy-ctl is not available")):
            payload = daemon.build_status(self.cfg)
        self.assertIsNone(payload["status"])
        self.assertIn("proxy-ctl", payload["error"])

    def test_outbounds_double_decodes_the_tab(self):
        self.inventory()
        rows = [{"key": "home", "tag": "home", "group": True}]
        # proxy-ctl prints an array; a wrapper may quote that array as a JSON string.
        tab = json.dumps(json.dumps([rows, "Selection: failover"]))
        with mock.patch.object(daemon, "run_proxy_ctl", return_value=(tab, None)):
            payload = daemon.build_outbounds(
                self.cfg, {"proxy": {"active": True}, "tun": {"active": False}}
            )
        self.assertEqual(payload["schemaVersion"], 1)
        self.assertEqual(payload["backend"], "socks")
        self.assertEqual(payload["rows"], rows)
        self.assertEqual(payload["summary"], "Selection: failover")
        self.assertEqual(payload["inventories"]["socks"]["url"], "https://www.gstatic.com/generate_204")

    def test_outbounds_falls_back_to_the_tun_inventory(self):
        tun = self.inventory("proxy-suite-tun", {
            "tags": ["tun-home"],
            "sources": {"tun-home": "sub:tun"},
            "pinned": "",
            "selection": "urltest",
            "groups": {},
            "top": ["tun-home"],
            "url": "https://example.invalid/generate_204",
        })
        self.assertTrue(tun.exists())
        with mock.patch.object(
            daemon, "run_proxy_ctl", return_value=(json.dumps([[], ""]), None)
        ):
            payload = daemon.build_outbounds(
                self.cfg, {"proxy": {"active": False}, "tun": {"active": True}}
            )
        self.assertEqual(payload["backend"], "tun")
        self.assertEqual([row["tag"] for row in payload["rows"]], ["tun-home"])
        self.assertIn("TUN inventory", payload["summary"])

    def test_inventory_whitelist_drops_unknown_keys(self):
        clean = daemon.sanitize_inventory({
            "tags": ["a"],
            "url": "https://example.invalid",
            "password": "s3cret",
            "groups": {"g": {"strategy": "failover", "members": ["a"], "token": "s3cret"}},
            "sources": {"a": "sub:x", "bad": 7},
        })
        self.assertNotIn("password", clean)
        self.assertNotIn("token", clean["groups"]["g"])
        self.assertEqual(clean["sources"], {"a": "sub:x"})

    def test_test_degraded_without_endpoints(self):
        self.inventory()
        rows = [
            {"tag": "home", "group": True},
            {"tag": "home-1", "group": False},
            {"tag": "block", "group": False},
        ]
        payload = daemon.build_test(
            self.cfg, [], rows, {"socks": {"url": "https://example.invalid"}}, "socks"
        )
        self.assertTrue(payload["degraded"])
        self.assertEqual(payload["source"], "unavailable")
        self.assertEqual(set(payload["results"]), {"home-1"})
        self.assertEqual(payload["results"]["home-1"]["error"], "endpoints-unavailable")

    def test_test_pings_tcp_and_labels_udp_and_groups(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        try:
            port = listener.getsockname()[1]
            write(
                self.root / "run" / "proxy-suite-socks" / "outbound-endpoints.json",
                {
                    "home-1": {"server": "127.0.0.1", "port": port, "network": "tcp"},
                    "home-2": {"server": "203.0.113.10", "port": 443, "network": "udp"},
                },
            )
            rows = [
                {"tag": "home", "group": True},
                {"tag": "home-1", "group": False},
                {"tag": "home-2", "group": False},
                {"tag": "home-3", "group": False},
            ]
            payload = daemon.build_test(
                self.cfg, ["home-1", "home-2", "home-3", "home"], rows,
                {"socks": {"url": "https://example.invalid"}}, "socks",
            )
        finally:
            listener.close()
        self.assertFalse(payload["degraded"])
        self.assertEqual(payload["source"], "tcp-ping")
        self.assertIsNotNone(payload["results"]["home-1"]["pingMs"])
        self.assertIsNone(payload["results"]["home-1"]["error"])
        self.assertEqual(payload["results"]["home-2"]["error"], "udp")
        self.assertEqual(payload["results"]["home-3"]["error"], "no-endpoint")
        self.assertEqual(payload["results"]["home"]["error"], "is-a-group")

    def test_pin_argument_mapping(self):
        self.assertEqual(daemon.pin_argv("home-1", "home"), ["proxy", "pin", "home-1", "--in", "home"])
        self.assertEqual(daemon.pin_argv("home-1", ""), ["proxy", "pin", "home-1"])
        self.assertEqual(daemon.pin_argv("", "home"), ["proxy", "unpin", "--in", "home"])
        self.assertEqual(daemon.pin_argv("", ""), ["proxy", "unpin"])
        for tag, group in (("home/home-1", ""), ("home-1", "home/member")):
            with self.assertRaises(daemon.InvalidArgs):
                daemon.pin_argv(tag, group)

    def test_scopes_are_unioned_by_uid(self):
        cfg = daemon.Config(
            bus="system",
            user_control=(("proxy-users", ("routing",)), ("proxy-admins", ())),
        )
        with mock.patch.object(daemon, "group_names_for_uid", return_value=frozenset({"proxy-users"})):
            self.assertEqual(daemon.scopes_for_uid(cfg, 1000), {"routing"})
        with mock.patch.object(daemon, "group_names_for_uid", return_value=frozenset({"proxy-users", "proxy-admins"})):
            self.assertEqual(daemon.scopes_for_uid(cfg, 1000), {"*"})
        with mock.patch.object(daemon, "group_names_for_uid", return_value=frozenset({"other"})):
            self.assertIsNone(daemon.scopes_for_uid(cfg, 1000))

    def test_authorization(self):
        cfg = daemon.Config(
            bus="system",
            user_control=(("proxy-users", ("routing",)), ("proxy-ops", ("services",))),
        )
        daemon.authorize(cfg, 0, daemon.SCOPE_SERVICES)
        daemon.authorize(cfg, 1000, None)
        with mock.patch.object(daemon, "group_names_for_uid", return_value=frozenset({"proxy-users"})):
            daemon.authorize(cfg, 1000, "member")
            daemon.authorize(cfg, 1000, daemon.SCOPE_ROUTING)
            with self.assertRaises(daemon.AccessDenied):
                daemon.authorize(cfg, 1000, daemon.SCOPE_SERVICES)
        with mock.patch.object(daemon, "group_names_for_uid", return_value=frozenset({"other"})):
            with self.assertRaises(daemon.AccessDenied):
                daemon.authorize(cfg, 1000, "member")
        daemon.authorize(daemon.Config(bus="session", user_control=()), 1000, daemon.SCOPE_SERVICES)

    def test_capabilities_follow_the_endpoints_file(self):
        executable(self.root / "proxy-ctl", "#!/bin/sh\nexit 0\n")
        executable(self.root / "systemctl", "#!/bin/sh\nexit 0\n")
        cfg = daemon.Config(
            bus="session",
            runtime_dir=str(self.root / "run"),
            proxy_ctl=str(self.root / "proxy-ctl"),
            systemctl=str(self.root / "systemctl"),
        )
        self.assertNotIn("test-ping", daemon.build_capabilities(cfg))
        write(
            self.root / "run" / "proxy-suite-socks" / "outbound-endpoints.json",
            {"home-1": {"server": "127.0.0.1", "port": 1, "network": "tcp"}},
        )
        self.assertIn("test-ping", daemon.build_capabilities(cfg))


FAKE_CTL = """#!/bin/sh
set -eu
printf '%s\n' "$*" >> "$PROXY_SUITE_TEST_LOG"
case "$1 $2" in
  "status --json") cat "$PROXY_SUITE_TEST_STATUS" ;;
  "status --tab") cat "$PROXY_SUITE_TEST_OUTBOUNDS" ;;
  *) exit 0 ;;
esac
"""

FAKE_SYSTEMCTL = """#!/bin/sh
set -eu
printf '%s\n' "$*" >> "$PROXY_SUITE_TEST_LOG"
last=""
for arg in "$@"; do last="$arg"; done
case "$1" in
  show) echo loaded ;;
  is-active)
    [ -f "$PROXY_SUITE_TEST_STATE/$last.active" ] && exit 0
    exit 3
    ;;
  start)
    mkdir -p "$PROXY_SUITE_TEST_STATE"
    touch "$PROXY_SUITE_TEST_STATE/$last.active"
    ;;
  stop)
    rm -f "$PROXY_SUITE_TEST_STATE/$last.active"
    ;;
  list-units) exit 0 ;;
  *) exit 0 ;;
esac
"""


async def smoke_assertions(name: str, object_path: str, log: Path, state: Path):
    from dbus_next import BusType
    from dbus_next.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SESSION).connect()
    deadline = time.monotonic() + 15
    while True:
        try:
            introspection = await bus.introspect(name, object_path)
            break
        except Exception:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(0.1)

    obj = bus.get_proxy_object(name, object_path, introspection)
    iface = obj.get_interface(name)
    properties = obj.get_interface("org.freedesktop.DBus.Properties")

    schema = await properties.call_get(name, "SchemaVersion")
    assert schema.value == 1, schema

    status = json.loads(await iface.call_status())
    assert status["schemaVersion"] == 1, status
    assert status["status"]["proxy"]["active"] is True, status

    outbounds = json.loads(await iface.call_outbounds())
    assert outbounds["backend"] == "socks", outbounds
    assert [row["tag"] for row in outbounds["rows"]] == ["home", "home-1"], outbounds
    assert outbounds["inventories"]["socks"]["pinned"] == "home-1", outbounds

    test = json.loads(await iface.call_test(["home-1"]))
    assert test["degraded"] is False, test
    assert test["source"] == "tcp-ping", test
    assert test["results"]["home-1"]["pingMs"] is not None, test

    await iface.call_pin("home-1", "home")
    await iface.call_set_tun(True)
    await iface.call_set_tun(False)
    bus.disconnect()

    lines = log.read_text().splitlines()
    assert "proxy pin home-1 --in home" in lines, lines
    assert "start proxy-suite-tun.service" in lines, lines
    assert "stop proxy-suite-tun.service" in lines, lines
    assert (state / "proxy-suite-tun.service.active").exists() is False


def smoke_inner() -> int:
    log = Path(os.environ["PROXY_SUITE_TEST_LOG"])
    state = Path(os.environ["PROXY_SUITE_TEST_STATE"])
    run = Path(os.environ["PROXY_SUITE_RUNTIME_DIR"])
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    port = listener.getsockname()[1]
    write(
        run / "proxy-suite-socks" / "outbound-endpoints.json",
        {"home-1": {"server": "127.0.0.1", "port": port, "network": "tcp"}},
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            str(Path(daemon.__file__).resolve()),
            "--bus",
            "session",
            "--interval",
            "1",
            "--timeout-ms",
            "1000",
        ],
        env=os.environ.copy(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        asyncio.run(
            smoke_assertions(
                os.environ.get("PROXY_SUITE_DBUS_NAME", daemon.DEFAULT_BUS_NAME),
                os.environ.get("PROXY_SUITE_DBUS_OBJECT_PATH", daemon.DEFAULT_OBJECT_PATH),
                log,
                state,
            )
        )
    except Exception as exc:
        proc.terminate()
        try:
            _out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            _out, err = proc.communicate()
        print(f"smoke failed: {type(exc).__name__}: {exc}\ndaemon stderr:\n{err}", file=sys.stderr)
        return 1
    finally:
        listener.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
    return 0


class SmokeTests(unittest.TestCase):
    def test_live_session_bus(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / "run"
            state = root / "state"
            log = root / "calls.log"
            ctl = executable(root / "proxy-ctl", FAKE_CTL)
            systemctl = executable(root / "systemctl", FAKE_SYSTEMCTL)
            write(
                run / "proxy-suite-socks" / "outbounds.json",
                {
                    "tags": ["home", "home-1"],
                    "sources": {"home": "group", "home-1": "sub:main"},
                    "pinned": "home-1",
                    "selection": "failover",
                    "detours": {},
                    "excluded": [],
                    "disabled": [],
                    "groups": {"home": {"strategy": "failover", "members": ["home-1"], "pinned": ""}},
                    "top": ["home"],
                    "priority": {},
                    "url": "https://www.gstatic.com/generate_204",
                },
            )
            status = {
                "proxy": {"available": True, "active": True},
                "tun": {"available": True, "active": False},
                "units": {"proxy-suite-socks": "active"},
            }
            write(root / "status.json", status)
            write(
                root / "outbounds.json",
                json.dumps([
                    [
                        {"key": "home", "tag": "home", "group": True},
                        {"key": "home/home-1", "tag": "home-1", "group": False},
                    ],
                    "Selection: failover",
                ]),
            )
            env = {
                **os.environ,
                "PROXY_CTL": str(ctl),
                "PROXY_SUITE_DBUS_SYSTEMCTL": str(systemctl),
                "PROXY_SUITE_DBUS_SERVICE_MANAGER": "systemd",
                "PROXY_SUITE_RUNTIME_DIR": str(run),
                "PROXY_SUITE_DBUS_USER_CONTROL": "[]",
                "PROXY_SUITE_TEST_LOG": str(log),
                "PROXY_SUITE_TEST_STATE": str(state),
                "PROXY_SUITE_TEST_STATUS": str(root / "status.json"),
                "PROXY_SUITE_TEST_OUTBOUNDS": str(root / "outbounds.json"),
            }
            command = ["dbus-run-session"]
            session_conf = env.get("DBUS_SESSION_CONFIG")
            if session_conf:
                command.append(f"--config-file={session_conf}")
            command += [
                "--",
                sys.executable,
                str(Path(__file__).resolve()),
                "--smoke-inner",
            ]
            inner = subprocess.run(
                command,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                inner.returncode,
                0,
                "smoke failed:\n" + inner.stdout + inner.stderr,
            )


if __name__ == "__main__":
    if "--smoke-inner" in sys.argv:
        sys.exit(smoke_inner())
    unittest.main()
