# shellcheck shell=bash
# Shared helpers for bouldersway-ops scripts. Sourced, never executed.
# Every value here is either a verified fact from BRIEF.md / VERDICT-OPUS.md
# or a name this repo owns. Anything else is discovered at run time.

# ---- locations -------------------------------------------------------------
BW_ETC=/etc/bouldersway-ops            # root-only config and secrets (600 files)
BW_STATE=/var/lib/bouldersway-ops      # gate markers and pre-change records
BW_LIB=/usr/local/lib/bouldersway-ops  # root-owned copy of this repo used by units
BW_IMAGES_ENV="$BW_ETC/images.env"     # digest pins resolved on the Pi

# ---- verified network facts (BRIEF.md) -------------------------------------
AP_IF=wlan1
AP_NET=192.168.27.0/24
AP_GW=192.168.27.1
UPLINK_IF=wlan0
TS_IP=100.92.121.38
AP_TABLE=100
QUAD9_A=9.9.9.9
QUAD9_B=149.112.112.112

# ---- names this repo owns ---------------------------------------------------
GLUETUN=gluetun
VETH_HOST=bldhost          # existing host-end name, kept from boulder-dock
VETH_PEER=bldvpn           # end inside the gluetun netns
VETH_HOST_IP=192.168.99.1
VETH_PEER_IP=192.168.99.2
VETH_NET=192.168.99.0/30
VETH_PREFIX=30
NETNS_TABLE=199            # table inside the gluetun netns for return routes to the AP
AP_RULE_PREF_DEFAULT=1000  # used only if no existing "from AP lookup 100" rule exists
NFT_AP_TABLE=bouldersway_ap
NFT_INPUT_TABLE=bouldersway_input

# REPO_DIR: the checkout this script lives in (lib/ is one level down).
REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

# ---- trace output -----------------------------------------------------------
pre()  { printf '\n[PRE ] %s\n' "$*"; }
step() { printf '\n[STEP] %s\n' "$*"; }
post() { printf '\n[POST] %s\n' "$*"; }
info() { printf '       %s\n' "$*"; }
warn() { printf '[WARN] %s\n' "$*" >&2; }
die()  { printf '[FAIL] %s\n' "$*" >&2; exit 1; }
gate_fail() {
  printf '[GATE] %s\n[GATE] Gate not met. Refusing to run. Nothing was changed.\n' "$*" >&2
  exit 3
}

require_root() {
  [[ ${EUID:-$(id -u)} -eq 0 ]] || die "run as root: sudo bash $0"
}

need_cmd() {
  local c
  for c in "$@"; do
    command -v "$c" >/dev/null 2>&1 || gate_fail "required command '$c' is not installed"
  done
}

# ---- gate markers -----------------------------------------------------------
mark_done() { install -d -m 755 "$BW_STATE"; date -u +%FT%TZ > "$BW_STATE/$1.done"; }
is_done()   { [[ -f "$BW_STATE/$1.done" ]]; }
require_done() {
  local m
  for m in "$@"; do
    is_done "$m" || gate_fail "$m has not passed (no $BW_STATE/$m.done)"
  done
}

# Ask the principal at the terminal. Used for gates that need a human present.
confirm_human() {
  local prompt=$1 ans
  [[ -r /dev/tty ]] || gate_fail "needs an interactive terminal: $prompt"
  printf '\n[ASK ] %s\n       Type yes to continue: ' "$prompt" > /dev/tty
  read -r ans < /dev/tty
  [[ $ans == yes ]] || gate_fail "principal did not confirm: $prompt"
}

throttled_clean() {
  local t
  t=$(vcgencmd get_throttled 2>/dev/null) || return 1
  [[ $t == "throttled=0x0" ]]
}

# ---- verification block -----------------------------------------------------
VERIFY_FAILS=0
verify_begin() { VERIFY_FAILS=0; printf '\n[VERIFY] %s\n' "${1:-checks}"; }
check() {
  local desc=$1; shift
  if "$@" >/dev/null 2>&1; then
    printf '  [ OK ] %s\n' "$desc"
  else
    printf '  [FAIL] %s\n' "$desc"
    VERIFY_FAILS=$((VERIFY_FAILS + 1))
  fi
}
verify_end() {
  if (( VERIFY_FAILS > 0 )); then
    printf '[VERIFY] %d check(s) failed.\n' "$VERIFY_FAILS"
    return 1
  fi
  printf '[VERIFY] all checks passed.\n'
}

# ---- docker helpers ---------------------------------------------------------
# docker inspect is only ever used with --format and a single non-secret field.
# Never run a bare "docker inspect" on a VPN container: its env holds secrets.
container_running() {
  [[ $(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null) == true ]]
}
container_pid() {
  docker inspect --format '{{.State.Pid}}' "$1" 2>/dev/null
}
container_health() {
  docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$1" 2>/dev/null
}
wait_healthy() {
  local name=$1 secs=${2:-120} i
  for (( i = 0; i < secs; i += 3 )); do
    [[ $(container_health "$name") == healthy ]] && return 0
    sleep 3
  done
  return 1
}

compose_gluetun() {
  GLUETUN_ENV_FILE="$BW_ETC/gluetun.env" docker compose \
    -f "$REPO_DIR/gluetun/compose.yml" --env-file "$BW_IMAGES_ENV" "$@"
}
compose_pihole() {
  PIHOLE_ENV_FILE="$BW_ETC/pihole.env" docker compose \
    -f "$REPO_DIR/pihole/compose.yml" --env-file "$BW_IMAGES_ENV" "$@"
}

# pin_image VAR REF: resolve REF to a registry digest once, record it in
# images.env, and reuse the recorded digest on every later run.
pin_image() {
  local var=$1 ref=$2 cur digest
  install -d -m 755 "$BW_ETC"
  touch "$BW_IMAGES_ENV"; chmod 644 "$BW_IMAGES_ENV"
  cur=$(grep -E "^${var}=" "$BW_IMAGES_ENV" | tail -1 | cut -d= -f2- || true)
  if [[ -n $cur ]]; then
    info "$var already pinned: $cur"
    return 0
  fi
  info "pulling $ref to resolve its digest"
  docker pull --quiet "$ref" >/dev/null
  digest=$(docker image inspect --format '{{index .RepoDigests 0}}' "$ref")
  [[ $digest == *@sha256:* ]] || die "could not resolve a digest for $ref"
  printf '%s=%s\n' "$var" "$digest" >> "$BW_IMAGES_ENV"
  info "$var pinned: $digest (commit this digest to the repo later)"
}

# Root-owned copy of the repo, so that units never execute files a
# non-root user can edit.
install_repo_copy() {
  install -d -m 755 "$BW_LIB"
  rsync -a --delete --exclude .git --chown=root:root --chmod=Du=rwx,Dgo=rx,Fu=rw,Fgo=r \
    "$REPO_DIR/" "$BW_LIB/"
}

# ---- network helpers --------------------------------------------------------
home_public_ip() {
  # Host egress uses the main table (uplink), never the tunnel.
  curl -4 -fsS --max-time 10 https://ipinfo.io/ip
}
