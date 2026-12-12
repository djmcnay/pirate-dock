#!/usr/bin/env bash
# ap-vpn/replumb-watch.sh: run by bouldersway-replumb.service.
#
# Why a docker-events watcher and not a systemd .path unit: a .path unit
# watches files, and nothing in the filesystem changes reliably when a
# container restarts (the netns appears under /proc/<pid>/ns, which inotify
# cannot watch). "docker events" reports every start of the container named
# gluetun, whoever started it: its restart policy, a compose recreate, or a
# person. The unit restarts this watcher if dockerd restarts (the event
# stream ends), and the watcher plumbs once on every start, so a gluetun
# start missed while the watcher was down is still caught.
#
# On each gluetun start: re-run plumb.sh, then restart every running
# container whose network_mode points at gluetun, because those keep the dead
# netns until they are restarted (VERDICT R5.2).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../lib/common.sh
source "$HERE/../lib/common.sh"
require_root

replumb() {
  local why=$1 gid c mode
  echo "replumb: $why"
  # A failed plumb must not kill the watcher; the next start retries and the
  # healthcheck reports the broken path.
  if ! bash "$HERE/plumb.sh"; then
    echo "replumb: plumb.sh FAILED" >&2
    return 0
  fi
  [[ $why == event ]] || return 0
  gid=$(docker inspect --format '{{.Id}}' "$GLUETUN" 2>/dev/null) || return 0
  for c in $(docker ps -q); do
    mode=$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$c" 2>/dev/null || true)
    if [[ $mode == "container:$gid" || $mode == "container:$GLUETUN" ]]; then
      echo "replumb: restarting dependent $(docker inspect --format '{{.Name}}' "$c")"
      docker restart "$c" >/dev/null || echo "replumb: restart of $c failed; recreate it with its compose project" >&2
    fi
  done
}

if container_running "$GLUETUN"; then
  replumb startup
fi

docker events --filter type=container --filter "container=$GLUETUN" --filter event=start \
  --format '{{.Status}}' | while read -r _; do
  # Give gluetun a moment to create its netns and firewall before plumbing.
  sleep 3
  replumb event
done

echo "replumb: docker event stream ended; exiting so systemd restarts the watcher" >&2
exit 1
