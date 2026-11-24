{ config, lib, pkgs, ... }:
{
  services.proxy-suite = {
  enable = true;
  proxy = {
    enable = true;
    autostart = "tun"; # no SOCKS listener needed
    tun.enable = true;

    autoGroups = {
      enable = true;
      whitelistTokens = [ "WL" "WLTE" "LTE" "🏳️" ];
    };

    subscriptions = [
      { tag = "home-sub"; urlFile = "/run/secrets/home-sub"; }
      { tag = "mobile-wl"; urlFile = "/run/secrets/mobile-wl-sub"; }
    ];

    # The top level picks whitelist first: only WL entries carry the traffic.
    selection = "first";
    priority = { whitelist = 0; home = 100; };
  };
};
}
