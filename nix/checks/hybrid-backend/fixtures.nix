{
  checkLib,
  pkgs,
  evalProxySuite,
  mkTProxyConfig,
  mkTunConfig,
  mkPerAppTunConfig,
  shellValueByPrefix,
}:

let
  inherit (checkLib) startScript unitScript;
  generated = import ../read-generated.nix;

  hybridModule = {
    system.stateVersion = "26.05";
    services.proxy-suite = {
      enable = true;
      proxy = {
        enable = true;
        backend = "hybrid";
        selection = "selector";
        outbounds = [
          {
            tag = "primary";
            url = "vless://uuid@example.com:443?type=tcp&security=reality&pbk=pubkey&fp=qq&sni=last.fm&sid=8a54&spx=%2F-%2Fen%2Fgp%2Fbestsellers&flow=xtls-rprx-vision&encryption=none";
          }
          {
            tag = "xray-only";
            url = "vless://uuid@example.com:443?type=xhttp&security=tls&sni=cdn.example.com&host=cdn.example.com&path=%2Fx";
          }
        ];
        tproxy.enable = true;
        tun.enable = true;
      };
      perAppRouting.tun.enable = true;
    };
  };
  hybridFixture = evalProxySuite [ hybridModule ];
  hybridXmuxStartScript = startScript (evalProxySuite [
    hybridModule
    { services.proxy-suite.proxy.xray.xhttpXmux.hKeepAlivePeriod = 10; }
  ]);
  hybridTproxyConfig = mkTProxyConfig hybridFixture;
  hybridTunConfig = mkTunConfig hybridFixture;
  hybridPerAppTunConfig = mkPerAppTunConfig hybridFixture;
  singBoxFixture = evalProxySuite [
    {
      system.stateVersion = "26.05";
      services.proxy-suite = {
        enable = true;
        proxy = {
          enable = true;
          outbounds = [
            {
              tag = "primary";
              url = "vless://uuid@example.com:443?type=tcp&security=reality&pbk=pubkey&fp=qq&sni=last.fm&sid=8a54&flow=xtls-rprx-vision&encryption=none";
            }
          ];
          tproxy.enable = true;
          tun.enable = true;
        };
        perAppRouting.tun.enable = true;
      };
    }
  ];
  singBoxTunConfig = mkTunConfig singBoxFixture;
  hybridStartScript = startScript hybridFixture;
  hybridTunStartScript = unitScript hybridFixture "proxy-suite-tun";
  hybridPerAppTunStartScript = unitScript hybridFixture "proxy-suite-per-app-tun";
  hybridBackendJqFilter =
    import ../../../modules/proxy-suite/service/script-blocks/backend-jq-filter.nix
      {
        lib = pkgs.lib;
        proxyInboundsGuardPrivate = false;
        pureXrayEnabled = false;
        selectionMode = hybridFixture.config.services.proxy-suite.proxy.selection;
      };

  hybridXrayRawFixture = evalProxySuite [
    {
      system.stateVersion = "26.05";
      services.proxy-suite = {
        enable = true;
        proxy = {
          enable = true;
          backend = "hybrid";
          outbounds = [
            {
              tag = "raw-xray";
              xrayJson = {
                protocol = "freedom";
                settings = { };
              };
            }
          ];
        };
      };
    }
  ];
  hybridXrayRawStartScript = startScript hybridXrayRawFixture;

  hybridSubscriptionFixture = evalProxySuite [
    {
      system.stateVersion = "26.05";
      services.proxy-suite = {
        enable = true;
        proxy = {
          enable = true;
          backend = "hybrid";
          subscriptions = [
            {
              tag = "community";
              url = "https://example.com/hybrid-sub";
            }
          ];
          selection = "selector";
        };
      };
    }
  ];
  hybridSubscriptionStartScript = startScript hybridSubscriptionFixture;
  hybridSubscriptionUpdateScript = unitScript hybridSubscriptionFixture "proxy-suite-subscription-update";

  # The DNS side of a hybrid route mode: the bridge rule at the head of the rendered
  # dns.rules, the browserDoh canary and .onion rule after the user's, the composed mirror
  # at the tail. Tor provides the .onion rule, so its place is checked too.
  hybridDnsModule = {
    system.stateVersion = "26.05";
    services.proxy-suite = {
      enable = true;
      tor = {
        enable = true;
        asOutbound = true;
      };
      proxy = {
        enable = true;
        backend = "hybrid";
        selection = "selector";
        outbounds = [
          {
            tag = "primary";
            url = "vless://uuid@example.com:443?type=tcp&security=reality&pbk=pubkey&fp=qq&sni=last.fm&sid=8a54&spx=%2F-%2Fen%2Fgp%2Fbestsellers&flow=xtls-rprx-vision&encryption=none";
          }
        ];
        routing = {
          proxy.domains = [ "proxied.example" ];
          direct.domains = [ "direct.example" ];
          block.domains = [ "blocked.example" ];
        };
        tproxy.enable = true;
      };
    };
  };
  hybridDnsFixture = evalProxySuite [ hybridDnsModule ];
  hybridDnsUserRule = {
    domain_suffix = [ "corp.example" ];
    server = "local";
  };
  hybridDnsUserFixture = evalProxySuite [
    hybridDnsModule
    { services.proxy-suite.proxy.dns.singBox.rules = [ hybridDnsUserRule ]; }
  ];
  hybridDnsTproxyConfig = mkTProxyConfig hybridDnsFixture;
  hybridDnsUserTproxyConfig = mkTProxyConfig hybridDnsUserFixture;
  hybridDnsTproxyConfigJson = pkgs.writeText "proxy-suite-hybrid-dns-check.json" (
    builtins.toJSON hybridDnsTproxyConfig
  );
  hybridDnsUserTproxyConfigJson = pkgs.writeText "proxy-suite-hybrid-dns-user-check.json" (
    builtins.toJSON hybridDnsUserTproxyConfig
  );
  hybridDnsRouteModeRulesJson = pkgs.writeText "proxy-suite-hybrid-dns-route-mode-check.json" (
    builtins.toJSON (checkLib.mkRouteModeRules hybridDnsFixture)
  );
  hybridDnsJqFilter =
    import ../../../modules/proxy-suite/service/script-blocks/backend-jq-filter.nix
      {
        lib = pkgs.lib;
        proxyInboundsGuardPrivate = false;
        pureXrayEnabled = false;
        selectionMode = hybridDnsFixture.config.services.proxy-suite.proxy.selection;
        userDnsRules = hybridDnsFixture.config.services.proxy-suite.proxy.dns.singBox.rules;
      };
  hybridDnsUserJqFilter =
    import ../../../modules/proxy-suite/service/script-blocks/backend-jq-filter.nix
      {
        lib = pkgs.lib;
        proxyInboundsGuardPrivate = false;
        pureXrayEnabled = false;
        selectionMode = hybridDnsUserFixture.config.services.proxy-suite.proxy.selection;
        userDnsRules = hybridDnsUserFixture.config.services.proxy-suite.proxy.dns.singBox.rules;
      };
  hybridDnsJqFilterFile = pkgs.writeText "proxy-suite-hybrid-dns-filter-check.jq" hybridDnsJqFilter;
  hybridDnsUserJqFilterFile = pkgs.writeText "proxy-suite-hybrid-dns-user-filter-check.jq" hybridDnsUserJqFilter;
in
{
  inherit
    hybridBackendJqFilter
    hybridDnsFixture
    hybridDnsJqFilter
    hybridDnsJqFilterFile
    hybridDnsRouteModeRulesJson
    hybridDnsTproxyConfig
    hybridDnsTproxyConfigJson
    hybridDnsUserJqFilter
    hybridDnsUserJqFilterFile
    hybridDnsUserRule
    hybridDnsUserTproxyConfig
    hybridDnsUserTproxyConfigJson
    hybridFixture
    hybridPerAppTunStartScript
    hybridStartScript
    hybridSubscriptionStartScript
    hybridSubscriptionUpdateScript
    hybridPerAppTunConfig
    hybridTproxyConfig
    hybridTunConfig
    hybridTunStartScript
    hybridXmuxStartScript
    hybridXrayRawStartScript
    singBoxTunConfig
    ;
}
