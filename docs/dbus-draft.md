# D-Bus API for Noctalia

Status: implementation. Files: `docs/dbus-draft.md`,
`modules/proxy-suite/dbus-interface.nix`, `pkgs/proxy-suite-dbus/`,
`pkgs/proxy-suite-dbus.nix`, `scripts/test-proxy-suite-dbus.py`.

The module is imported by `modules/proxy-suite/options/default.nix` and is off by
default. Enable it on a NixOS host with:

```nix
services.proxy-suite.dbus.enable = true;
```

The daemon is a Python 3 service using dbus-next (pure Python): PyGObject, pydbus and
GLib are deliberately not in its closure. It runs as root on the system bus, where it
can read the runtime inventories and drive systemctl; `bus = "session"` is the
rootless option. `package` defaults to the daemon built from `pkgs/proxy-suite-dbus`.

A Noctalia plugin should not scrape `proxy-ctl` text. A D-Bus service gives it one
typed, versioned, event-driven interface, and keeps the root-only pieces (systemctl,
TUN inventory, outbound endpoints) behind one small daemon.

```
Noctalia / QML  --D-Bus-->  io.github.FUFSoB.ProxySuite  --+--> proxy-ctl (status, actions)
                                                          +--> /run/proxy-suite-*/outbounds.json
                                                          +--> /run/proxy-suite-*/outbound-endpoints.json
```

## Bus, object and interface

| Item | Value |
|---|---|
| Bus | `system` by default. `session` for rootless hosts. |
| Bus name | `io.github.FUFSoB.ProxySuite` (option `dbus.busName`; a suffix is only for a dev instance) |
| Object path | `/io/github/FUFSoB/ProxySuite` |
| Interface | `io.github.FUFSoB.ProxySuite` (fixed, also when the bus name has a suffix) |
| Schema | `SchemaVersion = 1` (property and every JSON payload) |

The daemon runs as root on the system bus. Root is needed to run `systemctl` and to read
the root-only runtime files: `outbounds.json` and `outbound-endpoints.json` under
`/run/proxy-suite-*`. It never reads proxy credentials for the bus and never sends a secret
over D-Bus; see [Permissions](#permissions).

A session-bus instance (home-manager, nix-on-droid) is the same interface with the
same methods. There the caller is already the only user, so scope checks collapse to
"allowed"; rootless hosts have no privileged toggles to offer.

### Introspection

```xml
<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <interface name="io.github.FUFSoB.ProxySuite">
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
    <method name="Snapshot">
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
    <method name="AddSubscription">
      <arg name="url" type="s" direction="in"/>
      <arg name="tag" type="s" direction="out"/>
    </method>
    <method name="RefreshSubscription">
      <arg name="tag" type="s" direction="in"/>
    </method>
    <method name="TestSubscription">
      <arg name="tag" type="s" direction="in"/>
      <arg name="json" type="s" direction="out"/>
    </method>
  </interface>

  <interface name="org.freedesktop.DBus.Properties">
    <signal name="PropertiesChanged">
      <arg name="interface" type="s"/>
      <arg name="changed_properties" type="a{sv}"/>
      <arg name="invalidated_properties" type="as"/>
    </signal>
  </interface>
</node>
```

Methods return the same data as their property, refreshed. The properties are the cache the
signal announces; a plugin may either call `Status()` on demand or read `StatusJson` and wait
for `PropertiesChanged`.

Every JSON-returning method returns an object with `schemaVersion` first. Unknown fields are
ignored; a missing field is `null`, not an error. Nested data is plain JSON in a D-Bus string,
not `a{sv}`: QML's D-Bus bridge handles strings natively and keeps optional fields without a
variant type explosion.

## Methods

### `Status() -> s`

Snapshot of what runs. `status` is exactly `proxy-ctl status --json`; the wrapper adds the
schema and the time.

```json
{
  "schemaVersion": 1,
  "generatedAt": "2026-11-23T10:00:00Z",
  "source": { "command": "proxy-ctl status --json" },
  "status": {
    "proxy": { "available": true, "active": true },
    "tproxy": { "available": true, "active": false },
    "tun": { "available": true, "active": false },
    "killswitch": { "available": true, "active": false },
    "zapret": { "available": true, "active": true, "learned": 12, "learnedText": "12 learned" },
    "awg": { "available": false, "profiles": [], "active": "" },
    "route_mode": { "available": true, "current": "blacklist", "default": "blacklist" },
    "subscription_update": { "available": true, "state": "inactive" },
    "units": { "proxy-suite-socks.service": "active" },
    "failed": [],
    "overall": { "base": "active", "badge": "", "label": "Proxy + zapret" },
    "outbound": "home (pinned)",
    "pinnedTag": "home",
    "currentTag": "home-1",
    "currentGroup": "home",
    "autoproxy": "42 routed, 0 queued"
  }
}
```

`outbound` is the legacy display sentence, kept for existing consumers. `pinnedTag` is the
top-level pin (empty when none), `currentTag` is what the backend dials now, and
`currentGroup` is the group holding `currentTag` (the group itself when that is what the
backend selected; empty when Clash cannot say). `zapret.learned` is an integer;
`zapret.learnedText` keeps the display string for front ends that show one.

The shape of `status` is owned by `proxy_ctl._status_snapshot()`; this API promises not to
rename its keys. If it ever has to, the D-Bus schema version moves with it.

### `Outbounds() -> s`

The rows the Outbounds tab shows, plus all inventories the daemon can read. `rows` is the
first element of `proxy-ctl status --tab outbounds`; `summary` is the second.

```json
{
  "schemaVersion": 1,
  "generatedAt": "2026-11-23T10:00:00Z",
  "backend": "socks",
  "rows": [
    {
      "key": "home",
      "tag": "home",
      "name": "home",
      "depth": 0,
      "parent": "",
      "group": true,
      "mark": "★",
      "pinned": true,
      "current": false,
      "source": "group: failover",
      "notes": "pinned home-1",
      "now": "home-1",
      "reputation": "-",
      "runtime": false,
      "disabled": false
    }
  ],
  "summary": "Selection: failover   Pinned: home-1   Current: home-1",
  "inventories": {
    "socks": { "tags": ["proxy"], "top": ["home"], "pinned": "home-1", "selection": "failover", "url": "https://www.gstatic.com/generate_204" },
    "tun": null,
    "perAppTun": null
  }
}
```

`backend` is `socks` when the local proxy is the running backend, `tun` when only TUN is up
(the CLI still reads the socks inventory; this API reads the TUN one), and `none` when
neither inventory exists. Inventory objects carry no credentials: tags, sources, detours,
groups, the pin, the test URL. `tun` and `perAppTun` are `null` when the file is absent.

`mark` is kept, not removed: the daemon recomputes it from the inventory and Status, and
it uses the same glyphs as `proxy_model.outbound_rows()`: `★` pinned, `▸` selected
(current), `✕` disabled, empty otherwise. `pinned` and `current` are the matching
booleans; `disabled` already existed. The glyphs are display values whose meaning is
fixed, so a front end that wants machine data reads the booleans. `now` on a group row is
the group's selected member tag, empty when the backend cannot tell.

### `Snapshot() -> s`

One object for a front end that renders the panel: one call and one decode per cycle
instead of `Status` + `Outbounds` + a properties read. It is assembled from the same
cached payloads, so it is exactly as fresh as `Status`/`Outbounds`.

```json
{
  "schemaVersion": 1,
  "capabilities": ["outbounds", "pin", "status", "test"],
  "status": { "schemaVersion": 1, "generatedAt": "…", "status": { "pinnedTag": "home-1", "…": "…" } },
  "outbounds": {
    "backend": "socks",
    "summary": "Selection: failover   Pinned: home-1   Current: home-1",
    "rows": [
      { "key": "home", "tag": "home", "name": "home", "parent": "", "group": true,
        "mark": "▸", "now": "home-1", "delay": 222, "disabled": false, "current": false }
    ],
    "inventories": { "socks": { "pinned": "home-1", "top": ["home"], "…": "…" }, "tun": null }
  }
}
```

`status` is the document `Status()` returns, unchanged: no Status field is dropped.
`outbounds` keeps the group/member structure (`key`, `parent`, `group`, the indented
`name`), the backend/summary and `inventories.socks`/`inventories.tun` (the pin, the
group order and the members a front end resolves); `inventories.perAppTun` stays on
`Outbounds()` so the same tag/source map is not sent twice. Its `rows` carry only the
fields a front end renders:

| Field | Meaning |
|---|---|
| `key` | `parent/member` path, unique in the tab |
| `tag` | the outbound or group tag |
| `name` | display name, two spaces of indent per depth |
| `parent` | the group holding this row, `""` at the top level |
| `group` | true for a group row |
| `mark` | `★` pinned, `▸` selected, `✕` disabled, `""` otherwise |
| `now` | for a group, the member it uses now; `""` otherwise |
| `delay` | the backend's last delay in ms, `null` when it never tested it |
| `disabled` | the row is disabled |
| `current` | the row is the backend's current outbound |

The full rows (with `ancestors`, `depth`, `source`, `notes`, `reputation`, `runtime`,
`parent_runtime`, `pinned`) and `inventories.perAppTun` stay on `Outbounds()`; Snapshot
exposes nothing `Outbounds` does not, it only omits fields. A group row's `delay` is the
delay of the member it uses now, as in the CLI.

### `Test(tags: as) -> s`

A direct timing for each tag, from this host to the outbound's own server. There is no
Clash API and no broker: the daemon reads `outbound-endpoints.json` next to the inventory
(`{ "home-1": { "server": "203.0.113.10", "port": 443, "network": "tcp" } }`), then
times a TCP handshake and, on a TLS port, a TLS handshake. An empty list
means every non-group exit tag in the current inventory.

The probe is direct: it never goes through the proxy. The socket carries
`proxy.tproxy.proxyMark` (when the daemon runs as root) so a local TProxy, AmneziaWG or
WARP rule keeps it out of the tunnel; `marked` reports whether that was possible. An
unmarked probe is still measured, but says so instead of pretending it was direct.

```json
{
  "schemaVersion": 1,
  "generatedAt": "2026-11-23T10:00:00Z",
  "url": "https://www.gstatic.com/generate_204",
  "timeoutMs": 3000,
  "source": "direct-probe",
  "degraded": false,
  "results": {
    "home-1": { "pingMs": 24, "rawMs": 24, "method": "tls", "suspect": false, "marked": true, "delayMs": null, "error": null },
    "home-2": { "pingMs": null, "rawMs": null, "method": "tcp", "suspect": false, "marked": true, "delayMs": null, "error": "timeout" },
    "home-3": { "pingMs": null, "rawMs": null, "method": "udp", "suspect": false, "marked": true, "delayMs": null, "error": "udp" }
  }
}
```

`source` is `direct-probe` or `unavailable`. `method` is `tcp`, `tls` or `udp`.
`pingMs` is the measured time; `delayMs` is always `null` in schema 1, because this API
deliberately has no URL-delay probe. A failure has `pingMs: null`, never `0`: `0` would
read as a healthy (green) latency. A public reading of 10 ms or less cannot be a real round trip
and is flagged `suspect: true` with `pingMs: null`; `rawMs` keeps what was measured. An
error is one of `timeout`, `refused`, `failed`, `no-dns`, `no-endpoint`, `udp` (QUIC,
WireGuard and mKCP have no TCP handshake), `is-a-group`, or `endpoints-unavailable`.

`degraded` is `true` when no `outbound-endpoints.json` could be read. Results are then
per-tag `endpoints-unavailable`, not an exception: a TUN-only host is the expected case
today, because only the socks start script writes that file. `url` is the inventory's test
URL, reported for parity with the CLI; the TCP ping does not dial it. This method never
returns a D-Bus error for a per-tag failure; only an invalid argument does.

There is deliberately no `TestDownload`: the download test needs a loopback listener and
switches the shared selector, which is too stateful for a desktop widget, and it would
need the Clash API. Use `proxy-ctl proxy outbounds test <tag> --download` for that.

### `Pin(tag: s, group: s)`

Two arguments, mapping one-to-one onto `proxy-ctl proxy pin <tag> --in <group>`:

| `tag` | `group` | Effect | CLI |
|---|---|---|---|
| set | `""` | pin a top-level outbound | `proxy pin <tag>` |
| set | set | pin a member inside a group | `proxy pin <tag> --in <group>` |
| set | unknown | pin a top-level outbound | `proxy pin <tag>` |
| `""` | `""` | unpin everything | `proxy unpin` |
| `""` | set | unpin the group | `proxy unpin --in <group>` |

A group the running inventory does not have resolves to the top-level pin, not to an
`InvalidArgs`: an older front end may still name the removed `auto`/`home`/`whitelist`
autogroups, and the server the caller picked must still select directly. An unknown tag,
or a tag that is not a member of a group the inventory does have, is `InvalidArgs`.

Tags and groups cannot contain `/`. There is no slash form: a call shaped like the old
`Pin("home/home-1")`, or any tag/group containing `/`, is rejected with their `InvalidArgs`
message. A single-string call is also a signature mismatch at the bus (`ss` expected), so an
old client fails loudly instead of pinning something surprising.

The call returns when systemd accepted the pin unit, not necessarily when the backend
switched. The next `PropertiesChanged` carries the new `StatusJson`/`OutboundsJson`.

### `SetMode(mode: s)`

`default`, `whitelist`, `blacklist`, `all-proxy` or `all-bypass`, as `proxy-ctl proxy
mode`. The route-mode writer stores every value it is given, `default` included, in
`/run/proxy-suite/route-mode`; the start script and proxy-ctl treat `default` as "no
override" and fall back to the Nix-configured default. (A call that is already effective is
idempotent and may not rewrite the file.) That file has exactly one writer, the
`proxy-suite-route-mode@` unit (`setRouteModeScript`); no other unit declares the
`proxy-suite` runtime directory.

The switch is atomic. `setRouteModeScript` snapshots the current mode and the rendered
`config.json`/`outbounds.json`/`clash-api.json` of every consumer that is running, writes
the new mode, restarts those consumers, then verifies each is active, rendered a non-empty
config and left no `start-errors.json`. Only then is the mode also written to
`/var/lib/proxy-suite/route-mode` (the "last good" file the start scripts read after a
reboot). On any failure the previous mode and configs are restored and the consumers are
restarted, so a failed switch never leaves the new mode behind. `SetMode` reports success
only after that verification; `Status` carries any `start-errors.json` reason in
`warnings`.

### `AddSubscription(url: s) -> s`

Adds a runtime subscription through `proxy-ctl proxy subs add --json <url>` and returns its
generated tag. The URL must be `https://` unless `proxy.runtimeSubscriptions.allowHttp` is
set. A tag that collides with a declarative subscription is an error, never silently
ignored. Scope `outbounds`.

### `RefreshSubscription(tag: s)`

Starts `proxy-suite-subscription-update@<escaped tag>.service`, which refetches that one
declared or runtime subscription and restarts the proxy only if its cache changed. Scope
`outbounds`. An unknown tag is `InvalidArgs`; a missing template unit is `Unavailable`.

### `TestSubscription(tag: s) -> s`

Runs the updater's `test <tag>` mode: it fetches into a private temporary cache and reports
`{"tag": ..., "ok": true, "proxies": N}` or `{"tag": ..., "ok": false, "error": ...}`
without touching the running config. Scope `member`.

### `SetTun(enabled: b)`

Starts or stops `proxy-suite-tun.service`; on `false` the kill switch is lifted the way
`proxy-ctl proxy tun off` does. `SetProxy(true)` starts `proxy-suite-socks.service`;
`SetProxy(false)` stops the local proxy, TUN and TProxy and lifts the kill switch, matching
`proxy-ctl proxy off`. `SetZapret` toggles `proxy-suite-zapret.service`.

The three `Set*` methods are idempotent: setting the current state succeeds without
restarting anything.

### Errors

| Name | When |
|---|---|
| `org.freedesktop.DBus.Error.InvalidArgs` | malformed signature, unknown/ambiguous tag, a tag outside the named group, unknown mode, slash forms, wrong group membership |
| `org.freedesktop.DBus.Error.Unavailable` | the target unit or feature is not configured (no `proxy-suite-route-mode@<mode>` unit, no systemd/supervisor, no proxy-ctl) |
| `org.freedesktop.DBus.Error.AccessDenied` | the caller lacks the scope or is in no userControl group |
| `org.freedesktop.DBus.Error.Failed` | a genuine unexpected failure in systemd or the backend; the body says which command failed |

The error body is the human-readable detail; clients select the behaviour from the name,
never from the message text.

### Write timeout and the pending state

A state change may wait for a slow TUN stop. The daemon gives each `systemctl` write a
15 s budget (instead of the old default that could outlast a client's shorter busctl
timeout); clients should allow about 15 s for `Pin` and the `Set*` methods, and may poll
`Status` after a timeout rather than retrying blindly.

After a successful write the daemon does one short confirmation read. If that read has
not caught up, the call still **succeeds**: the write was accepted, so it is not reported
as `Failed`. Instead the `Status` envelope carries:

```json
"pending": {
  "method": "SetTun",
  "state": "applied-not-visible",
  "since": "2026-11-23T10:00:03Z",
  "detail": "the write was accepted, but proxy-suite-tun.service does not read back yet",
  "checks": [{ "unit": "proxy-suite-tun.service", "enabled": true }]
}
```

The object disappears on the next refresh that sees the expected state. A client can show
"applied, waiting" instead of a false failure. `SetMode` checks the route-mode file
instead of a unit, so its `checks` entry is `{"mode": "blacklist"}`.

## Signals

The standard `org.freedesktop.DBus.Properties.PropertiesChanged` is emitted on the object
path when a cached snapshot changes:

```
path:      /io/github/FUFSoB/ProxySuite
interface: org.freedesktop.DBus.Properties
signal:    PropertiesChanged(s, a{sv}, as)
args:      ("io.github.FUFSoB.ProxySuite",
            {"StatusJson": <s>, "OutboundsJson": <s>},
            ["Capabilities"])
```

Only changed properties are listed. `Capabilities` changes when a service or backend starts
or stops, and is invalidated (`as`) rather than re-sent. There is one signal, not a custom
event per action: the payloads are snapshots, so a missed batch is repaired by the next one.

Sources of change: unit states (`systemctl show`), `/run/proxy-suite/route-mode`,
and the `/run/proxy-suite-*/outbounds.json` inventories, all read by the
`refreshInterval` poll. Schema 1 does not use inotify; the poll is the contract, and a
method call refreshes a stale cache before answering.

The daemon does not emit at a higher rate than `refreshInterval` (default 5 s), and never
emits an identical payload. Method calls share that window: a read refreshes the cached
payload only when it is older than `refreshInterval`, so a panel polling every 5 s costs
one refresh per window, not one per call. Within a window the rows are built once, from a
single `GET /proxies` (the group picks and the per-proxy delays come from that one
document); `Pin`, `SetMode`, `TestGroups` and the group test rebuild immediately, so the
next read is fresh.

## Mapping to existing pieces

| D-Bus | Existing implementation | Notes |
|---|---|---|
| `Status` | `proxy-ctl status --json` -> `proxy_ctl._status_snapshot()` | Units via `systemctl show`; route mode from `/run/proxy-suite/route-mode`, falling back to `/var/lib/proxy-suite/route-mode` (last good); outbound and groups from the runtime inventory proxy-ctl already reads; autoProxy and zapret state files. `warnings` carries what a start script refused in `start-errors.json`. |
| `Outbounds` | `proxy-ctl status --tab outbounds` -> `proxy_model.outbound_rows()` | Rows plus `summary`. Merge the inventories below for TUN-only. |
| `Snapshot` | the cached `Status` and `Outbounds` payloads | One object: status, capabilities, compact rows (no inventories). |
| `Test` | Direct probe (TCP, then a TLS handshake on a TLS port) of `outbound-endpoints.json` (the file `proxy-ctl proxy outbounds test --ping` reads) | No Clash API, no broker, no secret. Per-tag degraded result when the endpoints file is absent. |
| `Pin` | `proxy-ctl proxy pin <tag> [--in <group>]` / `proxy unpin [--in <group>]` | Scope `routing`. The two D-Bus arguments are the CLI's tag and `--in` group; the old slash form is rejected. |
| `SetMode` | `proxy-suite-route-mode@<mode>.service` | Scope `routing`. `default` is the `default` instance. |
| `SetTun` | start/stop `proxy-suite-tun.service` (+ kill-switch stop) | Scope `services`. |
| `SetProxy` | start/stop `proxy-suite-socks.service`, and TProxy/TUN on `off` | Scope `services`. |
| `SetZapret` | start/stop `proxy-suite-zapret.service` | Scope `services`; the `zapret` scope is for learned sites and cutoff, not the service. |
| `AddSubscription` | `proxy-ctl proxy subs add --json <url>` | Scope `outbounds`; returns the tag proxy-ctl generated. |
| `RefreshSubscription` | `proxy-suite-subscription-update@<escaped tag>.service` | Scope `outbounds`; the updater refetches just that tag. |
| `TestSubscription` | `proxy-ctl proxy subs test <tag>` (the updater's `test` mode) | Scope `member`; private temp cache, no config change. |
| `PropertiesChanged` | `refreshInterval` poll of the files above | Never from the journal. |

### Inventories

There are three runtime inventories, all written atomically (`.tmp` then `mv`) by the start
scripts and all world-readable (mode 0644):

| File | Backend | Read by |
|---|---|---|
| `/run/proxy-suite-socks/outbounds.json` | local proxy (socks; also feeds TProxy) | `proxy-ctl` (`OUTBOUND_INVENTORY_FILE`) |
| `/run/proxy-suite-tun/outbounds.json` | global TUN | nothing in the CLI today |
| `/run/proxy-suite-per-app-tun/outbounds.json` | per-app TUN | nothing in the CLI today |

Each has the same shape:

```json
{
  "tags": ["home", "home-1"],
  "sources": { "home": "group", "home-1": "sub:main" },
  "pinned": "home-1",
  "selection": "failover",
  "detours": {},
  "excluded": [],
  "disabled": [],
  "groups": { "home": { "strategy": "failover", "members": ["home-1"], "pinned": "" } },
  "top": ["home"],
  "priority": {},
  "url": "https://www.gstatic.com/generate_204"
}
```

The daemon reads all three, but presents one `rows` list: the socks inventory when the local
proxy is up; otherwise the TUN inventory, with `backend: "tun"`. The per-app inventory is
always only in `inventories.perAppTun`. This makes the Noctalia plugin work on a TUN-only
machine without teaching it that the CLI reads a different file.

### Runtime files the daemon reads

- `/run/proxy-suite-*/outbounds.json` — tags, groups, pin and test URL. It is the source of
  truth for `Outbounds` and the list `Test` walks.
- `/run/proxy-suite-*/outbound-endpoints.json` —
  `{tag: {server, port, network}}`, written by the socks start script (mode 0600, or 0640
  for the userControl group). `Test` probes these servers directly; nothing else
  uses the file.
- `/run/proxy-suite/route-mode`, falling back to `/var/lib/proxy-suite/route-mode`
  after a reboot, plus each instance's `start-errors.json` (what a refused config said),
  the zapret and autoProxy state files, and `systemctl show` for the rest of `Status`.

There is no Clash API client in the daemon, no broker and no secret file. The endpoints
file carries destination addresses, not credentials, but it is still root-only because it
maps every outbound to its server; the daemon reads it as root and exposes only timings
over D-Bus. It never accepts a caller-supplied URL or host: `Test` connects only to the
recorded endpoints, so the interface cannot be turned into an SSRF primitive.

## Permissions

The daemon runs as root; every caller is checked by reading its uid from the bus
(`SO_PEERCRED` / `GetConnectionUnixUser`). Scope names are exactly `userControl.scopes`
from `options/user-control-scopes.nix`.

| Call | Root | userControl group with scope |
|---|---|---|
| `Status()`, `Outbounds()`, `Snapshot()`, property reads | yes | any member (read-only, no secrets) |
| `Test(tags)` | yes | any member (timings only; endpoint addresses never leave the host) |
| `Pin(tag, group)` | yes | `routing` |
| `SetMode(mode)` | yes | `routing` |
| `SetTun(bool)`, `SetProxy(bool)`, `SetZapret(bool)` | yes | `services` |
| `AddSubscription(url)`, `RefreshSubscription(tag)` | yes | `outbounds` |
| `TestSubscription(tag)` | yes | any member (a fetch verdict; no credentials leave the host) |
| receive `PropertiesChanged` | yes | any local user |

- An empty `scopes` list means all scopes, as everywhere else in proxy-suite.
- A caller in no `userControl` group gets `AccessDenied` for the setters and `Test`, and
  read access only.
- Membership changes need a re-login, because the kernel's group list is fixed per session.
- If `userControl.enable = false`, only root may call anything that changes state.
- The D-Bus policy must let all local users own nothing and call the interface; the daemon,
  not the bus, is the authorization point. Do not use a bus policy per method: it cannot see
  userControl's scopes. Polkit is optional; the group check reuses the model users already
  configured.
- Never put a secret in a payload: no proxy credential, no subscription URL, no share
  link, no `outbound-share.json`. `StatusJson`'s `autoproxy` and `zapret.learned` are
  counts, not host names; keep them that way. `Test` exposes timings, never the endpoint
  addresses it dialled.

## Schema versioning

Two independent versions:

1. **D-Bus surface** — the interface name and the method signatures. Adding a method or a
   property is compatible and does not change the name. Changing a signature or removing
   something means a new interface (`io.github.FUFSoB.ProxySuite2`) and object path, so an
   old plugin keeps working against an old daemon.
2. **JSON schema** — `schemaVersion` (uint32, property `SchemaVersion`, and the same key in
   every payload). Current: `1`.

Rules for schema 1:

- Adding an object key is compatible: plugins ignore unknown keys.
- Removing or renaming a key, changing its type, or changing the meaning of a value needs a
  new `schemaVersion` (2, 3, ...). Do not reuse a number.
- A plugin must check `SchemaVersion` at startup and refuse to guess when the daemon is
  newer than it knows: show "update the plugin", not partial data.
- The daemon may serve several schema versions during a transition by keeping the old keys,
  but it must not silently reinterpret them.
- `generatedAt` is UTC, RFC 3339, second precision. It changes every refresh; it is not
  part of the change detection that gates `PropertiesChanged`.

`Capabilities` advertises optional pieces so a plugin can hide what a host cannot do:

```json
["status", "outbounds", "test-ping", "pin", "mode", "tun", "proxy", "zapret"]
```

Absent entries mean the call returns `Error.Unavailable` or a per-tag error, not a crash.
`test-ping` is present only when some `outbound-endpoints.json` is readable; without it
`Test` still answers, with `degraded: true` and per-tag `endpoints-unavailable`.

## TUN latency

Decision: no private Clash API for TUN. The always-on loopback API option was considered
and rejected by the user, so there is no `tun-clash` capability, no broker, and no
`/proxies/{tag}/delay` call anywhere in this design. The fallback is a direct probe only.

What that means on a host:

- `Test` walks the inventory's exit tags and probes each server directly, as recorded
  in `outbound-endpoints.json`.
- Only the socks start script writes that file today; the TUN and per-app start scripts do
  not. On a TUN-only host `Test` returns `degraded: true` with per-tag
  `endpoints-unavailable`, and the plugin shows no latency rather than a wrong number.
- If a later change makes the TUN script write endpoints too (outside this lane), `Test`
  starts working there without an API change: the daemon already searches the TUN runtime
  directory.
- The measurement is reachability, not HTTP delay through the tunnel, and UDP-only
  transports (QUIC, WireGuard, mKCP) report `error: "udp"` instead of a figure.
- Do not parse `proxy-ctl` text and do not call the Clash API: both were rejected.

## Daemon, tests and a busctl example

`pkgs/proxy-suite-dbus.nix` builds the production daemon. It is the same implementation
on the system and session buses:

1. owns `io.github.FUFSoB.ProxySuite` (system bus by default);
2. caches snapshots and refreshes every `refreshInterval` seconds;
3. checks the caller's uid against the configured userControl group scopes;
4. calls `proxy-ctl` or systemd directly, never a shell with interpolated user input.

The old `scripts/proxy-dbus-stub.py` is kept only as a payload printer for development
(`--print`); it is not installed by the module and it has no authorization.

```sh
# enable (NixOS), then:
systemctl status proxy-suite-dbus.service

busctl --system call io.github.FUFSoB.ProxySuite \
  /io/github/FUFSoB/ProxySuite io.github.FUFSoB.ProxySuite Status
busctl --system call io.github.FUFSoB.ProxySuite \
  /io/github/FUFSoB/ProxySuite io.github.FUFSoB.ProxySuite Outbounds
busctl --system call io.github.FUFSoB.ProxySuite \
  /io/github/FUFSoB/ProxySuite io.github.FUFSoB.ProxySuite Test as 1 home-1
busctl --system call io.github.FUFSoB.ProxySuite \
  /io/github/FUFSoB/ProxySuite io.github.FUFSoB.ProxySuite Pin ss home-1 home
busctl --system get-property io.github.FUFSoB.ProxySuite \
  /io/github/FUFSoB/ProxySuite io.github.FUFSoB.ProxySuite SchemaVersion
```

The tests are a Nix check:

```sh
nix build .#checks.x86_64-linux.proxy-suite-dbus
```

They cover the model, the `Pin(tag, group)` mapping, the degraded `Test` path, the typed
D-Bus errors, the structured Status fields, the populated row marks, the integer learned
count, and the write-confirmation pending state. The live part starts the real daemon on a
private `dbus-run-session` bus where `Status`, `Outbounds`, `Test`, `Pin`, `SetMode`,
`SetTun`, `SetProxy` and `SetZapret` are called over D-Bus with a fake
proxy-ctl/systemctl. `nix build .#checks.x86_64-linux.route-mode-roundtrip` exercises the
route-mode writer's `default` plus four explicit modes against a temp state file.

## Resolved decisions and deferred items

1. **TUN Clash API — rejected, final.** No private API, no broker, no
   `/proxies/{tag}/delay`, no Clash client anywhere in the daemon. `Test` is a direct probe
   from `outbound-endpoints.json` only; a TUN-only host without that file reports
   `degraded: true` with per-tag `endpoints-unavailable`.
2. **Group pins — resolved, final.** `Pin(tag, group)` is the two-argument signature. The
   old slash form `"group/member"` is rejected, not parsed; an empty or unknown
   `group` pins a top-level tag, an empty `tag` unpins a group, both empty unpin everything.
3. **Per-app TUN** — deferred: per-app is per-invocation and stays CLI-only in schema 1.
4. **Actions that are not switches** — deferred: `restart`, `subscription update`,
   `tor newnym`, `killswitch off` are not in the eight schema-1 methods.
5. **Autostart and logout** — resolved operationally: a root daemon on the system bus is
   always up; on a home-manager host the session unit starts with the user manager. A
   plugin distinguishes "daemon absent" by the bus name's absence, not by a method.
6. **Secrets scope** — final for schema 1: nothing secret over D-Bus. `secrets` stays
   CLI/GUI-only.
7. **Unit names as API** — kept: `Status.units` exposes `proxy-suite-*` names, as the GUI
   and CLI already do.
8. **Latency in Status** — deferred: schema 1 has no latency cache; the plugin calls
   `Test` and may cache the result itself.
