# Subscription refresh, route-mode and outbound control scripts.
{
  lib,
  pkgs,
  proxyCfg,
  clashApi,
  routeModeStateFile,
  # /run on a normal host; derived for the check, which passes only routeModeStateFile.
  runtimeDir ? builtins.dirOf (builtins.dirOf routeModeStateFile),
  # /var/lib/proxy-suite/route-mode in the module; a temp file under ROUTE_MODE_LAST_GOOD_FILE in tests.
  routeModeLastGoodFile ? "/var/lib/proxy-suite/route-mode",
  pinnedOutboundFile,
  outboundInventoryFile,
  runtimeOutboundsDir,
  subscriptionCacheDir,
  subscriptionCacheHelpersBlock,
  mkSubscriptionFetchBlock,
  runtimeSubscriptionsFetchBlock,
  jq,
  systemctl,
  python3 ? "${pkgs.python3}/bin/python3",
  proxyMark ? 0,
  # The proxy-ctl script, for the boot ping: no wrapper, just the one command it needs.
  proxyCtlPy ? ../../../pkgs/proxy-ctl/proxy_ctl.py,
}:

let
  curl = "${pkgs.curl}/bin/curl";
  # As the start script reads them (script-blocks/outbounds.nix).
  groupPinsDir = "${dirOf pinnedOutboundFile}/group-pins";

  restartActiveBlock = lib.concatMapStrings (svc: ''
    if ${systemctl} is-active --quiet ${svc}; then
      ${systemctl} restart ${svc}
    fi
  '');

  # The TUN backends are sing-box instances of their own, without a Clash API.
  tunConsumers = [
    "proxy-suite-tun"
    "proxy-suite-per-app-tun"
  ];
  restartActiveConfigConsumersBlock = restartActiveBlock ([ "proxy-suite-socks" ] ++ tunConsumers);

  # The tag the running config dials, canonicalized, so a subscription refresh can tell
  # whether it touched the connection the user is on. Kept here (not in the cache template)
  # because it reads the same outbounds inventory proxy-ctl reads.
  selectionFingerprintBlock = ''
    _proxy_suite_selected_tag() {
      local tag next seen=""
      [ -r "${outboundInventoryFile}" ] || return 0
      tag=$(${jq} -r '
        . as $inv
        | ($inv.pinned // "") as $pinned
        | if $pinned != "" then $pinned
          else ([$inv.top[]? | . as $t
                 | select((($inv.excluded // []) | index([$t])) == null)
                 | select((($inv.disabled // []) | index([$t])) == null)]
                | .[0] // "")
          end' "${outboundInventoryFile}" 2>/dev/null) || return 0
      while [ -n "$tag" ]; do
        next=$(${jq} -r --arg t "$tag" '
          (.groups[$t]? // null) as $g
          | if $g == null then ""
            else (($g.pinned // "") as $p | if $p != "" then $p else (($g.members // [])[0] // "") end)
            end' "${outboundInventoryFile}" 2>/dev/null) || break
        [ -n "$next" ] || break
        case " $seen " in *" $tag "*) break ;; esac
        seen="$seen $tag"
        tag="$next"
      done
      printf '%s' "$tag"
    }

    # The cache entry for tag as the caches are now. Empty for a declared or runtime
    # outbound, which a subscription refresh cannot have changed.
    _proxy_suite_cached_outbound() {
      local tag="$1" f entry
      for f in "$SUB_CACHE_DIR"/*.json; do
        [ -e "$f" ] || continue
        entry=$(${jq} -c --arg t "$tag" '
          if type == "array" then (.[] | select(.tag == $t))
          elif type == "object" then
            ((.singBox // [])[] | select(.tag == $t)),
            ((.xray // [])[] | select(.tag == $t))
          else empty end' "$f" 2>/dev/null) || continue
        [ -n "$entry" ] || continue
        printf '%s\n' "$entry"
        return 0
      done
    }

    _proxy_suite_selection_fingerprint() {
      local tag entry
      tag=$(_proxy_suite_selected_tag) || return 0
      [ -n "$tag" ] || return 0
      entry=$(_proxy_suite_cached_outbound "$tag")
      printf '%s\t%s' "$tag" "$(printf '%s\n' "$entry" | ${jq} -cS . 2>/dev/null)"
    }
  '';

  # $1 mode, $2 optional tag:
  #   "due"  (the timer's unit, proxy-suite-subscription-refresh): only the subscriptions
  #          whose interval has run out.
  #   "all"  (default, proxy-ctl proxy subs update): every one.
  #   "tag"  with a tag: only that declared or runtime subscription (RefreshSubscription).
  #   "test" with a tag: fetch into a private temp cache and report, changing nothing. The
  #          result is one JSON line on stdout for TestSubscription.
  subscriptionUpdateScript = pkgs.writeShellScript "proxy-suite-core" ''
    set -euo pipefail
    SUB_UPDATE_MODE="''${1:-all}"
    SUB_UPDATE_TAG="''${2:-}"
    FAILED=0
    ${subscriptionCacheHelpersBlock}
    ${selectionFingerprintBlock}
    TEST_DIR=""
    # What the running config dials before the fetch. Compared after it, so a cache change
    # that leaves the selected server alone does not restart (and drop) the connection.
    SELECTION_BEFORE=""
    if [ "$SUB_UPDATE_MODE" != test ]; then
      SELECTION_BEFORE=$(_proxy_suite_selection_fingerprint || true)
    fi
    case "$SUB_UPDATE_MODE" in
      tag | test)
        [ -n "$SUB_UPDATE_TAG" ] || {
          echo "proxy-suite: subscription $SUB_UPDATE_MODE needs a tag" >&2
          exit 1
        }
        ;;
    esac
    # A boot refresh is best-effort: a dead provider, an invalid spool or a slow body must
    # not fail the unit or outlive its timer. Keep the previous cache and exit 0.
    if [ "$SUB_UPDATE_MODE" = boot ]; then
      set +e
      trap 'exit 0' EXIT
    fi
    if [ "$SUB_UPDATE_MODE" = test ]; then
      # A private cache: a test must not touch what the running config reads.
      TEST_DIR="$(${pkgs.coreutils}/bin/mktemp -d "''${TMPDIR:-/tmp}/proxy-suite-subscription-test.XXXXXX")"
      trap '${pkgs.coreutils}/bin/rm -rf "$TEST_DIR"' EXIT
      SUB_CACHE_DIR="$TEST_DIR/cache"
      SUB_META_DIR="$TEST_DIR/meta"
      ${pkgs.coreutils}/bin/mkdir -p "$SUB_CACHE_DIR" "$SUB_META_DIR"
      # The fetch helpers narrate progress on stdout; the test's answer is the only line.
      exec 3>&1 1>&2
    fi
    ${lib.concatMapStrings mkSubscriptionFetchBlock proxyCfg.subscriptions}
    ${runtimeSubscriptionsFetchBlock}
    if [ "$SUB_UPDATE_MODE" = test ]; then
      exec 1>&3 3>&-
      CACHE="$SUB_CACHE_DIR/$SUB_UPDATE_TAG.json"
      if [ -s "$CACHE" ] && ${jq} -e 'type == "array" or (type == "object" and (.singBox | type == "array") and (.xray | type == "array"))' "$CACHE" >/dev/null 2>&1; then
        COUNT=$(${jq} 'if type == "array" then length
          elif (.singBox | type == "array") and (.xray | type == "array") then (.singBox | length) + (.xray | length)
          else 0 end' "$CACHE")
        ${jq} -cn --arg tag "$SUB_UPDATE_TAG" --argjson proxies "$COUNT" \
          '{tag: $tag, ok: true, proxies: $proxies}'
      else
        ${jq} -cn --arg tag "$SUB_UPDATE_TAG" \
          '{tag: $tag, ok: false, error: "unknown subscription, or it could not be fetched and validated"}'
      fi
      exit 0
    fi
    _proxy_suite_prune_subscription_meta

    # Only a changed cache: the timer runs this 5 minutes after every switch and then hourly,
    # and a restart drops every connection through the proxy, the inbounds' users' included. A
    # failed subscription keeps its old cache, so the others' changes still apply.
    if [ "$SUB_CACHE_CHANGED" -eq 1 ]; then
      SELECTION_AFTER=$(_proxy_suite_selection_fingerprint || true)
      if [ -n "$SELECTION_BEFORE" ] && [ "$SELECTION_BEFORE" = "$SELECTION_AFTER" ]; then
        # The caches changed, but not the outbound this connection is on. A restart would
        # only drop it, so keep the running config; the new entries appear when the proxy
        # is next restarted (rebuild, switch backend, explicit restart).
        echo "proxy-suite: subscriptions changed; the selected outbound did not, so the proxy is not restarted" >&2
      else
        ${restartActiveConfigConsumersBlock}
      fi
    fi
    # At boot every subscription is refetched before the proxy reads its cache, so a server
    # the provider added or removed is seen without waiting for the timer. A dead provider is
    # not a failed boot: keep the previous cache and carry on.
    if [ "$SUB_UPDATE_MODE" = boot ]; then
      echo "proxy-suite: boot: refreshed every subscription (a failure kept its previous cache)" >&2
      exit 0
    fi
    exit "$FAILED"
  '';
  # The boot latency pass: after the local proxy is up, TCP/TLS-probe every server once,
  # directly (the proxy mark keeps it out of TUN/TProxy), and record the answer next to the
  # inventory for Status/Outbounds. It never fails the boot and never switches anything.
  bootPingScript = pkgs.writeShellScript "proxy-suite-core" ''
    set -uo pipefail
    export OUTBOUND_INVENTORY_FILE="${outboundInventoryFile}"
    export PROXY_MARK=${toString proxyMark}
    exec ${python3} ${proxyCtlPy} proxy outbounds boot-ping
  '';

  # Sole writer of routeModeStateFile: only the proxy-suite-route-mode@ unit runs this,
  # and only units.nix:967 declares the proxy-suite runtime directory (Preserve=yes).
  # Do not add another writer: the start scripts and proxy-ctl read this file as the
  # whole override, and "default" is recorded explicitly so the last SetMode survives.
  # ROUTE_MODE_STATE_FILE lets a test point it at a temp file; the unit leaves it unset.
  #
  # Route-mode semantics, exactly as start-scripts.nix (routeModeArms/routeModeCaseBlock) and
  # routing-compose.jq (keep) apply them:
  #   default    - no override: the configuration's routing.default decides. That is
  #                "blacklist" (final = proxy, DNS remote) when routing.default = "proxy",
  #                "whitelist" (final = direct, DNS local) otherwise. Written explicitly so
  #                the last SetMode stays readable, never removed.
  #   whitelist  - keep direct and block lists, final = direct, DNS = local. Only what the
  #                proxy list names goes through the proxy.
  #   blacklist  - keep proxy and block lists, final = proxy, DNS = remote. Only what the
  #                direct list names bypasses the proxy.
  #   all-proxy  - clear every direct list and final = proxy, DNS = remote: proxy everything
  #                except the block/safety rules.
  #   all-bypass - clear every direct list and final = direct, DNS = local: nothing but the
  #                block/safety rules, all traffic direct.
  # The switch is atomic: snapshot the current /run state and rendered configs, write the new
  # mode, restart the consumers that were running, then verify they are active and rendered a
  # config with no start error. Only then is the mode saved as last-good under /var/lib, which
  # is what the start scripts fall back to after a reboot. On any failure the previous state
  # and configs are restored and the consumers restarted, so a failed switch never leaves the
  # new mode behind.
  #
  # ROUTE_MODE_STATE_FILE and ROUTE_MODE_LAST_GOOD_FILE let a test point both at temp files;
  # the unit leaves them unset.
  setRouteModeScript = pkgs.writeShellScript "proxy-suite-core" ''
    set -euo pipefail
    mode="''${1:-}"

    case "$mode" in
      default | whitelist | blacklist | all-proxy | all-bypass)
        ;;
      *)
        echo "proxy-suite: route mode must be default, whitelist, blacklist, all-proxy, or all-bypass" >&2
        exit 1
        ;;
    esac

    state_file="''${ROUTE_MODE_STATE_FILE:-${routeModeStateFile}}"
    last_good_file="''${ROUTE_MODE_LAST_GOOD_FILE:-${routeModeLastGoodFile}}"
    state_dir="$(${pkgs.coreutils}/bin/dirname "$state_file")"
    ${pkgs.coreutils}/bin/mkdir -p "$state_dir" "$(${pkgs.coreutils}/bin/dirname "$last_good_file")"

    consumers="${lib.concatStringsSep " " ([ "proxy-suite-socks" ] ++ tunConsumers)}"

    # The mode that is live now, kept for the rollback. "default" is a value; a missing
    # file means no override has ever been written, so the rollback removes it again.
    previous=""
    had_previous=0
    if [ -r "$state_file" ]; then
      previous="$(${pkgs.coreutils}/bin/tr -d '\r\n[:space:]' < "$state_file" 2>/dev/null || true)"
      had_previous=1
    fi

    # The rendered configs of the instances this switch restarts, so a failed restart can put
    # the last working bytes back before the old mode is started again. Rows are <unit>.<file>.
    snapshot_dir="$(${pkgs.coreutils}/bin/mktemp -d "''${TMPDIR:-/tmp}/proxy-suite-route-mode.XXXXXX")"
    trap '${pkgs.coreutils}/bin/rm -rf "$snapshot_dir"' EXIT

    runtime_for() {
      case "$1" in
        proxy-suite-socks) printf '%s' "${runtimeDir}/proxy-suite-socks" ;;
        proxy-suite-tun) printf '%s' "${runtimeDir}/proxy-suite-tun" ;;
        proxy-suite-per-app-tun) printf '%s' "${runtimeDir}/proxy-suite-per-app-tun" ;;
      esac
    }

    active=""
    for svc in $consumers; do
      if ${systemctl} is-active --quiet "$svc"; then
        active="$active $svc"
        dir="$(runtime_for "$svc")"
        for f in config.json outbounds.json clash-api.json; do
          [ -e "$dir/$f" ] || continue
          ${pkgs.coreutils}/bin/cp -a "$dir/$f" "$snapshot_dir/$svc.$f" 2>/dev/null || true
        done
      fi
    done

    write_state() {
      local value="$1" file="$2" tmp
      tmp="$(${pkgs.coreutils}/bin/mktemp "$file.XXXXXX")"
      printf '%s\n' "$value" > "$tmp"
      ${pkgs.coreutils}/bin/chmod 0644 "$tmp"
      ${pkgs.coreutils}/bin/mv -f "$tmp" "$file"
    }

    restart_consumers() {
      local svc failed=0
      for svc in $consumers; do
        case " $active " in
          *" $svc "*) ${systemctl} restart "$svc" || failed=1 ;;
        esac
      done
      return "$failed"
    }

    # Status/health: a restarted consumer must be active, have rendered a non-empty config,
    # and (for the socks instance) a valid outbound inventory. start-errors.json is what a
    # refused switch (a group with no usable member, for one) leaves behind.
    verify_consumers() {
      local svc dir tries
      for svc in $consumers; do
        case " $active " in
          *" $svc "*) ;;
          *) continue ;;
        esac
        tries=0
        while ! ${systemctl} is-active --quiet "$svc"; do
          tries=$((tries + 1))
          if [ "$tries" -ge 20 ]; then
            echo "proxy-suite: route mode '$mode': $svc did not stay active" >&2
            return 1
          fi
          ${pkgs.coreutils}/bin/sleep 0.25
        done
        dir="$(runtime_for "$svc")"
        if [ ! -s "$dir/config.json" ]; then
          echo "proxy-suite: route mode '$mode': $svc rendered no config" >&2
          return 1
        fi
        if [ -s "$dir/start-errors.json" ]; then
          echo "proxy-suite: route mode '$mode': $svc refused the config:" >&2
          ${pkgs.coreutils}/bin/cat "$dir/start-errors.json" >&2 || true
          return 1
        fi
        if [ "$svc" = proxy-suite-socks ] && [ -e "$dir/outbounds.json" ]; then
          if ! ${jq} -e 'type == "object"' "$dir/outbounds.json" >/dev/null 2>&1; then
            echo "proxy-suite: route mode '$mode': the outbound inventory is invalid" >&2
            return 1
          fi
        fi
      done
    }

    rollback() {
      local svc dir
      if [ "$had_previous" -eq 1 ]; then
        write_state "$previous" "$state_file"
      else
        ${pkgs.coreutils}/bin/rm -f "$state_file"
      fi
      for svc in $consumers; do
        case " $active " in
          *" $svc "*) ;;
          *) continue ;;
        esac
        dir="$(runtime_for "$svc")"
        for f in config.json outbounds.json clash-api.json; do
          [ -e "$snapshot_dir/$svc.$f" ] || continue
          ${pkgs.coreutils}/bin/cp -a "$snapshot_dir/$svc.$f" "$dir/$f" 2>/dev/null || true
        done
      done
      echo "proxy-suite: route mode '$mode' failed; restored ''${previous:-no mode} and restarted the proxies" >&2
      restart_consumers || true
      verify_consumers || echo "proxy-suite: the previous route mode did not come back either; check: proxy-ctl status" >&2
    }

    # Only after the switch proved itself: a failed attempt never becomes last-good.
    write_state "$mode" "$state_file"
    if ! restart_consumers || ! verify_consumers; then
      rollback
      exit 1
    fi
    write_state "$mode" "$last_good_file"
  '';

  # Pins the outbound the proxy prefers; without a tag, unpins it and hands the choice
  # back to the configured selection. The pin is persisted either way; a live Clash
  # API switch only saves the restart.
  pinOutboundScript = pkgs.writeShellScript "proxy-suite-core" ''
    set -euo pipefail
    tag="''${1:-}"

    # proxy-ctl shortens a name whose escaped unit instance would pass systemd's 255
    # characters (a Cyrillic letter escapes to 8; proxy_ctl._pin_instance) to its start,
    # "~" and the first 12 hex digits of its SHA-256. $1 the name as it came, the rest jq
    # arguments listing the names it may stand for: prints the one it stands for, or $1.
    _proxy_suite_pin_name() {
      local name="$1" head sum candidate
      shift
      if [[ $name =~ ^(.*)~([0-9a-f]{12})$ ]] && [ -r "${outboundInventoryFile}" ]; then
        head="''${BASH_REMATCH[1]}" sum="''${BASH_REMATCH[2]}"
        while IFS= read -r candidate; do
          [ "$candidate" != "$name" ] || break
          [[ $candidate == "$head"* ]] || continue
          if [ "$(printf '%s' "$candidate" | ${pkgs.coreutils}/bin/sha256sum | ${pkgs.coreutils}/bin/cut -c1-12)" = "$sum" ]; then
            name="$candidate"
            break
          fi
        done < <(${jq} -r "$@" "${outboundInventoryFile}" 2>/dev/null || true)
      fi
      printf '%s' "$name"
    }

    # group/member pins inside a group, group/ unpins it (`proxy-ctl proxy pin --in`).
    case "$tag" in
      */*)
        group="''${tag%%/*}"
        member="''${tag#*/}"
        case "$group/$member" in
          /* | */*/* | . | .. | ./* | ../* | */. | */..)
            echo "proxy-suite: not a group and member: $tag" >&2
            exit 1
            ;;
        esac
        group=$(_proxy_suite_pin_name "$group" '.groups // {} | keys[]')
        [ -z "$member" ] || member=$(_proxy_suite_pin_name "$member" --arg g "$group" '.groups[$g].members // [] | .[]')
        if [ -r "${outboundInventoryFile}" ] \
          && ! ${jq} -e --arg g "$group" '.groups // {} | has($g)' "${outboundInventoryFile}" >/dev/null; then
          echo "proxy-suite: unknown group '$group'" >&2
          exit 1
        fi
        STRATEGY=$(${jq} -r --arg g "$group" '.groups[$g].strategy // ""' "${outboundInventoryFile}" 2>/dev/null || true)
        if [ -z "$member" ]; then
          rm -f "${groupPinsDir}/$group"
          if [ -f "${outboundInventoryFile}" ]; then
            INVENTORY_TMP=$(mktemp "${outboundInventoryFile}.XXXXXX")
            ${jq} --arg g "$group" '.groups[$g].pinned = ""' "${outboundInventoryFile}" > "$INVENTORY_TMP"
            chmod 644 "$INVENTORY_TMP"
            mv -f "$INVENTORY_TMP" "${outboundInventoryFile}"
          fi
          # A failover group is picked again by the watcher, a selector stays where it is; a
          # urltest group only becomes one again with a restart, the TUN backends' with it.
          if [ "$STRATEGY" = urltest ]; then
            ${restartActiveConfigConsumersBlock}
          else
            ${restartActiveBlock tunConsumers}
          fi
          exit 0
        fi
        if [ -r "${outboundInventoryFile}" ] \
          && ! ${jq} -e --arg g "$group" --arg t "$member" '.groups[$g].members | index([$t]) != null' "${outboundInventoryFile}" >/dev/null; then
          echo "proxy-suite: '$member' is not in group '$group'" >&2
          exit 1
        fi
        if [ -e "${runtimeOutboundsDir}/$member.disabled" ]; then
          echo "proxy-suite: outbound '$member' is disabled; enable it first: proxy-ctl proxy outbounds enable $member" >&2
          exit 1
        fi
        mkdir -p "${groupPinsDir}"
        printf '%s\n' "$member" > "${groupPinsDir}/$group"
        # Same as the top-level pin: the inventory a front end reads carries the choice
        # before the live switch or restart, never only after it.
        if [ -f "${outboundInventoryFile}" ]; then
          INVENTORY_TMP=$(mktemp "${outboundInventoryFile}.XXXXXX")
          if ${jq} --arg g "$group" --arg t "$member" '.groups[$g].pinned = $t' "${outboundInventoryFile}" > "$INVENTORY_TMP"; then
            chmod 644 "$INVENTORY_TMP"
            mv -f "$INVENTORY_TMP" "${outboundInventoryFile}"
          else
            rm -f "$INVENTORY_TMP"
          fi
        fi
        CLASH_SECRET_FILE="$(dirname "${outboundInventoryFile}")/clash-secret"
        CLASH_SECRET=""
        [ ! -r "$CLASH_SECRET_FILE" ] || CLASH_SECRET=$(${pkgs.coreutils}/bin/tr -d '\r\n' < "$CLASH_SECRET_FILE")
        if [ "$STRATEGY" != urltest ] && ${curl} -sf -X PUT "${clashApi}/proxies/$group" \
          -H "Content-Type: application/json" \
          -H @<(printf 'Authorization: Bearer %s\n' "$CLASH_SECRET") \
          -d "$(${jq} -cn --arg name "$member" '{name:$name}')" >/dev/null 2>&1; then
          # The inventory already carries the group pin (written above).
          ${restartActiveBlock tunConsumers}
          exit 0
        fi
        ${restartActiveConfigConsumersBlock}
        exit 0
        ;;
    esac

    if [ -z "$tag" ]; then
      rm -f "${pinnedOutboundFile}"
      if [ -f "${outboundInventoryFile}" ]; then
        INVENTORY_TMP=$(mktemp "${outboundInventoryFile}.XXXXXX")
        if ${jq} '.pinned = ""' "${outboundInventoryFile}" > "$INVENTORY_TMP"; then
          chmod 644 "$INVENTORY_TMP"
          mv -f "$INVENTORY_TMP" "${outboundInventoryFile}"
        else
          rm -f "$INVENTORY_TMP"
        fi
      fi
    else
      tag=$(_proxy_suite_pin_name "$tag" '(.tags // [])[], (.groups // {} | keys[])')
      # The inventory only exists once the proxy has run. Without it there is
      # nothing to check against, so accept the tag and let the start script warn
      # if it turns out to name nothing. A group is pinned like any outbound.
      if [ -r "${outboundInventoryFile}" ] \
        && ! ${jq} -e --arg t "$tag" '.tags + (.groups // {} | keys) | index($t) != null' "${outboundInventoryFile}" >/dev/null; then
        echo "proxy-suite: unknown outbound '$tag'" >&2
        exit 1
      fi
      # Disabled means nothing picks it on its own, a pin included.
      case "$tag" in
        */* | . | ..) ;;
        *)
          if [ -e "${runtimeOutboundsDir}/$tag.disabled" ]; then
            echo "proxy-suite: outbound '$tag' is disabled; enable it first: proxy-ctl proxy outbounds enable $tag" >&2
            exit 1
          fi
          ;;
      esac
      mkdir -p "$(dirname "${pinnedOutboundFile}")"
      printf '%s\n' "$tag" > "${pinnedOutboundFile}"
      # Record the pin in the inventory the front ends read at once: a live switch skips
      # the restart that would rewrite it, and a restart that is still running must not
      # leave Status reporting an empty pinnedTag after a successful select.
      if [ -f "${outboundInventoryFile}" ]; then
        INVENTORY_TMP=$(mktemp "${outboundInventoryFile}.XXXXXX")
        if ${jq} --arg t "$tag" '.pinned = $t' "${outboundInventoryFile}" > "$INVENTORY_TMP"; then
          chmod 644 "$INVENTORY_TMP"
          mv -f "$INVENTORY_TMP" "${outboundInventoryFile}"
        else
          rm -f "$INVENTORY_TMP"
        fi
      fi
      # Live switch when the running config exposes a selector; the persisted pin
      # is what keeps it after the next restart.
      CLASH_SECRET_FILE="$(dirname "${outboundInventoryFile}")/clash-secret"
      CLASH_SECRET=""
      [ ! -r "$CLASH_SECRET_FILE" ] || CLASH_SECRET=$(${pkgs.coreutils}/bin/tr -d '\r\n' < "$CLASH_SECRET_FILE")
      # The header from a pipe: argv is readable by every local user.
      if ${curl} -sf -X PUT "${clashApi}/proxies/proxy" \
        -H "Content-Type: application/json" \
        -H @<(printf 'Authorization: Bearer %s\n' "$CLASH_SECRET") \
        -d "$(${jq} -cn --arg name "$tag" '{name:$name}')" >/dev/null 2>&1; then
        # The inventory already carries the pin (written above), so a front end sees it
        # whether the selector switched live or the restart below rebuilds the config.
        ${restartActiveBlock tunConsumers}
        exit 0
      fi
    fi

    ${restartActiveConfigConsumersBlock}
  '';

  # Applies whatever is now in the runtime spool directories. A removed runtime
  # subscription leaves a root-owned cache behind that the group cannot unlink,
  # so the cache dir is reconciled against the sources here.
  reloadOutboundsScript = pkgs.writeShellScript "proxy-suite-core" ''
    set -euo pipefail
    ${subscriptionCacheHelpersBlock}

    KEEP="|${lib.concatMapStrings (sub: "${sub.tag}|") proxyCfg.subscriptions}"
    RUNTIME_SUBS_LIST="$(_proxy_suite_runtime_subscriptions)" || {
      echo "proxy-suite: refusing to reload: the runtime subscription spool is invalid" >&2
      exit 1
    }
    while IFS=$'\t' read -r TAG _; do
      [ -n "$TAG" ] || continue
      KEEP="$KEEP$TAG|"
    done <<< "$RUNTIME_SUBS_LIST"

    for CACHE in "$SUB_CACHE_DIR"/*.json; do
      [ -e "$CACHE" ] || continue
      TAG="''${CACHE##*/}"
      TAG="''${TAG%.json}"
      case "$KEEP" in
        *"|$TAG|"*) ;;
        *) rm -f "$CACHE" "''${CACHE%.json}.links" "''${CACHE%.json}.fingerprint" ;;
      esac
    done

    # A pin on a disabled outbound goes with it, so enabling the outbound later does not
    # bring the pin back. Here rather than through the unpin unit: disabling is the
    # outbounds scope's, pinning the routing scope's.
    if [ -r "${pinnedOutboundFile}" ]; then
      PINNED="$(tr -d '\r\n[:space:]' < "${pinnedOutboundFile}" 2>/dev/null || true)"
      case "$PINNED" in
        "" | */* | . | ..) ;;
        *)
          if [ -e "${runtimeOutboundsDir}/$PINNED.disabled" ]; then
            rm -f "${pinnedOutboundFile}"
          fi
          ;;
      esac
    fi

    ${restartActiveConfigConsumersBlock}
  '';
in
{
  inherit
    subscriptionUpdateScript
    bootPingScript
    setRouteModeScript
    pinOutboundScript
    reloadOutboundsScript
    ;
}
