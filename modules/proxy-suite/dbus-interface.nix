# Production D-Bus API for front ends that should not parse proxy-ctl's text.
#
# The daemon is pkgs/proxy-suite-dbus: Python 3 + dbus-next, no PyGObject, no GLib.
# It owns io.github.FUFSoB.ProxySuite on the system bus by default (root, because it
# runs systemctl and reads the root-only runtime inventories), with a session-bus mode
# for rootless hosts. See docs/dbus-draft.md.
#
# Where the pieces come from:
#   - Status:    proxy-ctl status --json
#   - Outbounds: proxy-ctl status --tab outbounds, plus the socks/TUN/per-app inventories
#   - Test:      direct TCP/TLS probe of /run/proxy-suite-*/outbound-endpoints.json (no Clash API)
#   - Pin:       proxy-ctl proxy pin <tag> [--in <group>]; D-Bus takes (tag, group)
#   - SetMode:   proxy-suite-route-mode@<mode>.service
#   - Set*:      proxy-suite-socks / proxy-suite-tun / proxy-suite-zapret units
#
# Scope checks (userControl's routing/services) happen in the daemon, by peer uid: a
# D-Bus bus policy cannot see userControl.scopes.
{
  config,
  lib,
  pkgs,
  options,
  ...
}:

let
  inherit (lib) mkEnableOption mkOption types;

  cfg = config.services.proxy-suite;
  s = cfg.dbus;

  defaultPackage = pkgs.callPackage ../../pkgs/proxy-suite-dbus.nix { };

  # The daemon reads this as [{"name": ..., "scopes": [...]}]. An empty scopes list
  # means all scopes, as userControl.scopes does.
  userControlGroups = lib.optionals cfg.userControl.enable (
    [
      {
        name = cfg.userControl.group;
        scopes = cfg.userControl.scopes;
      }
    ]
    ++ lib.mapAttrsToList (name: group: {
      inherit name;
      inherit (group) scopes;
    }) cfg.userControl.groups
  );

  execStart = lib.escapeShellArgs (
    [
      "${s.package}/bin/proxy-suite-dbus"
      "--bus"
      s.bus
      "--name"
      s.busName
      "--object-path"
      s.objectPath
      "--schema"
      (toString s.schemaVersion)
      "--interval"
      (toString s.refreshInterval)
      "--timeout-ms"
      (toString s.testTimeoutMs)
    ]
    ++ lib.optional (!s.includeTunInventory) "--no-tun"
  );

  environment = {
    PROXY_SUITE_RUNTIME_DIR = cfg.host.runtimeDir;
    PROXY_SUITE_STATE_DIR = cfg.host.stateDir;
    # proxy.tproxy.proxyMark: Test marks its direct probes with it (root only), so a local
    # TProxy/AWG/WARP rule keeps them out of the proxy.
    PROXY_MARK = toString cfg.proxy.tproxy.proxyMark;
    PROXY_SUITE_DBUS_BUS = s.bus;
    PROXY_SUITE_DBUS_NAME = s.busName;
    PROXY_SUITE_DBUS_OBJECT_PATH = s.objectPath;
    PROXY_SUITE_DBUS_SCHEMA = toString s.schemaVersion;
    PROXY_SUITE_DBUS_INTERVAL = toString s.refreshInterval;
    PROXY_SUITE_DBUS_TEST_TIMEOUT_MS = toString s.testTimeoutMs;
    PROXY_SUITE_DBUS_INCLUDE_TUN = if s.includeTunInventory then "1" else "0";
    PROXY_SUITE_DBUS_SYSTEMCTL = cfg.host.systemctl;
    PROXY_SUITE_DBUS_SERVICE_MANAGER = cfg.host.serviceManager;
    PROXY_SUITE_DBUS_USER_CONTROL = builtins.toJSON userControlGroups;
  }
  // lib.optionalAttrs (cfg.internal.proxyCtl != null) {
    PROXY_CTL = "${cfg.internal.proxyCtl}/bin/proxy-ctl";
  };

  # A system-bus policy: root owns the name, every local user may call the interface
  # and receive PropertiesChanged. The daemon, not the bus, decides scopes.
  policyFile = pkgs.writeTextFile {
    name = "proxy-suite-dbus-policy";
    destination = "/share/dbus-1/system.d/${s.busName}.conf";
    text = ''
      <!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
       "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
      <busconfig>
        <policy user="root">
          <allow own="${s.busName}"/>
          <allow send_destination="${s.busName}"/>
          <allow receive_sender="${s.busName}"/>
        </policy>
        <policy context="default">
          <allow send_destination="${s.busName}"/>
          <allow receive_sender="${s.busName}"/>
        </policy>
      </busconfig>
    '';
  };

  # NixOS renders services.dbus.packages; system-manager has no such option and
  # reads /etc/dbus-1/system.d, which environment.etc writes. Home-manager is session
  # bus only, where no policy file is needed. Do not read cfg here: that would make the
  # option set depend on config and recurse through services.dbus.packages.
  hasDbusPackages = options ? services && options.services ? dbus && options.services.dbus ? packages;
  hasEnvironmentEtc = options ? environment && options.environment ? etc;
in
{
  options.services.proxy-suite.dbus = {
    enable = mkEnableOption "the proxy-suite D-Bus API for desktop front ends" // {
      description = ''
        Serve io.github.FUFSoB.ProxySuite on the system or session bus. Off by default.

        Read-only calls need no privileges; Pin and SetMode require root or the routing
        userControl scope, the Set* switches the services scope, and Test any userControl
        group. Test is a direct TCP/TLS probe from outbound-endpoints.json, not a Clash API call.
        See docs/dbus-draft.md.
      '';
    };

    package = mkOption {
      type = types.package;
      default = defaultPackage;
      defaultText = lib.literalExpression "pkgs.callPackage ../../pkgs/proxy-suite-dbus.nix { }";
      description = ''
        The D-Bus daemon package; it must install bin/proxy-suite-dbus. The default is
        built from pkgs/proxy-suite-dbus.nix with python3 + dbus-next, chosen over
        pydbus/PyGObject to keep GLib out of a service that only needs D-Bus and sockets.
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
        the root-only runtime files and drive systemctl. session is for rootless hosts,
        where the caller is already the owning user.
      '';
    };

    busName = mkOption {
      type = types.strMatching "[A-Za-z_][A-Za-z0-9_]*([.][A-Za-z_][A-Za-z0-9_]*)+";
      default = "io.github.FUFSoB.ProxySuite";
      description = ''
        D-Bus name to own. Keep the default for the contract; a suffix is useful for a
        second instance on a private bus during development. The interface name stays
        io.github.FUFSoB.ProxySuite either way.
      '';
      example = "io.github.FUFSoB.ProxySuite.Dev";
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
        signals. A change found by a method call is cached immediately and announced by
        the next refresh.
      '';
    };

    testTimeoutMs = mkOption {
      type = types.ints.between 100 120000;
      default = 3000;
      description = ''
        Timeout for one direct-probe test (the TCP handshake, and the TLS handshake when the
        port speaks TLS), in milliseconds. Matches proxy-ctl proxy outbounds test --ping;
        there is no URL-delay probe.
      '';
    };

    includeTunInventory = mkOption {
      type = types.bool;
      default = true;
      description = ''
        Read <runtimeDir>/proxy-suite-tun/outbounds.json and
        <runtimeDir>/proxy-suite-per-app-tun/outbounds.json alongside the socks
        inventory. This is what makes Outbounds() useful on a TUN-only host, where the
        CLI's inventory is empty.
      '';
    };

    serviceName = mkOption {
      type = types.strMatching "[A-Za-z0-9@_.-]+";
      default = "proxy-suite-dbus";
      description = "Name of the unit declared under services.proxy-suite.internal.services.";
    };
  };

  config = lib.mkIf (cfg.enable && s.enable) (
    lib.mkMerge [
      {
        # Declared through the host-neutral unit set, as every other proxy-suite service is.
        services.proxy-suite.internal.services.${s.serviceName} = {
          description = "proxy-suite - D-Bus API for desktop front ends";
          # Status must also work with every proxy-suite unit stopped, so do not BindsTo
          # them. Only the bus itself is a hard prerequisite; a session unit has no
          # dbus.service.
          after = lib.optional (s.bus == "system") "dbus.service";
          wantedBy = if s.bus == "system" then [ "multi-user.target" ] else [ "default.target" ];

          # proxy-ctl itself shells out to systemctl, so keep systemd's tools on PATH.
          path = lib.optional (cfg.host.serviceManager != "supervisor") pkgs.systemd;

          inherit environment;

          serviceConfig = {
            ExecStart = execStart;
            Restart = "on-failure";
            RestartSec = 5;
            # Reads runtime files, talks to systemd over the system bus, and opens TCP
            # connections to outbound servers for Test. No secrets, no writes.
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
            ProtectProc = "invisible";
            RestrictNamespaces = true;
            RestrictRealtime = true;
            RestrictSUIDSGID = true;
            LockPersonality = true;
            SystemCallArchitectures = "native";
            RestrictAddressFamilies = [
              "AF_UNIX"
              "AF_INET"
              "AF_INET6"
            ];
            # No IPAddressAllow/Deny: Test dials the outbound servers recorded in the
            # endpoints file, which are arbitrary addresses. Nothing else leaves the host.
          }
          // lib.optionalAttrs (s.bus == "system") {
            User = "root";
            # CAP_NET_ADMIN is the one capability Test needs: SO_MARK on its probe sockets,
            # so a local TProxy/AWG/WARP rule keeps the direct probe out of the proxy. It
            # reads runtime files, talks D-Bus and opens the servers' TCP connections;
            # nothing else.
            CapabilityBoundingSet = [ "CAP_NET_ADMIN" ];
          };
        };

        # The daemon belongs to the host's package set, like proxy-ctl.
        services.proxy-suite.internal.packages = [ s.package ];
      }

      (lib.mkIf (s.bus == "system") (
        lib.mkMerge [
          # NixOS has services.dbus; its packages render into /etc/dbus-1/system.d.
          (lib.optionalAttrs hasDbusPackages {
            services.dbus.packages = [ policyFile ];
          })
          # system-manager has no services.dbus; dbus-broker reads /etc/dbus-1/system.d.
          (lib.optionalAttrs (!hasDbusPackages && hasEnvironmentEtc) {
            environment.etc."dbus-1/system.d/${s.busName}.conf".source = policyFile;
          })
        ]
      ))

      # A rootless host's unit cannot own a name on the system bus.
      (lib.optionalAttrs (options ? warnings) {
        warnings = lib.optional (!cfg.host.privileged && s.bus == "system") (
          "proxy-suite: dbus.bus is \"system\" on a rootless host; set services.proxy-suite.dbus.bus = \"session\""
        );
      })
    ]
  );
}
