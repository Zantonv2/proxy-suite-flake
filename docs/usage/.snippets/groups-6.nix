{ config, lib, pkgs, ... }:
{
  services.proxy-suite.proxy = {
  enable = true;
  tun = {
    enable = true;
    watchGroups = true; # the TUN instances get a Clash API and a watcher of their own
  };
  outbounds = [ { tag = "de-vps"; url = "http://proxy.example.com:8080"; } ];
  groups.eu.outbounds = [ "de-vps" ];
};
}
