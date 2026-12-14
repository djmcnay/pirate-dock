#!/usr/bin/env bash
# firewall/apply-with-rollback.sh: load firewall/input.nft with a 3-minute
# automatic rollback; persist only when the principal confirms.
#
#   sudo bash firewall/apply-with-rollback.sh --fire-tv lan|ap|tailscale
#       render, check, arm the rollback timer, load. Then, from a NEW
#       session, prove LAN SSH and a Tailscale ping.
#   sudo bash firewall/apply-with-rollback.sh --confirm
#       cancel the rollback and persist (bouldersway-firewall.service).
#   sudo bash firewall/apply-with-rollback.sh --remove
#       delete the table and the persistence unit.
#
# If nothing is confirmed within 180 s, systemd deletes the table and the
# host is back to accept-all input.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../lib/common.sh
source "$HERE/../lib/common.sh"
require_root
need_cmd nft ss systemd-run

RB_UNIT=bouldersway-fw-rollback
RENDERED=/run/bouldersway-ops/input.nft
PERSISTED="$BW_ETC/input.nft"
PERSIST_UNIT=/etc/systemd/system/bouldersway-firewall.service
MODE="" FIRE_TV=""
while (( $# )); do
  case $1 in
    --fire-tv) FIRE_TV=$2; shift ;;
    --confirm) MODE=confirm ;;
    --remove) MODE=remove ;;
    *) die "unknown option $1" ;;
  esac
  shift
done
[[ -n $MODE ]] || MODE=apply

case $MODE in
apply)
  case $FIRE_TV in
    lan) JF_LAN=accept ;;
    ap|tailscale) JF_LAN=drop ;;
    *) gate_fail "--fire-tv lan|ap|tailscale is required (where the Fire TV stick connects from)" ;;
  esac

  pre "discover values"
  LAN_NET=$(ip -4 route show dev "$UPLINK_IF" proto kernel scope link | awk '{print $1; exit}')
  [[ $LAN_NET =~ ^[0-9.]+/[0-9]+$ ]] || die "could not discover the subnet on $UPLINK_IF"
  TS_PORT=$(ss -Hulpn 2>/dev/null | awk '/"tailscaled"/ {n=split($4,a,":"); print a[n]; exit}')
  [[ $TS_PORT =~ ^[0-9]+$ ]] || die "could not discover tailscaled's UDP port"
  info "LAN $UPLINK_IF $LAN_NET, AP $AP_IF, tailscaled udp $TS_PORT, Jellyfin on LAN: $JF_LAN"

  step "render and check"
  install -d -m 755 /run/bouldersway-ops
  sed -e "s|@LAN_IF@|$UPLINK_IF|g" -e "s|@LAN_NET@|$LAN_NET|g" -e "s|@AP_IF@|$AP_IF|g" \
      -e "s|@TS_PORT@|$TS_PORT|g" -e "s|@JELLYFIN_LAN@|$JF_LAN|g" \
      "$HERE/input.nft" > "$RENDERED"
  ! grep -q '@[A-Z_]*@' "$RENDERED" || die "unrendered placeholder in $RENDERED"
  nft -c -f "$RENDERED"
  info "syntax ok"

  step "arm the 180 s rollback BEFORE loading"
  systemctl stop "$RB_UNIT.timer" 2>/dev/null || true
  systemctl reset-failed "$RB_UNIT.service" "$RB_UNIT.timer" 2>/dev/null || true
  systemd-run --quiet --unit="$RB_UNIT" --on-active=180 \
    /usr/sbin/nft delete table inet "$NFT_INPUT_TABLE"
  systemctl is-active --quiet "$RB_UNIT.timer" || die "rollback timer did not arm; NOT loading"
  info "armed: $RB_UNIT.timer"

  step "load"
  nft -f "$RENDERED"

  verify_begin "firewall loaded (not yet persisted)"
  check "table $NFT_INPUT_TABLE present" nft list table inet "$NFT_INPUT_TABLE"
  check "rollback timer armed" systemctl is-active --quiet "$RB_UNIT.timer"
  check "this SSH session still alive (established)" true
  verify_end
  post "Within 3 minutes, from a NEW terminal:"
  info "1. ssh from the house LAN to 192.168.0.27"
  info "2. tailscale ping bouldersway (from the Mac) and ssh over Tailscale"
  info "3. then: sudo bash $HERE/apply-with-rollback.sh --confirm"
  info "Do nothing and the rules are removed at the deadline."
  ;;

confirm)
  pre "confirm"
  nft list table inet "$NFT_INPUT_TABLE" >/dev/null 2>&1 ||
    gate_fail "table $NFT_INPUT_TABLE is not loaded (rolled back already?). Re-apply first."
  [[ -f $RENDERED ]] || gate_fail "no rendered ruleset at $RENDERED; re-apply first"
  step "cancel the rollback"
  systemctl stop "$RB_UNIT.timer" 2>/dev/null || true
  step "persist"
  install -d -m 755 "$BW_ETC"
  install -m 600 "$RENDERED" "$PERSISTED"
  install -m 644 "$HERE/bouldersway-firewall.service" "$PERSIST_UNIT"
  systemctl daemon-reload
  systemctl enable bouldersway-firewall.service
  if systemctl is-enabled --quiet nftables.service 2>/dev/null; then
    warn "nftables.service is enabled; check /etc/nftables.conf does not flush this table after boot"
  fi
  verify_begin "firewall persisted"
  check "rollback timer stopped" bash -c "! systemctl is-active --quiet $RB_UNIT.timer"
  check "persisted file checks" nft -c -f "$PERSISTED"
  check "bouldersway-firewall.service enabled" systemctl is-enabled --quiet bouldersway-firewall.service
  check "table loaded" nft list table inet "$NFT_INPUT_TABLE"
  verify_end
  ;;

remove)
  step "remove firewall"
  systemctl stop "$RB_UNIT.timer" 2>/dev/null || true
  systemctl disable bouldersway-firewall.service 2>/dev/null || true
  rm -f "$PERSIST_UNIT" "$PERSISTED"
  systemctl daemon-reload
  nft delete table inet "$NFT_INPUT_TABLE" 2>/dev/null || info "table was not loaded"
  verify_begin "firewall removed"
  check "table gone" bash -c "! nft list table inet $NFT_INPUT_TABLE"
  check "unit gone" test ! -e "$PERSIST_UNIT"
  verify_end
  ;;
esac
