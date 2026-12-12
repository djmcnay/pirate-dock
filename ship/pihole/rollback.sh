#!/usr/bin/env bash
# pihole/rollback.sh: put dnsmasq back on its original upstreams (Quad9
# direct) and remove the Pi-hole container. Volumes are kept unless
# --purge is given, so a second attempt does not have to rerun gravity.
#
# Deliberately NOT "set -e": a rollback must continue past steps that have
# nothing to undo. dnsmasq is only restarted after its config tests clean.
set -uo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root

PURGE=0
[[ ${1:-} == --purge ]] && PURGE=1
BACKUP_DIR="$BW_STATE/pihole/dnsmasq-backup"

pre "dnsmasq servers now"
grep -rhE '^\s*server=' /etc/dnsmasq.conf /etc/dnsmasq.d 2>/dev/null | sed 's/^/       /'

step "remove the Pi-hole drop-in and restore the backed-up dnsmasq files"
rm -f /etc/dnsmasq.d/99-pihole.conf && info "removed /etc/dnsmasq.d/99-pihole.conf"
if [[ -d $BACKUP_DIR ]]; then
  while IFS= read -r -d '' f; do
    orig=$(cat "$f.path")
    cp -p "$f" "$orig" && info "restored $orig"
  done < <(find "$BACKUP_DIR" -type f ! -name '*.path' -print0)
else
  warn "no backups in $BACKUP_DIR"
fi

step "test and restart dnsmasq"
if dnsmasq --test; then
  systemctl restart dnsmasq && info "dnsmasq restarted"
else
  die "dnsmasq --test failed; dnsmasq NOT restarted. Fix by hand before restarting."
fi

step "remove the Pi-hole container"
if (( PURGE )); then
  compose_pihole down --volumes 2>/dev/null || docker rm -f pihole 2>/dev/null
else
  compose_pihole down 2>/dev/null || docker rm -f pihole 2>/dev/null
fi
rm -f "$BW_STATE/M7.done"

verify_begin "pihole rollback"
check "99-pihole.conf absent" test ! -e /etc/dnsmasq.d/99-pihole.conf
check "dnsmasq active" systemctl is-active --quiet dnsmasq
check "dnsmasq has a non-Pi-hole upstream" bash -c "grep -rqE '^\s*server=' /etc/dnsmasq.conf /etc/dnsmasq.d"
check "pihole container gone" bash -c "! docker ps -a --format '{{.Names}}' | grep -qx pihole"
verify_end
