{ lib, ... }:

let
  inherit (lib) mkEnableOption mkOption types;
  inherit (import ./lib.nix { inherit lib; }) interfaceType ipv4CidrType;
in
{
  options.services.proxy-suite.proxy.tun = {
    enable = mkEnableOption "global TUN mode";

    only = mkOption {
      type = types.bool;
      default = false;
      description = ''
        Run the global TUN alone, with no local SOCKS5/HTTP listener: `proxy.socks.enable = false`.
        For a host whose apps need no system proxy. Requires `proxy.tun.enable`.
      '';
    };

    interface = mkOption {
      type = interfaceType;
      default = "singtun0";
      description = "TUN interface name.";
    };

    address = mkOption {
      type = ipv4CidrType;
      default = "172.19.0.1/30";
      description = "TUN interface IPv4 address (CIDR).";
    };

    mtu = mkOption {
      type = types.int;
      default = 1400;
      description = "TUN interface MTU.";
    };

    watchGroups = mkOption {
      type = types.bool;
      default = false;
      description = ''
        Drive failover groups of the TUN instances through a Clash API of their own, as
        `proxy-suite-outbound-groups` does for the local listener: each TUN backend gets a
        loopback API (127.0.0.1:19181, per-app TUN 19180) with a secret drawn per start and
        root's alone, and a watcher bound to that backend.

        Off (the default), the TUN instances carry no Clash API for groups and a failover group
        stays on its first usable member: no watcher means no silent move, and `urltest` is
        never substituted for it. On a `proxy.tun.only` host turn this on for true failover;
        nothing changes for accounts that leave it off.

        Only groups explicitly configured with `strategy = "failover"` are watched; the top
        level is never moved by the watcher. Requires the sing-box or hybrid backend.
      '';
    };
  };
}
