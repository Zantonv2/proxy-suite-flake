{ config, lib, pkgs, ... }:
{
  services.proxy-suite = {
  enable = true;
  proxy = {
    enable = true;
    autostart = "tun"; # optional: route the whole machine
    tun.enable = true;

    autoGroups.enable = true;

    subscriptions = [
      { tag = "main"; urlFile = "/run/secrets/main-sub"; }
      { tag = "reserve"; urlFile = "/run/secrets/reserve-sub"; }
    ];

    selection = "failover";
    priority = { home = 10; };
  };
};
}
