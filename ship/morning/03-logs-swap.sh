#!/usr/bin/env bash
# M3: journald cap (200M); zram through the existing Raspberry Pi mechanism.
# Gate: vcgencmd get_throttled is clean.
#
# zram (VERDICT R5.3, BRIEF): zram0 is ALREADY active, managed by rpi-swap.
# This script never installs zram-tools or systemd-zram-generator. It checks
# that zram has a higher priority than every other swap. If it does not, it
# stops and prints rpi-swap's config files for a by-hand change, because the
# config keys of rpi-swap are not assumed here.
#
# Rollback: rm /etc/systemd/journald.conf.d/size.conf && systemctl restart systemd-journald
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root

pre "M3 logs and swap. Gate: power clean."
t=$(vcgencmd get_throttled 2>/dev/null || echo unknown)
info "power: $t"
throttled_clean || gate_fail "power not clean ($t): check the PSU first"
info "journal now: $(journalctl --disk-usage 2>/dev/null)"
swapon --show=NAME,TYPE,SIZE,USED,PRIO | sed 's/^/       /'

step "journald cap"
DST=/etc/systemd/journald.conf.d/size.conf
install -d -m 755 /etc/systemd/journald.conf.d
if cmp -s "$REPO_DIR/system/journald.conf.d/size.conf" "$DST"; then
  info "already installed"
else
  install -m 644 "$REPO_DIR/system/journald.conf.d/size.conf" "$DST"
  systemctl restart systemd-journald
  info "installed and journald restarted"
fi

step "zram via rpi-swap (no other swap manager)"
for p in zram-tools systemd-zram-generator; do
  if dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed'; then
    die "$p is installed alongside rpi-swap: two swap managers. Resolve by hand."
  fi
done
dpkg-query -W -f='${Status}' rpi-swap 2>/dev/null | grep -q 'install ok installed' ||
  die "rpi-swap is not installed; R5.3 fallback (generic zram tool) needs a decision"
info "rpi-swap config files:"
dpkg -L rpi-swap | grep '^/etc/' | sed 's/^/         /' || true
ZPRIO=$(swapon --show=NAME,PRIO --noheadings | awk '$1 ~ /zram/ {print $2; exit}')
OTHER=$(swapon --show=NAME,PRIO --noheadings | awk '$1 !~ /zram/ {print $2}' | sort -n | tail -1)
info "zram priority: ${ZPRIO:-none}; highest other swap priority: ${OTHER:-none}"
[[ -n $ZPRIO ]] || die "zram is not active; check rpi-swap's config listed above"
if [[ -n $OTHER ]] && (( OTHER >= ZPRIO )); then
  die "zram priority ($ZPRIO) is not above the SD swapfile ($OTHER). Adjust via the rpi-swap config above, then re-run."
fi

verify_begin "M3"
check "journald drop-in installed" test -f "$DST"
check "journald active" systemctl is-active --quiet systemd-journald
check "journald reports SystemMaxUse 200M" bash -c "systemd-analyze cat-config systemd/journald.conf | grep -q '^SystemMaxUse=200M'"
check "zram active" bash -c "swapon --show=NAME --noheadings | grep -q zram"
check "zram highest swap priority" bash -c "[[ -z '$OTHER' ]] || (( $ZPRIO > ${OTHER:-0} ))"
verify_end
mark_done M3
post "M3 passed. journal: $(journalctl --disk-usage 2>/dev/null)"
