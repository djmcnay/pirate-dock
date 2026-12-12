#!/usr/bin/env bash
# backup/snapshot.sh: file-level config snapshot of bouldersway.
#
# Produces two archives on the NVMe in $BACKUP_DIR:
#   <stamp>.config.tar.gz   configs plus runtime state captures, no secrets
#   <stamp>.secrets.tar.gz  root-only (600): wifi passphrase, Tailscale state,
#                           SSH host keys, /etc/bouldersway-ops secrets
# The config archive is copied off-box to BACKUP_DEST (araminta). The secrets
# archive stays on the NVMe unless --offbox-secrets is given.
#
# Usage: sudo bash backup/snapshot.sh [--dest user@host:/path] [--ssh-as USER] [--offbox-secrets]
# Env (for the timer, from /etc/bouldersway-ops/backup.env):
#   BACKUP_DEST, BACKUP_SSH_USER, BACKUP_KEEP (default 14)
# The off-box destination is not invented here: it must be supplied.
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd tar gzip ip nft

BACKUP_DIR=${BACKUP_DIR:-/srv/jellyfin/.bouldersway-backups}
BACKUP_DEST=${BACKUP_DEST:-}
BACKUP_SSH_USER=${BACKUP_SSH_USER:-${SUDO_USER:-}}
BACKUP_KEEP=${BACKUP_KEEP:-14}
OFFBOX_SECRETS=0
while (( $# )); do
  case $1 in
    --dest) BACKUP_DEST=$2; shift ;;
    --ssh-as) BACKUP_SSH_USER=$2; shift ;;
    --offbox-secrets) OFFBOX_SECRETS=1 ;;
    *) die "unknown option $1" ;;
  esac
  shift
done

mountpoint -q /srv/jellyfin || die "/srv/jellyfin (NVMe) is not mounted"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
umask 077
install -d -m 700 "$BACKUP_DIR"

# Paths that hold secrets go ONLY into the secrets archive.
SECRET_PATHS=(
  /etc/hostapd
  /etc/bouldersway-ops
  /etc/NetworkManager/system-connections
  /etc/wpa_supplicant
  /var/lib/tailscale
  /etc/ssh/ssh_host_ed25519_key /etc/ssh/ssh_host_rsa_key /etc/ssh/ssh_host_ecdsa_key
)
CONFIG_PATHS=(
  /etc/dnsmasq.conf /etc/dnsmasq.d
  /etc/systemd/system /etc/systemd/journald.conf.d /etc/systemd/network
  /etc/docker /etc/sysctl.conf /etc/sysctl.d /etc/modules-load.d
  /etc/default /etc/rpi /etc/fstab /etc/hosts /etc/hostname
  /etc/nftables.conf /etc/network /etc/NetworkManager
  /etc/apt/sources.list /etc/apt/sources.list.d /etc/apt/apt.conf.d
  /etc/ssh/sshd_config /etc/ssh/sshd_config.d
  /etc/jellyfin /boot/firmware/config.txt /boot/firmware/cmdline.txt
)

pre "snapshot $STAMP into $BACKUP_DIR"

step "runtime state captures (no secrets; no docker inspect)"
S="$WORK/state"; mkdir -p "$S"
# Each capture tolerates failure: a missing tool must not abort the backup.
cap() { local out=$1; shift; "$@" > "$S/$out" 2>&1 || echo "(exit $?)" >> "$S/$out"; }
cap nft-ruleset.txt nft list ruleset
cap ip-rule.txt ip rule show
cap ip-route-all.txt ip route show table all
cap ip-addr.txt ip addr
cap iptables-save.txt iptables-save
cap swapon.txt swapon --show
cap dpkg-selections.txt dpkg --get-selections
cap units-enabled.txt systemctl list-unit-files --state=enabled
cap units-failed.txt systemctl --failed
cap docker-ps.txt docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}'
cap docker-volumes.txt docker volume ls
cap throttled.txt vcgencmd get_throttled
cap df.txt df -h
cap crontab-root.txt crontab -l
info "captured $(ls "$S" | wc -l) files"

step "config archive"
exist=(); for p in "${CONFIG_PATHS[@]}"; do [[ -e $p ]] && exist+=("$p"); done
excl=(); for p in "${SECRET_PATHS[@]}"; do excl+=(--exclude="${p#/}"); done
tar -czf "$BACKUP_DIR/$STAMP.config.tar.gz" "${excl[@]}" \
  --exclude='etc/NetworkManager/system-connections' \
  -C / "${exist[@]#/}" -C "$WORK" state
chmod 640 "$BACKUP_DIR/$STAMP.config.tar.gz"
info "$(du -h "$BACKUP_DIR/$STAMP.config.tar.gz" | cut -f1) config archive"

step "secrets archive (root only)"
sexist=(); for p in "${SECRET_PATHS[@]}"; do [[ -e $p ]] && sexist+=("${p#/}"); done
tar -czf "$BACKUP_DIR/$STAMP.secrets.tar.gz" -C / "${sexist[@]}"
chmod 600 "$BACKUP_DIR/$STAMP.secrets.tar.gz"
info "$(du -h "$BACKUP_DIR/$STAMP.secrets.tar.gz" | cut -f1) secrets archive"

step "retention: keep the newest $BACKUP_KEEP of each kind"
for kind in config secrets; do
  find "$BACKUP_DIR" -maxdepth 1 -name "*.$kind.tar.gz" -printf '%f\n' | sort -r |
    tail -n +"$((BACKUP_KEEP + 1))" | while read -r old; do rm -f "$BACKUP_DIR/$old"; info "pruned $old"; done
done

OFFBOX=skipped
if [[ -n $BACKUP_DEST ]]; then
  step "off-box copy to $BACKUP_DEST as $BACKUP_SSH_USER"
  [[ -n $BACKUP_SSH_USER ]] || die "no ssh user for the off-box copy (--ssh-as)"
  host=${BACKUP_DEST%%:*}; dir=${BACKUP_DEST#*:}
  send() {
    # Streamed through ssh as the unprivileged user, so root needs no keys
    # and the archive never becomes readable by that user on this box.
    runuser -u "$BACKUP_SSH_USER" -- ssh -o BatchMode=yes "$host" \
      "mkdir -p '$dir' && umask 077 && cat > '$dir/$1'" < "$BACKUP_DIR/$1"
  }
  send "$STAMP.config.tar.gz"
  (( OFFBOX_SECRETS )) && send "$STAMP.secrets.tar.gz"
  OFFBOX=done
else
  warn "BACKUP_DEST not set: no off-box copy"
fi

verify_begin "snapshot"
check "config archive readable" tar -tzf "$BACKUP_DIR/$STAMP.config.tar.gz"
check "secrets archive readable" tar -tzf "$BACKUP_DIR/$STAMP.secrets.tar.gz"
check "secrets archive is mode 600" bash -c "[[ \$(stat -c %a '$BACKUP_DIR/$STAMP.secrets.tar.gz') == 600 ]]"
check "config archive has no hostapd config" bash -c "! tar -tzf '$BACKUP_DIR/$STAMP.config.tar.gz' | grep -q '^etc/hostapd/'"
if [[ -n $BACKUP_DEST ]]; then
  check "off-box copy present" runuser -u "$BACKUP_SSH_USER" -- ssh -o BatchMode=yes "${BACKUP_DEST%%:*}" "test -s '${BACKUP_DEST#*:}/$STAMP.config.tar.gz'"
fi
verify_end
post "snapshot $STAMP done; off-box: $OFFBOX"
echo "$STAMP"
