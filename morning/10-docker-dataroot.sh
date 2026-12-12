#!/usr/bin/env bash
# M10: move the Docker data root to /srv/jellyfin/.docker-data (NVMe).
# Gate: someone present, AP downtime warned (gluetun and Pi-hole stop, so AP
# internet AND AP DNS are down for the duration of the copy).
#
# Usage: sudo bash morning/10-docker-dataroot.sh
# Rollback: sudo bash morning/10-docker-dataroot.sh --rollback
#   (stops Docker, removes data-root from daemon.json, starts Docker on the
#   untouched old /var/lib/docker). The old tree is kept until M13 passes;
#   delete it by hand afterwards.
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd docker rsync python3

NEW=/srv/jellyfin/.docker-data
DJ=/etc/docker/daemon.json
DROPIN=/etc/systemd/system/docker.service.d/bouldersway-mount.conf
RUNNING_LIST="$BW_STATE/m10-running.txt"

set_data_root() {  # set_data_root PATH|""
  python3 - "$DJ" "$1" <<'PY'
import json, os, sys
p, root = sys.argv[1], sys.argv[2]
d = json.load(open(p)) if os.path.exists(p) else {}
if root: d["data-root"] = root
else: d.pop("data-root", None)
json.dump(d, open(p, "w"), indent=2); open(p, "a").write("\n")
PY
}
start_recorded() {
  # gluetun first so that dependents find its netns; the watcher replumbs.
  if grep -qx "$GLUETUN" "$RUNNING_LIST" 2>/dev/null; then
    docker start "$GLUETUN" >/dev/null && wait_healthy "$GLUETUN" 120 || warn "gluetun not healthy"
  fi
  while read -r c; do
    [[ -z $c || $c == "$GLUETUN" ]] && continue
    docker start "$c" >/dev/null || warn "could not start $c"
  done < "$RUNNING_LIST"
}
stop_all() {
  docker ps --format '{{.Names}}' > "$RUNNING_LIST"
  info "stopping: $(tr '\n' ' ' < "$RUNNING_LIST")"
  systemctl stop bouldersway-replumb.service 2>/dev/null || true
  # live-restore keeps containers running across a dockerd stop, so stop
  # them explicitly before the data root moves under them.
  [[ -s $RUNNING_LIST ]] && xargs -r docker stop < "$RUNNING_LIST" >/dev/null
  systemctl stop docker.socket docker.service
}

if [[ ${1:-} == --rollback ]]; then
  pre "M10 rollback"
  stop_all
  set_data_root ""
  systemctl start docker
  start_recorded
  systemctl start bouldersway-replumb.service 2>/dev/null || true
  rm -f "$BW_STATE/M10.done"
  verify_begin "M10 rollback"
  check "data root is /var/lib/docker" bash -c "[[ \$(docker info --format '{{.DockerRootDir}}') == /var/lib/docker ]]"
  verify_end
  exit 0
fi

pre "M10 Docker data root. Gate: someone present, AP downtime warned."
mountpoint -q /srv/jellyfin || gate_fail "/srv/jellyfin is not mounted"
CUR=$(docker info --format '{{.DockerRootDir}}')
info "current data root: $CUR"
if [[ $CUR == "$NEW" ]]; then
  info "already moved"
else
  confirm_human "Someone is at the box and the household knows AP internet and AP DNS will be down for several minutes."
  throttled_clean || gate_fail "power not clean: $(vcgencmd get_throttled 2>/dev/null)"
  NEED=$(du -sxB1 "$CUR" | cut -f1)
  FREE=$(df --output=avail -B1 /srv/jellyfin | tail -1)
  info "need $NEED bytes, NVMe free $FREE bytes"
  (( FREE > NEED * 2 )) || gate_fail "not enough free space on the NVMe"

  step "1. make dockerd wait for the NVMe mount"
  install -d -m 755 "$(dirname "$DROPIN")"
  printf '[Unit]\nRequiresMountsFor=/srv/jellyfin\n' > "$DROPIN"
  systemctl daemon-reload

  step "2. stop containers and dockerd"
  stop_all

  step "3. copy $CUR -> $NEW (old tree kept)"
  install -d -m 710 "$NEW"
  rsync -aHAX --numeric-ids --delete "$CUR/" "$NEW/"

  step "4. point dockerd at the new root and start"
  set_data_root "$NEW"
  systemctl start docker
  start_recorded
  systemctl start bouldersway-replumb.service 2>/dev/null || true
fi

verify_begin "M10"
check "data root is $NEW" bash -c "[[ \$(docker info --format '{{.DockerRootDir}}') == $NEW ]]"
check "dockerd requires the NVMe mount" bash -c "systemctl show -p RequiresMountsFor --value docker | grep -q /srv/jellyfin"
if [[ -f $RUNNING_LIST ]]; then
  while read -r c; do
    [[ -n $c ]] && check "container $c running again" container_running "$c"
  done < "$RUNNING_LIST"
fi
if systemctl is-enabled --quiet bouldersway-replumb 2>/dev/null; then
  check "AP plumbing restored" bash -c "ip route show table $AP_TABLE | grep -q '^default via $VETH_PEER_IP'"
fi
verify_end
mark_done M10
post "M10 passed. Old tree left at $CUR; remove it only after M13."
