#!/usr/bin/env bash
# M1: full config backup with sudo, copied off-box. Gate: none.
# Step one is "nft list ruleset" (VERDICT R5.1): what are AP clients doing now?
#
# Usage: sudo bash morning/01-snapshot.sh --dest user@araminta:/path [--ssh-as bouldersway]
#   --dest is the off-box location on araminta; it is not guessed. It is
#   saved to /etc/bouldersway-ops/backup.env for the M14 backup timer.
# Rollback: none needed (read-only apart from the archives and backup.env).
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root

DEST="" SSH_AS=${SUDO_USER:-}
while (( $# )); do
  case $1 in
    --dest) DEST=$2; shift ;;
    --ssh-as) SSH_AS=$2; shift ;;
    *) die "unknown option $1" ;;
  esac
  shift
done
[[ -n $DEST ]] || gate_fail "--dest user@host:/path is required (off-box copy to araminta)"
[[ -n $SSH_AS ]] || gate_fail "--ssh-as USER is required (who holds the ssh key for araminta)"

pre "M1 snapshot. Gate: none."
install -d -m 755 "$BW_STATE"
REC="$BW_STATE/m1"; install -d -m 700 "$REC"

step "1. nft list ruleset (R5.1)"
nft list ruleset > "$REC/nft-ruleset.txt"
info "$(wc -l < "$REC/nft-ruleset.txt") lines saved to $REC/nft-ruleset.txt"
info "tables:"; nft list tables | sed 's/^/         /'

step "2. AP egress right now (R5.1)"
ip rule show > "$REC/ip-rule.txt"
ip route show table "$AP_TABLE" > "$REC/table-$AP_TABLE.txt" 2>&1 || true
sed 's/^/         /' "$REC/ip-rule.txt"
info "table $AP_TABLE:"; sed 's/^/         /' "$REC/table-$AP_TABLE.txt"
if grep -q '^default' "$REC/table-$AP_TABLE.txt"; then
  AP_STATE="table $AP_TABLE HAS a default route: $(grep '^default' "$REC/table-$AP_TABLE.txt")"
elif ! grep -q "from $AP_NET lookup $AP_TABLE" "$REC/ip-rule.txt"; then
  AP_STATE="NO AP policy rule: AP clients use the main table (plain NAT?). An unrecorded change may be live."
else
  AP_STATE="table $AP_TABLE has no default; AP traffic falls through to main. Egress depends on the forward rules:"
  if iptables -S FORWARD 2>/dev/null | grep -q -- "-P FORWARD DROP"; then
    AP_STATE+=" iptables FORWARD policy is DROP (fail closed unless a rule accepts $AP_IF -> $UPLINK_IF)."
  else
    AP_STATE+=" iptables FORWARD policy is NOT drop: check the ruleset for a $AP_IF -> $UPLINK_IF path."
  fi
fi
info "AP state: $AP_STATE"
echo "$AP_STATE" > "$REC/ap-state.txt"
info "old plumbing references to bldhost/boulder-vpn on disk (for M6):"
grep -rlsE 'bldhost|boulder-vpn' /etc/systemd/system /usr/local/bin /usr/local/sbin /etc/network /etc/NetworkManager/dispatcher.d 2>/dev/null \
  | sed 's/^/         /' || info "  none found"

step "3. tool inventory for later steps"
for c in dig curl python3 nsenter rsync jq iptables; do
  if command -v "$c" >/dev/null; then info "$c: $(command -v "$c")"; else info "$c: MISSING"; fi
done
info "iptables backend: $(iptables -V 2>/dev/null || echo unknown)"
info "rpi-swap config files: $(dpkg -L rpi-swap 2>/dev/null | grep '^/etc/' | tr '\n' ' ' || echo none)"
info "power: $(vcgencmd get_throttled 2>/dev/null || echo unknown)"

step "4. snapshot archives and off-box copy"
install -d -m 755 "$BW_ETC"
umask 077
printf 'BACKUP_DEST=%s\nBACKUP_SSH_USER=%s\n' "$DEST" "$SSH_AS" > "$BW_ETC/backup.env"
umask 022
bash "$REPO_DIR/backup/snapshot.sh" --dest "$DEST" --ssh-as "$SSH_AS"

verify_begin "M1"
check "ruleset saved" test -s "$REC/nft-ruleset.txt"
check "AP state recorded" test -s "$REC/ap-state.txt"
check "a config archive exists on the NVMe" bash -c "ls /srv/jellyfin/.bouldersway-backups/*.config.tar.gz"
check "backup.env saved (600)" bash -c "[[ \$(stat -c %a $BW_ETC/backup.env) == 600 ]]"
verify_end
mark_done M1
post "M1 passed. Put the AP state line above at the top of the handoff."
