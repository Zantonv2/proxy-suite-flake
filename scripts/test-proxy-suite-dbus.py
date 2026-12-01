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
        self.assertEqual(payload["status"]["proxy"], status["proxy"])
        self.assertEqual(payload["status"]["units"], status["units"])
        self.assertEqual(payload["status"]["pinnedTag"], "")
        self.assertEqual(payload["status"]["currentTag"], "")
        self.assertEqual(payload["status"]["currentGroup"], "")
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
        # The daemon fills the marks and booleans the D-Bus contract promises.
        self.assertEqual(
            payload["rows"],
            [{**rows[0], "mark": "", "pinned": False, "current": False, "disabled": False, "now": ""}],
        )
        self.assertEqual(payload["summary"], "Selection: failover")
        self.assertEqual(payload["inventories"]["socks"]["url"], "https://www.gstatic.com/generate_204")

    def test_outbounds_rows_carry_now_for_groups(self):
        self.inventory()
        # An older proxy-ctl has no "now" on any row; a newer one carries the group's
        # selected member. The daemon fills in only what is missing.
        rows = [
            {"key": "home", "tag": "home", "group": True, "parent": "", "mark": "", "disabled": False, "notes": "using home-2", "now": "home-2"},
            {"key": "home/home-1", "tag": "home-1", "group": False, "parent": "home", "mark": "", "disabled": False},
            {"key": "home/home-2", "tag": "home-2", "group": False, "parent": "home", "mark": "", "disabled": False, "now": ""},
        ]
        with mock.patch.object(
            daemon, "run_proxy_ctl", return_value=(json.dumps([rows, ""]), None)
        ):
            payload = daemon.build_outbounds(
                self.cfg, {"proxy": {"active": True}, "pinnedTag": "", "currentTag": "home-2"}
            )
        by_tag = {row["tag"]: row for row in payload["rows"]}
        self.assertEqual(by_tag["home"]["now"], "home-2")
        self.assertEqual(by_tag["home-1"]["now"], "")
        self.assertEqual(by_tag["home-2"]["now"], "")
        self.assertEqual(by_tag["home"]["notes"], "using home-2")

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

    def test_fallback_rows_show_a_tag_once_and_drop_removed_entries(self):
        self.inventory("proxy-suite-tun", {
            "tags": ["home", "home-1", "us", "us-1"],
            "sources": {"home": "group", "home-1": "sub:a", "us": "group", "us-1": "sub:a"},
            "pinned": "",
            "selection": "first",
            "groups": {
                "home": {"strategy": "urltest", "members": ["home-1"], "pinned": ""},
                "us": {"strategy": "failover", "members": ["home-1", "us-1", "gone"], "pinned": ""},
            },
            "top": ["home", "us"],
            "url": "https://example.invalid/generate_204",
        })
        with mock.patch.object(
            daemon, "run_proxy_ctl", return_value=(json.dumps([[], ""]), None)
        ):
            payload = daemon.build_outbounds(
                self.cfg, {"proxy": {"active": False}, "tun": {"active": True}}
            )
        # home-1 is in both groups: one row, under the first. "gone" is no longer an
        # inventory tag: a removed subscription entry must not survive as a phantom.
        self.assertEqual(
            [row["tag"] for row in payload["rows"]],
            ["home", "home-1", "us", "us-1"],
        )

    def test_mark_rows_paints_only_one_row_current_when_a_tag_repeats(self):
        rows = [
            {"tag": "home-1", "parent": "", "mark": ""},
            {"tag": "home-1", "parent": "", "mark": ""},
        ]
        marked = daemon.mark_rows(
            rows,
            {"groups": {}, "pinned": "", "disabled": []},
            {"pinnedTag": "", "currentTag": "home-1"},
        )
        self.assertEqual([row["current"] for row in marked], [True, False])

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
        self.assertEqual(payload["source"], "direct-probe")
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

    def test_status_keeps_the_structured_fields_and_an_integer_learned(self):
        # proxy-ctl may still hand learned back as a string: the D-Bus contract is int.
        status = {
            "proxy": {"available": True, "active": True},
            "zapret": {"available": True, "active": True, "learned": "12"},
            "outbound": "home-1 (pinned)",
            "pinnedTag": "home-1",
            "currentTag": "home-1",
            "currentGroup": "home",
        }
        with mock.patch.object(daemon, "run_proxy_ctl", return_value=(json.dumps(status), None)):
            payload = daemon.build_status(self.cfg)
        inner = payload["status"]
        self.assertEqual(inner["outbound"], "home-1 (pinned)")
        self.assertEqual(inner["pinnedTag"], "home-1")
        self.assertEqual(inner["currentTag"], "home-1")
        self.assertEqual(inner["currentGroup"], "home")
        self.assertIsInstance(inner["zapret"]["learned"], int)
        self.assertEqual(inner["zapret"]["learned"], 12)
        self.assertEqual(inner["zapret"]["learnedText"], "12 learned")

    def test_outbounds_rows_carry_marks_and_booleans(self):
        self.inventory("proxy-suite-socks", {
            "tags": ["home", "home-1", "home-2", "off"],
            "sources": {"home": "group", "home-1": "sub:main", "home-2": "sub:main"},
            "pinned": "",
            "selection": "failover",
            "detours": {},
            "excluded": [],
            "disabled": ["off"],
            "groups": {
                "home": {
                    "strategy": "failover",
                    "members": ["home-1", "home-2"],
                    "pinned": "home-1",
                }
            },
            "top": ["home", "off"],
            "priority": {},
            "url": "https://www.gstatic.com/generate_204",
        })
        # proxy-ctl (or an old payload) left mark empty; the daemon owns the contract.
        rows = [
            {"key": "home", "tag": "home", "group": True, "parent": "", "mark": "", "disabled": False},
            {"key": "home/home-1", "tag": "home-1", "group": False, "parent": "home", "mark": "", "disabled": False},
            {"key": "home/home-2", "tag": "home-2", "group": False, "parent": "home", "mark": "", "disabled": False},
            {"key": "off", "tag": "off", "group": False, "parent": "", "mark": "", "disabled": True},
        ]
        with mock.patch.object(
            daemon, "run_proxy_ctl", return_value=(json.dumps([rows, ""]), None)
        ):
            payload = daemon.build_outbounds(
                self.cfg, {"proxy": {"active": True}, "pinnedTag": "", "currentTag": "home-2"}
            )
        by_tag = {row["tag"]: row for row in payload["rows"]}
        self.assertEqual(by_tag["home-1"]["mark"], "★")
        self.assertTrue(by_tag["home-1"]["pinned"])
        self.assertEqual(by_tag["home-2"]["mark"], "▸")
        self.assertTrue(by_tag["home-2"]["current"])
        self.assertEqual(by_tag["off"]["mark"], "✕")
        self.assertTrue(by_tag["off"]["disabled"])
        self.assertEqual(by_tag["home"]["mark"], "")
        self.assertFalse(by_tag["home"]["pinned"])

    def test_snapshot_projects_outbounds_rows_and_keeps_status(self):
        self.inventory()
        rows = [
            {
                "key": "home", "tag": "home", "name": "home", "parent": "", "depth": 0,
                "group": True, "mark": "★", "pinned": True, "current": False,
                "disabled": False, "now": "home-1", "delay": 42, "ancestors": [],
                "source": "group: failover", "notes": "pinned home-1", "reputation": "-",
                "runtime": False, "parent_runtime": False,
            },
            {
                "key": "home/home-1", "tag": "home-1", "name": "  home-1", "parent": "home",
                "depth": 1, "group": False, "mark": "▸", "pinned": False, "current": True,
                "disabled": False, "now": "", "delay": 17, "ancestors": ["home"],
                "source": "sub:main", "notes": "", "reputation": "24 ms",
                "runtime": False, "parent_runtime": False,
            },
        ]
        status = {
            "proxy": {"active": True}, "pinnedTag": "home-1", "currentTag": "home-1",
            "currentGroup": "home",
        }
        tab = json.dumps([rows, "Selection: failover"])

        def fake(config, argv, timeout=60.0):
            if argv[:2] == ["status", "--json"]:
                return json.dumps(status), None
            return tab, None

        with mock.patch.object(daemon, "run_proxy_ctl", side_effect=fake):
            status_payload = daemon.build_status(self.cfg)
            outbounds = daemon.build_outbounds(self.cfg, status_payload["status"])
        capabilities = ["outbounds", "pin", "status"]
        snapshot = daemon.build_snapshot(self.cfg, status_payload, outbounds, capabilities)
        self.assertEqual(
            set(snapshot), {"schemaVersion", "capabilities", "status", "outbounds"}
        )
        # No Status field is dropped: Snapshot carries the document Status() returns.
        self.assertIs(snapshot["status"], status_payload)
        self.assertEqual(snapshot["capabilities"], capabilities)
        self.assertEqual(snapshot["outbounds"]["backend"], "socks")
        self.assertEqual(snapshot["outbounds"]["summary"], "Selection: failover")
        compact = snapshot["outbounds"]["rows"]
        self.assertEqual([row["tag"] for row in compact], ["home", "home-1"])
        omitted = {
            "ancestors", "depth", "source", "notes", "reputation", "runtime",
            "parent_runtime", "pinned",
        }
        for row in compact:
            self.assertEqual(set(row), set(daemon.COMPACT_ROW_FIELDS))
            self.assertFalse(omitted & set(row))
        # Nothing Snapshot shows is absent from Outbounds: same values, compact only.
        full = {row["tag"]: row for row in outbounds["rows"]}
        for row in compact:
            for field in daemon.COMPACT_ROW_FIELDS:
                self.assertEqual(row[field], full[row["tag"]].get(field, row[field]))
        self.assertEqual(compact[1]["delay"], 17)
        self.assertEqual(compact[0]["now"], "home-1")
        # The inventories a front end reads for pins/order are here; per-app stays behind.
        self.assertEqual(
            set(snapshot["outbounds"]["inventories"]), {"socks", "tun"}
        )
        self.assertEqual(
            snapshot["outbounds"]["inventories"]["socks"]["pinned"], "home-1"
        )
        self.assertIsNone(snapshot["outbounds"]["inventories"]["tun"])

    def test_pin_resolves_a_removed_autogroup_to_the_top_level(self):
        self.inventory()
        calls = []
        with mock.patch.object(
            daemon, "run_proxy_ctl", side_effect=lambda cfg, argv, timeout=60.0: (calls.append(argv) or ("", None))
        ):
            daemon.pin_sync(self.cfg, "home-1", "auto")
        # "auto" is gone; the server still selects directly, with no group dependency.
        self.assertEqual(calls, [["proxy", "pin", "home-1"]])

    def test_pin_keeps_a_group_the_backend_still_has(self):
        self.inventory()
        calls = []
        with mock.patch.object(
            daemon, "run_proxy_ctl", side_effect=lambda cfg, argv, timeout=60.0: (calls.append(argv) or ("", None))
        ):
            daemon.pin_sync(self.cfg, "home-1", "home")
        self.assertEqual(calls, [["proxy", "pin", "home-1", "--in", "home"]])

    def test_pin_rejects_unknown_member_and_tag_as_invalid_args(self):
        self.inventory()
        for tag, group in (("nope", "home"), ("nope", ""), ("nope", "auto")):
            with self.assertRaises(daemon.InvalidArgs):
                daemon.pin_sync(self.cfg, tag, group)

    def test_set_mode_rejects_an_unknown_mode_as_invalid_args(self):
        with self.assertRaises(daemon.InvalidArgs):
            daemon.set_mode_sync(self.cfg, "nope")

    def test_set_mode_reports_an_unconfigured_unit_as_unavailable(self):
        with mock.patch.object(daemon, "unit_exists", return_value=False):
            with self.assertRaises(daemon.Unavailable):
                daemon.set_mode_sync(self.cfg, "whitelist")

    def test_the_error_names_are_in_the_standard_dbus_namespace(self):
        self.assertEqual(daemon.ERROR_INVALID_ARGS, "org.freedesktop.DBus.Error.InvalidArgs")
        self.assertEqual(daemon.ERROR_ACCESS_DENIED, "org.freedesktop.DBus.Error.AccessDenied")
        self.assertEqual(daemon.ERROR_UNAVAILABLE, "org.freedesktop.DBus.Error.Unavailable")
        self.assertEqual(daemon.ERROR_FAILED, "org.freedesktop.DBus.Error.Failed")

    def test_a_state_change_uses_the_write_timeout(self):
        with (
            mock.patch.object(daemon, "unit_active", return_value=False),
            mock.patch.object(daemon, "unit_exists", return_value=True),
            mock.patch.object(daemon, "run_systemctl", return_value=(0, "", "")) as run,
        ):
            daemon._set_unit_sync(self.cfg, "proxy-suite-tun.service", True)
        self.assertEqual(run.call_args.kwargs["timeout"], daemon.WRITE_TIMEOUT)

    def test_set_tun_reports_applied_but_not_visible(self):
        with (
            mock.patch.object(daemon, "_set_unit_sync", return_value=True),
            mock.patch.object(daemon, "unit_active", return_value=False),
            mock.patch.object(daemon, "_lift_killswitch"),
        ):
            pending = daemon.set_tun_sync(self.cfg, True)
        self.assertEqual(pending["state"], "applied-not-visible")
        self.assertEqual(pending["method"], "SetTun")
        self.assertEqual(pending["checks"], [{"unit": "proxy-suite-tun.service", "enabled": True}])

    def test_set_tun_that_writes_nothing_has_no_pending_state(self):
        with (
            mock.patch.object(daemon, "_set_unit_sync", return_value=False),
            mock.patch.object(daemon, "_lift_killswitch"),
        ):
            self.assertIsNone(daemon.set_tun_sync(self.cfg, False))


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
  show)
    case " ${PROXY_SUITE_TEST_MISSING:-} " in
      *" $last "*) echo not-found ;;
      *) echo loaded ;;
    esac
    ;;
  is-active)
    [ -f "$PROXY_SUITE_TEST_STATE/$last.active" ] && exit 0
    exit 3
    ;;
  start)
    case " ${PROXY_SUITE_TEST_FAIL_START:-} " in
      *" $last "*) echo "start $last failed" >&2; exit 1 ;;
    esac
    mkdir -p "$PROXY_SUITE_TEST_STATE"
    # A real start would make the unit active; this one leaves it pending.
    [ -f "$PROXY_SUITE_TEST_STATE/noop-start" ] || touch "$PROXY_SUITE_TEST_STATE/$last.active"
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
    from dbus_next.errors import DBusError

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
    assert status["status"]["pinnedTag"] == "home-1", status
    assert status["status"]["currentTag"] == "home-1", status
    assert status["status"]["currentGroup"] == "home", status
    learned = status["status"]["zapret"]["learned"]
    assert isinstance(learned, int) and learned == 12, status
    assert status["status"]["zapret"]["learnedText"] == "12 learned", status

    outbounds = json.loads(await iface.call_outbounds())
    assert outbounds["backend"] == "socks", outbounds
    assert [row["tag"] for row in outbounds["rows"]] == ["home", "home-1"], outbounds
    assert outbounds["inventories"]["socks"]["pinned"] == "home-1", outbounds
    rows = {row["tag"]: row for row in outbounds["rows"]}
    assert rows["home-1"]["mark"] == "★", outbounds
    assert rows["home-1"]["pinned"] is True, outbounds
    assert rows["home"]["mark"] == "", outbounds

    snapshot = json.loads(await iface.call_snapshot())
    assert set(snapshot) == {"schemaVersion", "capabilities", "status", "outbounds"}, snapshot
    assert snapshot["status"] == status, snapshot
    compact = snapshot["outbounds"]["rows"]
    assert [row["tag"] for row in compact] == ["home", "home-1"], snapshot
    assert compact[0]["now"] == "home-1", compact
    # One decode, the fields a front end renders: none of the full row's extras.
    assert set(compact[0]) == {
        "key", "tag", "name", "parent", "group", "mark", "now", "delay",
        "disabled", "current",
    }, compact

    test = json.loads(await iface.call_test(["home-1"]))
    assert test["degraded"] is False, test
    assert test["source"] == "direct-probe", test
    assert test["results"]["home-1"]["pingMs"] is not None, test

    async def expect_error(name, call):
        try:
            await call()
        except DBusError as exc:
            assert exc.type == name, (exc.type, exc.text)
        else:
            raise AssertionError(f"{name} was not raised")

    await expect_error(
        "org.freedesktop.DBus.Error.InvalidArgs", lambda: iface.call_set_mode("nope")
    )
    await expect_error(
        "org.freedesktop.DBus.Error.InvalidArgs", lambda: iface.call_pin("nope", "")
    )
    # A removed autogroup is not an argument error: the named server selects at top level,
    # so a stale "auto"/"home" still lands on the server the caller picked.
    await iface.call_pin("home-1", "nope")
    await expect_error(
        "org.freedesktop.DBus.Error.Unavailable",
        lambda: iface.call_set_mode("whitelist"),
    )
    await expect_error(
        "org.freedesktop.DBus.Error.Failed", lambda: iface.call_set_zapret(True)
    )

    await iface.call_pin("home-1", "home")
    await iface.call_set_tun(True)
    await iface.call_set_tun(False)

    # A write that systemctl accepted but the next read cannot see is pending, not Failed.
    (state / "noop-start").write_text("")
    await iface.call_set_tun(True)
    pending = json.loads(await iface.call_status()).get("pending")
    assert pending is not None, "the pending state is missing"
    assert pending["method"] == "SetTun", pending
    assert pending["state"] == "applied-not-visible", pending
    (state / "noop-start").unlink()
    await iface.call_set_tun(False)
    assert "pending" not in json.loads(await iface.call_status()), "stale pending state"

    bus.disconnect()

    lines = log.read_text().splitlines()
    assert "proxy pin home-1" in lines, lines
    assert "proxy pin home-1 --in home" in lines, lines
    assert "start proxy-suite-tun.service" in lines, lines
    assert "stop proxy-suite-tun.service" in lines, lines
    # The confirmation read comes after the write, not only before it.
    starts = [i for i, line in enumerate(lines) if line == "start proxy-suite-tun.service"]
    assert starts, lines
    assert any(
        "is-active --quiet proxy-suite-tun.service" in line for line in lines[starts[-1] + 1 :]
    ), lines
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
                    "groups": {"home": {"strategy": "failover", "members": ["home-1"], "pinned": "home-1"}},
                    "top": ["home"],
                    "priority": {},
                    "url": "https://www.gstatic.com/generate_204",
                },
            )
            status = {
                "proxy": {"available": True, "active": True},
                "tun": {"available": True, "active": False},
                "zapret": {"available": True, "active": False, "learned": "12"},
                "units": {"proxy-suite-socks": "active"},
                "outbound": "home-1 (pinned)",
                "pinnedTag": "home-1",
                "currentTag": "home-1",
                "currentGroup": "home",
            }
            write(root / "status.json", status)
            write(
                root / "outbounds.json",
                json.dumps([
                    [
                        {"key": "home", "tag": "home", "group": True, "parent": "", "disabled": False, "now": "home-1", "delay": 24},
                        {"key": "home/home-1", "tag": "home-1", "group": False, "parent": "home", "disabled": False, "delay": 24},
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
                "PROXY_SUITE_TEST_MISSING": "proxy-suite-route-mode@whitelist.service",
                "PROXY_SUITE_TEST_FAIL_START": "proxy-suite-zapret.service",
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
