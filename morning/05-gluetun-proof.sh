#!/usr/bin/env bash
# M5: gluetun proof in isolation. Gate: M4 done.
#   modprobe wireguard (and persist), fetch the NordLynx private key, start
#   gluetun on its own disposable bridge (no veth, AP untouched), check the
#   exit IP and country, prove the kill switch, stop gluetun.
#
# Usage: sudo bash morning/05-gluetun-proof.sh --country "<Country>" [--token-var NAME] [--refetch-key]
#   --country     exit country as gluetun spells it (principal's choice;
#                 stored in the root-only env file; not needed on re-runs)
#   --token-var   name of the token variable in the boulder-dock env file,
#                 if more than one name there contains TOKEN
#   --refetch-key fetch the private key again even if one is stored
#
# Secrets: the Nord token is read only by the python block below, inside
# this process, and sent only to api.nordvpn.com. It is never printed,
# never put on a command line, never written anywhere. The private key goes
# only into /etc/bouldersway-ops/gluetun.env (root, 600).
#
# Rollback: docker compose down (done at the end anyway);
#           rm /etc/modules-load.d/wireguard.conf to undo the persistence.
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd docker curl python3 nsenter modprobe

TOKEN_FILE=/home/bouldersway/GitHub/araminta-toolshed/boulder-dock/dock/env
ENV_FILE="$BW_ETC/gluetun.env"
GLUETUN_REF=qmcgaw/gluetun:v3.40.0
COUNTRY="" TOKEN_VAR="" REFETCH=0
while (( $# )); do
  case $1 in
    --country) COUNTRY=$2; shift ;;
    --token-var) TOKEN_VAR=$2; shift ;;
    --refetch-key) REFETCH=1 ;;
    *) die "unknown option $1" ;;
  esac
  shift
done

pre "M5 gluetun proof. Gate: M4 done."
require_done M4
[[ $(docker info --format '{{.LiveRestoreEnabled}}') == true ]] || gate_fail "live-restore is not on (M4)"
if is_done M6; then
  info "M6 has passed: gluetun is live on the AP. The isolated proof is superseded; nothing to do."
  exit 0
fi
throttled_clean || warn "power not clean: $(vcgencmd get_throttled 2>/dev/null)"
MAIN_DEFAULT_BEFORE=$(ip route show default)
info "host default route: $MAIN_DEFAULT_BEFORE"

step "1. WireGuard kernel module"
modprobe wireguard
echo wireguard > /etc/modules-load.d/wireguard.conf
info "loaded and persisted in /etc/modules-load.d/wireguard.conf"

step "2. env file $ENV_FILE"
install -d -m 755 "$BW_ETC"
umask 077
touch "$ENV_FILE"; chmod 600 "$ENV_FILE"; chown root:root "$ENV_FILE"
if [[ -n $COUNTRY ]]; then
  grep -v '^SERVER_COUNTRIES=' "$ENV_FILE" > "$ENV_FILE.tmp" || true
  printf 'SERVER_COUNTRIES=%s\n' "$COUNTRY" >> "$ENV_FILE.tmp"
  mv "$ENV_FILE.tmp" "$ENV_FILE"
fi
grep -q '^SERVER_COUNTRIES=.' "$ENV_FILE" || gate_fail "no exit country: pass --country"
COUNTRY=$(grep '^SERVER_COUNTRIES=' "$ENV_FILE" | tail -1 | cut -d= -f2-)
info "exit country: $COUNTRY"

if grep -q '^WIREGUARD_PRIVATE_KEY=.' "$ENV_FILE" && (( ! REFETCH )); then
  info "private key already stored; not fetching"
else
  step "3. fetch the NordLynx private key from Nord's credentials API"
  [[ -r $TOKEN_FILE ]] || die "token file not readable: $TOKEN_FILE"
  if [[ -z $TOKEN_VAR ]]; then
    mapfile -t names < <(grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' "$TOKEN_FILE" | tr -d = | grep -i token || true)
    info "variable names in the token file containing TOKEN: ${names[*]:-none}"
    (( ${#names[@]} == 1 )) || gate_fail "pass --token-var NAME (found ${#names[@]} candidates)"
    TOKEN_VAR=${names[0]}
  fi
  python3 - "$TOKEN_FILE" "$TOKEN_VAR" "$ENV_FILE" <<'PY'
import base64, json, os, re, sys, urllib.request
tok_file, var, env_file = sys.argv[1:4]
tok = None
for line in open(tok_file):
    m = re.match(r'\s*(?:export\s+)?' + re.escape(var) + r'\s*=\s*(.*)$', line.rstrip("\n"))
    if m:
        tok = m.group(1).strip().strip('"').strip("'")
if not tok:
    sys.exit("token variable is empty or missing")
req = urllib.request.Request(
    "https://api.nordvpn.com/v1/users/services/credentials",
    headers={"Authorization": "Basic " + base64.b64encode(("token:" + tok).encode()).decode()})
try:
    data = json.load(urllib.request.urlopen(req, timeout=20))
except Exception as e:
    sys.exit("credentials request failed: %s" % type(e).__name__)
key = data.get("nordlynx_private_key", "")
if not re.fullmatch(r"[A-Za-z0-9+/]{43}=", key):
    sys.exit("response has no valid nordlynx_private_key")
lines = [l for l in open(env_file) if not l.startswith("WIREGUARD_PRIVATE_KEY=")]
lines.append("WIREGUARD_PRIVATE_KEY=%s\n" % key)
tmp = env_file + ".tmp"
with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
    f.writelines(lines)
os.replace(tmp, env_file)
print("       private key stored (not shown)")
PY
fi
umask 022

step "4. pin the gluetun image by digest"
pin_image GLUETUN_IMAGE "$GLUETUN_REF"

step "5. start gluetun on its own bridge (no veth, AP untouched)"
compose_gluetun down --remove-orphans >/dev/null 2>&1 || true
compose_gluetun up -d
info "waiting for healthy (up to 180 s)"
wait_healthy "$GLUETUN" 180 || { docker logs --tail 40 "$GLUETUN" 2>&1 | grep -viE 'key|token|password'; die "gluetun not healthy"; }
PID=$(container_pid "$GLUETUN")

step "6. exit IP and country"
HOME_IP=$(home_public_ip)
LOGLINE=$(docker logs "$GLUETUN" 2>&1 | grep -i 'public ip address is' | tail -1 || true)
VPN_IP=$(nsenter -t "$PID" -n -- curl -4 -fsS --max-time 15 https://ipinfo.io/ip || true)
VPN_COUNTRY=$(nsenter -t "$PID" -n -- curl -4 -fsS --max-time 15 https://ipinfo.io/country || true)
info "home IP:   $HOME_IP"
info "tunnel IP: ${VPN_IP:-none} (country code ${VPN_COUNTRY:-?})"
info "gluetun:   ${LOGLINE:-no public IP line logged}"

step "7. kill switch: traffic that tries to bypass tun0 must fail"
if nsenter -t "$PID" -n -- curl -4 -sS --max-time 8 --interface eth0 -o /dev/null http://1.1.1.1 2>/dev/null; then
  BYPASS=leaked
else
  BYPASS=blocked
fi
info "bypass via eth0: $BYPASS"

step "8. stop gluetun"
compose_gluetun down
sleep 2

verify_begin "M5"
check "tunnel IP obtained" test -n "$VPN_IP"
check "tunnel IP differs from home IP" test "$VPN_IP" != "$HOME_IP"
check "gluetun log names the exit country ($COUNTRY)" bash -c "grep -qi -- '$COUNTRY' <<< '$LOGLINE'"
check "kill switch blocks eth0 bypass" test "$BYPASS" = blocked
check "gluetun stopped" bash -c "! docker ps --format '{{.Names}}' | grep -qx $GLUETUN"
check "host default route unchanged" test "$(ip route show default)" = "$MAIN_DEFAULT_BEFORE"
check "env file is root 600" bash -c "[[ \$(stat -c '%U %a' $ENV_FILE) == 'root 600' ]]"
verify_end
mark_done M5
post "M5 passed. Record for the handoff: exit $VPN_IP ($VPN_COUNTRY)."
