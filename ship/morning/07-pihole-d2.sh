#!/usr/bin/env bash
# M7: Pi-hole D2. Container on 127.0.0.1:5335, gravity, dnsmasq drop-in,
# dig tests. Gate: M4 done (Docker daemon configured). M6 is not required;
# this can run in parallel with M5.
#
# Usage: sudo bash morning/07-pihole-d2.sh
#   Asks once for the Pi-hole admin password (not echoed); stored only in
#   /etc/bouldersway-ops/pihole.env (root, 600).
# Rollback: sudo bash pihole/rollback.sh
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd docker dnsmasq

ENV_FILE="$BW_ETC/pihole.env"
BACKUP_DIR="$BW_STATE/pihole/dnsmasq-backup"
DROPIN=/etc/dnsmasq.d/99-pihole.conf
PIHOLE_REF=pihole/pihole:latest

pre "M7 Pi-hole D2. Gate: M4 done."
require_done M4
info "dnsmasq upstreams now:"
grep -rnsE '^\s*server=' /etc/dnsmasq.conf /etc/dnsmasq.d | sed 's/^/         /' || true

step "1. dig available"
if ! command -v dig >/dev/null; then
  info "installing bind9-dnsutils (one package, no upgrades)"
  apt-get install -y --no-install-recommends --no-upgrade bind9-dnsutils
fi

step "2. admin password in $ENV_FILE"
install -d -m 755 "$BW_ETC"
if grep -q '^FTLCONF_webserver_api_password=.' "$ENV_FILE" 2>/dev/null; then
  info "already set"
else
  [[ -r /dev/tty ]] || gate_fail "needs a terminal to read the admin password"
  printf '       Pi-hole admin password (not shown): ' > /dev/tty
  read -rs PW < /dev/tty; echo > /dev/tty
  [[ ${#PW} -ge 8 ]] || die "password shorter than 8 characters"
  ( umask 077; printf 'FTLCONF_webserver_api_password=%s\n' "$PW" > "$ENV_FILE" )
  unset PW
fi
chmod 600 "$ENV_FILE"; chown root:root "$ENV_FILE"

step "3. allow binding the UI to the Tailscale address before tailscaled is up"
echo 'net.ipv4.ip_nonlocal_bind = 1' > /etc/sysctl.d/90-bouldersway-nonlocal-bind.conf
sysctl -q -p /etc/sysctl.d/90-bouldersway-nonlocal-bind.conf

step "4. pin the image and start Pi-hole"
pin_image PIHOLE_IMAGE "$PIHOLE_REF"
compose_pihole up -d
for _ in $(seq 1 40); do
  dig +short +time=2 +tries=1 -p 5335 @127.0.0.1 example.com | grep -q . && break
  sleep 3
done

step "5. gravity"
docker exec pihole pihole -g >/dev/null
info "gravity updated"

step "6. switch dnsmasq to Pi-hole"
install -d -m 700 "$BACKUP_DIR"
mapfile -t FILES < <(grep -rlsE '^\s*server=' /etc/dnsmasq.conf /etc/dnsmasq.d | grep -v "^$DROPIN\$" || true)
for f in "${FILES[@]}"; do
  key=$(echo "$f" | tr / _)
  if [[ ! -f $BACKUP_DIR/$key ]]; then
    cp -p "$f" "$BACKUP_DIR/$key"; echo "$f" > "$BACKUP_DIR/$key.path"
  fi
  sed -i -E 's/^(\s*server=)/#bouldersway-pihole# \1/' "$f"
  info "commented server= lines in $f (backup kept)"
done
install -m 644 "$REPO_DIR/pihole/99-pihole.conf" "$DROPIN"
if ! dnsmasq --test; then
  bash "$REPO_DIR/pihole/rollback.sh"
  die "dnsmasq --test failed; rolled back"
fi
systemctl restart dnsmasq

step "7. tests"
sleep 2
HOST_ANS=$(dig +short +time=3 +tries=2 @"$AP_GW" example.com | head -1 || true)
PIHOLE_ANS=$(dig +short +time=3 +tries=2 -p 5335 @127.0.0.1 example.com | head -1 || true)
info "via dnsmasq $AP_GW: ${HOST_ANS:-no answer}"
info "via Pi-hole direct: ${PIHOLE_ANS:-no answer}"

verify_begin "M7"
check "Pi-hole answers on 127.0.0.1:5335" test -n "$PIHOLE_ANS"
check "dnsmasq on $AP_GW answers through Pi-hole" test -n "$HOST_ANS"
check "only Pi-hole is a dnsmasq upstream" bash -c "[[ \$(grep -rhsE '^\s*server=' /etc/dnsmasq.conf /etc/dnsmasq.d) == 'server=127.0.0.1#5335' ]]"
check "host resolver does not point at Pi-hole" bash -c "! grep -qE '^nameserver (127\.0\.0\.1|$AP_GW)' /etc/resolv.conf"
check "UI bound to the Tailscale address only" bash -c "docker port pihole 80/tcp | grep -qx '$TS_IP:80'"
check "pihole.env is root 600" bash -c "[[ \$(stat -c '%U %a' $ENV_FILE) == 'root 600' ]]"
verify_end || { warn "M7 checks failed: run pihole/rollback.sh if AP DNS is broken"; exit 1; }
mark_done M7
post "M7 passed. Now test from one AP client: open a site, then check it appears in the Pi-hole query log at http://$TS_IP/admin"
