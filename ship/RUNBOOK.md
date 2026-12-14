# RUNBOOK: bouldersway morning procedure

Order and gates follow the QUEUED table in `docs/VERDICT-OPUS.md` (R4):
M1 to M14, then P2 after the soak. Each item is gated on the one before it
passing, except M7, which may run alongside M5. Every script prints
`[PRE ]`, `[STEP]`, `[POST]` lines and ends with a `[VERIFY]` block. A script
whose gate is not met prints `[GATE] ... Refusing to run` and exits 3
without changing anything. A passed item leaves `/var/lib/bouldersway-ops/MNN.done`.

Approval: bring M1 to M14 and P2 to the principal as one list, with the two
questions at the end of this file.

## Before M1 (from the Mac)

```bash
scp -r ~/GitHub/bouldersway-ops bouldersway@192.168.0.27:~/      # or the Tailscale IP 100.92.121.38
ssh bouldersway@192.168.0.27
cd ~/bouldersway-ops
```

All commands below run on the Pi from `~/bouldersway-ops`, with sudo
(password prompt). Scripts that set up units copy the repo to
`/usr/local/lib/bouldersway-ops` (root-owned) and run from there.

## Summary

| # | Command | Gate | Present at box | Warn household |
|---|---|---|---|---|
| M1 | `sudo bash morning/01-snapshot.sh --dest USER@araminta:/PATH --ssh-as bouldersway` | none | no | no |
| M2 | `sudo bash morning/02-apt-hold.sh` | copy still running | no | no |
| M3 | `sudo bash morning/03-logs-swap.sh` | `vcgencmd get_throttled` = `0x0` | no | no |
| M4 | `sudo bash morning/04-docker-daemon.sh` | M1 | no | no |
| M5 | `sudo bash morning/05-gluetun-proof.sh --country "<Country>"` | M4 | no | no |
| M6 | `sudo bash morning/06-ap-swap.sh`, then `--confirm` | M5, present, household told | YES | YES |
| M7 | `sudo bash morning/07-pihole-d2.sh` | M4 (M6 not needed) | no | brief AP DNS blip |
| M8 | `sudo bash morning/08-jellyfin.sh` | copy finished | no | no |
| M9 | `sudo bash morning/09-jellyfin-library.sh` | M8, copy verified | no | no |
| M10 | `sudo bash morning/10-docker-dataroot.sh` | present, AP downtime warned | YES | YES |
| M11 | `sudo bash morning/11-pirate-dock.sh --image-tar T --compose C` | M6, M10, P2P check | no | no |
| M12 | `sudo bash morning/12-firewall.sh --fire-tv lan\|ap\|tailscale`, then `--confirm` | present, Fire TV answer | YES | no |
| M13 | attended reboot test (by hand, below) | M1 to M12 | YES | YES |
| M14 | enable backup and healthcheck timers (by hand, below) | M13 | no | no |
| P2 | Pi-hole upstream to gluetun DNS (by hand, below) | 7-day soak clean | no | no |

---

## M1: snapshot

- **Gate:** none.
- **Command:** `sudo bash morning/01-snapshot.sh --dest USER@araminta:/PATH --ssh-as bouldersway`
  (the destination on araminta is the principal's choice; it is saved to
  `/etc/bouldersway-ops/backup.env` for M14).
- **Expected:** step 1 lists nft tables; step 2 prints one `AP state:` line
  (put it at the top of the handoff, VERDICT R5.1); tool inventory; snapshot
  archives in `/srv/jellyfin/.bouldersway-backups`; `[VERIFY] all checks passed.`
- **Rollback:** none (read-only apart from archives).
- **Presence:** not needed.

## M2: apt hold

- **Gate:** `jellyfin-media-copy.service` still active. If the copy has
  finished, the script exits 3 with "no hold needed": that is the expected
  result, go on to M3.
- **Command:** `sudo bash morning/02-apt-hold.sh`
- **Expected:** `apt-daily-upgrade.timer inactive`.
- **Rollback:** `sudo bash morning/02-apt-hold.sh --release` (M9 does this).
- **Presence:** not needed.

## M3: journald cap and zram

- **Gate:** `vcgencmd get_throttled` returns `throttled=0x0`.
- **Command:** `sudo bash morning/03-logs-swap.sh`
- **Expected:** journald drop-in installed; zram active with the highest
  swap priority. If the SD swapfile outranks zram the script stops and lists
  rpi-swap's config files: change the priority there by hand, re-run.
- **Rollback:** `sudo rm /etc/systemd/journald.conf.d/size.conf && sudo systemctl restart systemd-journald`
- **Presence:** not needed.

## M4: Docker daemon

- **Gate:** M1 passed.
- **Command:** `sudo bash morning/04-docker-daemon.sh`
- **Expected:** `log driver json-file`, `live-restore enabled`.
- **Rollback:** restore `/etc/docker/daemon.json.pre-M4` if printed, else
  `sudo rm /etc/docker/daemon.json`; then `sudo systemctl restart docker`.
- **Presence:** not needed (boulder-vpn is already down).

## M5: gluetun proof (isolated)

- **Gate:** M4 passed.
- **Command:** `sudo bash morning/05-gluetun-proof.sh --country "<Country>"`
  (add `--token-var NAME` if it asks which token variable to use).
- **Expected:** private key stored (never shown); image pinned by digest in
  `/etc/bouldersway-ops/images.env`; tunnel IP not the home IP; gluetun log
  names the country; `kill switch blocks eth0 bypass`; gluetun stopped; host
  default route unchanged.
- **Rollback:** nothing is left running. `sudo rm /etc/modules-load.d/wireguard.conf`
  undoes the module persistence.
- **Presence:** not needed. AP is untouched.
- Before M6: check the gluetun env names and `/iptables/post-rules.txt`
  against the pinned version's wiki (VERDICT R2).

## M6: AP swap

- **Gate:** M5 passed; someone at the box with a phone on "35 Boulders Way";
  household told AP internet may drop. The script asks for `yes`.
- **Command:** `sudo bash morning/06-ap-swap.sh`, phone test, then
  `sudo bash morning/06-ap-swap.sh --confirm` within 3 minutes.
- **Expected:** rollback timer armed first; boulder-vpn stopped (kept);
  gluetun healthy; plumb.sh verify passes; watcher active. On the phone:
  ipinfo.io shows a Nord IP in the chosen country; test-ipv6.com shows no
  IPv6. `--confirm` prints `M6 passed`.
- **Rollback:** automatic at 180 s if not confirmed
  (`ap-vpn/rollback.sh --stop-gluetun --restore-pre`: AP back to fail closed,
  pins and boulder-vpn policy restored). By hand later:
  `sudo bash /usr/local/lib/bouldersway-ops/ap-vpn/rollback.sh --stop-gluetun --restore-pre`
- **Presence:** YES. **Household:** YES. Afterwards tell them: AP internet
  exits via the VPN in country X; check at ipinfo.io; a tunnel outage means
  no AP internet (by design).

## M7: Pi-hole D2

- **Gate:** M4 passed. M6 not required; may run alongside M5.
- **Command:** `sudo bash morning/07-pihole-d2.sh` (asks for the admin password once).
- **Expected:** Pi-hole answers on `127.0.0.1:5335`; dnsmasq on
  `192.168.27.1` answers through it; only `server=127.0.0.1#5335` remains;
  host resolver unchanged; UI on `http://100.92.121.38/admin` only. Then one
  AP client query appears in the Pi-hole log.
- **Rollback:** `sudo bash pihole/rollback.sh` (`--purge` also drops the volume).
- **Presence:** not needed. AP DNS blips during the dnsmasq restart.

## M8: Jellyfin install

- **Gate:** copy finished (`ActiveState=inactive`, `Result=success`).
- **Command:** `sudo bash morning/08-jellyfin.sh`
- **Expected:** repo added for the running Debian suite; installed with the
  service held; dirs under `/srv/jellyfin/{data,cache,log}`; Healthy; the
  script waits while you finish the wizard at `http://100.92.121.38:8096`
  (admin user, NO library); MemoryHigh/MemoryMax applied. Then in the
  Dashboard: hardware acceleration None, transcoding off per user.
- **Rollback:** `sudo systemctl disable --now jellyfin && sudo apt-get purge 'jellyfin*'`,
  remove `/etc/systemd/system/jellyfin.service.d` and `/etc/apt/sources.list.d/jellyfin.sources`.
- **Presence:** not needed (wizard is over Tailscale).

## M9: library

- **Gate:** M8 passed; copy verified by the script (rsync dry run from the
  unit's own ExecStart shows 0 files to transfer, and file count and bytes
  match).
- **Command:** `sudo bash morning/09-jellyfin-library.sh` (asks for an API
  key from Dashboard > API Keys; `--type` defaults to `mixed`).
- **Expected:** `copy verified`; permissions fixed (nothing world-writable,
  jellyfin can read all); library added with realtime monitor, trickplay and
  chapter images off; one scan started; apt hold released.
- **Rollback:** delete the library in the Dashboard.
- **Presence:** not needed.

## M10: Docker data root to NVMe

- **Gate:** someone present; household told AP internet and AP DNS go down
  for the copy. The script asks for `yes` and checks power and free space.
- **Command:** `sudo bash morning/10-docker-dataroot.sh`
- **Expected:** containers stopped, `/var/lib/docker` copied to
  `/srv/jellyfin/.docker-data`, dockerd requires the NVMe mount, containers
  back, AP plumbing restored.
- **Rollback:** `sudo bash morning/10-docker-dataroot.sh --rollback` (old tree kept until after M13).
- **Presence:** YES. **Household:** YES.

## M11: pirate-dock

- **Gate:** M6 and M10 passed; the exit server is in Nord's P2P group
  (checked first by the script).
- **Prep on the Mac:** pirate-dock branch with its own VPN removed,
  `network_mode: container:gluetun`, noVNC profile off, memory limits,
  aria2 secret and caps. Build arm64 with buildx, then
  `docker save IMAGE | ssh bouldersway@100.92.121.38 'cat > ~/pirate-dock.tar'`.
- **Command:** `sudo bash morning/11-pirate-dock.sh --image-tar ~/pirate-dock.tar --compose ~/pirate-dock/compose.yml`
- **Expected:** every container in the gluetun netns; LEAKTEST checks 1 to 5
  pass; gluetun and AP plumbing restored after the stop test. Then LEAKTEST
  check 6 by hand.
- **Rollback:** `docker compose -f ~/pirate-dock/compose.yml down`
- **Presence:** not needed.

## M12: host firewall

- **Gate:** someone present (lockout recovery needs a keyboard and screen);
  `--fire-tv` answered by the principal.
- **Command:** `sudo bash morning/12-firewall.sh --fire-tv lan|ap|tailscale`,
  then from NEW sessions: SSH from the LAN to 192.168.0.27 and
  `tailscale ping bouldersway` plus SSH over Tailscale from the Mac; then
  `sudo bash morning/12-firewall.sh --confirm`.
- **Expected:** rollback timer armed before load; table
  `inet bouldersway_input` loaded; after confirm, persisted and enabled.
- **Rollback:** automatic at 180 s; later `sudo bash firewall/apply-with-rollback.sh --remove`.
- **Presence:** YES.

## M13: attended reboot test (by hand)

- **Gate:** M1 to M12 passed. Someone present, household warned.
- **Command:** `sudo systemctl reboot`
- **Expected, checked in this order (ember's order):**
  1. mounts: `findmnt /srv/jellyfin`
  2. `systemctl is-active hostapd dnsmasq` and a phone gets a DHCP lease
  3. `tailscale status` (box visible from the Mac)
  4. SSH from the LAN and over Tailscale
  5. only then: `docker ps` (gluetun healthy, pihole, pirate-dock),
     `ip route show table 100` has `default via 192.168.99.2`, phone on the
     AP gets the VPN exit; LEAKTEST checks 1 to 4.
  6. `sudo bash health/healthcheck.sh` reports `0 failed`.
- **Rollback:** item by item, using the rollbacks above.
- After it passes: `sudo rm -rf /var/lib/docker` (old data root, M10) only
  if `docker info` shows `/srv/jellyfin/.docker-data`.

## M14: timers (by hand)

- **Gate:** M13 passed.
- **Status 12 Dec 2026:** not yet done. `bouldersway-healthcheck.*` is not
  installed (`systemctl` returns not-found), so there is no root-run health
  report and an unprivileged agent has no docker visibility.
- **Command:**
  ```bash
  sudo rsync -a --delete --exclude .git --chown=root:root ~/bouldersway-ops/ /usr/local/lib/bouldersway-ops/
  sudo install -m 644 /usr/local/lib/bouldersway-ops/backup/bouldersway-backup.{service,timer} \
       /usr/local/lib/bouldersway-ops/health/bouldersway-healthcheck.{service,timer} /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now bouldersway-backup.timer bouldersway-healthcheck.timer
  sudo systemctl start bouldersway-healthcheck.service bouldersway-backup.service
  ```
- **Expected:** `systemctl list-timers 'bouldersway-*'` shows both;
  `journalctl -u bouldersway-healthcheck -n 30` ends `0 failed`; a new
  config archive on araminta.
- **Rollback:** `sudo systemctl disable --now bouldersway-backup.timer bouldersway-healthcheck.timer`
- **Presence:** not needed.
- Updates from here: security-only, reboots always attended (PLAN_v1).
  unattended-upgrades is not installed; installing it limited to
  Debian-Security is a separate decision.

## P2: Pi-hole upstream to gluetun DNS (after 7 days)

- **Gate:** 7-day soak clean: healthcheck journal clean; no case of a
  gluetun or dockerd restart leaving the AP path broken after the watcher
  ran (R2 evidence 1); torrent load not hurting AP browsing (R2 evidence 3).
- **Prerequisite (not built yet, deliberately):** Pi-hole's queries leave
  its container from a Docker bridge address, but gluetun's post-rules
  accept DNS on the veth only from `192.168.99.1`. Before P2, add a host
  masquerade for non-AP traffic leaving by `bldhost` to `ap-vpn/plumb.sh`
  (`oifname "bldhost" ip saddr != 192.168.27.0/24 masquerade` in an
  `ip` nat postrouting chain) so it survives gluetun restarts, and test it.
- **Command:** edit `pihole/compose.yml`:
  `FTLCONF_dns_upstreams: "192.168.99.2#53"`, then
  `sudo PIHOLE_ENV_FILE=/etc/bouldersway-ops/pihole.env docker compose -f pihole/compose.yml --env-file /etc/bouldersway-ops/images.env up -d`
- **Expected:** `dig @192.168.27.1 example.com` answers;
  `dig @127.0.0.1 -p 5335 TXT o-o.myaddr.l.google.com` no longer shows the
  home IP. Host `/etc/resolv.conf` still Quad9 direct.
- **Rollback:** set the upstream back to `9.9.9.9;149.112.112.112` and `up -d`.
- **Presence:** not needed.
- Review R2's three deciding evidence items and record the result.

---

## Questions for the principal (go with the approval list)

1. Is an AP that is offline whenever the tunnel is down acceptable to the
   household? If not, a direct SSID is designed in daylight.
2. Where does the Fire TV stick "davids-fire-tv" connect from: house LAN,
   the AP, or Tailscale only? M12 needs the answer (`--fire-tv`).
3. Exit country for gluetun (`--country` in M5), and the off-box backup
   path on araminta (`--dest` in M1).
