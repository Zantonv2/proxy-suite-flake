"""Production D-Bus daemon for proxy-suite (docs/dbus-draft.md).

Serves the fixed interface io.github.FUFSoB.ProxySuite on the system bus (root) or
the session bus. The daemon owns only cached snapshots: StatusJson and
OutboundsJson come from proxy-ctl and the runtime inventories, Test is a direct probe
to the servers in outbound-endpoints.json, and the setters drive systemd. It never
talks to the Clash API, never forwards a proxy credential, and never lets a caller
supply a host or URL to dial.

Dependencies are deliberately small: Python 3 and dbus-next (pure Python). PyGObject
is not needed, so the daemon has no GLib/GTK closure.
"""

import argparse
import asyncio
import grp
import ipaddress
import json
import logging
import os
import pwd
import shutil
import socket
import ssl
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from dbus_next import (
    BusType,
    Message,
    MessageType,
    NameFlag,
    PropertyAccess,
    RequestNameReply,
)
from dbus_next.aio import MessageBus
from dbus_next.service import ServiceInterface, dbus_property, method

LOG = logging.getLogger("proxy-suite-dbus")

DEFAULT_BUS_NAME = "io.github.FUFSoB.ProxySuite"
INTERFACE = DEFAULT_BUS_NAME
DEFAULT_OBJECT_PATH = "/io/github/FUFSoB/ProxySuite"
SCHEMA_VERSION = 1

MODES = ("default", "whitelist", "blacklist", "all-proxy", "all-bypass")
SCOPE_ROUTING = "routing"
SCOPE_SERVICES = "services"
SCOPE_OUTBOUNDS = "outbounds"

INVENTORY_KEYS = (
    "tags",
    "sources",
    "pinned",
    "selection",
    "detours",
    "excluded",
    "disabled",
    "groups",
    "top",
    "priority",
    "url",
)
INVENTORY_NAMES = ("proxy-suite-socks", "proxy-suite-tun", "proxy-suite-per-app-tun")

# The org.freedesktop.DBus namespace, so every client already knows how to tell a bad
# argument from a permission refusal or an unconfigured target. The human-readable detail
# stays in the error body; a client must not have to match it.
ERROR_INVALID_ARGS = "org.freedesktop.DBus.Error.InvalidArgs"
ERROR_ACCESS_DENIED = "org.freedesktop.DBus.Error.AccessDenied"
ERROR_FAILED = "org.freedesktop.DBus.Error.Failed"
ERROR_UNAVAILABLE = "org.freedesktop.DBus.Error.Unavailable"

# A state-changing systemctl call may wait for a slow TUN stop. Fifteen seconds is the
# write budget the client should allow too (docs/dbus-draft.md, "Write timeout").
WRITE_TIMEOUT = 15.0
# One confirmation read after a successful write, short enough not to compound the wait.
CONFIRM_TIMEOUT = 3.0
# TestGroups runs proxy-ctl, which probes each member directly within its own per-server
# timeout; this is the hard stop above that, so a stuck backend still ends the call the
# panel is spinning on.
TEST_GROUPS_TIMEOUT = 30.0

# The marks proxy_model.outbound_rows() gives the front ends: pinned, selected, disabled.
MARK_PINNED = "★"
MARK_CURRENT = "▸"
MARK_DISABLED = "✕"

# dbus-next reads D-Bus signatures from the annotations. Constants keep both the
# decorator and ruff happy: the annotation is the signature string, not a Python type.
SIG_B = "b"
SIG_S = "s"
SIG_U = "u"
SIG_AS = "as"

# The ancillary units SetUnit may switch, each with the proxy-ctl verb that owns its
# start/stop (cmd_warp, and the `tg` toggle). The argv is built from this table and the
# boolean, never from the caller's string: no other unit is reachable.
UNIT_TOGGLES = {
    "tg-ws-proxy": "tg",
    "warp": "warp",
}

# The units a toggle writes, when a single stable name exists to read back. `warp` may
# own one unit per WARP device, which this daemon cannot enumerate (WARP_DEVICES lives in
# the proxy-ctl wrapper, not here), so it gets no confirmation read.
UNIT_CONFIRM = {
    "tg-ws-proxy": ("proxy-suite-tg-ws-proxy.service",),
}

METHOD_SIGNATURES = {
    "Status": "",
    "Outbounds": "",
    "Snapshot": "",
    "Test": "as",
    "TestGroups": "s",
    "Pin": "ss",
    "SetMode": "s",
    "SetTun": "b",
    "SetProxy": "b",
    "SetZapret": "b",
    "SetUnit": "sb",
    "AddSubscription": "s",
    "RefreshSubscription": "s",
    "TestSubscription": "s",
}


class InvalidArgs(Exception):
    """The caller's arguments cannot be honoured."""


class AccessDenied(Exception):
    """The caller is not allowed to make this call."""


class Failed(Exception):
    """systemd or proxy-ctl refused the action."""


class Unavailable(Exception):
    """The daemon is up, but the proxy or the manager it needs is not."""


# --- small helpers -----------------------------------------------------------


def now() -> str:
    """UTC RFC 3339, second precision, as the contract says."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _string(value: Any) -> str:
    """A JSON field as a string, empty when the producer sent another type."""
    return value if isinstance(value, str) else ""


def stable(payload: Any) -> Any:
    """The payload without generatedAt, for PropertiesChanged change detection."""
    if isinstance(payload, dict):
        return {key: value for key, value in payload.items() if key != "generatedAt"}
    return payload


def decode_json(text: str) -> Any:
    """Decode JSON, and decode again when a wrapper quoted the document.

    proxy-ctl status --tab outbounds prints an array. A future or local wrapper may
    hand the same document back as a JSON string; accepting both keeps the D-Bus
    payload stable. Three passes is the whole allowance.
    """
    value: Any = text
    for _ in range(3):
        if not isinstance(value, str):
            break
        value = json.loads(value)
    return value


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = _env(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(value, maximum))


def _json_env(name: str) -> Any:
    raw = _env(name)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _run(argv: list[str], timeout: float = 60.0) -> tuple[str | None, str | None]:
    """(stdout, error) of a command. error is None on exit 0."""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ.copy(),
        )
    except FileNotFoundError:
        return None, f"{argv[0]} was not found"
    except subprocess.TimeoutExpired:
        return None, f"{argv[0]} timed out"
    except OSError as exc:
        return None, f"{argv[0]} could not run: {exc}"
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        return None, message or f"{argv[0]} exited {proc.returncode}"
    return proc.stdout, None


def _run_status(argv: list[str], timeout: float = 60.0) -> tuple[int, str, str]:
    """(returncode, stdout, stderr) for probes where a non-zero code is data."""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ.copy(),
        )
    except FileNotFoundError:
        return 127, "", f"{argv[0]} was not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} timed out"
    except OSError as exc:
        return 126, "", f"{argv[0]} could not run: {exc}"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


# --- configuration -----------------------------------------------------------


@dataclass(frozen=True)
class Config:
    bus: str = "system"
    bus_name: str = DEFAULT_BUS_NAME
    object_path: str = DEFAULT_OBJECT_PATH
    schema_version: int = SCHEMA_VERSION
    refresh_interval: int = 5
    test_timeout_ms: int = 3000
    include_tun: bool = True
    runtime_dir: str = "/run"
    # The persistent half: the last-good route mode lives here (read_route_mode fallback).
    state_dir: str = "/var/lib/proxy-suite"
    # proxy.tproxy.proxyMark: Test marks its probe sockets with it so a local TProxy/AWG/WARP
    # rule keeps the probe out of the proxy. 0: leave the sockets unmarked (and say so).
    proxy_mark: int = 0
    proxy_ctl: str = "proxy-ctl"
    systemctl: str = "systemctl"
    service_manager: str = "systemd"
    # ((group, (scope, ...)), ...). An empty scope tuple means every scope.
    user_control: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def session(self) -> bool:
        return self.bus == "session"


def user_control_pairs(raw: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Validate PROXY_SUITE_DBUS_USER_CONTROL: [{"name": ..., "scopes": [...]}]."""
    if not isinstance(raw, list):
        return ()
    pairs: list[tuple[str, tuple[str, ...]]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        scopes = entry.get("scopes")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
            scopes = []
        pairs.append((name, tuple(scopes)))
    return tuple(pairs)


def config_from_args(args: argparse.Namespace) -> Config:
    raw_user_control = _json_env("PROXY_SUITE_DBUS_USER_CONTROL")
    return Config(
        bus=args.bus,
        bus_name=args.name,
        object_path=args.object_path,
        schema_version=max(1, args.schema),
        refresh_interval=max(1, args.interval),
        test_timeout_ms=max(100, min(args.timeout_ms, 120000)),
        include_tun=not args.no_tun,
        runtime_dir=args.runtime_dir,
        # A systemd specifier ("%S") is not expanded in an environment value; the daemon
        # only needs a readable path, so fall back to the NixOS default.
        state_dir=(
            args.state_dir
            if args.state_dir and "%" not in args.state_dir
            else "/var/lib/proxy-suite"
        ),
        proxy_mark=max(0, args.proxy_mark),
        proxy_ctl=args.proxy_ctl,
        systemctl=args.systemctl,
        service_manager=args.service_manager,
        user_control=user_control_pairs(raw_user_control),
    )


# --- data sources ------------------------------------------------------------


def proxy_ctl_path(config: Config) -> str | None:
    candidate = config.proxy_ctl
    if os.path.isabs(candidate):
        return candidate if os.access(candidate, os.X_OK) else None
    return shutil.which(candidate)


def systemctl_path(config: Config) -> str | None:
    candidate = config.systemctl
    if os.path.isabs(candidate):
        return candidate if os.access(candidate, os.X_OK) else None
    return shutil.which(candidate)


def run_proxy_ctl(
    config: Config, args: list[str], timeout: float = 60.0
) -> tuple[str | None, str | None]:
    path = proxy_ctl_path(config)
    if path is None:
        return None, "proxy-ctl is not available"
    return _run([path, *args], timeout=timeout)


def _manager_argv(config: Config, args: list[str]) -> list[str]:
    if config.service_manager == "supervisor":
        raise Unavailable("this host is managed by proxy-suitectl, not systemd")
    path = systemctl_path(config)
    if path is None:
        raise Unavailable("systemctl is not available")
    prefix = [path]
    if config.service_manager == "systemd-user":
        prefix.append("--user")
    return [*prefix, *args]


def run_systemctl(config: Config, args: list[str], timeout: float = 60.0) -> tuple[int, str, str]:
    return _run_status(_manager_argv(config, args), timeout=timeout)


def unit_exists(config: Config, unit: str, timeout: float = WRITE_TIMEOUT) -> bool:
    code, out, _ = run_systemctl(
        config, ["show", "--property=LoadState", "--value", unit], timeout=timeout
    )
    return code == 0 and out.strip() not in ("", "not-found")


def unit_active(config: Config, unit: str, timeout: float = WRITE_TIMEOUT) -> bool:
    code, _, _ = run_systemctl(config, ["is-active", "--quiet", unit], timeout=timeout)
    return code == 0


def _path(config: Config, name: str) -> str:
    return os.path.join(config.runtime_dir, name)


def read_inventory(config: Config, name: str) -> dict[str, Any] | None:
    path = os.path.join(_path(config, name), "outbounds.json")
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return sanitize_inventory(value)


def read_endpoints(config: Config) -> tuple[dict[str, Any] | None, str | None]:
    """(endpoints, path) from the first runtime directory that has them."""
    names = ["proxy-suite-socks"]
    if config.include_tun:
        names.extend(["proxy-suite-tun", "proxy-suite-per-app-tun"])
    for name in names:
        path = os.path.join(_path(config, name), "outbound-endpoints.json")
        try:
            with open(path, encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(value, dict):
            return value, path
    return None, None


def read_route_mode(config: Config) -> str:
    # /run first, then the last-good mode proxy-suite-route-mode@ keeps under /var/lib for
    # after a reboot (the same fallback proxy-ctl uses).
    for path in (
        os.path.join(_path(config, "proxy-suite"), "route-mode"),
        os.path.join(config.state_dir, "route-mode"),
    ):
        try:
            with open(path, encoding="utf-8") as handle:
                mode = handle.read().strip()
        except OSError:
            continue
        if mode in MODES:
            return mode
    return ""


def _as_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _as_string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items() if isinstance(item, str)}


def sanitize_inventory(value: Any) -> dict[str, Any] | None:
    """Keep only the documented inventory keys, so no secret can ride along.

    The start scripts already write only tags, sources, groups, the pin and the test
    URL. Whitelisting is a second fence: an inventory edited by hand, or a future
    writer, cannot turn Status/Outbounds into a secret leak.
    """
    if not isinstance(value, dict):
        return None
    result: dict[str, Any] = {}
    for key in INVENTORY_KEYS:
        if key not in value:
            continue
        item = value[key]
        if key in ("tags", "excluded", "disabled", "top"):
            result[key] = _as_string_list(item)
        elif key in ("sources", "detours"):
            result[key] = _as_string_map(item)
        elif key in ("pinned", "selection", "url"):
            if isinstance(item, str):
                result[key] = item
        elif key == "priority":
            if isinstance(item, dict):
                result[key] = {
                    str(tag): number
                    for tag, number in item.items()
                    if isinstance(number, int) and not isinstance(number, bool)
                }
        elif key == "groups":
            if isinstance(item, dict):
                groups: dict[str, Any] = {}
                for tag, group in item.items():
                    if not isinstance(tag, str) or not isinstance(group, dict):
                        continue
                    clean: dict[str, Any] = {}
                    if isinstance(group.get("strategy"), str):
                        clean["strategy"] = group["strategy"]
                    if isinstance(group.get("pinned"), str):
                        clean["pinned"] = group["pinned"]
                    if isinstance(group.get("members"), list):
                        clean["members"] = _as_string_list(group["members"])
                    if isinstance(group.get("runtime"), bool):
                        clean["runtime"] = group["runtime"]
                    groups[tag] = clean
                result[key] = groups
    return result


# --- payloads ----------------------------------------------------------------


def normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep each row's machine fields typed, whatever proxy-ctl version answered.

    Older proxy-ctl rows carry no "now": the group's selected member tag is then unknown,
    not something the daemon can recompute from marks.
    """
    if not isinstance(rows, list):
        return rows
    for row in rows:
        if not isinstance(row, dict):
            continue
        now = row.get("now")
        row["now"] = now if isinstance(now, str) else ""
    return rows


def mark_rows(
    rows: list[dict[str, Any]], inventory: dict[str, Any], status: Any
) -> list[dict[str, Any]]:
    """Fill each row's mark and pinned/current booleans from the inventory and Status.

    proxy-ctl already marks the rows it produces, but a fallback row set, an older
    proxy-ctl or a Clash API that cannot answer left `mark` empty. The D-Bus payload is
    the contract, so the daemon recomputes the three states proxy_model defines:
    ★ pinned, ▸ selected (current) and ✕ disabled.
    """
    if not isinstance(rows, list):
        return rows
    groups = inventory.get("groups") or {}
    disabled = set(inventory.get("disabled") or [])
    pinned = status.get("pinnedTag") if isinstance(status, dict) else ""
    current = status.get("currentTag") if isinstance(status, dict) else ""
    pinned = pinned if isinstance(pinned, str) else ""
    current = current if isinstance(current, str) else ""
    if not pinned:
        pinned = str(inventory.get("pinned") or "")
    current_marked = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        tag = row.get("tag")
        parent = row.get("parent") or ""
        group = groups.get(parent) if parent else None
        # A member is pinned by its group; a top-level row by the top-level pin. A
        # top-level pin that names a member is the CLI's old spelling, and is not a
        # group pin: the group's own `pinned` is authoritative inside a group.
        if parent:
            pinned_here = isinstance(group, dict) and tag == str(group.get("pinned") or "")
        else:
            pinned_here = bool(pinned) and tag == pinned
        # One selected server, one current row: a duplicate row set must not paint the
        # same tag current more than once.
        current_here = bool(current) and tag == current and not current_marked
        if current_here:
            current_marked = True
        disabled_here = tag in disabled or row.get("disabled") is True
        row["pinned"] = bool(pinned_here)
        row["current"] = bool(current_here)
        row["disabled"] = bool(disabled_here)
        if pinned_here:
            row["mark"] = MARK_PINNED
        elif current_here:
            row["mark"] = MARK_CURRENT
        elif disabled_here:
            row["mark"] = MARK_DISABLED
        else:
            row["mark"] = ""
    return rows


def structured_status(status: Any) -> Any:
    """Keep the Status JSON's machine fields typed, whatever proxy-ctl version answered.

    `outbound` remains the human display sentence. pinnedTag/currentTag/currentGroup are
    the raw fields; zapret.learned is an integer, and learnedText keeps the display form.
    """
    if not isinstance(status, dict):
        return status
    for key in ("pinnedTag", "currentTag", "currentGroup"):
        value = status.get(key)
        status[key] = value if isinstance(value, str) else ""
    zapret = status.get("zapret")
    if isinstance(zapret, dict):
        learned = zapret.get("learned")
        if isinstance(learned, bool):
            learned = int(learned)
        elif isinstance(learned, str):
            try:
                learned = int(learned.strip())
            except ValueError:
                learned = 0
        elif not isinstance(learned, int):
            learned = 0
        zapret["learned"] = learned
        if not isinstance(zapret.get("learnedText"), str):
            zapret["learnedText"] = str(learned) + " learned" if learned else ""
    return status


def fallback_rows(inventory: dict[str, Any]) -> list[dict[str, Any]]:
    """Minimal Outbounds rows from an inventory when proxy-ctl cannot answer.

    Each tag is shown once (under the first group that holds it), and a member no longer
    in the inventory's tags is left out: one selected server must not appear as several
    current rows, and a removed subscription entry must not survive as a phantom.
    """
    groups = inventory.get("groups") or {}
    pinned = inventory.get("pinned") or ""
    sources = inventory.get("sources") or {}
    disabled = set(inventory.get("disabled") or [])
    tags = inventory.get("tags") or []
    known = {str(t) for t in tags} | {str(g) for g in groups} if tags else None
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def walk(tag: str, depth: int, parent: str, path: tuple[str, ...]) -> None:
        if tag in seen:
            return
        seen.add(tag)
        group = groups.get(tag)
        if isinstance(group, dict):
            chosen = group.get("pinned") or ""
            source = "group: " + str(group.get("strategy") or "failover")
        else:
            chosen = pinned if not parent else ""
            source = str(sources.get(tag) or "-")
        pinned_here = tag == chosen if parent else bool(pinned) and tag == pinned
        rows.append(
            {
                "key": "/".join([*path, tag]),
                "tag": tag,
                "name": "  " * depth + tag,
                "depth": depth,
                "parent": parent,
                "group": isinstance(group, dict),
                "mark": (
                    MARK_PINNED
                    if pinned_here
                    else MARK_DISABLED if tag in disabled else ""
                ),
                "pinned": bool(pinned_here),
                "current": False,
                "source": source,
                "notes": "disabled" if tag in disabled else "",
                "reputation": "-",
                "runtime": False,
                "disabled": tag in disabled,
                "now": "",
            }
        )
        if not isinstance(group, dict) or tag in path:
            return
        for member in group.get("members") or []:
            member = str(member) if isinstance(member, str) else ""
            if member and (known is None or member in known):
                walk(member, depth + 1, tag, (*path, tag))

    for raw in inventory.get("top") or tags:
        tag = str(raw) if isinstance(raw, str) else ""
        if not tag or (known is not None and tag not in known):
            continue
        walk(tag, 0, "", ())
    return rows


def read_start_errors(config: Config) -> list[dict[str, str]]:
    """Warnings a start script left when it refused a config (start-errors.json).

    The route-mode switch and every restart read this: an empty group is a build error,
    never a silent "block", and Status carries the reason to the front ends.
    """
    result: list[dict[str, str]] = []
    names = ["proxy-suite-socks"]
    if config.include_tun:
        names.extend(["proxy-suite-tun", "proxy-suite-per-app-tun"])
    for name in names:
        if name not in INVENTORY_NAMES and name != "proxy-suite-socks":
            continue
        path = os.path.join(_path(config, name), "start-errors.json")
        try:
            with open(path, encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        for level, key in (("error", "errors"), ("warning", "warnings")):
            messages = value.get(key)
            if not isinstance(messages, list):
                continue
            for message in messages:
                if isinstance(message, str) and message:
                    result.append({"source": name, "level": level, "message": message})
    return result


def build_status(config: Config) -> dict[str, Any]:
    out, error = run_proxy_ctl(config, ["status", "--json"])
    status: Any = None
    if out:
        try:
            status = structured_status(decode_json(out))
        except ValueError:
            error = error or "proxy-ctl status --json returned invalid JSON"
    elif error is None:
        error = "proxy-ctl status --json returned no output"
    payload: dict[str, Any] = {
        "schemaVersion": config.schema_version,
        "generatedAt": now(),
        "source": {"command": "proxy-ctl status --json"},
        "status": status,
    }
    if error is not None:
        payload["error"] = error
    if start_warnings := read_start_errors(config):
        payload["warnings"] = start_warnings
    return payload


def _status_flag(status: Any, key: str, flag: str = "active") -> bool:
    if not isinstance(status, dict):
        return False
    section = status.get(key)
    return bool(isinstance(section, dict) and section.get(flag) is True)


def _inventory_url(inventories: dict[str, Any], backend: str) -> str | None:
    inventory = inventories.get(backend)
    if not isinstance(inventory, dict):
        inventory = inventories.get("socks")
    if isinstance(inventory, dict) and isinstance(inventory.get("url"), str):
        return inventory["url"]
    return None


def build_outbounds(config: Config, status: Any = None) -> dict[str, Any]:
    out, error = run_proxy_ctl(config, ["status", "--tab", "outbounds"])
    rows: list[dict[str, Any]] = []
    summary = ""
    if out:
        try:
            parsed = decode_json(out)
        except ValueError:
            parsed = None
        if isinstance(parsed, list) and len(parsed) == 2:
            rows = parsed[0] if isinstance(parsed[0], list) else []
            summary = parsed[1] if isinstance(parsed[1], str) else ""
        elif isinstance(parsed, dict):
            rows = parsed.get("rows") if isinstance(parsed.get("rows"), list) else []
            summary = parsed.get("summary") if isinstance(parsed.get("summary"), str) else ""
        elif error is None:
            error = "proxy-ctl status --tab outbounds returned an unexpected shape"
    elif error is None:
        error = "proxy-ctl status --tab outbounds returned no output"

    socks = read_inventory(config, "proxy-suite-socks")
    tun = read_inventory(config, "proxy-suite-tun") if config.include_tun else None
    per_app = read_inventory(config, "proxy-suite-per-app-tun") if config.include_tun else None

    socks_up = _status_flag(status, "proxy")
    tun_up = _status_flag(status, "tun")
    if socks_up:
        backend = "socks"
    elif tun_up:
        backend = "tun"
    elif socks is not None:
        backend = "socks"
    elif tun is not None:
        backend = "tun"
    else:
        backend = "none"

    chosen = tun if backend == "tun" else socks if backend == "socks" else None
    if not rows and chosen is not None:
        rows = fallback_rows(chosen)
        summary = summary or ("TUN inventory (no socks backend)" if backend == "tun" else "")
    if chosen is not None:
        rows = mark_rows(rows, chosen, status)
    rows = normalize_rows(rows)

    payload: dict[str, Any] = {
        "schemaVersion": config.schema_version,
        "generatedAt": now(),
        "backend": backend,
        "rows": rows,
        "summary": summary,
        "inventories": {"socks": socks, "tun": tun, "perAppTun": per_app},
    }
    if error is not None:
        payload["error"] = error
    return payload


# Snapshot's rows carry only the fields a front end renders, so one decode fits a panel's
# CPU budget: key, tag, name, parent, group, mark, now, delay, disabled, current.
# Outbounds() keeps the full rows (ancestors, depth, source, notes, reputation, runtime,
# parent_runtime, pinned) for callers that need them; Snapshot exposes no field Outbounds
# does not (build_snapshot projects Outbounds' own rows; nothing new is read).
COMPACT_ROW_FIELDS = (
    "key",
    "tag",
    "name",
    "parent",
    "group",
    "mark",
    "now",
    "delay",
    "disabled",
    "current",
)


def compact_outbound_row(row: dict[str, Any]) -> dict[str, Any]:
    """One Outbounds row reduced to COMPACT_ROW_FIELDS, typed like the full row."""
    delay = row.get("delay")
    return {
        "key": _string(row.get("key")),
        "tag": _string(row.get("tag")),
        "name": _string(row.get("name")),
        "parent": _string(row.get("parent")),
        "group": row.get("group") is True,
        "mark": _string(row.get("mark")),
        "now": _string(row.get("now")),
        "delay": delay if isinstance(delay, int) and not isinstance(delay, bool) else None,
        "disabled": row.get("disabled") is True,
        "current": row.get("current") is True,
    }


def compact_outbound_rows(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    return [compact_outbound_row(row) for row in rows if isinstance(row, dict)]


def build_snapshot(
    config: Config, status: Any, outbounds: Any, capabilities: list[str]
) -> dict[str, Any]:
    """One object a front end decodes once: status, capabilities and compact rows.

    `status` is the same document Status() returns, so no Status field is lost here.
    `outbounds` keeps the group/member structure (key, parent, group, name), the
    backend/summary and the socks/tun inventories a front end reads for group pins and
    order. `inventories.perAppTun` stays on Outbounds(): no panel renders it, and it
    would repeat the same tags/sources a second time.
    """
    source = outbounds if isinstance(outbounds, dict) else {}
    inventories = source.get("inventories")
    if not isinstance(inventories, dict):
        inventories = {}
    compact: dict[str, Any] = {
        "backend": _string(source.get("backend")) or "none",
        "summary": _string(source.get("summary")),
        "rows": compact_outbound_rows(source.get("rows")),
        "inventories": {
            "socks": inventories.get("socks"),
            "tun": inventories.get("tun"),
        },
    }
    error = source.get("error")
    if isinstance(error, str):
        compact["error"] = error
    return {
        "schemaVersion": config.schema_version,
        "capabilities": list(capabilities),
        "status": status,
        "outbounds": compact,
    }


def build_capabilities(config: Config) -> list[str]:
    caps = ["status", "outbounds"]
    if proxy_ctl_path(config) is not None:
        caps.extend(["pin", "units", "test"])
    if config.service_manager != "supervisor" and systemctl_path(config) is not None:
        caps.extend(["mode", "tun", "proxy", "zapret"])
    if read_endpoints(config)[0] is not None:
        caps.append("test-ping")
    return sorted(set(caps))


# --- Test: direct probe (never through the proxy) ----------------------------
#
# A TCP handshake first; where the port speaks TLS, a TLS handshake, a round trip a plain
# connect does not show. The socket carries proxy.tproxy.proxyMark (root only) so a local
# TProxy/AWG/WARP rule keeps it out of the proxy; an unmarked probe is reported as such,
# never passed off as direct.

SUSPECT_PING_MS = 10
TLS_PROBE_PORTS = frozenset({443, 8443, 2053, 2083, 2087, 2096, 8843, 9443})


def _ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _private_host(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


def ping_endpoint(endpoint: Any, timeout: float, mark: int = 0) -> dict[str, Any]:
    """Direct probe of one endpoint -> {pingMs, rawMs, method, suspect, marked, error}.

    A TCP handshake, then a TLS handshake on a TLS port. pingMs is None for a failure or a
    suspect reading; rawMs keeps the measured value then. A failure is never 0. A public
    reading of SUSPECT_PING_MS or less cannot be real: it is flagged suspect and pingMs stays
    None so it is not shown as a healthy (green) latency. A TLS port that does not complete
    TLS keeps its TCP figure (method "tcp"): the server is still reachable.
    """
    result: dict[str, Any] = {
        "pingMs": None,
        "rawMs": None,
        "method": "",
        "suspect": False,
        "marked": False,
        "error": None,
    }
    if not isinstance(endpoint, dict):
        result["error"] = "no-endpoint"
        return result
    if endpoint.get("network") == "udp":
        result.update(method="udp", error="udp")
        return result
    server = endpoint.get("server")
    port = endpoint.get("port")
    if not isinstance(server, str) or not server or not isinstance(port, int):
        result["error"] = "no-endpoint"
        return result
    try:
        family, kind, proto, _, addr = socket.getaddrinfo(
            server, port, type=socket.SOCK_STREAM
        )[0]
    except (OSError, UnicodeError, TypeError):
        result["error"] = "no-dns"
        return result
    sock = socket.socket(family, kind, proto)
    sock.settimeout(timeout)
    marked = False
    if mark > 0 and hasattr(socket, "SO_MARK"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, mark)
            marked = True
        except OSError:
            marked = False
    result["marked"] = marked
    start = time.monotonic()
    try:
        sock.connect(addr)
    except TimeoutError:
        sock.close()
        result["error"] = "timeout"
        return result
    except ConnectionRefusedError:
        sock.close()
        result["error"] = "refused"
        return result
    except OSError:
        sock.close()
        result["error"] = "failed"
        return result
    # 1 ms is the floor for a real measurement: 0 is reserved for "not known"/failure, so
    # it can never be shown as a healthy (green) latency.
    method, ms = "tcp", max(1, round((time.monotonic() - start) * 1000))
    if port in TLS_PROBE_PORTS:
        try:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            tls = context.wrap_socket(
                sock, server_hostname=None if _ip_literal(server) else server
            )
            tls.settimeout(timeout)
            method, ms = "tls", max(1, round((time.monotonic() - start) * 1000))
            tls.close()
        except (ssl.SSLError, OSError):
            # Not a TLS listener: keep the TCP figure, the server is still reachable.
            try:
                sock.close()
            except OSError:
                pass
    else:
        sock.close()
    suspect = 0 < ms <= SUSPECT_PING_MS and not _private_host(addr[0])
    result.update(method=method, rawMs=ms, suspect=suspect, pingMs=None if suspect else ms)
    return result


def build_test(
    config: Config,
    tags: Iterable[str],
    rows: list[dict[str, Any]],
    inventories: dict[str, Any],
    backend: str = "none",
) -> dict[str, Any]:
    groups = {
        str(row.get("tag"))
        for row in rows
        if isinstance(row, dict) and row.get("group") and row.get("tag")
    }
    requested = [tag for tag in tags if isinstance(tag, str)]
    if not requested:
        requested = [
            str(row.get("tag"))
            for row in rows
            if isinstance(row, dict)
            and not row.get("group")
            and row.get("tag")
            and row.get("tag") != "block"
        ]
    endpoints, _path = read_endpoints(config)
    timeout_ms = config.test_timeout_ms
    if endpoints is None:
        results = {
            tag: {
                "pingMs": None,
                "rawMs": None,
                "method": "",
                "suspect": False,
                "marked": False,
                "delayMs": None,
                "error": "endpoints-unavailable",
            }
            for tag in requested
        }
        source, degraded = "unavailable", True
    else:
        timeout = timeout_ms / 1000.0

        def one(tag: str) -> tuple[str, dict[str, Any]]:
            if tag in groups:
                return tag, {
                    "pingMs": None,
                    "rawMs": None,
                    "method": "",
                    "suspect": False,
                    "marked": False,
                    "error": "is-a-group",
                }
            return tag, ping_endpoint(endpoints.get(tag), timeout, config.proxy_mark)

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = {
                tag: {**probe, "delayMs": None}
                for tag, probe in pool.map(one, requested)
            }
        source, degraded = "direct-probe", False
    return {
        "schemaVersion": config.schema_version,
        "generatedAt": now(),
        "url": _inventory_url(inventories, backend),
        "timeoutMs": timeout_ms,
        "source": source,
        "degraded": degraded,
        "results": results,
    }


# --- actions -----------------------------------------------------------------


def pin_argv(tag: str, group: str) -> list[str]:
    """The proxy-ctl argv Pin(tag, group) means; the old slash form is rejected."""
    if not isinstance(tag, str) or not isinstance(group, str):
        raise InvalidArgs("Pin expects two strings: tag and group")
    if "/" in tag or "/" in group:
        raise InvalidArgs(
            "Pin: tags and groups cannot contain '/'; use Pin(tag, group), not Pin(\"group/member\")"
        )
    if not group:
        return ["proxy", "unpin"] if not tag else ["proxy", "pin", tag]
    if not tag:
        return ["proxy", "unpin", "--in", group]
    return ["proxy", "pin", tag, "--in", group]


def resolve_pin_group(config: Config, group: str) -> str:
    """The group Pin actually writes to; "" when the running backend has no such group.

    The home/whitelist/auto autogroups are gone, but a front end from an older generation
    may still name one. The server the caller picked is what matters: a stale group name
    resolves to the top-level pin instead of refusing the select and leaving pinnedTag and
    currentTag empty. An empty group is already a top-level pin.
    """
    if not group:
        return ""
    inventory = read_inventory(config, "proxy-suite-socks")
    if inventory is None:
        # Nothing to check against: a group the script cannot name would be a refusal, and
        # the top-level pin is the direct server select this call means.
        return ""
    return group if group in (inventory.get("groups") or {}) else ""


def validate_pin(config: Config, tag: str, group: str) -> None:
    """Unknown members and tags are the caller's mistake, not a backend failure.

    The inventory is the same one the pin script checks; when it is absent (no socks
    backend has run yet) the script stays authoritative and its error is a Failed.
    A group that is absent is resolved by resolve_pin_group before this runs.
    """
    if "/" in tag or "/" in group:
        return  # pin_argv rejects the grammar with InvalidArgs.
    inventory = read_inventory(config, "proxy-suite-socks")
    if inventory is None:
        return
    groups = inventory.get("groups") or {}
    tags = set(inventory.get("tags") or []) | set(inventory.get("top") or [])
    if group:
        if tag and tag not in (groups[group].get("members") or []):
            raise InvalidArgs(f"'{tag}' is not a member of group '{group}'")
    elif tag and tag not in tags and tag not in groups:
        raise InvalidArgs(f"unknown outbound '{tag}'")


def pin_sync(config: Config, tag: str, group: str) -> None:
    # A removed autogroup ("auto", "home" from an older generation) must still select the
    # server the caller named: resolve it to the top-level pin, never refuse it.
    group = resolve_pin_group(config, group)
    validate_pin(config, tag, group)
    argv = pin_argv(tag, group)
    _out, error = run_proxy_ctl(config, argv, timeout=WRITE_TIMEOUT)
    if error is not None:
        lowered = error.lower()
        if "not available" in lowered:
            raise Unavailable(error)
        # A race with a restart, or an older inventory: keep the typed answer the
        # caller would have got from validate_pin.
        if any(word in lowered for word in ("unknown group", "not in group", "unknown outbound")):
            raise InvalidArgs(error)
        raise Failed(error)


def validate_test_scope(config: Config, scope: str) -> str:
    """The proxy-ctl scope TestGroups passes on: "all" or one known group tag.

    The groups come from the same inventory Pin validates against. No groups at all is
    not a bad argument but a missing thing to test: the proxy is not running.
    """
    if not isinstance(scope, str):
        raise InvalidArgs("TestGroups expects one scope string")
    inventory = read_inventory(config, "proxy-suite-socks")
    groups = (inventory or {}).get("groups") or {}
    if not groups:
        raise Unavailable("no outbound groups are available; is the proxy running?")
    scope = scope.strip()
    if scope in ("", "all"):
        return "all"
    if scope not in groups:
        raise InvalidArgs(
            f"unknown group '{scope}'; valid groups: {', '.join(sorted(groups))}"
        )
    return scope


def test_groups_sync(config: Config, scope: str) -> int:
    """Run `proxy groups test <scope> --json`; the reply says how many members it tested."""
    argv = ["proxy", "groups", "test", validate_test_scope(config, scope), "--json"]
    out, error = run_proxy_ctl(config, argv, timeout=TEST_GROUPS_TIMEOUT)
    if error is not None:
        lowered = error.lower()
        if "is not available" in lowered or "are available" in lowered:
            raise Unavailable(error)
        if "unknown group" in lowered:
            raise InvalidArgs(error)
        raise Failed(error)
    payload = decode_json(out or "")
    tested = payload.get("tested") if isinstance(payload, dict) else None
    if not isinstance(tested, int) or isinstance(tested, bool) or tested < 0:
        raise Failed("proxy-ctl did not say how many members it tested")
    return tested


SUBSCRIPTION_ADD_TIMEOUT = 120.0
SUBSCRIPTION_TEST_TIMEOUT = 120.0


def _validate_subscription_tag(tag: str) -> str:
    if not isinstance(tag, str) or not tag.strip():
        raise InvalidArgs("a subscription tag is required")
    tag = tag.strip()
    if len(tag) > 128 or "/" in tag or tag in (".", "..") or any(c.isspace() for c in tag):
        raise InvalidArgs(f"invalid subscription tag '{tag}'")
    return tag


def add_subscription_sync(config: Config, url: str) -> str:
    """Add a runtime subscription through proxy-ctl and return the tag it got."""
    if not isinstance(url, str) or not url.strip():
        raise InvalidArgs("a subscription URL is required")
    url = url.strip()
    if url.startswith("-"):
        raise InvalidArgs("a subscription URL cannot start with '-'")
    out, error = run_proxy_ctl(
        config, ["proxy", "subs", "add", "--json", url], timeout=SUBSCRIPTION_ADD_TIMEOUT
    )
    if error is not None:
        lowered = error.lower()
        if "must be an https://" in lowered or "already exists" in lowered or "declared" in lowered:
            raise InvalidArgs(error)
        raise Failed(error)
    # --json prints one object, but a wrapper or systemctl may add a line: take the last
    # JSON object that names a tag instead of failing on stray output.
    tag = None
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict) and isinstance(candidate.get("tag"), str):
            tag = candidate["tag"]
            break
    if not isinstance(tag, str) or not tag:
        raise Failed("proxy-ctl added the subscription but did not name its tag")
    return tag


def refresh_subscription_sync(config: Config, tag: str) -> None:
    tag = _validate_subscription_tag(tag)
    _out, error = run_proxy_ctl(
        config, ["proxy", "subs", "refresh", tag], timeout=SUBSCRIPTION_ADD_TIMEOUT
    )
    if error is not None:
        lowered = error.lower()
        if "no subscription named" in lowered or "invalid subscription tag" in lowered:
            raise InvalidArgs(error)
        if "not enabled" in lowered:
            raise Unavailable(error)
        raise Failed(error)


def test_subscription_sync(config: Config, tag: str) -> str:
    """Fetch one subscription into a temp cache and return the JSON verdict."""
    tag = _validate_subscription_tag(tag)
    out, error = run_proxy_ctl(
        config, ["proxy", "subs", "test", tag], timeout=SUBSCRIPTION_TEST_TIMEOUT
    )
    if error is not None:
        lowered = error.lower()
        if "no subscription named" in lowered or "invalid subscription tag" in lowered:
            raise InvalidArgs(error)
        if "not available" in lowered or "not enabled" in lowered:
            raise Unavailable(error)
        raise Failed(error)
    payload = decode_json(out or "")
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        raise Failed("proxy-ctl returned no subscription test result")
    return json.dumps(payload, ensure_ascii=False)


def _set_unit_sync(config: Config, unit: str, enabled: bool) -> bool:
    """Write the unit state; True when systemctl was actually called."""
    if enabled:
        if unit_active(config, unit):
            return False
        if not unit_exists(config, unit):
            raise Unavailable(f"{unit} is not enabled in this configuration")
        code, _, err = run_systemctl(config, ["start", unit], timeout=WRITE_TIMEOUT)
        if code != 0:
            raise Failed(err.strip() or f"systemctl start {unit} failed")
        return True
    if not unit_active(config, unit):
        return False
    code, _, err = run_systemctl(config, ["stop", unit], timeout=WRITE_TIMEOUT)
    if code != 0:
        raise Failed(err.strip() or f"systemctl stop {unit} failed")
    return True


def _checks_visible(config: Config, checks: list[dict[str, Any]]) -> bool:
    """The one short confirmation read after a successful write."""
    for check in checks:
        if "mode" in check:
            if read_route_mode(config) != check["mode"]:
                return False
        elif unit_active(config, str(check["unit"]), timeout=CONFIRM_TIMEOUT) != bool(
            check.get("enabled")
        ):
            return False
    return True


def _pending(
    config: Config, method: str, checks: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """None when every write is visible; the applied-not-visible state otherwise.

    A successful write that the next read has not caught up with is not a failure: the
    unit did accept it. Status carries this object until a later refresh sees the
    expected state, so a client can say "applied, waiting" and stop polling.
    """
    if not checks or _checks_visible(config, checks):
        return None
    names = ", ".join(
        str(check["mode"]) if "mode" in check else str(check["unit"]) for check in checks
    )
    return {
        "method": method,
        "state": "applied-not-visible",
        "since": now(),
        "detail": f"the write was accepted, but {names} does not read back yet",
        "checks": checks,
    }


def _lift_killswitch(config: Config) -> None:
    unit = "proxy-suite-killswitch.service"
    if not unit_exists(config, unit) or not unit_active(config, unit):
        return
    for tunnel in ("proxy-suite-tun.service", "proxy-suite-tproxy.service"):
        if unit_active(config, tunnel):
            return
    code, out, _ = run_systemctl(
        config,
        [
            "list-units",
            "--type=service",
            "--state=active",
            "--plain",
            "--no-legend",
            "proxy-suite-awg@*",
        ],
        timeout=WRITE_TIMEOUT,
    )
    if code == 0 and any(line.strip().startswith("proxy-suite-awg@") for line in out.splitlines()):
        return
    code, _, err = run_systemctl(config, ["stop", unit], timeout=WRITE_TIMEOUT)
    if code != 0:
        raise Failed(err.strip() or f"systemctl stop {unit} failed")


def set_tun_sync(config: Config, enabled: bool) -> dict[str, Any] | None:
    unit = "proxy-suite-tun.service"
    wrote = _set_unit_sync(config, unit, enabled)
    if not enabled:
        _lift_killswitch(config)
    return _pending(config, "SetTun", [{"unit": unit, "enabled": enabled}] if wrote else [])


def set_proxy_sync(config: Config, enabled: bool) -> dict[str, Any] | None:
    socks = "proxy-suite-socks.service"
    checks: list[dict[str, Any]] = []
    if enabled:
        if _set_unit_sync(config, socks, True):
            checks.append({"unit": socks, "enabled": True})
        return _pending(config, "SetProxy", checks)
    tunnels = ("proxy-suite-tproxy.service", "proxy-suite-tun.service")
    active_tunnels = [unit for unit in tunnels if unit_active(config, unit)]
    socks_active = unit_active(config, socks)
    if not active_tunnels and not socks_active:
        return None
    for unit in active_tunnels:
        if _set_unit_sync(config, unit, False):
            checks.append({"unit": unit, "enabled": False})
    _lift_killswitch(config)
    if socks_active and _set_unit_sync(config, socks, False):
        checks.append({"unit": socks, "enabled": False})
    return _pending(config, "SetProxy", checks)


def set_zapret_sync(config: Config, enabled: bool) -> dict[str, Any] | None:
    unit = "proxy-suite-zapret.service"
    wrote = _set_unit_sync(config, unit, enabled)
    return _pending(config, "SetZapret", [{"unit": unit, "enabled": enabled}] if wrote else [])


def set_unit_sync(config: Config, unit: str, enabled: bool) -> dict[str, Any] | None:
    """SetUnit: switch one ancillary unit through proxy-ctl, never an arbitrary name.

    The argv comes from UNIT_TOGGLES and the boolean alone: `proxy-ctl tg on|off` is the
    same path as `proxy-ctl tg`, and `proxy-ctl warp on|off` takes every WARP device
    (or the one unit a wrapper from before WARP_DEVICES knows), as cmd_warp does.
    """
    if not isinstance(unit, str) or unit not in UNIT_TOGGLES:
        raise InvalidArgs("SetUnit: expected one of " + ", ".join(sorted(UNIT_TOGGLES)))
    argv = [UNIT_TOGGLES[unit], "on" if enabled else "off"]
    _out, error = run_proxy_ctl(config, argv, timeout=WRITE_TIMEOUT)
    if error is not None:
        lowered = error.lower()
        # proxy-ctl absent, or the unit not in this configuration: nothing to toggle.
        if "not available" in lowered or "not enabled" in lowered:
            raise Unavailable(error)
        raise Failed(error)
    checks: list[dict[str, Any]] = []
    if config.service_manager != "supervisor" and systemctl_path(config) is not None:
        checks = [
            {"unit": name, "enabled": enabled} for name in UNIT_CONFIRM.get(unit, ())
        ]
    return _pending(config, "SetUnit", checks)


def set_mode_sync(config: Config, mode: str) -> dict[str, Any] | None:
    if mode not in MODES:
        raise InvalidArgs("SetMode: expected one of " + ", ".join(MODES))
    current = read_route_mode(config) or "default"
    if current == mode:
        return None
    unit = f"proxy-suite-route-mode@{mode}.service"
    if not unit_exists(config, unit):
        raise Unavailable(f"{unit} is not enabled in this configuration")
    code, _, err = run_systemctl(config, ["start", unit], timeout=WRITE_TIMEOUT)
    if code != 0:
        raise Failed(err.strip() or f"systemctl start {unit} failed")
    # The route-mode script writes the file itself; read it back once.
    if read_route_mode(config) != mode:
        return _pending(config, "SetMode", [{"mode": mode}])
    return None


# --- authorization -----------------------------------------------------------


_GROUP_CACHE: dict[int, frozenset[str]] = {}


def group_names_for_uid(uid: int) -> frozenset[str]:
    """Every group of the caller, primary and supplementary, from the local account db."""
    if uid in _GROUP_CACHE:
        return _GROUP_CACHE[uid]
    names: set[str] = set()
    try:
        account = pwd.getpwuid(uid)
        gids = os.getgrouplist(account.pw_name, account.pw_gid)
        for gid in gids:
            try:
                names.add(grp.getgrgid(gid).gr_name)
            except KeyError:
                continue
    except (KeyError, OSError):
        pass
    result = frozenset(names)
    _GROUP_CACHE[uid] = result
    return result


def scopes_for_uid(config: Config, uid: int) -> set[str] | None:
    """The caller's union of scopes, or None when they are in no configured group.

    An empty scope list on one of their groups means every scope, as everywhere else
    in proxy-suite.
    """
    if not config.user_control:
        return None
    groups = group_names_for_uid(uid)
    matched = [(name, scopes) for name, scopes in config.user_control if name in groups]
    if not matched:
        return None
    if any(not scopes for _, scopes in matched):
        return {"*"}
    allowed: set[str] = set()
    for _, scopes in matched:
        allowed.update(scopes)
    return allowed


def authorize(config: Config, uid: int, required: str | None) -> None:
    """Raise AccessDenied unless uid may make the call.

    required: None for reads, "member" for Test, or a scope name for a setter. Root
    may do everything. On the session bus the caller is the owning user, so the
    check collapses to allowed, matching the contract.
    """
    if uid == 0:
        return
    if config.session:
        return
    if required is None:
        return
    allowed = scopes_for_uid(config, uid)
    if allowed is None:
        raise AccessDenied("not a member of any userControl group")
    if required == "member":
        return
    if "*" in allowed or required in allowed:
        return
    raise AccessDenied(f"the caller lacks the {required} scope")


# --- D-Bus service -----------------------------------------------------------


class ProxySuiteInterface(ServiceInterface):
    """The introspection surface. Method calls are dispatched by Server for peer checks."""

    def __init__(self, server: "Server"):
        super().__init__(INTERFACE)
        self._server = server

    @dbus_property(access=PropertyAccess.READ)
    def SchemaVersion(self) -> SIG_U:
        return self._server.cfg.schema_version

    @dbus_property(access=PropertyAccess.READ)
    def StatusJson(self) -> SIG_S:
        return self._server.status_json

    @dbus_property(access=PropertyAccess.READ)
    def OutboundsJson(self) -> SIG_S:
        return self._server.outbounds_json

    @dbus_property(access=PropertyAccess.READ)
    def Capabilities(self) -> SIG_AS:
        return self._server.capabilities

    @method()
    def Status(self) -> SIG_S:
        return self._server.status_json

    @method()
    def Outbounds(self) -> SIG_S:
        return self._server.outbounds_json

    @method()
    def Snapshot(self) -> SIG_S:
        return self._server.snapshot_json

    @method()
    def Test(self, tags: SIG_AS) -> SIG_S:
        raise RuntimeError("Test is dispatched by Server")

    @method()
    def TestGroups(self, scope: SIG_S) -> SIG_U:
        raise RuntimeError("TestGroups is dispatched by Server")

    @method()
    def Pin(self, tag: SIG_S, group: SIG_S):
        raise RuntimeError("Pin is dispatched by Server")

    @method()
    def SetMode(self, mode: SIG_S):
        raise RuntimeError("SetMode is dispatched by Server")

    @method()
    def SetTun(self, enabled: SIG_B):
        raise RuntimeError("SetTun is dispatched by Server")

    @method()
    def SetProxy(self, enabled: SIG_B):
        raise RuntimeError("SetProxy is dispatched by Server")

    @method()
    def SetZapret(self, enabled: SIG_B):
        raise RuntimeError("SetZapret is dispatched by Server")

    @method()
    def SetUnit(self, unit: SIG_S, enabled: SIG_B):
        raise RuntimeError("SetUnit is dispatched by Server")

    @method()
    def AddSubscription(self, url: SIG_S) -> SIG_S:
        raise RuntimeError("AddSubscription is dispatched by Server")

    @method()
    def RefreshSubscription(self, tag: SIG_S):
        raise RuntimeError("RefreshSubscription is dispatched by Server")

    @method()
    def TestSubscription(self, tag: SIG_S) -> SIG_S:
        raise RuntimeError("TestSubscription is dispatched by Server")


class Server:
    """Cached snapshots, change detection and argument dispatch."""

    def __init__(self, config: Config):
        self.cfg = config
        self.status: Any = None
        self.outbounds: Any = None
        self.status_json = "{}"
        self.outbounds_json = "{}"
        self.snapshot: Any = None
        self.snapshot_json = "{}"
        self.capabilities: list[str] = []
        self.interface: ProxySuiteInterface | None = None
        self.dbus: Any = None
        self._bus: MessageBus | None = None
        self._last_refresh = 0.0
        self._last_emit = 0.0
        self._pending_changed: dict[str, Any] = {}
        self._pending_invalidated: list[str] = []
        self._uid_cache: dict[str, int] = {}
        # A successful write whose confirmation read disagreed; announced in Status
        # until a later refresh sees it (see _pending in the actions section).
        self.pending: dict[str, Any] | None = None

    def attach(self, interface: ProxySuiteInterface, bus: MessageBus, dbus: Any) -> None:
        self.interface = interface
        self._bus = bus
        self.dbus = dbus

    def refresh(self) -> None:
        status = build_status(self.cfg)
        if self.pending is not None:
            if _checks_visible(self.cfg, self.pending.get("checks") or []):
                self.pending = None
            else:
                status["pending"] = self.pending
        outbounds = build_outbounds(self.cfg, status.get("status"))
        capabilities = build_capabilities(self.cfg)
        # Snapshot is assembled from the payloads just built, so it costs one projection
        # here and one cached string per read (see build_snapshot for the compact rows).
        snapshot = build_snapshot(self.cfg, status, outbounds, capabilities)
        if snapshot != self.snapshot:
            self.snapshot = snapshot
            self.snapshot_json = json.dumps(snapshot, ensure_ascii=False)

        changed: dict[str, Any] = {}
        if stable(status) != stable(self.status):
            self.status = status
            self.status_json = json.dumps(status, ensure_ascii=False)
            changed["StatusJson"] = self.status_json
        if stable(outbounds) != stable(self.outbounds):
            self.outbounds = outbounds
            self.outbounds_json = json.dumps(outbounds, ensure_ascii=False)
            changed["OutboundsJson"] = self.outbounds_json
        capabilities_changed = capabilities != self.capabilities
        if capabilities_changed:
            self.capabilities = capabilities

        self._last_refresh = time.monotonic()
        if changed:
            self._pending_changed.update(changed)
        if capabilities_changed and "Capabilities" not in self._pending_invalidated:
            self._pending_invalidated.append("Capabilities")
        if not self._pending_changed and not self._pending_invalidated:
            return
        if self.interface is None:
            return
        if time.monotonic() - self._last_emit < max(self.cfg.refresh_interval, 1):
            # The payload is cached; the next allowed refresh announces this batch.
            return
        self._last_emit = time.monotonic()
        changed, invalidated = self._pending_changed, self._pending_invalidated
        self._pending_changed, self._pending_invalidated = {}, []
        try:
            self.interface.emit_properties_changed(changed, invalidated)
        except Exception:
            LOG.exception("could not emit PropertiesChanged")

    def refresh_if_stale(self, seconds: float | None = None) -> None:
        """Re-read only once per refresh window: the cached payload is the contract.

        A method call used to force a rebuild after one second, so a panel polling three
        methods every 5 s plus the background loop could rebuild the payloads (and run
        proxy-ctl twice) more than once per window. The window is the interval the daemon
        logs and the interval PropertiesChanged uses.
        """
        window = self.cfg.refresh_interval if seconds is None else seconds
        if time.monotonic() - self._last_refresh >= window:
            self.refresh()

    async def uid_for(self, sender: str | None) -> int:
        if self.cfg.session:
            return os.geteuid()
        if not sender:
            raise AccessDenied("no sender on the message")
        if sender in self._uid_cache:
            return self._uid_cache[sender]
        if self.dbus is None:
            raise AccessDenied("cannot read the caller's uid")
        try:
            uid = await self.dbus.call_get_connection_unix_user(sender)
        except Exception as exc:
            raise AccessDenied(f"cannot read the caller's uid: {exc}") from exc
        self._uid_cache[sender] = int(uid)
        return int(uid)

    async def dispatch(self, msg: Message) -> None:
        try:
            if msg.member not in METHOD_SIGNATURES:
                raise InvalidArgs(f"unknown method {msg.member}")
            expected = METHOD_SIGNATURES[msg.member]
            if msg.signature != expected:
                raise InvalidArgs(
                    f"{msg.member} expects signature '{expected}', got '{msg.signature}'"
                )
            uid = await self.uid_for(msg.sender)
            if msg.member in ("Status", "Outbounds", "Snapshot"):
                authorize(self.cfg, uid, None)
            elif msg.member == "Test":
                authorize(self.cfg, uid, "member")
            elif msg.member in ("Pin", "SetMode"):
                authorize(self.cfg, uid, SCOPE_ROUTING)
            elif msg.member == "TestSubscription":
                authorize(self.cfg, uid, "member")
            elif msg.member in ("AddSubscription", "RefreshSubscription"):
                authorize(self.cfg, uid, SCOPE_OUTBOUNDS)
            else:
                authorize(self.cfg, uid, SCOPE_SERVICES)

            self.refresh_if_stale()
            if msg.member == "Status":
                self._reply(msg, "s", [self.status_json])
            elif msg.member == "Outbounds":
                self._reply(msg, "s", [self.outbounds_json])
            elif msg.member == "Snapshot":
                self._reply(msg, "s", [self.snapshot_json])
            elif msg.member == "Test":
                tags = msg.body[0] if msg.body else []
                payload = await asyncio.to_thread(
                    build_test,
                    self.cfg,
                    tags,
                    (self.outbounds or {}).get("rows") or [],
                    (self.outbounds or {}).get("inventories") or {},
                    (self.outbounds or {}).get("backend") or "none",
                )
                self._reply(msg, "s", [json.dumps(payload, ensure_ascii=False)])
            elif msg.member == "TestGroups":
                tested = await asyncio.to_thread(
                    test_groups_sync, self.cfg, msg.body[0]
                )
                # The test rewrites the backend's delay history: rebuild at once so the
                # next Outbounds/Status/Snapshot carries the fresh delays.
                self.refresh()
                self._reply(msg, SIG_U, [tested])
            elif msg.member == "Pin":
                tag, group = msg.body
                await asyncio.to_thread(pin_sync, self.cfg, tag, group)
                self.pending = None
                self.refresh()
                self._reply(msg)
            elif msg.member == "SetMode":
                self.pending = await asyncio.to_thread(
                    set_mode_sync, self.cfg, msg.body[0]
                )
                self.refresh()
                self._reply(msg)
            elif msg.member == "SetTun":
                self.pending = await asyncio.to_thread(
                    set_tun_sync, self.cfg, bool(msg.body[0])
                )
                self.refresh()
                self._reply(msg)
            elif msg.member == "SetProxy":
                self.pending = await asyncio.to_thread(
                    set_proxy_sync, self.cfg, bool(msg.body[0])
                )
                self.refresh()
                self._reply(msg)
            elif msg.member == "SetZapret":
                self.pending = await asyncio.to_thread(
                    set_zapret_sync, self.cfg, bool(msg.body[0])
                )
                self.refresh()
                self._reply(msg)
            elif msg.member == "SetUnit":
                unit, enabled = msg.body
                self.pending = await asyncio.to_thread(
                    set_unit_sync, self.cfg, unit, bool(enabled)
                )
                self.refresh()
                self._reply(msg)
            elif msg.member == "AddSubscription":
                tag = await asyncio.to_thread(
                    add_subscription_sync, self.cfg, msg.body[0]
                )
                # The reload restarted the backend: rebuild so the next read sees the tag.
                self.refresh()
                self._reply(msg, SIG_S, [tag])
            elif msg.member == "RefreshSubscription":
                await asyncio.to_thread(
                    refresh_subscription_sync, self.cfg, msg.body[0]
                )
                self.refresh()
                self._reply(msg)
            elif msg.member == "TestSubscription":
                verdict = await asyncio.to_thread(
                    test_subscription_sync, self.cfg, msg.body[0]
                )
                self._reply(msg, SIG_S, [verdict])
        except InvalidArgs as exc:
            self._error(msg, ERROR_INVALID_ARGS, str(exc))
        except AccessDenied as exc:
            self._error(msg, ERROR_ACCESS_DENIED, str(exc))
        except Unavailable as exc:
            self._error(msg, ERROR_UNAVAILABLE, str(exc))
        except Failed as exc:
            self._error(msg, ERROR_FAILED, str(exc))
        except Exception as exc:
            LOG.exception("method %s failed", msg.member)
            self._error(msg, ERROR_FAILED, f"{type(exc).__name__}: {exc}")

    def _reply(self, msg: Message, signature: str = "", body: list[Any] | None = None) -> None:
        if self._bus is not None:
            self._bus.send(Message.new_method_return(msg, signature, body or []))

    def _error(self, msg: Message, name: str, text: str) -> None:
        if self._bus is not None:
            self._bus.send(Message.new_error(msg, name, text[:1000]))


def message_handler(server: Server):
    """Intercept this interface's methods so the peer uid is checked before dispatch."""

    def handler(msg: Message) -> bool | None:
        if msg.message_type != MessageType.METHOD_CALL:
            return None
        if msg.path != server.cfg.object_path or msg.interface != INTERFACE:
            return None
        if msg.member not in METHOD_SIGNATURES:
            return None
        asyncio.ensure_future(server.dispatch(msg))
        return True

    return handler


# --- main --------------------------------------------------------------------


async def _refresh_loop(server: Server) -> None:
    while True:
        interval = max(server.cfg.refresh_interval, 1)
        await asyncio.sleep(interval)
        try:
            # A method call just before this tick may have refreshed already; do not pay
            # for a second proxy-ctl run in the same window.
            server.refresh_if_stale(interval * 0.5)
        except Exception:
            LOG.exception("refresh failed")


async def _serve(config: Config) -> None:
    if not config.session and os.geteuid() != 0:
        raise SystemExit("proxy-suite-dbus: the system-bus daemon must run as root")

    bus_type = BusType.SESSION if config.session else BusType.SYSTEM
    bus = await MessageBus(bus_type=bus_type).connect()

    introspection = await bus.introspect("org.freedesktop.DBus", "/org/freedesktop/DBus")
    dbus_object = bus.get_proxy_object(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", introspection
    )
    dbus_interface = dbus_object.get_interface("org.freedesktop.DBus")

    server = Server(config)
    interface = ProxySuiteInterface(server)
    bus.export(config.object_path, interface)
    server.attach(interface, bus, dbus_interface)
    bus.add_message_handler(message_handler(server))
    # Fill the properties before the name appears, so the first reader never sees "{}".
    server.refresh()

    reply = await bus.request_name(config.bus_name, NameFlag.DO_NOT_QUEUE)
    if reply not in (RequestNameReply.PRIMARY_OWNER, RequestNameReply.ALREADY_OWNER):
        raise SystemExit(
            f"proxy-suite-dbus: could not own {config.bus_name} on the {config.bus} bus"
        )

    refresh_task = asyncio.create_task(_refresh_loop(server))
    LOG.info(
        "%s on the %s bus at %s; refreshing every %ss",
        config.bus_name,
        config.bus,
        config.object_path,
        config.refresh_interval,
    )
    try:
        await bus.wait_for_disconnect()
    finally:
        refresh_task.cancel()


def _print_payloads(config: Config) -> int:
    status = build_status(config)
    outbounds = build_outbounds(config, status.get("status"))
    capabilities = build_capabilities(config)
    print(
        json.dumps(
            {
                "status": status,
                "outbounds": outbounds,
                "snapshot": build_snapshot(config, status, outbounds, capabilities),
                "capabilities": capabilities,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def _check(config: Config) -> int:
    endpoints, endpoint_path = read_endpoints(config)
    print(
        json.dumps(
            {
                "bus": config.bus,
                "busName": config.bus_name,
                "objectPath": config.object_path,
                "schemaVersion": config.schema_version,
                "refreshInterval": config.refresh_interval,
                "testTimeoutMs": config.test_timeout_ms,
                "includeTunInventory": config.include_tun,
                "runtimeDir": config.runtime_dir,
                "proxyCtl": proxy_ctl_path(config),
                "systemctl": systemctl_path(config),
                "serviceManager": config.service_manager,
                "userControl": [
                    {"name": name, "scopes": list(scopes)}
                    for name, scopes in config.user_control
                ],
                "inventories": {
                    name: os.path.exists(os.path.join(_path(config, name), "outbounds.json"))
                    for name in INVENTORY_NAMES
                },
                "endpoints": endpoint_path,
                "endpointCount": len(endpoints or {}),
                "capabilities": build_capabilities(config),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="proxy-suite D-Bus daemon")
    parser.add_argument(
        "--bus",
        choices=("system", "session"),
        default=_env("PROXY_SUITE_DBUS_BUS", "system"),
        help="bus to own the name on (default: system)",
    )
    parser.add_argument("--name", default=_env("PROXY_SUITE_DBUS_NAME", DEFAULT_BUS_NAME))
    parser.add_argument(
        "--object-path", default=_env("PROXY_SUITE_DBUS_OBJECT_PATH", DEFAULT_OBJECT_PATH)
    )
    parser.add_argument(
        "--schema",
        type=int,
        default=_env_int("PROXY_SUITE_DBUS_SCHEMA", SCHEMA_VERSION, 1, 1000),
    )
    parser.add_argument(
        "--interval", type=int, default=_env_int("PROXY_SUITE_DBUS_INTERVAL", 5, 1, 86400)
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=_env_int("PROXY_SUITE_DBUS_TEST_TIMEOUT_MS", 3000, 100, 120000),
    )
    parser.add_argument("--runtime-dir", default=_env("PROXY_SUITE_RUNTIME_DIR", "/run"))
    parser.add_argument(
        "--state-dir", default=_env("PROXY_SUITE_STATE_DIR", "/var/lib/proxy-suite")
    )
    parser.add_argument(
        "--proxy-mark", type=int, default=_env_int("PROXY_MARK", 0, 0, 0xFFFFFFFF)
    )
    parser.add_argument("--proxy-ctl", default=_env("PROXY_CTL", "proxy-ctl"))
    parser.add_argument("--systemctl", default=_env("PROXY_SUITE_DBUS_SYSTEMCTL", "systemctl"))
    parser.add_argument(
        "--service-manager",
        choices=("systemd", "systemd-user", "supervisor"),
        default=_env("PROXY_SUITE_DBUS_SERVICE_MANAGER", "systemd"),
    )
    parser.add_argument(
        "--no-tun",
        action="store_true",
        default=_env("PROXY_SUITE_DBUS_INCLUDE_TUN", "1") == "0",
        help="do not read the TUN and per-app inventories",
    )
    parser.add_argument("--print", action="store_true", help="print the payloads and exit")
    parser.add_argument("--check", action="store_true", help="print what the daemon found and exit")
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="proxy-suite-dbus: %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    config = config_from_args(args)
    if args.print:
        return _print_payloads(config)
    if args.check:
        return _check(config)
    try:
        asyncio.run(_serve(config))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
