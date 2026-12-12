#!/usr/bin/env bash
# M6: AP swap. Retire boulder-vpn, start gluetun with the veth plumbing.
# Gate: M5 passed, someone present at the box, household told.
#
# Two invocations:
#   sudo bash morning/06-ap-swap.sh
#       arms a 3-minute auto-rollback FIRST, then makes the changes and
#       prints the phone test.
#   sudo bash morning/06-ap-swap.sh --confirm
#       after the phone test passes: cancels the rollback, marks M6 passed.
# If --confirm is not run within 180 s, ap-vpn/rollback.sh --stop-gluetun
# --restore-pre runs from a systemd timer and the AP returns to fail closed.
#
# This is the only script in the repo that names boulder-vpn (retirement).
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd docker nsenter systemd-run rsync

RB_UNIT=bouldersway-ap-rollback
PRE_DIR="$BW_STATE/m6-pre"
OLD=boulder-vpn

if [[ ${1:-} == --confirm ]]; then
  pre "M6 confirm"
  if ! systemctl is-active --quiet "$RB_UNIT.timer"; then
    gate_fail "no rollback timer is armed. If it already fired, the swap was rolled back: check 'journalctl -u $RB_UNIT' and re-run without --confirm."
  fi
  step "cancel the auto-rollback"
  systemctl stop "$RB_UNIT.timer"
  verify_begin "M6 confirmed"
  check "rollback timer stopped" bash -c "! systemctl is-active --quiet $RB_UNIT.timer"
  check "gluetun healthy" bash -c "[[ \$(docker inspect --format '{{.State.Health.Status}}' $GLUETUN) == healthy ]]"
  check "replumb watcher active" systemctl is-active --quiet bouldersway-replumb
  check "table $AP_TABLE default via veth" bash -c "ip route show table $AP_TABLE | grep -q '^default via $VETH_PEER_IP'"
  verify_end
  mark_done M6
  rm -f "$BW_STATE/ap-vpn.rolled-back"
  post "M6 passed. Tell the household: AP internet now exits via the VPN; if the tunnel is down, AP internet is down (by design)."
  exit 0
fi

pre "M6 AP swap. Gate: M5 passed, someone present, household told."
require_done M5
[[ -s $BW_ETC/gluetun.env ]] || gate_fail "no $BW_ETC/gluetun.env (M5)"
grep -q '^GLUETUN_IMAGE=' "$BW_IMAGES_ENV" 2>/dev/null || gate_fail "gluetun image not pinned (M5)"
confirm_human "Someone is at the box, a phone is ready on the AP '35 Boulders Way', and the household has been told AP internet may drop for a few minutes."

step "record the pre-swap state in $PRE_DIR"
install -d -m 700 "$PRE_DIR"
ip rule show > "$PRE_DIR/ip-rule.txt"
ip route show table "$AP_TABLE" > "$PRE_DIR/table-$AP_TABLE.txt" 2>&1 || true
nft list tables > "$PRE_DIR/nft-tables.txt"
docker ps -a --format '{{.Names}}\t{{.Status}}' > "$PRE_DIR/docker-ps.txt"
if docker ps -a --format '{{.Names}}' | grep -qx "$OLD"; then
  docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "$OLD" > "$PRE_DIR/boulder-vpn.policy"
  docker inspect --format '{{.State.Running}}' "$OLD" > "$PRE_DIR/boulder-vpn.running"
fi
info "nft tables present: $(tr '\n' ' ' < "$PRE_DIR/nft-tables.txt")"
info "(foreign nft tables from boulder-dock are left untouched)"
OLD_UNITS=$(grep -rlsE 'bldhost|boulder-vpn' /etc/systemd/system 2>/dev/null || true)
if [[ -n $OLD_UNITS ]]; then
  warn "units that mention bldhost/boulder-vpn (may fight the new plumbing):"
  printf '         %s\n' $OLD_UNITS
  confirm_human "I have read the unit list above and it is safe to continue."
fi

step "arm the 180 s auto-rollback BEFORE any change"
install_repo_copy
systemctl stop "$RB_UNIT.timer" 2>/dev/null || true
systemctl reset-failed "$RB_UNIT.service" "$RB_UNIT.timer" 2>/dev/null || true
systemd-run --quiet --unit="$RB_UNIT" --on-active=180 \
  /usr/bin/env bash "$BW_LIB/ap-vpn/rollback.sh" --stop-gluetun --restore-pre
systemctl is-active --quiet "$RB_UNIT.timer" || die "rollback timer did not arm; nothing changed"
info "armed: $RB_UNIT.timer fires in 180 s"

step "retire $OLD"
if docker ps -a --format '{{.Names}}' | grep -qx "$OLD"; then
  docker update --restart=no "$OLD" >/dev/null
  docker stop "$OLD" >/dev/null 2>&1 || true
  info "$OLD stopped, restart policy no (container kept for rollback)"
else
  info "$OLD not present"
fi

step "start gluetun"
compose_gluetun up -d
wait_healthy "$GLUETUN" 120 || die "gluetun not healthy within 120 s; the timer will roll back"

step "plumb the AP into gluetun"
bash "$BW_LIB/ap-vpn/plumb.sh"

step "install the re-plumb watcher"
install -m 644 "$BW_LIB/ap-vpn/bouldersway-replumb.service" /etc/systemd/system/bouldersway-replumb.service
systemctl daemon-reload
systemctl enable --now bouldersway-replumb.service

verify_begin "M6 (host side)"
check "gluetun healthy" bash -c "[[ \$(docker inspect --format '{{.State.Health.Status}}' $GLUETUN) == healthy ]]"
check "$OLD not running" bash -c "! docker ps --format '{{.Names}}' | grep -qx $OLD"
check "replumb watcher active" systemctl is-active --quiet bouldersway-replumb
check "AP route lookup leaves by $VETH_HOST" bash -c "ip route get 1.1.1.1 from 192.168.27.50 iif $AP_IF | grep -q 'dev $VETH_HOST'"
check "rollback still armed" systemctl is-active --quiet "$RB_UNIT.timer"
verify_end || warn "host-side checks failed: let the timer roll back"

post "PHONE TEST NOW (under 3 minutes):"
info "1. On the phone, on '35 Boulders Way', open https://ipinfo.io"
info "   PASS: a Nord IP in the chosen country, NOT the house IP"
info "2. Open https://test-ipv6.com   PASS: no IPv6"
info "3. Then on the Pi: sudo bash $REPO_DIR/morning/06-ap-swap.sh --confirm"
info "Any failure: do nothing. The timer rolls back at the deadline."
