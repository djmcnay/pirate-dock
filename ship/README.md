# bouldersway-ops

Deploy repo for **bouldersway**, a Raspberry Pi 5 that serves the
"35 Boulders Way" wifi network, Jellyfin, Pi-hole and a VPN-only download
stack. Local git only, no remote. No secrets in this repo, ever: real values
live on the Pi in `/etc/bouldersway-ops/` (root, mode 600).

The architecture is fixed by `docs/VERDICT-OPUS.md`. This repo implements its
R4 item 1. `RUNBOOK.md` is the morning procedure; `LEAKTEST.md` is the gate
before any download.

## Host

| | |
|---|---|
| Hardware / OS | Raspberry Pi 5, 2 GB RAM, Debian 13 trixie, aarch64 |
| Uplink | wlan0, 192.168.0.27 via 192.168.0.1 |
| AP | wlan1, SSID "35 Boulders Way", 192.168.27.1/24, dnsmasq DHCP .10 to .110 |
| Tailscale | 100.92.121.38 (only remote way in) |
| Storage | 1 TB NVMe at /srv/jellyfin (media in /srv/jellyfin/media) |
| Swap | zram0 via rpi-swap (already active) |

## Agent access

The ship's agent (Captain Flint, Hermes profile `flint` on araminta) logs in
as `bouldersway@100.92.121.38` with the araminta account key
(`~/.ssh/id_ed25519`, ed25519 `SHA256:5rSkGlUJaQnvlkwmkn55zp0qF0SAoyyHbBJx+vfZDes`,
authorized_keys comment `captain-flint@araminta`). Pin the host key: ed25519
`SHA256:5FXX1s8kcX8jIBz+jj34jOn7cYgoUY+gmSILt/ByhY4` (the Mac keeps it under
HostKeyAlias 192.168.0.25). The account is not in the docker group and sudo
asks for a password, so an agent reads container state only through the
root-run healthcheck unit (M14).

## Target design (VERDICT summary)

- One **gluetun** container (Nord, WireGuard) is the only VPN client.
- **AP clients** enter gluetun's netns over a veth (`bldhost` 192.168.99.1 <->
  `bldvpn` 192.168.99.2) and exit through the tunnel, **fail closed**: no
  tunnel, no AP internet; DHCP, DNS and Jellyfin on the gateway still work.
- **pirate-dock** joins gluetun's netns. Host routing (main table, sshd,
  tailscaled, Jellyfin, apt) never touches the VPN.
- **Pi-hole** in Docker on 127.0.0.1:5335, behind the system dnsmasq (D2).
  Upstream Quad9 now, gluetun's DoT resolver after a 7-day soak (P2).
- A **re-plumb watcher** re-creates the veth and restarts dependents every
  time gluetun starts, because a restart gives gluetun a new netns.

## Morning flow

Copy the repo to the Pi, then one command per item, in order, each gated on
the previous one:

```bash
scp -r ~/GitHub/bouldersway-ops bouldersway@192.168.0.27:~/
ssh bouldersway@192.168.0.27
cd ~/bouldersway-ops
sudo bash morning/01-snapshot.sh --dest USER@araminta:/PATH --ssh-as bouldersway
# ... through morning/12-firewall.sh; M13 and M14 are by hand (RUNBOOK.md)
```

## Files

| Path | What it is |
|---|---|
| `lib/common.sh` | Shared helpers: facts, trace output, gates, verify blocks, compose wrappers, digest pinning |
| `gluetun/compose.yml` | gluetun, digest-pinned at deploy, IPv6 off, ports on loopback |
| `gluetun/post-rules.txt` | AP forward, masquerade and drop rules inside gluetun's firewall |
| `gluetun/.env.example` | Placeholder for the root-only env (private key, country) |
| `ap-vpn/plumb.sh` | Idempotent veth, policy routing, MSS clamp, ip6 drop, fail closed |
| `ap-vpn/rollback.sh` | Back to the found state: AP fail closed, no veth |
| `ap-vpn/replumb-watch.sh` | docker-events watcher that runs plumb.sh on every gluetun start |
| `ap-vpn/bouldersway-replumb.service` | Unit for the watcher |
| `pihole/compose.yml` | Pi-hole, DNS on 127.0.0.1:5335, UI on the Tailscale IP |
| `pihole/99-pihole.conf` | dnsmasq drop-in: forward everything to Pi-hole |
| `pihole/rollback.sh` | Restore dnsmasq upstreams, remove Pi-hole |
| `jellyfin/override.conf` | systemd drop-in: memory caps, restart, workstation GC, NVMe mount |
| `jellyfin/default.env` | Data, cache, log dirs under /srv/jellyfin |
| `system/journald.conf.d/size.conf` | journald 200M |
| `system/daemon.json` | Docker log caps and live-restore |
| `backup/snapshot.sh` | Config snapshot plus separate secrets archive, off-box copy |
| `backup/bouldersway-backup.{service,timer}` | Daily snapshot (enabled in M14) |
| `health/healthcheck.sh` | Read-only health report to the journal |
| `health/bouldersway-healthcheck.{service,timer}` | Every 15 minutes (enabled in M14) |
| `firewall/input.nft` | Default-deny host INPUT template, own table |
| `firewall/apply-with-rollback.sh` | Load with a 180 s rollback, persist on confirm |
| `firewall/bouldersway-firewall.service` | Loads the confirmed ruleset at boot |
| `morning/01..12-*.sh` | M1 to M12, one script each |
| `RUNBOOK.md` | Ordered morning procedure with gates and rollbacks |
| `LEAKTEST.md` | Download gate checklist |
| `docs/VERDICT-OPUS.md` | The adjudicated architecture (authoritative) |

## Rules this repo keeps

- Scripts: `#!/usr/bin/env bash`, `set -euo pipefail` (rollback and health
  scripts deliberately tolerate step failures and say so), idempotent.
- `docker inspect` only with `--format` and one non-secret field.
- The Nord token is read only on the Pi by M5, inside a python process,
  and sent only to Nord's API. It is never printed or stored here.
- Units run scripts from the root-owned copy in `/usr/local/lib/bouldersway-ops`.

Check before copying to the Pi (bash -n, shellcheck, dash scan, compose
config):

```bash
bash .check.sh
```
