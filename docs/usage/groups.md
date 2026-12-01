# Group outbounds and fail over

A group is one tag standing for several outbounds. Whatever names the group (a routing rule,
a chain, a pin, the top-level pick) uses whichever member the group picks. A group stays on
its first usable member (or the member you pin) and only moves when you ask it to; automatic
failover and urltest are opt-in, never defaults.

Why: every automatic move re-homes new connections to another exit IP and cuts chained hops,
which breaks logins, calls and downloads that span it. A dead member is reported in Status;
it is not silently routed around.

## A failover group

```nix
services.proxy-suite = {
  enable = true;
  proxy = {
    enable = true;
    outbounds = [
      { tag = "de-vps"; urlFile = "/run/secrets/de-vps-url"; }
      { tag = "nl-vps"; urlFile = "/run/secrets/nl-vps-url"; }
    ];
    groups.eu = {
      outbounds = [ "de-vps" "nl-vps" ]; # de-vps first, nl-vps only if you opt in
      strategy = "failover";            # explicit: let the watcher move on a failed test
    };
  };
};
```

The members leave the top level: the top level now picks between `eu` and whatever is in no
group. Members can be any outbound, including subscription entries, WARP, Tor and AmneziaWG,
and other groups.

Each group has a `strategy`:

| Strategy | Picks |
|---|---|
| `selector` (default) | The first member, or the one you pick. It stays there until a pin moves it; a dead member is not routed around. |
| `failover` | Opt in to the watcher moving off a member that fails a health check. `failback` (off by default) goes back to an earlier member once it has worked three checks in a row. |
| `urltest` | Opt in to sing-box picking the fastest member, switching only when another is faster by `proxy.urlTest.tolerance`. |

`failover` is driven by `proxy-suite-outbound-groups`, which tests the members every
`interval` (30 s by default) and switches through sing-box's Clash API. A member is down after
two failed tests in a row. Watchdogs that already watch a tunnel (the AmneziaWG watchdog, the
sing-box WARP tunnel) tell it at the first sign of trouble, so their outbounds are dropped
within seconds. A watcher move does not cut existing connections: new ones go to the new
member, the old ones finish or fail on their own.

A failback — going back to an earlier member only because it works again — is a preference,
not a rescue, so it waits while the group still carries connections. The watcher asks the
Clash API for the live connections whose chains include the group and leaves the group where
it is, logging `deferring failback for <group>: N active connections`, and looks again on
each pass. The switch happens as soon as the last download or stream through the group ends.
If the API cannot be read the switch goes ahead anyway, logged once, rather than holding the
group on a guess.

Groups need the sing-box or hybrid backend. The TUN instances of sing-box have no Clash API:
there a `failover` group is a selector on its first usable member too, not a silent
`urltest`. Turn on `proxy.tun.watchGroups` if you want the TUN watcher.

## Selection is sticky

A group picks at start — the first usable member in order for `selector` and `failover`, the
fastest for `urltest` — and moves only when you ask, not to improve the pick. A faster member
does not replace a working one. A pin still picks by hand and switches live where the selector
is exposed.

The TUN and per-app instances have no Clash API and keep a `failover` group as a selector on
its first member, never sing-box's own `urltest`. Turn on `proxy.tun.watchGroups` for their
watcher; `proxy.failoverTolerance` is no longer used.

## Members from subscriptions and patterns

```nix
services.proxy-suite.proxy = {
  enable = true;
  subscriptions = [ { tag = "provider"; urlFile = "/run/secrets/provider-sub"; } ];
  groups.fast = {
    subscriptions = [ "provider" ]; # every entry the subscription holds
    match = [ "de-*" ];             # and every outbound whose tag matches
    strategy = "urltest";
  };
};
```

Listed `outbounds` come first, in their order; members pulled in by `subscriptions` or `match`
follow, ordered by `proxy.priority`.

## The top level, and priority

The top level is never watched. `proxy.selection = "first"` (the default) holds a single
outbound; `"selector"` exposes every tag to a live pin; `"failover"` is kept so old
configurations evaluate and now behaves like `"selector"` — it does not move on its own.
A dead member is a Status error, not a silent hop. Order comes from `proxy.priority`, lower
first; anything not listed follows in its usual order:

```nix
services.proxy-suite.proxy = {
  enable = true;
  selection = "first";
  priority = { eu = 10; warp = 20; };
};
```

## Several WARP devices

One WARP device is one key and one session. With several, `warp` becomes a group of them, so
rules and pins that name `warp` keep working. It stays on the first device by default; set
`warp.group.strategy = "failover"` to let the watcher move on a failed test:

```nix
services.proxy-suite = {
  enable = true;
  amneziaWg.enable = true;
  proxy.enable = true;
  warp = {
    enable = true;
    asOutbound = "interface";
    instances = 2; # warp-1 (keeps an existing registration) and warp-2
  };
};
```

Name them yourself, each with its own endpoint, through `warp.devices`:

```nix
services.proxy-suite.warp = {
  enable = true;
  asOutbound = "interface";
  devices = {
    warp-a = { };
    warp-b.endpoint = "162.159.193.10:500";
  };
  group.strategy = "failover";
};
```

Devices whose outages come at the same time (the path to Cloudflare, say) do not help each
other; a different endpoint for each, or a member that is not WARP, does.

## At runtime

```sh
proxy-ctl proxy outbounds                          # the tree: groups, members, what each uses
proxy-ctl proxy groups add eu de-vps nl-vps        # a selector group (stable)
proxy-ctl proxy groups add eu de-vps nl-vps --strategy failover
proxy-ctl proxy groups add fast --sub provider --strategy urltest
proxy-ctl proxy groups members eu add pl-vps
proxy-ctl proxy pin nl-vps --in eu                 # hold eu on nl-vps
proxy-ctl proxy unpin --in eu
proxy-ctl proxy priority eu 5                      # or: eu up, eu down, eu --clear
proxy-ctl warp restart warp-2
```

Groups added at runtime can be changed and removed there; declared ones change in Nix. In
the TUI and the GUI, the Outbounds tab shows the same tree: `space` folds a group, `p` on a
member pins it inside its group, `g` adds a group, and `+` and `-` move a top-level entry.

<!-- watchTun: begin (opt-in failover inside the TUN) -->
## Opt-in: failover inside the TUN

By default the TUN instances keep sing-box's own `urltest`; nothing below applies unless you
ask for it. With `proxy.tun.watchGroups = true`, a failover group keeps its failover
semantics inside the TUN too, as it already does for the local SOCKS/HTTP listener:

```nix
services.proxy-suite.proxy = {
  enable = true;
  tun = {
    enable = true;
    watchGroups = true; # the TUN instances get a Clash API and a watcher of their own
  };
  outbounds = [ { tag = "de-vps"; url = "http://proxy.example.com:8080"; } ];
  groups.eu.outbounds = [ "de-vps" ];
};
```

What changes:

- Each TUN backend that has a failover group gets a loopback Clash API of its own:
  `127.0.0.1:19181` for the global TUN, `127.0.0.1:19180` for the per-app TUN. Its secret is
  drawn per start, written mode `0600` and readable by root alone; it is not in
  `config.json`, so it does not reach the secrets scope.
- A watcher unit per instance (`proxy-suite-outbound-groups-tun`,
  `proxy-suite-outbound-groups-per-app-tun`) binds to that backend alone and does the same
  work as `proxy-suite-outbound-groups` for the listener: tests each failover group on its
  `interval`, moves it off a member after two misses, defers a failback while the group
  still carries connections, and honours the WARP and AmneziaWG watchdogs' hints and
  no-IPv4 verdicts.
- `proxy.selection = "failover"` is watched there too. Runtime failover groups are watched
  only when at least one declared failover group (or `failover` selection) turned the
  instance's API on at build time.

Trade-offs: an extra loopback listener per TUN instance, reachable by local users only
through a secret that root alone reads; the watcher cuts the connections still open on a
member it moves off, exactly as the listener's watcher does. A host that leaves the option
off gets none of it and behaves as before.

On a `proxy.tun.only` host there is no local listener and no listener watcher; the TUN
watcher binds to `proxy-suite-tun.service` instead, so failover still works with the TUN as
the only backend.

<!-- watchTun: end -->

## See also

- [`proxy.groups`](../options/proxy.md#services-proxy-suite-proxy-groups)
- [`proxy.priority`](../options/proxy.md#services-proxy-suite-proxy-priority)
- [`warp.devices`](../options/warp.md#services-proxy-suite-warp-devices)
- [Chain proxies and add exits](./chains.md)
