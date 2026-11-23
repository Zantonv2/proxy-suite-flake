#!/usr/bin/env python3
"""A smoke-test D-Bus server for the Noctalia plugin (docs/dbus-draft.md).

It implements the read path, the setters and Pin(tag, group) by calling proxy-ctl, and
Test by timing a TCP connect to the servers in outbound-endpoints.json:

  Status()      -> proxy-ctl status --json
  Outbounds()   -> proxy-ctl status --tab outbounds, plus the TUN inventories
  Test(tags)    -> TCP connect to outbound-endpoints.json; degraded when it is absent
  Pin(tag, group), SetMode, SetTun, SetProxy, SetZapret -> the matching proxy-ctl command

It is a stub, not the production daemon: there is no authorization and no polkit, and it
never calls the Clash API. Run it on the session bus for a plugin smoke test, never on a
multi-user system bus.

  python3 scripts/proxy-dbus-stub.py --print          # payloads, no D-Bus needed
  python3 scripts/proxy-dbus-stub.py --check          # what it found
  python3 scripts/proxy-dbus-stub.py --bus session    # own the name on the session bus
  gdbus call --session --dest io.github.FUFSoB.ProxySuite \
    --object-path /io/github/FUFSoB/ProxySuite \
    --method io.github.FUFSoB.ProxySuite.Status
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

BUS_NAME = "io.github.FUFSoB.ProxySuite"
OBJECT_PATH = "/io/github/FUFSoB/ProxySuite"
INTERFACE = BUS_NAME
SCHEMA_VERSION = 1

DEFAULT_BUS_NAME = BUS_NAME

MODES = ("default", "whitelist", "blacklist", "all-proxy", "all-bypass")

Gio = None
GLib = None

INTROSPECTION_XML = """<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <interface name="{interface}">
    <property name="SchemaVersion" type="u" access="read"/>
    <property name="StatusJson" type="s" access="read"/>
    <property name="OutboundsJson" type="s" access="read"/>
    <property name="Capabilities" type="as" access="read"/>

    <method name="Status">
      <arg name="json" type="s" direction="out"/>
    </method>
    <method name="Outbounds">
      <arg name="json" type="s" direction="out"/>
    </method>
    <method name="Test">
      <arg name="tags" type="as" direction="in"/>
      <arg name="json" type="s" direction="out"/>
    </method>
    <method name="Pin">
      <arg name="tag" type="s" direction="in"/>
      <arg name="group" type="s" direction="in"/>
    </method>
    <method name="SetMode">
      <arg name="mode" type="s" direction="in"/>
    </method>
    <method name="SetTun">
      <arg name="enabled" type="b" direction="in"/>
    </method>
    <method name="SetProxy">
      <arg name="enabled" type="b" direction="in"/>
    </method>
    <method name="SetZapret">
      <arg name="enabled" type="b" direction="in"/>
    </method>
  </interface>
</node>
"""


class StubError(Exception):
    """An action failed; reported as a D-Bus error, not a traceback."""


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _stable(payload):
    """A payload without generatedAt, for change detection."""
    if not isinstance(payload, dict):
        return payload
    return {key: value for key, value in payload.items() if key != "generatedAt"}


def _runtime_dir():
    return os.environ.get("PROXY_SUITE_RUNTIME_DIR", "/run")


def _ctl():
    return os.environ.get("PROXY_CTL") or shutil.which("proxy-ctl") or "proxy-ctl"


def _run(args, timeout=20):
    """(stdout, error) of a proxy-ctl call. error is None on exit 0."""
    try:
        proc = subprocess.run(
            [_ctl(), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ.copy(),
        )
    except FileNotFoundError:
        return None, "proxy-ctl was not found; set PROXY_CTL or add it to PATH"
    except subprocess.TimeoutExpired:
        return None, "proxy-ctl timed out"
    except OSError as exc:
        return None, f"proxy-ctl could not run: {exc}"
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        return None, message or f"proxy-ctl exited {proc.returncode}"
    return proc.stdout, None


def _json_object(text):
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _read_inventory(name):
    path = os.path.join(_runtime_dir(), name, "outbounds.json")
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _readable(path):
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False


def _read_endpoints(include_tun=True):
    """(endpoints, path) from the first runtime dir that has outbound-endpoints.json."""
    names = ["proxy-suite-socks"]
    if include_tun:
        names.extend(["proxy-suite-tun", "proxy-suite-per-app-tun"])
    for name in names:
        path = os.path.join(_runtime_dir(), name, "outbound-endpoints.json")
        try:
            with open(path, encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(value, dict):
            return value, path
    return None, None


def _test_timeout_ms():
    raw = os.environ.get("PROXY_SUITE_DBUS_TEST_TIMEOUT_MS", "3000")
    try:
        value = int(raw)
    except ValueError:
        return 3000
    return max(100, min(value, 120000))


def _status_payload():
    out, error = _run(["status", "--json"])
    status = _json_object(out)
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": _now(),
        "source": {"command": "proxy-ctl status --json"},
        "status": status,
    }
    if error is not None:
        payload["error"] = error
    elif status is None:
        payload["error"] = "proxy-ctl status --json returned no JSON"
    return payload


def _walk_inventory(inventory):
    """(depth, tag, parent, path) for the inventory, cycle-safe."""
    groups = inventory.get("groups") or {}
    rows = []

    def walk(tag, depth, parent, path):
        rows.append((depth, tag, parent, path))
        group = groups.get(tag)
        if not isinstance(group, dict) or tag in path:
            return
        for member in group.get("members") or []:
            if isinstance(member, str):
                walk(member, depth + 1, tag, (*path, tag))

    for tag in inventory.get("top") or inventory.get("tags") or []:
        if isinstance(tag, str):
            walk(tag, 0, "", ())
    return rows


def _fallback_rows(inventory):
    """Minimal Outbounds rows from an inventory, when proxy-ctl cannot answer."""
    groups = inventory.get("groups") or {}
    pinned = inventory.get("pinned") or ""
    sources = inventory.get("sources") or {}
    disabled = set(inventory.get("disabled") or [])
    rows = []
    for depth, tag, parent, path in _walk_inventory(inventory):
        group = groups.get(tag)
        if isinstance(group, dict):
            chosen = group.get("pinned") or ""
            source = "group: " + str(group.get("strategy") or "failover")
        else:
            chosen = pinned if not parent else ""
            source = str(sources.get(tag) or "-")
        rows.append(
            {
                "key": "/".join([*path, tag]),
                "tag": tag,
                "name": "  " * depth + tag,
                "depth": depth,
                "parent": parent,
                "group": isinstance(group, dict),
                "mark": "*" if tag == chosen else "x" if tag in disabled else "",
                "source": source,
                "notes": "disabled" if tag in disabled else "",
                "reputation": "-",
                "runtime": False,
                "disabled": tag in disabled,
            }
        )
    return rows


def _outbounds_payload(include_tun=True):
    out, error = _run(["status", "--tab", "outbounds"])
    rows = []
    summary = ""
    parsed = _json_object(out)
    if isinstance(parsed, list) and len(parsed) == 2:
        rows, summary = parsed[0] or [], parsed[1] or ""
    elif isinstance(parsed, dict):
        rows, summary = parsed.get("rows") or [], parsed.get("summary") or ""
    elif error is None:
        error = "proxy-ctl status --tab outbounds returned an unexpected shape"

    socks = _read_inventory("proxy-suite-socks")
    tun = _read_inventory("proxy-suite-tun") if include_tun else None
    per_app = _read_inventory("proxy-suite-per-app-tun") if include_tun else None

    if not rows and tun is not None and socks is None:
        rows = _fallback_rows(tun)
        summary = "TUN inventory (no socks backend)"
    elif not rows and socks is not None:
        rows = _fallback_rows(socks)

    backend = "socks" if socks is not None else "tun" if tun is not None else "none"
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": _now(),
        "backend": backend,
        "rows": rows,
        "summary": summary,
        "inventories": {"socks": socks, "tun": tun, "perAppTun": per_app},
    }
    if error is not None:
        payload["error"] = error
    return payload


def _capabilities(include_tun=True):
    caps = ["status", "outbounds"]
    if shutil.which(_ctl()) or os.path.isabs(_ctl()):
        caps.extend(["pin", "mode", "tun", "proxy", "zapret"])
    if _read_endpoints(include_tun)[0] is not None:
        caps.append("test-ping")
    return caps


def _action(args):
    out, error = _run(args, timeout=60)
    if error is not None:
        raise StubError(error)
    return out


def _ping(endpoint, timeout):
    """(pingMs, error) for one endpoint: a TCP connect, like proxy-ctl --ping."""
    if not isinstance(endpoint, dict):
        return None, "no-endpoint"
    # QUIC and WireGuard servers have no TCP handshake to time.
    if endpoint.get("network") == "udp":
        return None, "udp"
    try:
        family, kind, proto, _, addr = socket.getaddrinfo(
            endpoint["server"], endpoint["port"], type=socket.SOCK_STREAM
        )[0]
    except (OSError, UnicodeError, KeyError, TypeError):
        return None, "no-dns"
    with socket.socket(family, kind, proto) as sock:
        sock.settimeout(timeout)
        start = time.monotonic()
        try:
            sock.connect(addr)
        except TimeoutError:
            return None, "timeout"
        except ConnectionRefusedError:
            return None, "refused"
        except OSError:
            return None, "failed"
    return round((time.monotonic() - start) * 1000), None


def _pin(tag, group):
    if not isinstance(tag, str) or not isinstance(group, str):
        raise StubError("Pin: expected two string arguments (tag, group)")
    # The former single-string "group/member" form is gone; reject it, do not parse it.
    if "/" in tag or "/" in group:
        raise StubError(
            "Pin: tags and groups cannot contain '/'; use Pin(tag, group), not "
            "Pin(\"group/member\")"
        )
    if not group:
        _action(["proxy", "unpin"] if not tag else ["proxy", "pin", tag])
        return
    if tag:
        _action(["proxy", "pin", tag, "--in", group])
    else:
        _action(["proxy", "unpin", "--in", group])


def _set_mode(mode):
    if mode not in MODES:
        raise StubError("SetMode: expected one of " + ", ".join(MODES))
    _action(["proxy", "mode", mode])


def _set_tun(enabled):
    _action(["proxy", "tun", "on" if enabled else "off"])


def _set_proxy(enabled):
    _action(["proxy", "on" if enabled else "off"])


def _set_zapret(enabled):
    _action(["zapret", "on" if enabled else "off"])


class Server:
    """The cached snapshots the bus exposes and the refresh loop maintains."""

    def __init__(self, include_tun=True):
        self.include_tun = include_tun
        self.status_json = "{}"
        self.outbounds_json = "{}"
        self.status = None
        self.outbounds = None
        self.capabilities = []
        self.connection = None
        self._last_emit = 0.0
        self._last_refresh = 0.0

    def _maybe_refresh(self):
        if time.monotonic() - self._last_refresh >= 1.0:
            self.refresh()

    def refresh(self):
        self._last_refresh = time.monotonic()
        status = _status_payload()
        outbounds = _outbounds_payload(self.include_tun)
        capabilities = _capabilities(self.include_tun)
        capabilities_changed = capabilities != self.capabilities

        changed = {}
        if _stable(status) != _stable(self.status):
            self.status = status
            self.status_json = json.dumps(status)
            changed["StatusJson"] = self.status_json
        if _stable(outbounds) != _stable(self.outbounds):
            self.outbounds = outbounds
            self.outbounds_json = json.dumps(outbounds)
            changed["OutboundsJson"] = self.outbounds_json
        if capabilities_changed:
            self.capabilities = capabilities

        if (changed or capabilities_changed) and self.connection is not None:
            now = time.monotonic()
            if now - self._last_emit >= 0.2:
                self._last_emit = now
                self._emit(changed, ["Capabilities"] if capabilities_changed else [])

    def _emit(self, changed, invalidated):
        assert Gio is not None and GLib is not None
        variants = {name: GLib.Variant("s", value) for name, value in changed.items()}
        self.connection.emit_signal(
            None,
            OBJECT_PATH,
            "org.freedesktop.DBus.Properties",
            "PropertiesChanged",
            GLib.Variant("(sa{sv}as)", (INTERFACE, variants, invalidated)),
        )

    def get_property(self, _connection, _sender, _path, _interface, name):
        assert GLib is not None
        if name == "SchemaVersion":
            return GLib.Variant("u", SCHEMA_VERSION)
        if name == "StatusJson":
            return GLib.Variant("s", self.status_json)
        if name == "OutboundsJson":
            return GLib.Variant("s", self.outbounds_json)
        if name == "Capabilities":
            return GLib.Variant("as", self.capabilities)
        raise KeyError(name)

    def method_call(
        self,
        connection,
        sender,
        _object_path,
        _interface_name,
        method_name,
        parameters,
        invocation,
    ):
        assert GLib is not None
        try:
            self._maybe_refresh()
            if method_name == "Status":
                invocation.return_value(GLib.Variant("(s)", (self.status_json,)))
            elif method_name == "Outbounds":
                invocation.return_value(GLib.Variant("(s)", (self.outbounds_json,)))
            elif method_name == "Test":
                tags = list(parameters.unpack()[0])
                invocation.return_value(GLib.Variant("(s)", (self._test(tags),)))
            elif method_name == "Pin":
                tag, group = parameters.unpack()
                _pin(tag, group)
                self.refresh()
                invocation.return_value(GLib.Variant("()", ()))
            elif method_name == "SetMode":
                _set_mode(parameters.unpack()[0])
                self.refresh()
                invocation.return_value(GLib.Variant("()", ()))
            elif method_name == "SetTun":
                _set_tun(bool(parameters.unpack()[0]))
                self.refresh()
                invocation.return_value(GLib.Variant("()", ()))
            elif method_name == "SetProxy":
                _set_proxy(bool(parameters.unpack()[0]))
                self.refresh()
                invocation.return_value(GLib.Variant("()", ()))
            elif method_name == "SetZapret":
                _set_zapret(bool(parameters.unpack()[0]))
                self.refresh()
                invocation.return_value(GLib.Variant("()", ()))
            else:
                invocation.return_dbus_error(
                    "org.freedesktop.DBus.Error.UnknownMethod",
                    f"no method {method_name}",
                )
        except StubError as exc:
            invocation.return_dbus_error(f"{INTERFACE}.Error.Failed", str(exc))
        except Exception as exc:  # a stub must answer, not take the bus down
            invocation.return_dbus_error(
                f"{INTERFACE}.Error.Failed",
                f"{type(exc).__name__}: {exc}",
            )

    def _test(self, tags):
        outbounds = self.outbounds or {}
        rows = outbounds.get("rows") or []
        groups = {
            row["tag"]
            for row in rows
            if isinstance(row, dict) and row.get("group") and row.get("tag")
        }
        if not tags:
            tags = [
                row["tag"]
                for row in rows
                if isinstance(row, dict) and not row.get("group") and row.get("tag")
            ]
        backend = outbounds.get("backend") or "none"
        inventories = outbounds.get("inventories") or {}
        inventory = inventories.get(backend) or inventories.get("socks") or {}
        url = inventory.get("url") if isinstance(inventory, dict) else None
        endpoints, _path = _read_endpoints(self.include_tun)
        timeout_ms = _test_timeout_ms()

        if endpoints is None:
            results = {
                tag: {"pingMs": None, "delayMs": None, "error": "endpoints-unavailable"}
                for tag in tags
            }
            source, degraded = "unavailable", True
        else:
            timeout = timeout_ms / 1000

            def one(tag):
                if tag in groups:
                    return tag, (None, "is-a-group")
                return tag, _ping(endpoints.get(tag), timeout)

            with ThreadPoolExecutor(max_workers=16) as pool:
                results = {
                    tag: {"pingMs": ping, "delayMs": None, "error": error}
                    for tag, (ping, error) in pool.map(one, tags)
                }
            source, degraded = "tcp-ping", False

        return json.dumps(
            {
                "schemaVersion": SCHEMA_VERSION,
                "generatedAt": _now(),
                "url": url,
                "timeoutMs": timeout_ms,
                "source": source,
                "degraded": degraded,
                "results": results,
            }
        )


def _load_gi():
    global Gio, GLib
    try:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import Gio as _Gio
        from gi.repository import GLib as _GLib
    except (ImportError, ValueError) as exc:
        raise SystemExit(
            "PyGObject is required for the D-Bus mode: "
            + str(exc)
            + "\nUse --print for the payloads without D-Bus."
        ) from exc
    Gio, GLib = _Gio, _GLib


def _serve(args, server):
    assert Gio is not None and GLib is not None
    bus_type = Gio.BusType.SYSTEM if args.bus == "system" else Gio.BusType.SESSION
    connection = Gio.bus_get_sync(bus_type, None)
    server.connection = connection

    node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML.format(interface=INTERFACE))
    interface = node.lookup_interface(INTERFACE)
    registration = connection.register_object(
        OBJECT_PATH,
        interface,
        server.method_call,
        server.get_property,
        None,
    )

    main_loop = GLib.MainLoop()

    def on_name_lost(_connection, _name):
        print(f"{BUS_NAME}: could not own the name on the {args.bus} bus", file=sys.stderr)
        main_loop.quit()

    Gio.bus_own_name_on_connection(
        connection,
        BUS_NAME,
        Gio.BusNameOwnerFlags.NONE,
        None,
        on_name_lost,
    )

    server.refresh()

    def tick():
        try:
            server.refresh()
        except Exception as exc:
            print(f"refresh failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return True

    GLib.timeout_add_seconds(max(args.interval, 1), tick)
    print(
        f"{BUS_NAME} on the {args.bus} bus, object {OBJECT_PATH}; "
        f"refreshing every {max(args.interval, 1)}s",
        file=sys.stderr,
    )
    try:
        main_loop.run()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            connection.unregister_object(registration)
        except Exception:
            pass


def main(argv=None):
    global BUS_NAME, INTERFACE, SCHEMA_VERSION
    parser = argparse.ArgumentParser(description="proxy-suite D-Bus stub (Noctalia smoke test)")
    parser.add_argument("--bus", choices=("system", "session"), default="session")
    parser.add_argument("--name", default=DEFAULT_BUS_NAME, help="bus name and interface, for a dev instance")
    parser.add_argument("--interval", type=int, default=5)
    parser.add_argument("--schema", type=int, default=1)
    parser.add_argument("--no-tun", action="store_true", help="do not read the TUN inventories")
    parser.add_argument("--print", action="store_true", help="print both payloads and exit")
    parser.add_argument("--check", action="store_true", help="report what the stub found")
    args = parser.parse_args(argv)
    BUS_NAME = args.name
    INTERFACE = args.name
    SCHEMA_VERSION = max(args.schema, 1)

    if args.print:
        print(
            json.dumps(
                {
                    "status": _status_payload(),
                    "outbounds": _outbounds_payload(not args.no_tun),
                },
                indent=2,
            )
        )
        return 0

    if args.check:
        print(json.dumps(
            {
                "proxyCtl": _ctl(),
                "proxyCtlFound": bool(shutil.which(_ctl()) or os.path.isabs(_ctl())),
                "runtimeDir": _runtime_dir(),
                "inventories": {
                    name: os.path.exists(os.path.join(_runtime_dir(), name, "outbounds.json"))
                    for name in ("proxy-suite-socks", "proxy-suite-tun", "proxy-suite-per-app-tun")
                },
                "endpoints": _read_endpoints(not args.no_tun)[1],
                "capabilities": _capabilities(not args.no_tun),
            },
            indent=2,
        ))
        return 0

    _load_gi()
    server = Server(include_tun=not args.no_tun)
    _serve(args, server)
    return 0


if __name__ == "__main__":
    sys.exit(main())
