#!/usr/bin/env bash
# M9: verify the copy against the source, fix permissions, add the library,
# run one manual scan. Gate: M8 passed and the copy is verified (this script
# does the verification and refuses to continue if it fails).
#
# Usage: sudo bash morning/09-jellyfin-library.sh [--name Media] [--type mixed]
#                  [--expected-files N --expected-bytes B]
#   The source is discovered from jellyfin-media-copy.service's ExecStart.
#   If that is not a plain rsync command, give the source's file count and
#   byte total by hand with --expected-files/--expected-bytes.
#   Asks for a Jellyfin API key (Dashboard > API Keys), not echoed, not stored.
# Rollback: remove the library in the Dashboard (files are never touched
#           except for the permission fix, which only adds read access and
#           removes group/other write).
set -euo pipefail
# shellcheck source=../lib/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/common.sh"
require_root
need_cmd curl python3 runuser find

COPY=jellyfin-media-copy.service
MEDIA=/srv/jellyfin/media
JF=http://127.0.0.1:8096
NAME=Media CTYPE=mixed EXP_FILES="" EXP_BYTES=""
while (( $# )); do
  case $1 in
    --name) NAME=$2; shift ;;
    --type) CTYPE=$2; shift ;;
    --expected-files) EXP_FILES=$2; shift ;;
    --expected-bytes) EXP_BYTES=$2; shift ;;
    *) die "unknown option $1" ;;
  esac
  shift
done

pre "M9 library. Gate: M8 passed, copy verified."
require_done M8
state=$(systemctl show -p ActiveState --value "$COPY")
[[ $state == inactive ]] || gate_fail "$COPY is $state"
systemctl is-active --quiet jellyfin || gate_fail "jellyfin is not running"

step "1. verify the copy against the source"
LOCAL=$MEDIA PD=""
if [[ -z $EXP_FILES ]]; then
  TMP=$(mktemp); trap 'rm -f "$TMP"' EXIT
  systemctl cat "$COPY" | python3 -c '
import shlex, sys
line = ""
for l in sys.stdin:
    l = l.strip()
    if l.startswith("ExecStart=") and len(l) > len("ExecStart="):
        line = l[len("ExecStart="):]
argv = shlex.split(line.lstrip("-@+!:"))
sys.stdout.write("\0".join(argv) + "\0")
' > "$TMP"
  mapfile -d '' ARGV < "$TMP"
  (( ${#ARGV[@]} >= 3 )) && [[ $(basename "${ARGV[0]}") == rsync ]] ||
    gate_fail "ExecStart is not a plain rsync command; pass --expected-files and --expected-bytes"
  CUSER=$(systemctl show -p User --value "$COPY"); CUSER=${CUSER:-root}
  SRC=${ARGV[-2]} DST=${ARGV[-1]}
  for a in "${ARGV[@]}"; do [[ $a == --partial-dir=* ]] && PD=${a#--partial-dir=}; done
  if [[ $SRC == */ ]]; then LOCAL=${DST%/}; else LOCAL=${DST%/}/$(basename "$SRC"); fi
  info "source $SRC -> $DST (as $CUSER), local tree $LOCAL, partial-dir ${PD:-none}"
  info "rsync dry run (read-only on both sides)..."
  STATS=$(runuser -u "$CUSER" -- "${ARGV[0]}" --dry-run --stats "${ARGV[@]:1}" 2>&1 | tr -d ',')
  TRANSFER=$(sed -n 's/^Number of regular files transferred: \([0-9]*\).*/\1/p' <<< "$STATS")
  EXP_FILES=$(sed -n 's/^Number of files: .*reg: \([0-9]*\).*/\1/p' <<< "$STATS")
  EXP_BYTES=$(sed -n 's/^Total file size: \([0-9]*\) bytes.*/\1/p' <<< "$STATS")
  [[ -n $TRANSFER && -n $EXP_FILES && -n $EXP_BYTES ]] || { echo "$STATS" | tail -20; die "could not parse rsync stats"; }
  info "files still to transfer: $TRANSFER"
else
  TRANSFER=0
  info "using the expected values given by hand"
fi
if [[ -n $PD ]]; then
  read -r GOT_FILES GOT_BYTES < <(find "$LOCAL" -path "*/$PD" -prune -o -type f -printf '%s\n' | awk '{n++; s+=$1} END {printf "%d %d\n", n, s}')
else
  read -r GOT_FILES GOT_BYTES < <(find "$LOCAL" -type f -printf '%s\n' | awk '{n++; s+=$1} END {printf "%d %d\n", n, s}')
fi
info "source: $EXP_FILES files, $EXP_BYTES bytes"
info "local:  $GOT_FILES files, $GOT_BYTES bytes"
[[ $TRANSFER == 0 && $GOT_FILES == "$EXP_FILES" && $GOT_BYTES == "$EXP_BYTES" ]] ||
  gate_fail "copy NOT verified (re-run $COPY; rsync resumes)"
info "copy verified"

step "2. permissions: jellyfin must read everything; nothing world-writable"
info "owners in the tree: $(find "$MEDIA" -printf '%u\n' | sort | uniq -c | tr '\n' ' ')"
find "$MEDIA" -perm /022 -exec chmod go-w {} +
chmod -R a+rX "$MEDIA"
UNREADABLE=$(runuser -u jellyfin -- find "$MEDIA" \( -type f ! -readable \) -o \( -type d ! -executable \) -print -quit 2>/dev/null || true)
[[ -z $UNREADABLE ]] || die "jellyfin still cannot read $UNREADABLE (check the path's parents)"

step "3. library '$NAME' at $MEDIA"
[[ -r /dev/tty ]] || gate_fail "needs a terminal to read the API key"
printf '       Jellyfin API key (Dashboard > API Keys; not shown): ' > /dev/tty
read -rs KEY < /dev/tty; echo > /dev/tty
[[ -n $KEY ]] || die "no API key"
jf() {  # jf METHOD PATH [JSON]; the key goes through curl's stdin config, never argv
  local m=$1 p=$2 body=${3:-}
  printf 'header = "Authorization: MediaBrowser Token=\\"%s\\""\n' "$KEY" |
    curl -fsS --max-time 30 -K - -X "$m" -H 'Content-Type: application/json' \
      ${body:+--data "$body"} "$JF$p"
}
lib_ok() {
  jf GET /Library/VirtualFolders | python3 -c "import json,sys; sys.exit(0 if any('$MEDIA' in f.get('Locations',[]) for f in json.load(sys.stdin)) else 1)"
}
if lib_ok; then
  info "a library on $MEDIA already exists"
else
  OPTS='{"LibraryOptions":{"EnableRealtimeMonitor":false,"EnableChapterImageExtraction":false,"ExtractChapterImagesDuringLibraryScan":false,"EnableTrickplayImageExtraction":false,"ExtractTrickplayImagesDuringLibraryScan":false}}'
  jf POST "/Library/VirtualFolders?name=$(python3 -c 'import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$NAME")&collectionType=$CTYPE&paths=%2Fsrv%2Fjellyfin%2Fmedia&refreshLibrary=false" "$OPTS" >/dev/null
  info "library added (realtime monitor, trickplay, chapter images off)"
fi

step "4. one manual scan"
throttled_clean || warn "power not clean: $(vcgencmd get_throttled 2>/dev/null)"
jf POST /Library/Refresh >/dev/null
info "scan started; follow it in Dashboard > Scheduled Tasks"

step "5. release the apt hold (copy verified)"
if is_done M2; then bash "$REPO_DIR/morning/02-apt-hold.sh" --release; else info "no hold was set"; fi

verify_begin "M9"
check "library on $MEDIA registered (API)" lib_ok
check "nothing world-writable under $MEDIA" bash -c "[[ -z \$(find $MEDIA -perm -002 -print -quit) ]]"
check "jellyfin can read a sample file" bash -c "f=\$(find $MEDIA -type f -print -quit); runuser -u jellyfin -- head -c1 \"\$f\" >/dev/null"
verify_end
unset KEY
mark_done M9
post "M9 passed. Copy verified: $GOT_FILES files, $GOT_BYTES bytes."
