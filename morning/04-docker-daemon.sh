#!/usr/bin/env bash
# M4: daemon.json (json-file 10m x 3, live-restore), then restart dockerd.
# Gate: M1 done. boulder-vpn is already down, so the restart loses nothing.
#
# Rollback: restore the backup this script prints (or rm daemon.json if there
#           was none), then systemctl restart docker.
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd docker python3

pre "M4 docker daemon. Gate: M1 done."
require_done M1
DST=/etc/docker/daemon.json
info "running containers: $(docker ps --format '{{.Names}}' | tr '\n' ' ')"
info "current: logging=$(docker info --format '{{.LoggingDriver}}') live-restore=$(docker info --format '{{.LiveRestoreEnabled}}')"

# True when every key in the repo file already has the same value live
# (M10 later adds data-root, which must not count as a difference).
subset_ok() {
  [[ -f $DST ]] && python3 - "$REPO_DIR/system/daemon.json" "$DST" <<'PY'
import json, sys
want = json.load(open(sys.argv[1])); have = json.load(open(sys.argv[2]))
sys.exit(0 if all(have.get(k) == v for k, v in want.items()) else 1)
PY
}

step "install daemon.json"
if subset_ok; then
  info "already in place; no restart needed"
else
  install -d -m 755 /etc/docker
  if [[ -f $DST ]]; then
    cp -p "$DST" "$DST.pre-M4"
    info "backup: $DST.pre-M4"
    python3 - "$REPO_DIR/system/daemon.json" "$DST" <<'PY'
import json, sys
want = json.load(open(sys.argv[1])); have = json.load(open(sys.argv[2]))
have.update(want)
json.dump(have, open(sys.argv[2], "w"), indent=2); open(sys.argv[2], "a").write("\n")
PY
  else
    install -m 644 "$REPO_DIR/system/daemon.json" "$DST"
  fi
  if dockerd --help 2>&1 | grep -q -- '--validate'; then
    dockerd --validate --config-file "$DST"
  fi
  step "restart dockerd"
  systemctl restart docker
fi

verify_begin "M4"
check "dockerd active" systemctl is-active --quiet docker
check "log driver json-file" bash -c "[[ \$(docker info --format '{{.LoggingDriver}}') == json-file ]]"
check "live-restore enabled" bash -c "[[ \$(docker info --format '{{.LiveRestoreEnabled}}') == true ]]"
verify_end
mark_done M4
post "M4 passed. Log caps apply to containers created from now on."
