# D-Bus API for front ends that should not parse proxy-ctl's text (docs/dbus-draft.md).
#
# New in lane C. This file is not imported by options/default.nix: that file is owned by
# another lane. To turn it on, import it from a local module (or from options/default.nix
# once the lane lands) and, in service/default.nix where control.proxyCtl is in scope, add
# the package and environment the daemon needs:
#
#   services.proxy-suite.internal.services.proxy-suite-dbus.path = [ control.proxyCtl ];
#   # The stub finds proxy-ctl on PATH; a production daemon wants PROXY_CTL set explicitly.
#
# The unit is deliberately independent of proxy-suite-socks, TUN and the rest: Status must
# work with everything stopped. With package = null it runs scripts/proxy-dbus-stub.py,
# which is a smoke-test server, not the production API; enabling it in a real
# configuration means setting package or accepting that stub.
#
# Where the pieces come from:
#   - Status:    proxy-ctl status --json            (proxy_ctl._status_snapshot)
#   - Outbounds: proxy-ctl status --tab outbounds   (proxy_model.outbound_rows)
#   - Test:      TCP connect to /run/proxy-suite-*/outbound-endpoints.json (no Clash API)
#   - Pin:       proxy-ctl proxy pin <tag> [--in <group>]; D-Bus takes (tag, group)
#   - SetMode:   proxy-suite-route-mode@<mode>.service
#   - Set*:      proxy-suite-socks / proxy-suite-tun / proxy-suite-zapret units
#
# Scope checks (userControl's routing/services) belong in the daemon, by peer uid: a D-Bus
# bus policy cannot see userControl.scopes. See docs/dbus-draft.md, "Permissions".
{
  config,
  lib,
  pkgs,
  ...
}:

let
  inherit (lib) mkEnableOption mkOption types;

  cfg = config.services.proxy-suite;
  s = cfg.dbus;

  # PyGObject is present on a desktop session; this is only the stub's dependency. A real
  # daemon sets dbus.package and the stub is not built.
  stubPython = pkgs.python3.withPackages (ps: [ ps.pygobject3 ]);

  execStart =
    if s.package != null then
      "${s.package}/bin/proxy-suite-dbus"
    else
      "${stubPython}/bin/python3 ${../../scripts/proxy-dbus-stub.py} --bus ${s.bus} --name ${s.busName} --interval ${toString s.refreshInterval} --schema ${toString s.schemaVersion}${
        lib.optionalString (!s.includeTunInventory) " --no-tun"
      }";
in
{
  options.services.proxy-suite.dbus = {
    enable = mkEnableOption "the proxy-suite D-Bus API for desktop front ends" // {
      description = ''
        Serve io.github.FUFSoB.ProxySuite on the system or session bus. Off by default:
        the interface is a draft, and the unit starts only once a daemon package is set or
        the stub is deliberately chosen.

        Read-only calls need no privileges; Pin, SetMode and the Set* switches require
        root or the matching userControl scope. Test is a TCP ping, not a Clash API call.
        See docs/dbus-draft.md.
      '';
    };

    package = mkOption {
      type = types.nullOr types.package;
      default = null;
      description = ''
        The D-Bus daemon package; it must install bin/proxy-suite-dbus. When null, the
        unit runs scripts/proxy-dbus-stub.py with PyGObject, for a Noctalia smoke test
        only: the stub has no authorization, and its Test times TCP connects rather than
        the real backend.
      '';
      example = lib.literalExpression "pkgs.callPackage ./dbus-daemon.nix { }";
    };

    bus = mkOption {
      type = types.enum [
        "system"
        "session"
      ];
      default = "system";
      description = ''
        Bus to own busName on. system is the production choice: one root daemon can read
        the root-only runtime files and start units. session is for rootless hosts and for
        the stub; on a home-manager host the user already has all the rights it needs.
      '';
    };

    busName = mkOption {
      type = types.strMatching "[A-Za-z_][A-Za-z0-9_]*([.][A-Za-z_][A-Za-z0-9_]*)+";
      default = "io.github.FUFSoB.ProxySuite";
      description = ''
        D-Bus name to own. Keep the default for the contract; a suffix is useful for a
        second instance on the session bus during development.
      '';
      example = "io.github.FUFSoB.ProxySuite.Stub";
    };

    objectPath = mkOption {
      type = types.strMatching "/[A-Za-z0-9_/]*";
      default = "/io/github/FUFSoB/ProxySuite";
      description = "Object path of the manager interface.";
    };

    schemaVersion = mkOption {
      type = types.ints.between 1 1000;
      default = 1;
      description = ''
        Value of the SchemaVersion property and of every payload's schemaVersion. Bump
        only for a breaking JSON change; additive fields keep the number. The D-Bus
        signature is versioned by the interface name instead (docs/dbus-draft.md).
      '';
    };

    refreshInterval = mkOption {
      type = types.ints.positive;
      default = 5;
      description = ''
        Seconds between status refreshes, and the floor between two PropertiesChanged
        signals. The daemon also watches the runtime files with inotify when it can.
      '';
    };

    testTimeoutMs = mkOption {
      type = types.ints.between 100 120000;
      default = 3000;
      description = ''
        Timeout for one TCP-connect test, in milliseconds. Matches `proxy-ctl proxy
        outbounds test --ping`; there is no URL-delay probe.
      '';
    };

    includeTunInventory = mkOption {
      type = types.bool;
      default = true;
      description = ''
        Read <runtimeDir>/proxy-suite-tun/outbounds.json and
        <runtimeDir>/proxy-suite-per-app-tun/outbounds.json alongside the socks inventory.
        This is what makes Outbounds() useful on a TUN-only host, where the CLI's
        inventory is empty.
      '';
    };

    serviceName = mkOption {
      type = types.strMatching "[A-Za-z0-9@_.-]+";
      default = "proxy-suite-dbus";
      description = "Name of the unit declared under services.proxy-suite.internal.services.";
    };

    group = mkOption {
      type = types.strMatching "^[a-z_][a-z0-9_-]*$";
      default = "proxy-suite";
      description = ''
        Group whose members are recognized for the scope check. Keep it equal to
        userControl.group; the daemon reads the same group table, so this is only a
        fallback for a daemon that cannot reach the userControl options.
      '';
    };
  };

  config = lib.mkIf (cfg.enable && s.enable) {
    # Declared through the host-neutral unit set, as every other proxy-suite service is.
    # The NixOS and system-manager adapters install it; the rootless adapters render it as
    # a user unit, which is why the session bus is the useful choice there.
    services.proxy-suite.internal.services.${s.serviceName} = {
      description = "proxy-suite - D-Bus API for desktop front ends";
      # Status must also work with every proxy-suite unit stopped, so do not BindsTo them.
      # Only the bus itself is a hard prerequisite; a session unit has no dbus.service.
      after = lib.optional (s.bus == "system") "dbus.service";
      wantedBy = if s.bus == "system" then [ "multi-user.target" ] else [ "default.target" ];

      serviceConfig = {
        ExecStart = execStart;
        Restart = "on-failure";
        RestartSec = 5;
        # Root needs no capability for this: reads runtime files, talks to systemd over the
        # system bus, and opens TCP connections to outbound servers for Test. A session
        # instance is the user.
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectClock = true;
        ProtectControlGroups = true;
        ProtectHostname = true;
        ProtectKernelLogs = true;
        ProtectKernelModules = true;
        ProtectKernelTunables = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
        ];
        # No IPAddressAllow/Deny: Test dials the outbound servers recorded in the endpoints
        # file, which are arbitrary addresses. Nothing else leaves the host.
      }
      // lib.optionalAttrs (s.bus == "system") {
        User = "root";
        # The runtime and state directories are root's; the daemon reads, never writes.
        CapabilityBoundingSet = [ "" ];
      };

      environment = {
        PROXY_SUITE_RUNTIME_DIR = cfg.host.runtimeDir;
        PROXY_SUITE_DBUS_BUS = s.bus;
        PROXY_SUITE_DBUS_SCHEMA = toString s.schemaVersion;
        PROXY_SUITE_DBUS_GROUP = s.group;
        PROXY_SUITE_DBUS_TEST_TIMEOUT_MS = toString s.testTimeoutMs;
      };
    };

    # TODO(wiring, service/default.nix): add
    #   path = [ control.proxyCtl ];
    # so the stub finds proxy-ctl without a system-wide PATH, and once the real daemon
    # lands, replace package = null with its package.
    #
    # TODO(status): Status and Outbounds should be one refresh that reads the inventory
    # once and runs proxy-ctl status --json plus status --tab outbounds together;
    # proxy_model memoizes only inside one process, not across two exec calls.
    #
    # TODO(policy): NixOS hosts need a D-Bus policy that lets local users call the
    # interface and receive PropertiesChanged. That is host configuration, not this module.
  };
}
