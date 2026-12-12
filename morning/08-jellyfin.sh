#!/usr/bin/env bash
# M8: install native Jellyfin, apply the override and env, start it, finish
# the setup wizard straight away, create NO library (that is M9).
# Gate: the media copy has finished successfully.
#
# Usage: sudo bash morning/08-jellyfin.sh
# Rollback: systemctl disable --now jellyfin; apt-get purge jellyfin*;
#           rm -r /etc/systemd/system/jellyfin.service.d /etc/apt/sources.list.d/jellyfin.sources
#           (data under /srv/jellyfin/{data,cache,log} can then be removed)
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd curl apt-get python3

COPY=jellyfin-media-copy.service
KEYRING=/etc/apt/keyrings/jellyfin.asc
SOURCES=/etc/apt/sources.list.d/jellyfin.sources
DROPIN_DIR=/etc/systemd/system/jellyfin.service.d

pre "M8 Jellyfin. Gate: copy finished."
state=$(systemctl show -p ActiveState --value "$COPY")
result=$(systemctl show -p Result --value "$COPY")
info "$COPY: state=$state result=$result"
[[ $state == inactive && $result == success ]] || gate_fail "copy not finished cleanly (state=$state result=$result)"
mountpoint -q /srv/jellyfin || gate_fail "/srv/jellyfin is not mounted"
throttled_clean || warn "power not clean: $(vcgencmd get_throttled 2>/dev/null)"
# shellcheck source=/dev/null
. /etc/os-release
ARCH=$(dpkg --print-architecture)
info "suite $VERSION_CODENAME, arch $ARCH"

step "1. Jellyfin apt repository"
curl -fsSI "https://repo.jellyfin.org/debian/dists/$VERSION_CODENAME/Release" >/dev/null ||
  gate_fail "repo.jellyfin.org has no '$VERSION_CODENAME' suite"
install -d -m 755 /etc/apt/keyrings
[[ -s $KEYRING ]] || curl -fsSL https://repo.jellyfin.org/jellyfin_team.gpg.key -o "$KEYRING"
cat > "$SOURCES" <<EOF
Types: deb
URIs: https://repo.jellyfin.org/debian
Suites: $VERSION_CODENAME
Components: main
Architectures: $ARCH
Signed-By: $KEYRING
EOF
info "written $SOURCES"

step "2. override and env BEFORE install"
install -d -m 755 "$DROPIN_DIR" "$BW_ETC"
install -m 644 "$REPO_DIR/jellyfin/override.conf" "$DROPIN_DIR/override.conf"
install -m 644 "$REPO_DIR/jellyfin/default.env" "$BW_ETC/jellyfin.env"

step "3. install (service start blocked during install)"
if dpkg-query -W -f='${Status}' jellyfin 2>/dev/null | grep -q 'install ok installed'; then
  info "already installed"
else
  apt-get update
  printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d; chmod 755 /usr/sbin/policy-rc.d
  trap 'rm -f /usr/sbin/policy-rc.d' EXIT
  apt-get install -y --no-install-recommends jellyfin
  rm -f /usr/sbin/policy-rc.d; trap - EXIT
fi

step "4. data, cache and log dirs on the NVMe"
# shellcheck source=/dev/null
. "$BW_ETC/jellyfin.env"
for d in "$JELLYFIN_DATA_DIR" "$JELLYFIN_CACHE_DIR" "$JELLYFIN_LOG_DIR"; do
  install -d -m 750 -o jellyfin -g jellyfin "$d"
done

step "5. start"
systemctl daemon-reload
systemctl enable jellyfin
systemctl restart jellyfin
for _ in $(seq 1 60); do
  curl -fsS --max-time 3 http://127.0.0.1:8096/health 2>/dev/null | grep -q Healthy && break
  sleep 3
done

step "6. finish the setup wizard NOW"
wizard_done() {
  curl -fsS --max-time 5 http://127.0.0.1:8096/System/Info/Public 2>/dev/null |
    python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("StartupWizardCompleted") else 1)'
}
if wizard_done; then
  info "wizard already completed"
else
  info "Open http://$TS_IP:8096 (over Tailscale) and complete the wizard now:"
  info "  - create the admin user with a strong password"
  info "  - add NO library (M9 adds it)"
  info "  - leave remote access off"
  info "Waiting up to 15 minutes..."
  for _ in $(seq 1 180); do wizard_done && break; sleep 5; done
fi
post "after the wizard, in the Dashboard (PLAN_v1, all off):"
info "  Playback > Transcoding: Hardware acceleration = None"
info "  Users > each user: untick 'Allow video playback that requires transcoding'"
info "  M9 turns off trickplay, chapter images and realtime monitor on the library"

verify_begin "M8"
check "jellyfin active" systemctl is-active --quiet jellyfin
check "health endpoint Healthy" bash -c "curl -fsS http://127.0.0.1:8096/health | grep -q Healthy"
check "wizard completed" wizard_done
check "MemoryMax 900M applied" bash -c "[[ \$(systemctl show -p MemoryMax --value jellyfin) == 943718400 ]]"
check "MemoryHigh 600M applied" bash -c "[[ \$(systemctl show -p MemoryHigh --value jellyfin) == 629145600 ]]"
check "data dir on the NVMe" bash -c "systemctl show -p Environment --value jellyfin | grep -q 'DOTNET_gcServer=0' && [[ -d $JELLYFIN_DATA_DIR ]]"
check "process sees JELLYFIN_DATA_DIR=$JELLYFIN_DATA_DIR" bash -c "tr '\0' '\n' < /proc/\$(systemctl show -p MainPID --value jellyfin)/environ | grep -qx 'JELLYFIN_DATA_DIR=$JELLYFIN_DATA_DIR'"
verify_end
mark_done M8
post "M8 passed."
