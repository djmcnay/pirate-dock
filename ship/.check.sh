#!/usr/bin/env bash
# .check.sh: pre-copy checks on the Mac (BRIEF acceptance).
#   bash -n on every script, shellcheck if installed, no em or en dashes,
#   docker compose config -q on both compose files if docker is available.
# Usage: bash .check.sh
set -uo pipefail   # not -e: every check runs and the summary reports all
cd "$(dirname "$0")" || exit 1
rc=0

echo "--- bash -n"
while IFS= read -r f; do
  if bash -n "$f"; then echo "ok    $f"; else echo "FAIL  $f"; rc=1; fi
done < <(find . -name '*.sh' -not -path './.git/*' | sort)

echo "--- shellcheck"
if command -v shellcheck >/dev/null; then
  find . -name '*.sh' -not -path './.git/*' -print0 | xargs -0 shellcheck -x -S warning || rc=1
else
  echo "shellcheck not installed; skipped"
fi

echo "--- em/en dashes"
EM=$(printf '\342\200\224'); EN=$(printf '\342\200\223')
if grep -rIn -e "$EM" -e "$EN" . --exclude-dir=.git; then echo "FAIL: dashes found"; rc=1; else echo "none"; fi

echo "--- docker compose config -q"
if command -v docker >/dev/null; then
  GLUETUN_ENV_FILE=gluetun/.env.example GLUETUN_IMAGE=qmcgaw/gluetun:v3.40.0 \
    docker compose -f gluetun/compose.yml config -q && echo "ok    gluetun" || { echo "FAIL  gluetun"; rc=1; }
  PIHOLE_ENV_FILE=/dev/null PIHOLE_IMAGE=pihole/pihole:latest \
    docker compose -f pihole/compose.yml config -q && echo "ok    pihole" || { echo "FAIL  pihole"; rc=1; }
else
  echo "docker not installed; skipped"
fi
exit $rc
