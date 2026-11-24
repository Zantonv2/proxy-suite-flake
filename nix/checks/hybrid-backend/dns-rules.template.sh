# The hybrid DNS filter over the rendered config, with the route mode the start script
# composes: no mode may drop the XRay sidecar's bridge rule, and it leads every mode.
set -eu
export HOME=$PWD
mkdir work
cd work

# The DNS mirror the default route mode composes, as start-scripts.nix does it.
jq -c --arg mode blacklist --slurpfile runtime <(printf '%s' '[]') -f @composeJq@ @routeModeRules@ > composed.json
jq -c '.dns' composed.json > route-dns.json
jq '.staticDnsCount' composed.json > static-dns-count
test "$(cat static-dns-count)" -gt 0
test "$(jq 'length' route-dns.json)" -gt 0

# $1 name, $2 rendered config, $3 filter, $4 clear_dns_rules
run_filter() {
  jq \
    --slurpfile obs <(printf '%s' '[]') \
    --slurpfile probe_inbounds <(printf '%s' '[]') \
    --slurpfile probe_pin_rules <(printf '%s' '[]') \
    --slurpfile autoproxy_rule_sets <(printf '%s' '[]') \
    --slurpfile autoproxy_rules <(printf '%s' '[]') \
    --slurpfile route_rules <(printf '%s' '[]') \
    --slurpfile route_dns route-dns.json \
    --argjson static_dns_count "$(cat static-dns-count)" \
    --slurpfile user_rule_sets <(printf '%s' '[]') \
    --slurpfile asn_prefixes <(printf '%s' '{}') \
    --slurpfile outbound_sources <(printf '%s' '{}') \
    --slurpfile xray_selectable <(printf '%s' '[]') \
    --argjson auth_enabled false \
    --arg user "" \
    --arg password "" \
    --argjson route_enabled true \
    --arg route_final proxy \
    --arg dns_final remote \
    --argjson clear_dns_rules "$4" \
    --arg xray_loglevel "" \
    --arg xray_single_proxy_tag "" \
    --argjson xray_tun_dns_runtime false \
    --argjson host_addresses '[]' \
    -f "$3" "$2" > "$1.json"
}

# The bridge, the .onion rule, the browserDoh canary: the head no route mode may drop, in
# that order after the user's rules.
common_checks='
  def is_bridge: ((.inbound? // []) | index("xray-dns-in")) != null;
  def is_onion: .domain_suffix? == ["onion"];
  def is_canary: .domain? == ["use-application-dns.net"];
  def count(f): map(select(f)) | length;
  def at(f): to_entries | map(select(.value | f))[0].key;
  (.dns.rules | count(is_bridge)) == 1
  and (.dns.rules[0] | is_bridge)
  and (.dns.rules | count(is_canary)) == 1
  and (.dns.rules | to_entries as $rules
       | ([$rules[] | select(.value | is_bridge) | .key][0]) as $bridge
       | ([$rules[] | select(.value | is_canary) | .key][0]) as $canary
       | ([$rules[] | select(.value | is_onion) | .key]) as $onion
       | ($onion | length) >= 1 and ($onion | all(. > $bridge and . < $canary)))
'

# The configuration's own dns rules are empty: the bridge leads, then the .onion rule, the
# canary, and the composed mirror.
run_filter default @tproxyConfig@ @jqFilter@ false
jq -e "$common_checks"'
  and (.dns.rules[(.dns.rules | at(is_canary)) + 1:] == $route[0])
' --slurpfile route route-dns.json default.json > /dev/null

# A user rule sits after the bridge, before .onion and the canary: its place is unchanged,
# and the bridge is still there once, first.
run_filter user @userTproxyConfig@ @userJqFilter@ false
jq -e "$common_checks"'
  and (.dns.rules | count(.domain_suffix? == ["corp.example"] and .server == "local")) == 1
  and (.dns.rules | at(.domain_suffix? == ["corp.example"])) > (.dns.rules | at(is_bridge))
  and (.dns.rules | at(.domain_suffix? == ["corp.example"])) < (.dns.rules | at(is_onion))
  and (.dns.rules[(.dns.rules | at(is_canary)) + 1:] == $route[0])
' --slurpfile route route-dns.json user.json > /dev/null

# clear_dns_rules keeps the bridge, the user's rule and the mode's, and drops the mirror.
run_filter clear @userTproxyConfig@ @userJqFilter@ true
jq -e "$common_checks"'
  and (.dns.rules | length) == 5
  and .dns.rules[1] == {domain_suffix: ["corp.example"], server: "local"}
  and (.dns.rules[2] | is_onion)
  and (.dns.rules[3] | is_onion)
  and (.dns.rules[4] | is_canary)
' clear.json > /dev/null

touch "$out"
