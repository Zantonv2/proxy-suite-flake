{
  checkLib,
  pkgs,
  evalProxySuite,
  mkTProxyConfig,
  mkTunConfig,
  mkPerAppTunConfig,
  shellValueByPrefix,
  checkConstants,
}:

let
  fixtures = import ./hybrid-backend/fixtures.nix {
    inherit checkLib;
    inherit
      pkgs
      evalProxySuite
      mkTProxyConfig
      mkTunConfig
      mkPerAppTunConfig
      shellValueByPrefix
      ;
  };

  inherit (fixtures)
    hybridBackendJqFilter
    hybridDnsJqFilterFile
    hybridDnsRouteModeRulesJson
    hybridDnsTproxyConfigJson
    hybridDnsUserJqFilterFile
    hybridDnsUserTproxyConfigJson
    hybridFixture
    hybridPerAppTunConfig
    hybridPerAppTunStartScript
    hybridStartScript
    hybridSubscriptionStartScript
    hybridSubscriptionUpdateScript
    hybridTproxyConfig
    hybridTunConfig
    hybridTunStartScript
    hybridXmuxStartScript
    hybridXrayRawStartScript
    singBoxTunConfig
    ;

  fillTemplate = import ../../modules/proxy-suite/lib/fill-template.nix;
  dnsRulesRuntime =
    pkgs.runCommand "proxy-suite-hybrid-backend-check"
      {
        nativeBuildInputs = [ pkgs.jq ];
      }
      (
        fillTemplate ./hybrid-backend/dns-rules.template.sh {
          composeJq = pkgs.lib.escapeShellArg ../../modules/proxy-suite/service/script-blocks/routing-compose.jq;
          routeModeRules = pkgs.lib.escapeShellArg hybridDnsRouteModeRulesJson;
          tproxyConfig = pkgs.lib.escapeShellArg hybridDnsTproxyConfigJson;
          jqFilter = pkgs.lib.escapeShellArg hybridDnsJqFilterFile;
          userTproxyConfig = pkgs.lib.escapeShellArg hybridDnsUserTproxyConfigJson;
          userJqFilter = pkgs.lib.escapeShellArg hybridDnsUserJqFilterFile;
        }
      );
in
{
  inherit dnsRulesRuntime;

  assertions = [
    # -- hybrid backend: sing-box frontend with XRay loopback sidecar --
    (
      let
        dnsBridgeInbound = builtins.head (
          builtins.filter (inbound: inbound.tag == "xray-dns-in") hybridTproxyConfig.inbounds
        );
        mixedInbound = builtins.head (
          builtins.filter (inbound: inbound.tag == "mixed-in") hybridTproxyConfig.inbounds
        );
        tproxyInbound = builtins.head (
          builtins.filter (inbound: inbound.tag == "tproxy-in") hybridTproxyConfig.inbounds
        );
        tunDnsBridgeInbound = builtins.head (
          builtins.filter (inbound: inbound.tag == "xray-dns-in") hybridTunConfig.inbounds
        );
        dnsBridgeRouteRule = builtins.head (
          builtins.filter (
            rule:
            (rule.action or "") == "hijack-dns" && (rule ? inbound) && builtins.elem "xray-dns-in" rule.inbound
          ) hybridTproxyConfig.route.rules
        );
        bridgeDnsRule = {
          inbound = [ "xray-dns-in" ];
          server = "local";
        };
        isBridgeDnsRule =
          rule: (rule.inbound or [ ]) == [ "xray-dns-in" ] && (rule.server or "") == "local";
      in
      assert hybridFixture.config.services.proxy-suite.proxy.backend == "hybrid";
      assert hybridTproxyConfig ? route;
      assert !(hybridTproxyConfig ? routing);
      assert dnsBridgeInbound.type == "direct";
      assert dnsBridgeInbound.listen == "127.0.0.1";
      assert dnsBridgeInbound.listen_port == checkConstants.xrayDnsBridgePorts.socks;
      assert mixedInbound.type == "mixed";
      assert tproxyInbound.type == "tproxy";
      assert tunDnsBridgeInbound.listen_port == checkConstants.xrayDnsBridgePorts.tun;
      assert
        dnsBridgeRouteRule.network == [
          "tcp"
          "udp"
        ];
      # The sidecar's own lookups answer from "local" (direct), ahead of every other rule.
      assert builtins.head hybridTproxyConfig.dns.rules == bridgeDnsRule;
      assert builtins.head hybridTunConfig.dns.rules == bridgeDnsRule;
      assert builtins.head hybridPerAppTunConfig.dns.rules == bridgeDnsRule;
      # Pure sing-box has no sidecar, so no bridge inbound or rule.
      assert !(builtins.any isBridgeDnsRule singBoxTunConfig.dns.rules);
      assert !(builtins.any (inbound: inbound.tag == "xray-dns-in") singBoxTunConfig.inbounds);
      assert pkgs.lib.hasInfix "/bin/sing-box run -c" hybridStartScript;
      assert pkgs.lib.hasInfix "/bin/xray run -c" hybridStartScript;
      assert pkgs.lib.hasInfix "xray-sidecar.json" hybridStartScript;
      # A normal stop leaves the unit inactive, not failed.
      assert pkgs.lib.hasInfix "trap 'exit 0' INT TERM" hybridStartScript;
      assert !(pkgs.lib.hasInfix "exit 143" hybridStartScript);
      assert pkgs.lib.hasInfix "XRAY_SIDECAR_PORT=${toString checkConstants.xraySidecarPorts.socks}"
        hybridStartScript;
      assert pkgs.lib.hasInfix "XRAY_SIDECAR_DNS_PORT=${toString checkConstants.xrayDnsBridgePorts.socks}"
        hybridStartScript;
      assert pkgs.lib.hasInfix "XRAY_SIDECAR_PORT=${toString checkConstants.xraySidecarPorts.tun}"
        hybridTunStartScript;
      assert pkgs.lib.hasInfix "XRAY_SIDECAR_DNS_PORT=${toString checkConstants.xrayDnsBridgePorts.tun}"
        hybridTunStartScript;
      assert pkgs.lib.hasInfix "XRAY_SIDECAR_PORT=${toString checkConstants.xraySidecarPorts.perAppTun}"
        hybridPerAppTunStartScript;
      assert pkgs.lib.hasInfix
        "XRAY_SIDECAR_DNS_PORT=${toString checkConstants.xrayDnsBridgePorts.perAppTun}"
        hybridPerAppTunStartScript;
      assert pkgs.lib.hasInfix "--backend sing-box" hybridStartScript;
      assert pkgs.lib.hasInfix "--backend xray" hybridStartScript;
      assert pkgs.lib.hasInfix "_proxy_suite_add_xray_sidecar_ob" hybridStartScript;
      # proxy.xray.xhttpXmux reaches the sidecar's outbounds, and nothing without it.
      assert !pkgs.lib.hasInfix "xmux" hybridStartScript;
      assert pkgs.lib.hasInfix ''.streamSettings.xhttpSettings.extra.xmux = {"hKeepAlivePeriod":10}''
        hybridXmuxStartScript;
      # The outbounds test pings a sidecar outbound's real server, over UDP when XRay dials
      # XHTTP over HTTP/3 or mKCP: no TCP handshake to time there.
      assert pkgs.lib.hasInfix ''.streamSettings.tlsSettings.alpn? == ["h3"]'' hybridStartScript;
      assert pkgs.lib.hasInfix ''$net == "kcp"'' hybridStartScript;
      assert pkgs.lib.hasInfix "hybrid XRay json sidecar" hybridXrayRawStartScript;
      assert pkgs.lib.hasInfix ''{type: "vless", tag: $tag, server: "127.0.0.1"''
        hybridXrayRawStartScript;
      assert pkgs.lib.hasInfix ''packet_encoding: "xudp"'' hybridXrayRawStartScript;
      assert pkgs.lib.hasInfix "user: [$tag]" hybridXrayRawStartScript;
      assert pkgs.lib.hasInfix "{routing_mark: 2}" hybridXrayRawStartScript;
      assert pkgs.lib.hasInfix "sing_box_preserved_rules" hybridBackendJqFilter;
      assert pkgs.lib.hasInfix "sing_box_preserved_dns" hybridBackendJqFilter;
      assert pkgs.lib.hasInfix "xray-dns-in" hybridBackendJqFilter;
      assert pkgs.lib.hasInfix "--backend hybrid" hybridSubscriptionStartScript;
      assert pkgs.lib.hasInfix "--backend hybrid" hybridSubscriptionUpdateScript;
      assert pkgs.lib.hasInfix
        ''type == "object" and (.singBox | type == "array") and (.xray | type == "array")''
        hybridSubscriptionStartScript;
      assert pkgs.lib.hasInfix ".singBox" hybridSubscriptionStartScript;
      assert pkgs.lib.hasInfix "_proxy_suite_add_xray_sidecar_obs \"$(" hybridSubscriptionStartScript;
      assert pkgs.lib.hasInfix "_proxy_suite_add_xray_sidecar_ob" hybridSubscriptionStartScript;
      # A subscription entry only XRay parsed, whose subscription chains through sing-box, is
      # left out like a runtime one rather than failing the start.
      assert pkgs.lib.hasInfix ''.sidecar == true and ($s // "" | startswith("sub:"))'' hybridStartScript;
      true
    )
  ];
}
