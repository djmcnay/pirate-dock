#!/usr/bin/env bash
# ap-vpn/plumb.sh: put BouldersWay AP clients (wlan1, 192.168.27.0/24) into
# the gluetun netns over a veth, fail closed (VERDICT R1, R5.2).
#
# Ported from the boulder-dock plumbing, retargeted at the container named
# "gluetun". Its PID is discovered at run time. Safe to re-run at any time,
# and re-run automatically by bouldersway-replumb.service whenever gluetun
# starts (a gluetun restart creates a new netns and destroys the old veth).
#
# What it maintains:
#   host:   veth bldhost 192.168.99.1/30 <-> bldvpn 192.168.99.2/30 (in netns)
#   host:   ip rule  from 192.168.27.0/24 lookup 100   (existing rule kept)
#   host:   ip rule  from 192.168.27.0/24 unreachable  (next pref: fail closed
#           at routing level if table 100 has no default)
#   host:   table 100: AP subnet, multicast, veth subnet, default via veth
#   host:   nft table inet bouldersway_ap: MSS clamp, ip6 forward drop on
#           wlan1, AP may only leave by bldhost, AP source never on uplink
#   host:   DOCKER-USER accepts for wlan1 <-> bldhost (Docker's FORWARD
#           policy is drop)
#   netns:  addresses, MTU matched to tun0, ip_forward, return route to the
#           AP in table 199 at rule pref 10 (beats gluetun's own rules)
#   DNS pins (to 9.9.9.9 / 149.112.112.112 lookup 100): ported behind
#           DNS_PINS. Default 0 removes them, because VERDICT R3 says the
#           host resolver never goes through the tunnel. DNS_PINS=1 restores
#           the boulder-dock behaviour.
#
# Usage: sudo bash ap-vpn/plumb.sh            (DNS_PINS=0|1 in the env)
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd ip nft nsenter docker iptables

DNS_PINS=${DNS_PINS:-0}

pre "gluetun container and netns"
container_running "$GLUETUN" || die "container '$GLUETUN' is not running"
PID=$(container_pid "$GLUETUN")
[[ $PID =~ ^[0-9]+$ && $PID -gt 0 ]] || die "could not discover the PID of '$GLUETUN'"
info "gluetun PID: $PID"
nsx() { nsenter -t "$PID" -n -- "$@"; }

step "veth pair $VETH_HOST <-> $VETH_PEER"
veth_ok() {
  ip link show "$VETH_HOST" >/dev/null 2>&1 &&
    nsx ip -o -4 addr show dev "$VETH_PEER" 2>/dev/null | grep -q " $VETH_PEER_IP/$VETH_PREFIX "
}
if veth_ok; then
  info "veth already into the current gluetun netns; keeping it"
else
  # A stale bldhost (peer in a dead netns, or the old boulder-vpn) is replaced.
  if ip link show "$VETH_HOST" >/dev/null 2>&1; then
    info "removing stale $VETH_HOST"
    ip link del "$VETH_HOST"
  fi
  ip link add "$VETH_HOST" type veth peer name "$VETH_PEER" netns "$PID"
  info "created"
fi
ip addr replace "$VETH_HOST_IP/$VETH_PREFIX" dev "$VETH_HOST"
ip link set "$VETH_HOST" up
nsx ip addr replace "$VETH_PEER_IP/$VETH_PREFIX" dev "$VETH_PEER"
nsx ip link set "$VETH_PEER" up

step "MTU: match the veth to the tunnel so the MSS clamp (rt mtu) is right"
MTU=""
for _ in $(seq 1 30); do
  MTU=$(nsx ip -o link show tun0 2>/dev/null | sed -n 's/.* mtu \([0-9]\+\) .*/\1/p' || true)
  [[ -n $MTU ]] && break
  sleep 2
done
if [[ -z $MTU ]]; then
  MTU=1280
  warn "tun0 not up after 60s; using the safe minimum MTU $MTU"
fi
ip link set "$VETH_HOST" mtu "$MTU"
nsx ip link set "$VETH_PEER" mtu "$MTU"
info "veth MTU $MTU"

step "inside the gluetun netns: forwarding and the return route to the AP"
nsx sysctl -qw net.ipv4.ip_forward=1
nsx ip route replace "$AP_NET" via "$VETH_HOST_IP" dev "$VETH_PEER" table "$NETNS_TABLE"
if ! nsx ip rule show | grep -q "to $AP_NET lookup $NETNS_TABLE"; then
  nsx ip rule add to "$AP_NET" lookup "$NETNS_TABLE" pref 10
fi

step "host: forwarding, rp_filter, table $AP_TABLE"
sysctl -qw net.ipv4.ip_forward=1
sysctl -qw "net.ipv4.conf.$VETH_HOST.rp_filter=2"
ip route replace "$AP_NET" dev "$AP_IF" table "$AP_TABLE"
ip route replace 224.0.0.0/4 dev "$AP_IF" table "$AP_TABLE"
ip route replace "$VETH_NET" dev "$VETH_HOST" table "$AP_TABLE"
ip route replace default via "$VETH_PEER_IP" dev "$VETH_HOST" table "$AP_TABLE"

step "host: policy rules for the AP"
# Keep the existing rule's priority if there is one; collapse duplicates.
mapfile -t AP_PREFS < <(ip rule show | awk -v n="$AP_NET" -v t="$AP_TABLE" \
  '$2=="from" && $3==n && $4=="lookup" && $5==t {sub(":","",$1); print $1}')
if (( ${#AP_PREFS[@]} == 0 )); then
  AP_PREF=$AP_RULE_PREF_DEFAULT
  ip rule add from "$AP_NET" lookup "$AP_TABLE" pref "$AP_PREF"
  info "added from $AP_NET lookup $AP_TABLE pref $AP_PREF"
else
  AP_PREF=${AP_PREFS[0]}
  for p in "${AP_PREFS[@]:1}"; do ip rule del pref "$p" from "$AP_NET" lookup "$AP_TABLE"; done
  info "existing from $AP_NET lookup $AP_TABLE pref $AP_PREF kept"
fi
# Fail closed: if table 100 ever loses its default, AP packets must not fall
# through to the main table (uplink).
if ! ip rule show | grep -q "from $AP_NET unreachable"; then
  ip rule add from "$AP_NET" unreachable pref $((AP_PREF + 1))
  info "added from $AP_NET unreachable pref $((AP_PREF + 1))"
fi

step "host: DNS pins (DNS_PINS=$DNS_PINS)"
for q in "$QUAD9_A" "$QUAD9_B"; do
  if [[ $DNS_PINS == 1 ]]; then
    ip rule show | grep -q "to $q lookup $AP_TABLE" || ip rule add to "$q" lookup "$AP_TABLE"
    info "pinned $q to table $AP_TABLE"
  else
    while ip rule del to "$q" lookup "$AP_TABLE" 2>/dev/null; do info "removed pin $q"; done
  fi
done

step "host: nft table inet $NFT_AP_TABLE (MSS clamp, ip6 drop, fail closed)"
nft -f - <<EOF
table inet $NFT_AP_TABLE
delete table inet $NFT_AP_TABLE
table inet $NFT_AP_TABLE {
  chain forward {
    type filter hook forward priority filter - 10; policy accept;
    meta nfproto ipv6 iifname "$AP_IF" drop
    meta nfproto ipv6 oifname "$AP_IF" drop
    iifname "$AP_IF" oifname "$VETH_HOST" tcp flags syn tcp option maxseg size set rt mtu
    iifname "$VETH_HOST" oifname "$AP_IF" tcp flags syn tcp option maxseg size set rt mtu
    iifname "$AP_IF" oifname != "$VETH_HOST" counter drop
    ip saddr $AP_NET oifname "$UPLINK_IF" counter drop
  }
}
EOF

step "host: DOCKER-USER accepts for the AP path"
CHAIN=DOCKER-USER
iptables -nL "$CHAIN" >/dev/null 2>&1 || CHAIN=FORWARD
add_rule() { iptables -C "$CHAIN" "$@" 2>/dev/null || iptables -I "$CHAIN" 1 "$@"; }
add_rule -i "$AP_IF" -o "$VETH_HOST" -s "$AP_NET" -j ACCEPT
add_rule -i "$VETH_HOST" -o "$AP_IF" -d "$AP_NET" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
info "rules in $CHAIN"

verify_begin "plumb.sh"
check "$VETH_HOST up with $VETH_HOST_IP" bash -c "ip -o -4 addr show dev $VETH_HOST | grep -q ' $VETH_HOST_IP/'"
check "$VETH_PEER in gluetun netns with $VETH_PEER_IP" veth_ok
check "table $AP_TABLE default via $VETH_PEER_IP" bash -c "ip route show table $AP_TABLE | grep -q '^default via $VETH_PEER_IP dev $VETH_HOST'"
check "AP-sourced route lookup leaves by $VETH_HOST" bash -c "ip route get 1.1.1.1 from 192.168.27.50 iif $AP_IF | grep -q 'dev $VETH_HOST'"
check "fail-closed unreachable rule present" bash -c "ip rule show | grep -q 'from $AP_NET unreachable'"
check "netns return route to AP via $VETH_PEER" bash -c "nsenter -t $PID -n -- ip route get 192.168.27.50 | grep -q 'dev $VETH_PEER'"
check "nft table $NFT_AP_TABLE loaded" nft list table inet "$NFT_AP_TABLE"
if [[ $DNS_PINS == 0 ]]; then
  check "no DNS pins (host resolver stays direct)" bash -c "! ip rule show | grep -qE 'to ($QUAD9_A|$QUAD9_B) lookup $AP_TABLE'"
fi
verify_end
