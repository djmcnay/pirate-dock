#!/usr/bin/env bash
# M2: stop apt-daily-upgrade.timer until the media copy is verified.
# Gate: only if jellyfin-media-copy.service is still running.
#
# Usage: sudo bash morning/02-apt-hold.sh            hold
#        sudo bash morning/02-apt-hold.sh --release  undo (M9 calls this)
# The hold is a "stop", not a "mask": it does not survive a reboot, and the
# attended reboot (M13) happens only after the copy is verified.
# Note: unattended-upgrades is not installed (BRIEF), so the timer had
# nothing to install anyway. This removes the residual risk regardless.
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
TIMER=apt-daily-upgrade.timer

if [[ ${1:-} == --release ]]; then
  pre "release the apt hold"
  step "start $TIMER"
  systemctl start "$TIMER"
  rm -f "$BW_STATE/M2.done"
  verify_begin "M2 release"
  check "$TIMER active" systemctl is-active --quiet "$TIMER"
  verify_end
  exit 0
fi

pre "M2 apt hold. Gate: the copy is still running."
cs=$(systemctl show -p ActiveState --value jellyfin-media-copy.service)
info "jellyfin-media-copy: $cs"
info "unattended-upgrades: $(dpkg-query -W -f='${Status}' unattended-upgrades 2>/dev/null || echo 'not installed')"
[[ $cs == active || $cs == activating ]] || gate_fail "copy is not running ($cs); no hold needed"
throttled_clean || warn "power not clean: $(vcgencmd get_throttled 2>/dev/null)"

step "stop $TIMER"
systemctl stop "$TIMER"

verify_begin "M2"
check "$TIMER inactive" bash -c "! systemctl is-active --quiet $TIMER"
check "no apt-daily-upgrade.service running" bash -c "! systemctl is-active --quiet apt-daily-upgrade.service"
verify_end
mark_done M2
post "M2 passed. Release with --release after M9 verifies the copy."
