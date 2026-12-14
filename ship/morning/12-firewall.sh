#!/usr/bin/env bash
# M12: default-deny host input with a timed rollback.
# Gate: someone present; the Fire TV question answered (--fire-tv).
#
# Usage: sudo bash morning/12-firewall.sh --fire-tv lan|ap|tailscale
#        (prove LAN SSH and a Tailscale ping from NEW sessions, then)
#        sudo bash morning/12-firewall.sh --confirm
# Rollback: automatic after 180 s unless confirmed; afterwards
#           sudo bash firewall/apply-with-rollback.sh --remove
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root

if [[ ${1:-} == --confirm ]]; then
  pre "M12 confirm"
  bash "$REPO_DIR/firewall/apply-with-rollback.sh" --confirm
  mark_done M12
  post "M12 passed. Rules persist across reboots (bouldersway-firewall.service)."
  exit 0
fi

FIRE_TV=""
[[ ${1:-} == --fire-tv ]] && FIRE_TV=${2:-}
pre "M12 firewall. Gate: someone present, Fire TV path known."
[[ $FIRE_TV =~ ^(lan|ap|tailscale)$ ]] ||
  gate_fail "--fire-tv lan|ap|tailscale is required. Ask the principal where the Fire TV stick connects from."
confirm_human "Someone is at the box (a lockout means a keyboard and screen) and the Mac is ready to test SSH and Tailscale."
info "listening sockets now:"
ss -Hltunp | awk '{print "         " $1, $5, $7}'

step "apply with a 180 s rollback"
bash "$REPO_DIR/firewall/apply-with-rollback.sh" --fire-tv "$FIRE_TV"

post "then: sudo bash $REPO_DIR/morning/12-firewall.sh --confirm"
info "also check from a phone on the AP: DHCP lease, a web page (if M6), Jellyfin at http://$AP_GW:8096"
