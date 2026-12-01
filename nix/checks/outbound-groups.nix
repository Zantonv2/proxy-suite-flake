# proxy.groups and "failover" selection, as the module evaluates them. The start-time
# resolution itself is the outbound-disabled check (repo.nix); the watcher is proxy-ctl's.
# A failover group is only watched when explicitly configured; the top level never is.
{
  pkgs,
  checkLib,
  evalProxySuite,
  baseModule,
  rejects,
}:

let
  inherit (checkLib) startScript;

  grouped = evalProxySuite [
    baseModule
    {
      services.proxy-suite.proxy = {
        selection = "failover";
        outbounds = [
          {
            tag = "second";
            url = "http://second.example.com:8080";
          }
        ];
        groups.pool.outbounds = [
          "primary"
          "second"
        ];
        priority.pool = 1;
        # A rule may name a group like any outbound.
        routing.rules = [
          {
            outbound = "pool";
            domains = [ "example.org" ];
          }
        ];
      };
    }
  ];
  script = startScript grouped;
  # A TUN with the same failover groups but the option off: the default path.
  plainTun = evalProxySuite [
    baseModule
    {
      services.proxy-suite.proxy = {
        tun.enable = true;
        selection = "failover";
        outbounds = [
          {
            tag = "second";
            url = "http://second.example.com:8080";
          }
        ];
        groups.pool.outbounds = [
          "primary"
          "second"
        ];
        priority.pool = 1;
      };
    }
  ];
  plainTunScript = checkLib.unitScript plainTun "proxy-suite-tun";
  plainTunConfig = checkLib.mkTunConfig plainTun;

  # proxy.tun.watchGroups: an opt-in Clash API and watcher for the TUN. Off, nothing of this
  # is generated and the TUN start script keeps setting GROUPS_WATCHED=false.
  watched = evalProxySuite [
    baseModule
    {
      services.proxy-suite.proxy = {
        tun = {
          enable = true;
          watchGroups = true;
        };
        outbounds = [
          {
            tag = "second";
            url = "http://second.example.com:8080";
          }
        ];
        groups.pool = {
          outbounds = [
            "primary"
            "second"
          ];
          strategy = "failover"; # explicit: this is what the TUN watcher drives
        };
        priority.pool = 1;
      };
    }
  ];
  watchedTunConfig = checkLib.mkTunConfig watched;
  watchedTunScript = checkLib.unitScript watched "proxy-suite-tun";
  watchedUnit = watched.config.systemd.services.proxy-suite-outbound-groups-tun;

  # proxy.tun.only: no local listener, so no listener watcher either; the TUN one is what runs.
  tunOnly = evalProxySuite [
    baseModule
    {
      services.proxy-suite.proxy = {
        socks.enable = false;
        tun = {
          enable = true;
          only = true;
          watchGroups = true;
        };
        outbounds = [
          {
            tag = "second";
            url = "http://second.example.com:8080";
          }
        ];
        groups.pool = {
          outbounds = [
            "primary"
            "second"
          ];
          strategy = "failover";
        };
      };
    }
  ];
in
{
  assertions = [
    # The watcher runs beside the socks backend, and the start script resolves the groups.
    (
      let
        unit = grouped.config.systemd.services.proxy-suite-outbound-groups;
      in
      assert builtins.elem "proxy-suite-socks.service" unit.bindsTo;
      assert pkgs.lib.hasInfix "proxy groups watch" unit.serviceConfig.ExecStart;
      assert pkgs.lib.hasInfix ''"outbounds":["primary","second"]'' script;
      # The top-level "failover" wrapper is a plain selector now: it stays on its first pick
      # until a pin or a front end switches it, and it never becomes urltest.
      assert pkgs.lib.hasInfix ''{type:"selector",tag:"proxy"'' script;
      assert !(pkgs.lib.hasInfix ''{type:"urltest",tag:"proxy"'' script);
      # The failover-guard arg is kept for the jq call, but no group takes urltest just
      # because it is unwatched.
      assert pkgs.lib.hasInfix "--argjson failoverTolerance 50000" script;
      # A chain may go through a group: the detour stage takes the group names as hops.
      assert pkgs.lib.hasInfix "--argjson declared '[\"pool\"]'" script;
      true
    )

    # watchTun=false (the default): the TUN keeps a selector on its first member, with no
    # Clash API and no watcher. Nothing moves it, and no urltest is substituted silently.
    (
      assert !(plainTunConfig ? experimental);
      assert pkgs.lib.hasInfix "GROUPS_WATCHED=false" plainTunScript;
      assert !(plainTun.config.systemd.services ? proxy-suite-outbound-groups-tun);
      true
    )

    # watchTun=true: the TUN config carries its Clash API, its start script says so, and the
    # watcher binds to it alone.
    (
      assert watchedTunConfig.experimental.clash_api.external_controller == "127.0.0.1:19181";
      assert pkgs.lib.hasInfix "GROUPS_WATCHED=true" watchedTunScript;
      assert builtins.elem "proxy-suite-tun.service" watchedUnit.bindsTo;
      assert builtins.elem "proxy-suite-tun.service" watchedUnit.partOf;
      assert builtins.elem "proxy-suite-tun.service" watchedUnit.wantedBy;
      assert !(builtins.elem "proxy-suite-socks.service" watchedUnit.bindsTo);
      assert watchedUnit.environment.GROUPS_WATCH_CLASH_API == "http://127.0.0.1:19181";
      assert pkgs.lib.hasInfix "proxy-suite-tun/clash-secret"
        watchedUnit.environment.GROUPS_WATCH_CLASH_SECRET;
      assert pkgs.lib.hasInfix "proxy-suite-tun/outbounds.json"
        watchedUnit.environment.GROUPS_WATCH_INVENTORY_FILE;
      assert pkgs.lib.hasInfix "proxy-suite-outbound-groups-tun"
        watchedUnit.environment.GROUPS_WATCH_STATE_DIR;
      true
    )

    # On a TUN-only host the TUN watcher is the one that exists, bound to the TUN.
    (
      assert !(tunOnly.config.systemd.services ? proxy-suite-outbound-groups);
      assert tunOnly.config.systemd.services ? proxy-suite-outbound-groups-tun;
      assert builtins.elem "proxy-suite-tun.service"
        tunOnly.config.systemd.services.proxy-suite-outbound-groups-tun.bindsTo;
      true
    )

    # Pure XRay has neither groups nor failover selection, nor the watcher.
    (rejects "proxy.groups requires proxy.backend" [
      {
        services.proxy-suite.proxy = {
          backend = pkgs.lib.mkForce "xray";
          groups.pool.outbounds = [ "primary" ];
        };
      }
    ])
    (rejects "proxy.selection = \"failover\" requires" [
      {
        services.proxy-suite.proxy = {
          backend = pkgs.lib.mkForce "xray";
          selection = "failover";
        };
      }
    ])
    (
      let
        xray = evalProxySuite [
          baseModule
          { services.proxy-suite.proxy.backend = pkgs.lib.mkForce "xray"; }
        ];
      in
      assert !(xray.config.systemd.services ? proxy-suite-outbound-groups);
      true
    )

    # A group takes a name of its own, and has members.
    (rejects "proxy.groups names must differ" [
      { services.proxy-suite.proxy.groups.primary.outbounds = [ "primary" ]; }
    ])
    (rejects "proxy.groups names must differ" [
      { services.proxy-suite.proxy.groups.direct.outbounds = [ "primary" ]; }
    ])
    (rejects "proxy.groups need members" [
      { services.proxy-suite.proxy.groups.empty = { }; }
    ])
    (rejects "proxy.groups names may hold only" [
      { services.proxy-suite.proxy.groups."a/b".outbounds = [ "primary" ]; }
    ])
  ];
}
