#!/usr/bin/env bash
# health/healthcheck.sh: local health report to the journal (VERDICT PLAN_v1
# monitoring). Run by bouldersway-healthcheck.timer as root. Read-only: it
# never changes anything. Exits 1 if any hard check fails, so the unit shows
# as failed in "systemctl --failed".
#
# Off-box heartbeat is Tailscale presence (the node shows offline on the
# tailnet if this box is down), not this script.
#
# Deliberately NOT "set -e": every check must run even when one fails.
set -uo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root

FAILS=0 WARNS=0
ok()   { printf 'ok    %s\n' "$*"; }
bad()  { printf 'FAIL  %s\n' "$*"; FAILS=$((FAILS + 1)); }
soft() { printf 'warn  %s\n' "$*"; WARNS=$((WARNS + 1)); }
hard() { local d=$1; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else bad "$d"; fi; }

# Power: a brownout is the most likely cause of trouble on a Pi 5.
t=$(vcgencmd get_throttled 2>/dev/null || echo unknown)
[[ $t == "throttled=0x0" ]] && ok "power $t" || soft "power $t (not clean)"

# Disk and memory
for m in / /srv/jellyfin; do
  use=$(df --output=pcent "$m" 2>/dev/null | tail -1 | tr -dc 0-9)
  if [[ -z $use ]]; then bad "disk $m not mounted"
  elif (( use >= 95 )); then bad "disk $m ${use}%"
  elif (( use >= 85 )); then soft "disk $m ${use}%"
  else ok "disk $m ${use}%"; fi
done
avail=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
(( avail >= 150 )) && ok "memory available ${avail}M" || soft "memory available ${avail}M"

# Management plane and AP services
for u in ssh tailscaled hostapd dnsmasq docker; do
  hard "service $u active" systemctl is-active --quiet "$u"
done
hard "tailscale up" tailscale status --peers=false
if systemctl list-unit-files jellyfin.service >/dev/null 2>&1 &&
   systemctl is-enabled --quiet jellyfin 2>/dev/null; then
  hard "service jellyfin active" systemctl is-active --quiet jellyfin
fi

# AP DNS through dnsmasq on the gateway
if command -v dig >/dev/null; then
  hard "dnsmasq answers on $AP_GW" bash -c "dig +short +time=2 +tries=1 @$AP_GW example.com | grep -q ."
  if docker ps --format '{{.Names}}' | grep -qx pihole; then
    hard "pihole answers on 127.0.0.1:5335" bash -c "dig +short +time=2 +tries=1 -p 5335 @127.0.0.1 example.com | grep -q ."
  fi
else
  soft "dig not installed; DNS checks skipped"
fi

# VPN path, only once gluetun exists (after M6)
if docker ps -a --format '{{.Names}}' | grep -qx "$GLUETUN"; then
  st=$(docker ps --filter "name=^${GLUETUN}\$" --format '{{.Status}}')
  [[ $st == *"(healthy)"* ]] && ok "gluetun $st" || bad "gluetun '${st:-not running}'"
  if systemctl is-enabled --quiet bouldersway-replumb 2>/dev/null; then
    hard "replumb watcher active" systemctl is-active --quiet bouldersway-replumb
    hard "$VETH_HOST up" bash -c "ip -o link show $VETH_HOST | grep -q 'state UP\|LOWER_UP'"
    hard "table $AP_TABLE default via veth" bash -c "ip route show table $AP_TABLE | grep -q '^default via $VETH_PEER_IP'"
    pid=$(container_pid "$GLUETUN")
    if [[ $pid =~ ^[0-9]+$ && $pid -gt 0 ]]; then
      hard "$VETH_PEER inside gluetun netns" nsenter -t "$pid" -n -- ip link show "$VETH_PEER"
      hard "tun0 inside gluetun netns" nsenter -t "$pid" -n -- ip link show tun0
    fi
  fi
  hard "fail-closed rule present" bash -c "ip rule show | grep -q 'from $AP_NET unreachable'"
fi

# Copy progress (informational)
cs=$(systemctl show -p ActiveState --value jellyfin-media-copy.service 2>/dev/null)
ok "jellyfin-media-copy ${cs:-unknown}"

printf 'summary: %d failed, %d warnings\n' "$FAILS" "$WARNS"
(( FAILS == 0 ))
