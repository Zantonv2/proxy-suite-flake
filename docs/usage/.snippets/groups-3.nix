{ config, lib, pkgs, ... }:
{
  services.proxy-suite.proxy = {
  enable = true;
  selection = "first";
  priority = { eu = 10; warp = 20; };
};
}
