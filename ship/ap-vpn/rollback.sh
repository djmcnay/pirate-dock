#!/usr/bin/env bash
# ap-vpn/rollback.sh: undo ap-vpn/plumb.sh and return the AP to the state
# found on 2026-12-12: fail closed, table 100 without a default, no AP
# internet. Used by the M6 3-minute auto-rollback timer and by hand.
#
# Options:
#   --stop-gluetun   also stop the re-plumb watcher and bring gluetun down
#   --restore-pre    restore what morning/06 recorded before the swap:
#                    DNS pins and the old boulder-vpn restart policy/state
#
# Deliberately NOT "set -e": a rollback must keep going past a step that has
# nothing to undo (already removed, never created). Each step reports.
set -uo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root

STOP_GLUETUN=0 RESTORE_PRE=0
for a in "$@"; do
  case $a in
    --stop-gluetun) STOP_GLUETUN=1 ;;
    --restore-pre) RESTORE_PRE=1 ;;
    *) die "unknown option $a" ;;
  esac
done
PRE_DIR="$BW_STATE/m6-pre"
try() { if "$@" 2>/dev/null; then info "done: $*"; else info "nothing to undo: $*"; fi; }

pre "rollback starting at $(date -u +%FT%TZ)"
ip rule show | sed 's/^/       /'

if (( STOP_GLUETUN )); then
  step "stop the re-plumb watcher and gluetun"
  try systemctl disable --now bouldersway-replumb.service
  if docker ps -a --format '{{.Names}}' | grep -qx "$GLUETUN"; then
    try docker stop "$GLUETUN"
  fi
fi

step "remove host plumbing"
try ip link del "$VETH_HOST"
try nft delete table inet "$NFT_AP_TABLE"
for chain in DOCKER-USER FORWARD; do
  while iptables -D "$chain" -i "$AP_IF" -o "$VETH_HOST" -s "$AP_NET" -j ACCEPT 2>/dev/null; do info "removed $chain accept"; done
  while iptables -D "$chain" -i "$VETH_HOST" -o "$AP_IF" -d "$AP_NET" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null; do info "removed $chain return"; done
done
try ip route del default table "$AP_TABLE"
try ip route del "$VETH_NET" table "$AP_TABLE"

step "keep the AP fail closed"
ip rule show | grep -q "from $AP_NET lookup $AP_TABLE" ||
  try ip rule add from "$AP_NET" lookup "$AP_TABLE" pref "$AP_RULE_PREF_DEFAULT"
ip rule show | grep -q "from $AP_NET unreachable" ||
  try ip rule add from "$AP_NET" unreachable pref $((AP_RULE_PREF_DEFAULT + 1))

if (( RESTORE_PRE )); then
  step "restore pre-swap records from $PRE_DIR"
  if [[ -f $PRE_DIR/ip-rule.txt ]]; then
    for q in "$QUAD9_A" "$QUAD9_B"; do
      if grep -q "to $q lookup $AP_TABLE" "$PRE_DIR/ip-rule.txt" &&
         ! ip rule show | grep -q "to $q lookup $AP_TABLE"; then
        try ip rule add to "$q" lookup "$AP_TABLE"
      fi
    done
  else
    warn "no $PRE_DIR/ip-rule.txt; DNS pins not restored"
  fi
  if [[ -f $PRE_DIR/boulder-vpn.policy ]] &&
     docker ps -a --format '{{.Names}}' | grep -qx boulder-vpn; then
    try docker update --restart "$(cat "$PRE_DIR/boulder-vpn.policy")" boulder-vpn
    if [[ $(cat "$PRE_DIR/boulder-vpn.running" 2>/dev/null) == true ]]; then
      try docker start boulder-vpn
    fi
  fi
fi

[[ -d $BW_STATE ]] && date -u +%FT%TZ > "$BW_STATE/ap-vpn.rolled-back"

verify_begin "rollback"
check "$VETH_HOST gone" bash -c "! ip link show $VETH_HOST"
check "table $AP_TABLE has no default" bash -c "! ip route show table $AP_TABLE | grep -q '^default'"
check "AP still policy-routed to table $AP_TABLE" bash -c "ip rule show | grep -q 'from $AP_NET lookup $AP_TABLE'"
check "AP fail-closed unreachable rule present" bash -c "ip rule show | grep -q 'from $AP_NET unreachable'"
check "nft table $NFT_AP_TABLE gone" bash -c "! nft list table inet $NFT_AP_TABLE"
verify_end
post "AP clients have no internet (fail closed), as before the swap. DHCP, DNS and the gateway still work."
