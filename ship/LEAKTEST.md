# LEAKTEST: download gates

No torrent or download starts on bouldersway until every check below passes.
Source: VERDICT-OPUS.md (ember's Q2 gates, used as-is; R2 deciding evidence 2).
`morning/11-pirate-dock.sh` runs checks 1 to 5 automatically and refuses to
leave pirate-dock running if any fails. Check 6 is by hand.

Run on the Pi as root. Shared setup for the commands below:

```bash
sudo -i
HOME_IP=$(curl -4 -fsS --max-time 10 https://ipinfo.io/ip)          # uplink, not the tunnel
DEP=$(docker compose -f /path/to/pirate-dock/compose.yml ps -q | head -1)
DPID=$(docker inspect --format '{{.State.Pid}}' "$DEP")
nsd() { nsenter -t "$DPID" -n -- "$@"; }                             # run a host tool inside pirate-dock's netns
```

`docker inspect` is only ever used with `--format` and one field. Never run it
bare on gluetun or boulder-vpn: the output includes secrets.

## 1. Exit IP

```bash
nsd curl -4 -fsS --max-time 15 https://ipinfo.io/json
```

Pass: `ip` is not `$HOME_IP`, `org` names a Nord provider, `country` is the
chosen exit country.

## 2. DNS

```bash
nsd dig +short @127.0.0.1 TXT o-o.myaddr.l.google.com
nsd dig +short @127.0.0.1 whoami.akamai.net
docker exec gluetun cat /etc/resolv.conf
```

Pass: neither answer contains `$HOME_IP` or an address of the house ISP;
gluetun's `resolv.conf` points at `127.0.0.1` (its own DoT resolver inside
the tunnel), so pirate-dock, which shares that netns, resolves through it.

## 3. IPv6

```bash
nsd ip -6 addr show scope global
nsd curl -6 -sS --max-time 8 https://ipv6.icanhazip.com
```

Pass: no global IPv6 address and the curl fails. (gluetun has
`net.ipv6.conf.all.disable_ipv6=1`; the host drops IPv6 forwarding on wlan1.)
aria2 must also run with `--disable-ipv6=true`:

```bash
docker compose -f /path/to/pirate-dock/compose.yml config | grep -n 'disable-ipv6'
```

Pass: the aria2 command line contains `--disable-ipv6=true`.

## 4. Stopped-tunnel egress

```bash
systemctl stop bouldersway-replumb.service
docker stop gluetun
DPID=$(docker inspect --format '{{.State.Pid}}' "$DEP")
nsenter -t "$DPID" -n -- curl -4 -sS --max-time 8 -o /dev/null https://1.1.1.1; echo "exit=$?"
docker start gluetun && systemctl start bouldersway-replumb.service
```

Pass: the curl fails (non-zero exit). With gluetun stopped, pirate-dock is
left in a netns with no route out. After the restart the watcher re-plumbs
the AP and restarts pirate-dock (VERDICT R5.2); confirm with
`ip route show table 100` (default via 192.168.99.2) and `docker ps`.

## 5. P2P server category (VERDICT R2 evidence 2)

```bash
EP=$(docker logs gluetun 2>&1 | grep -oE 'Connecting to [0-9.]+:[0-9]+' | tail -1 | awk '{print $3}' | cut -d: -f1)
curl -fsS 'https://api.nordvpn.com/v1/servers?limit=16384' | python3 -c '
import json, sys
for s in json.load(sys.stdin):
    if s.get("station") == sys.argv[1]:
        print(s["hostname"], [g["title"] for g in s.get("groups", [])])' "$EP"
```

Pass: the group list for the connected server contains `P2P`.
Fail: AP traffic and torrent traffic need different exits. Do not start
pirate-dock; the remedy is the second gluetun for downloads only, pinned to a
P2P server set (VERDICT R2), designed while someone is present.

## 6. One small lawful test torrent (by hand)

1. Through the pirate-dock API, add a small torrent of a free Linux ISO (for
   example the current Debian netinst `.torrent` from debian.org).
2. While it runs, in the aria2 or pirate-dock UI, check the peer list or
   tracker announce shows the tunnel IP from check 1, never `$HOME_IP`.
3. Check the caps are in force: upload no more than 70 percent of the
   measured upstream, 2 concurrent downloads, about 50 peers (VERDICT R2).
4. Remove the torrent and the file when done.

Pass: download completes, no sign of `$HOME_IP`, caps visible in the aria2
options (`aria2.getGlobalOption` via the RPC with its secret).

## Re-run

Re-run checks 1 to 4 after any gluetun image change, any change to
`gluetun/compose.yml` or `ap-vpn/plumb.sh`, and after every reboot test.
