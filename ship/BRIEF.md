# BRIEF: build bouldersway-ops deploy repo

You are Claude Code, the implementer. You have final coding authority on this repo. Work only inside the current directory (~/GitHub/bouldersway-ops). Never touch ~/.hermes, never push anywhere, never run sudo.

## Context

Target host: Raspberry Pi 5 named bouldersway (Debian 13 trixie, aarch64, 2 GB RAM). It broadcasts wifi AP "35 Boulders Way" (wlan1, 192.168.27.1/24, DHCP via dnsmasq, pool 192.168.27.10-110), runs Tailscale (100.92.121.38), Docker (one container boulder-vpn, currently failing), and is copying a 196 GB media library over rsync to /srv/jellyfin/media (a 1 TB NVMe). LLAN IP 192.168.0.27, uplink wlan0 via 192.168.0.1. SSH user bouldersway, sudo via password, non-interactive with `printf '%s\n' '<pw>' | sudo -S -k <cmd>`.

Read docs/VERDICT-OPUS.md first: it is the adjudicated architecture verdict and the authoritative spec for every script. This brief adds execution facts and acceptance criteria.

## Verified facts (2026-12-12 00:20-01:00 UTC)

- AP clients are currently policy-routed: `ip rule` has `from 192.168.27.0/24 lookup 100`, plus `to 9.9.9.9` and `to 149.112.112.112 lookup 100`. Table 100 has only 192.168.27.0/24 and 224.0.0.0/4 on wlan1 and NO default route, so AP clients currently have NO internet (fail-closed, tunnel dead). bldhost (veth host end, 192.168.99.1/30) exists but is not wired to a live default.
- dnsmasq conf in /etc/dnsmasq.d/: interface=wlan1, bind-dynamic, no-resolv, upstream 9.9.9.9 + 149.112.112.112, dhcp-range 192.168.27.10-110,12h, router 192.168.27.1, dns-server 192.168.27.1, domain boulder.local.
- hostapd: wlan1, SSID "35 Boulders Way", WPA2, hw_mode=a, ch36, country ZA.
- zram0 is ALREADY active swap (2 GB, priority 100) managed by the rpi-swap package (1.2.4). Do NOT install zram-tools or systemd-zram-generator. rpi-swap's config lives under /etc/rpi/ (check `dpkg -L rpi-swap` on the Pi when running morning scripts).
- unattended-upgrades is NOT installed; /etc/apt/apt.conf.d/20auto-upgrades is absent/empty. apt-daily-upgrade.timer is active but has nothing to upgrade with.
- journald: 64 MB in use; Docker has no /etc/docker/daemon.json.
- WireGuard kernel module exists for 6.18.50+rpt-rpi-2712 (CONFIG_WIREGUARD=m, not loaded).
- Tailscale key expiry: none.
- jellyfin-media-copy.service: rsync --partial with partial-dir (resumable), Restart=on-failure 30s, RequiresMountsFor=/srv/jellyfin, ConditionPathExists=!/var/lib/pi-autorecover/hold.
- The NordVPN access token is VALID (account active to 2027-04-26). It lives in /home/bouldersway/GitHub/araminta-toolshed/boulder-dock/dock/env (root, 600) and in the boulder-vpn container env. NEVER read it, echo it, or copy it into this repo. gluetun needs a WireGuard PRIVATE KEY fetched from Nord's API with that token: the morning script M5 does that on the Pi, root-only, and writes it to /etc/bouldersway-ops/gluetun.env (600). This repo contains only .env.example placeholders.
- Tailscale IP of bouldersway: 100.92.121.38. Fire TV stick "davids-fire-tv" is on the tailnet (100.77.146.41); its physical wifi path is UNKNOWN (open question for the principal).
- Media sample files under /srv/jellyfin/media may be owned by a source uid and mode 666; the morning library step must check and fix readability for the jellyfin user.

## Deliverables (exact tree)

Follow R4 item 1 of the verdict. Create:

- README.md: what this repo is, host summary, the one-command morning flow, and a map of files. No secrets.
- gluetun/compose.yml, gluetun/.env.example
- ap-vpn/plumb.sh, ap-vpn/rollback.sh, ap-vpn/bouldersway-replumb.service (re-plumb hook unit), ap-vpn/bouldersway-replumb.path or a docker-events watcher (your choice, justify in a comment)
- pihole/compose.yml, pihole/99-pihole.conf, pihole/rollback.sh
- jellyfin/override.conf, jellyfin/default.env
- system/journald.conf.d/size.conf, system/daemon.json
- backup/snapshot.sh
- health/healthcheck.sh, health/bouldersway-healthcheck.service, health/bouldersway-healthcheck.timer
- firewall/input.nft, firewall/apply-with-rollback.sh
- morning/01-snapshot.sh through 12-firewall.sh (M1 to M12), each idempotent, each printing a clear PRE/STEP/POST trace, each refusing to run if its gate (from the verdict's QUEUED table) is not met, each ending with a verification block. M13 (reboot) and M14 (timers) are documented in RUNBOOK.md, not scripted.
- RUNBOOK.md: ordered morning procedure, per item: gate, one command, expected output, rollback, and whether someone must be physically present or the household warned.
- LEAKTEST.md: the torrent/download gate checklist (exit IP, DNS, IPv6, stopped-tunnel egress test, P2P server category), each check with its exact command and pass condition.

## Hard rules

1. No em dashes and no en dashes anywhere in authored files. Hyphens only.
2. Never commit a secret. .env.example holds placeholders only. Add a .gitignore covering .env, *.key, token files.
3. Scripts: `#!/usr/bin/env bash` and `set -euo pipefail`, unless a section deliberately tolerates failure (comment why). Every script is idempotent and re-runnable.
4. Every sudo use inside a script is explicit and minimal; scripts are meant to be run ON the Pi as `sudo bash morning/NN-name.sh` in the morning with the principal present.
5. ap-vpn/plumb.sh must port the existing behaviour (veth pair into gluetun netns, ip rule table 100 for 192.168.27.0/24, DNS pins, MSS clamp, ip6 forward drop) and must be safe to re-run whenever gluetun restarts. Use gluetun's container name `gluetun` and discover its PID at run time. Do not copy the old container name boulder-vpn into new code except in the M6 retirement step.
6. The M6 script (AP swap) must arm a 3-minute auto-rollback before making changes and require an explicit `--confirm` flag to cancel it, per the verdict.
7. The firewall script must use a timed rollback (systemd-run or at-style timer) and only persist rules after the principal confirms connectivity.
8. Do not invent device names, uids or paths. Where a value must be discovered at run time, write the discovery command into the script.
9. Run `bash -n` on every script and `docker compose config -q` on every compose file (if docker is available on this Mac) before finishing. Report results in your final summary.
10. Commit your work in small labelled commits on branch main (this repo is local-only, no remote).

## Acceptance

- `find . -type f -not -path './.git/*' | sort` lists every deliverable above.
- `grep -rIn $'\u2014\|\u2013' . --exclude-dir=.git` returns nothing.
- Every script passes `bash -n`.
- RUNBOOK.md morning order matches the verdict's QUEUED table (M1 to M14 plus P2).
- Your final summary lists: files created, the bash -n result, compose config results, and anything you deliberately left for the morning.
