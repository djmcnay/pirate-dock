#!/usr/bin/env bash
# M11: load the pirate-dock image (built on the Mac, arm64), start it in the
# gluetun netns, run every scripted check in LEAKTEST.md.
# Gate: M6 and M10 passed, and the P2P category check (VERDICT R2 evidence 2)
# passes; this script runs that check before starting anything.
#
# Usage: sudo bash morning/11-pirate-dock.sh --image-tar /path/pirate-dock.tar --compose /path/compose.yml
#   The image tar arrives with "docker save | ssh ... docker load" or scp;
#   the compose file is pirate-dock's own (network_mode container:gluetun,
#   Chromium/noVNC profile off). Neither path is guessed.
# The one small lawful test torrent is a by-hand step (LEAKTEST.md, check 6).
# Rollback: docker compose -f <compose> down
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd docker curl python3 nsenter dig

TAR="" COMPOSE=""
while (( $# )); do
  case $1 in
    --image-tar) TAR=$2; shift ;;
    --compose) COMPOSE=$2; shift ;;
    *) die "unknown option $1" ;;
  esac
  shift
done

pre "M11 pirate-dock. Gate: M6, M10, P2P check."
require_done M6 M10
[[ -f $COMPOSE ]] || gate_fail "--compose FILE is required"
[[ $(container_health "$GLUETUN") == healthy ]] || gate_fail "gluetun is not healthy"
GPID=$(container_pid "$GLUETUN")
HOME_IP=$(home_public_ip)
info "home IP $HOME_IP"

step "gate: P2P category of the current Nord exit (LEAKTEST check 5)"
ENDPOINT=$(docker logs "$GLUETUN" 2>&1 | grep -oE 'Connecting to [0-9.]+:[0-9]+' | tail -1 | awk '{print $3}' | cut -d: -f1 || true)
[[ -n $ENDPOINT ]] || gate_fail "could not find the WireGuard endpoint in gluetun's log"
info "endpoint $ENDPOINT; querying Nord's public server list (large download)"
P2P=$(curl -fsS --max-time 120 'https://api.nordvpn.com/v1/servers?limit=16384' | python3 -c '
import json, sys
ep = sys.argv[1]
for s in json.load(sys.stdin):
    if s.get("station") == ep:
        groups = [g.get("title", "") for g in s.get("groups", [])]
        print(s.get("hostname"), "|", ", ".join(groups))
        sys.exit(0 if any("P2P" in g for g in groups) else 3)
sys.exit(4)
' "$ENDPOINT") && P2P_RC=0 || P2P_RC=$?
info "server: ${P2P:-not found}"
case $P2P_RC in
  0) info "P2P category present" ;;
  3) gate_fail "the exit server is NOT in Nord's P2P group: R2 evidence 2 applies (second gluetun for downloads). Stop." ;;
  *) gate_fail "could not match the endpoint in Nord's server list" ;;
esac

step "load the image"
if [[ -n $TAR ]]; then
  [[ -f $TAR ]] || die "no such file $TAR"
  docker load -i "$TAR"
else
  info "no --image-tar: assuming the image was loaded already"
fi

step "start pirate-dock"
docker compose -f "$COMPOSE" up -d
sleep 5
GID=$(docker inspect --format '{{.Id}}' "$GLUETUN")
mapfile -t DEPS < <(docker compose -f "$COMPOSE" ps -q)
(( ${#DEPS[@]} > 0 )) || die "no pirate-dock containers running"
for c in "${DEPS[@]}"; do
  mode=$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$c")
  n=$(docker inspect --format '{{.Name}}' "$c")
  [[ $mode == "container:$GID" || $mode == "container:$GLUETUN" ]] ||
    { docker compose -f "$COMPOSE" down; die "$n is NOT in the gluetun netns ($mode); stopped everything"; }
  info "$n in gluetun netns"
done
DPID=$(docker inspect --format '{{.State.Pid}}' "${DEPS[0]}")
nsd() { nsenter -t "$DPID" -n -- "$@"; }

step "LEAKTEST checks 1 to 4 from inside the pirate-dock netns"
EXIT_IP=$(nsd curl -4 -fsS --max-time 15 https://ipinfo.io/ip || true)
info "1 exit IP: ${EXIT_IP:-none}"
DNS_SEEN=$(nsd dig +short +time=3 @127.0.0.1 TXT o-o.myaddr.l.google.com | tr -d '"' | head -1 || true)
info "2 DNS resolver seen by Google: ${DNS_SEEN:-none}"
V6_ADDR=$(nsd ip -6 addr show scope global 2>/dev/null || true)
V6_OUT=$(nsd curl -6 -sS --max-time 8 https://ipv6.icanhazip.com 2>/dev/null || true)
info "3 IPv6 global addr: ${V6_ADDR:-none}; IPv6 egress: ${V6_OUT:-none}"
info "4 stopped-tunnel egress: stopping gluetun for the test"
systemctl stop bouldersway-replumb.service
docker stop "$GLUETUN" >/dev/null
DPID2=$(docker inspect --format '{{.State.Pid}}' "${DEPS[0]}")
if [[ $DPID2 =~ ^[1-9] ]] && nsenter -t "$DPID2" -n -- curl -4 -sS --max-time 8 -o /dev/null https://1.1.1.1 2>/dev/null; then
  STOPPED=leaked
else
  STOPPED=blocked
fi
info "  egress with gluetun stopped: $STOPPED"
docker start "$GLUETUN" >/dev/null
systemctl start bouldersway-replumb.service
wait_healthy "$GLUETUN" 120 || warn "gluetun slow to recover"
sleep 5   # the watcher replumbs and restarts the dependents

verify_begin "M11 (LEAKTEST 1 to 5)"
check "1 exit IP is not the home IP" bash -c "[[ -n '$EXIT_IP' && '$EXIT_IP' != '$HOME_IP' ]]"
check "2 DNS does not reveal the home IP" bash -c "[[ -n '$DNS_SEEN' && '$DNS_SEEN' != *'$HOME_IP'* ]]"
check "3 no IPv6 address and no IPv6 egress" bash -c "[[ -z '$V6_ADDR' && -z '$V6_OUT' ]]"
check "4 no egress with the tunnel stopped" test "$STOPPED" = blocked
check "5 exit server in Nord's P2P group" test "$P2P_RC" = 0
check "gluetun healthy again" bash -c "[[ \$(docker inspect --format '{{.State.Health.Status}}' $GLUETUN) == healthy ]]"
check "AP plumbing restored" bash -c "ip route show table $AP_TABLE | grep -q '^default via $VETH_PEER_IP'"
verify_end || { docker compose -f "$COMPOSE" down; die "leak test failed; pirate-dock stopped"; }
mark_done M11
post "M11 scripted checks passed. Now do LEAKTEST check 6 (test torrent) by hand before any real use."
