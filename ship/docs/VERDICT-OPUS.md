# VERDICT: bouldersway appliance buildout

Adjudicator: Opus 5.5 (Claude Code). Date: 2026-12-12.
Inputs: PANEL-SYNTHESIS.md, PLAN_DRAFT.md, r-gemini/answer.md, r-deepseek/answer.md, r-hy4/answer.md, r-ember/answer.md.
Scope: rulings on R1 to R5, then PLAN_v1. Anything that needs sudo, a Docker write, or the principal's consent is marked QUEUED.

## Summary in five lines

1. AP clients WILL exit through the VPN, fail closed, in the target state. Tonight nothing about AP egress changes.
2. Target topology is ONE gluetun container: AP clients enter it over the existing veth pattern, pirate-dock joins its netns. No host policy-routed VPN. A host tunnel is reopened only if specific evidence (named below) shows up in the soak.
3. Pi-hole upstream is Quad9 on the uplink in phase 1. In phase 2 it becomes gluetun's own resolver over the veth, so AP DNS follows AP traffic. Host DNS never depends on Pi-hole or the tunnel.
4. Tonight: Mac-side repo, scripts, runbook, vault docs, and read-only checks only. Every system change is one QUEUED morning command, in a fixed order.
5. The panel missed four things that change the plan. Nobody has checked what AP clients are actually doing right now. Restarting gluetun breaks the veth and the dependent containers. Raspberry Pi OS trixie probably manages zram through its own package. And Docker access is root-equivalent, so the sudo gate covers it too.

---

## R1. AP client exit

**Decision.** Target state: BouldersWay wifi clients exit through the Nord tunnel and fail closed. If the tunnel is down, AP clients lose internet but can still reach the gateway for DHCP, DNS and Jellyfin. They never fall back to the house uplink. Tonight: no change to AP egress in either direction. Whatever path the AP uses right now stays as it is until the morning (see R5.1, because that path is not actually known).

**Overruled: deepseek** (AP stays off the VPN). The arguments about household impact are real, but they argue against a decision the principal has already made. The brief asks for a VPN exit on an appliance "serving the Boulders Way wifi network". The principal describes the Pi as "an isolated machine running a VPN". And the design that already exists on the box (boulder-vpn plus veth plus nft fail-close) was built specifically to put AP clients through the tunnel. The panel is not here to reopen the purpose of the network. What deepseek and ember (Q5 item 8) did get right is kept: the morning handoff must state plainly the exit country AP clients now have, how to check it, and that a tunnel outage means no AP internet. If that turns out to hurt real household use, the remedy is a separate direct SSID or a per-device exception, designed while someone is present. It is not a fail-open rule.

**Agreed with:** gemini (veth into gluetun, fail closed) and ember (gluetun swap inside the existing veth pattern). hy4 agrees with the intent and differs only on mechanism (R2).

**Is tonight different from the target?** Yes. Tonight the AP is left exactly as found, because no change can be made without sudo and there is no tunnel that works. The target is reached in the morning (QUEUED M6), only after gluetun has passed an isolated proof.

**Implementation step.** Port the existing boulder-dock veth and nft fail-close plumbing from the archived araminta-toolshed repo into `bouldersway-ops/ap-vpn/`, retargeted at a gluetun container. Do not rewrite it. Add MSS clamping on the AP forward path (`tcp flags syn tcp option maxseg size set rt mtu`). Add an explicit `ip6` forward drop for wlan1. Write the plumbing as a script that is idempotent, so it can be re-run whenever gluetun restarts (see R5.2).

---

## R2. Target topology

**Decision.** The target is a single gluetun container on the host, and it is the only Nord client on the box:
- AP clients: wlan1, then the veth (192.168.99.0/30), then the gluetun netns, then the tunnel. The host nft forward chain drops wlan1 to eth0.
- Downloads: pirate-dock services (FastAPI :9876, Jackett :9118, aria2) run with `network_mode: service:gluetun`.
- Host: the main table, the default route, tailscaled, sshd, Jellyfin, Pi-hole, the media copy and apt are never touched by the VPN.

**Overruled: hy4** (A2 host policy routing as the target) **and ember** (A2-prime after a soak, plus two gluetun containers in phase 1).
- Against host routing: the only remote way into the box is Tailscale. Tailscale uses its own table 52, its own fwmark 0x80000/0xff0000 and its own ip rules. Any host policy-routing design has to fit around that correctly on the first try, on a box nobody can reach physically. gemini and deepseek both count roughly eight places where it can go wrong, against one line (`network_mode: service:gluetun`). A container netns gives a kill switch that is structural. It is also what the settled gluetun decision already points to. The principal's "whole Pi is a VPN machine" model is met in substance (one tunnel, one client, everything that should be private goes through it) without putting the management plane at risk.
- Against two gluetun containers (ember): it doubles what has to be maintained, uses a second Nord session, and solves a problem that has not been shown to exist. One exception is named below.

**Agreed with:** gemini (who proposed exactly this shape) and deepseek on the host side, though deepseek keeps the AP off the VPN (R1).

**Deciding evidence that would reopen the question** (to be checked during a soak of at least 7 days):
1. Veth survival. If, during the soak, a gluetun restart or a dockerd restart leaves the AP path broken after the re-plumb hook has run (R5.2), the container topology has failed on its own terms, and A2-prime (ember's design, `Table=off`, fwmark only, timed rollback) is reopened while someone is present.
2. P2P permission on the exit. If the Nord servers that serve the principal's SA-content exit do not carry Nord's P2P category, AP traffic and torrent traffic need different exits. That justifies ember's second gluetun for downloads only, pinned to a P2P server set. Check this in the morning against gluetun's Nord server data before pirate-dock is started.
3. Contention. If torrent load inside the shared tunnel measurably hurts AP browsing, even with aria2 caps in place (upload at no more than 70 percent of measured upstream, 2 concurrent downloads, about 50 peers), the second-gluetun split is justified on the same grounds.

None of these three would justify host default-route A2. The draft's A2 is rejected outright, and the whole panel agrees on that.

**Implementation step.** Write `bouldersway-ops/gluetun/compose.yml`:
- `qmcgaw/gluetun` pinned by digest, `VPN_SERVICE_PROVIDER=nordvpn`, `VPN_TYPE=wireguard`, with `WIREGUARD_PRIVATE_KEY` read from a root-only `.env` (mode 600, outside git).
- `IPV6` off, the firewall on, and the AP forward and masquerade rules in gluetun's custom post-rules file. Check the exact file name and variables against the pinned version's documentation.
- `FIREWALL_OUTBOUND_SUBNETS` set to cover 192.168.27.0/24 for return traffic over the veth.
- Ports published by gluetun bound to 100.92.121.38 or 127.0.0.1, never 0.0.0.0.

The NordLynx private key comes from Nord's credentials API using the existing token, not from the token directly. gemini implies gluetun takes the token itself; for WireGuard it does not.

---

## R3. Pi-hole upstream

**Decision.** Two phases.
- **Phase 1 (from the moment D2 goes live until the gluetun soak passes):** FTL upstream is Quad9 `9.9.9.9` and `149.112.112.112`, over the physical uplink. No DoT stub is added in this phase.
- **Phase 2 (after the soak):** FTL upstream is gluetun's built-in resolver, reached over the veth at the gluetun-side address. That resolver does DoT inside the tunnel. The direct Quad9 upstream is removed from FTL.
- **Always:** the host's own resolver (`/etc/resolv.conf`, used by tailscaled, apt and gluetun's endpoint lookups) points straight at Quad9. It never points at Pi-hole and never at the tunnel.

**Does DNS need to follow the AP when the AP exits via the VPN?** Not for things to work: AP clients get a usable answer either way. For things to hang together: yes. While the AP exits through the tunnel, plaintext queries to Quad9 from the house IP are a metadata leak, and CDN answers are steered from the UK. Phase 2 fixes both. It also gives the right failure mode: if the tunnel is down, AP DNS fails along with AP traffic. That is harmless, because a fail-closed AP has no internet to resolve names for anyway.

**Overruled, partly: gemini** (VPN-routed now). It cannot be done tonight. FTL runs on the host and has no way into the gluetun tunnel until the veth path exists and has been proven. **deepseek and hy4** (Quad9 on the uplink permanently) are overruled for the end state only. Their worry that "DNS must survive a tunnel drop" is about the host, and the always-direct host resolver deals with it. For a fail-closed AP, DNS surviving the tunnel buys nothing. **ember** (an encrypted DoT stub tonight) is overruled as complexity added before it is needed: phase 2 gets DoT from gluetun at no extra cost.

**Also ruled.** D2 is the steady state, not only tonight's position (deepseek). D1 is reopened only if a concrete need appears, for example Pi-hole DHCP integration. deepseek's "hand out 9.9.9.9 as a secondary DHCP resolver" is rejected: clients would quietly go around Pi-hole. FTL down is handled by `Restart=always` or a container restart policy, plus the healthcheck.

**Implementation step.** Pi-hole runs as a Docker container, image pinned:
- DNS published on `127.0.0.1:5335` (tcp and udp).
- Web UI published on `100.92.121.38:80` only.
- An admin password from the root-only `.env`.
- A short query-log retention.

Docker is chosen over a native install because the native installer runs as root and has a history of rearranging resolv.conf and the system dnsmasq. Rollback then means removing one container and one dnsmasq drop-in.

Run gravity before the switch. The switch itself is `/etc/dnsmasq.d/99-pihole.conf` containing `no-resolv`, `server=127.0.0.1#5335` and `strict-order`, followed by a dnsmasq restart. Then run `dig` from the host and from one AP client. AP stays IPv4-only; this is unanimous.

---

## R4. Tonight's executable scope under the sudo gate

**Decision.** Tonight is preparation only. The gate blocks sudo, and **Docker counts as sudo for this purpose**. Docker group membership is root-equivalent, so using `docker run`, `docker pull`, `docker exec` or `docker compose up` to work around a blocked consent would break the spirit of the gate. No new containers, no pulls, no builds on the Pi.

**Overruled: hy4 and ember**, who both scheduled a live gluetun proof tonight, and ember an AP swap tonight. The gate makes that moot. Even without the gate, the AP swap needs someone present. **gemini and deepseek** listed zram, Jellyfin and Pi-hole as tonight work; all of those are now QUEUED.

**Executable tonight (no sudo, no Docker writes):**
1. Create `~/GitHub/bouldersway-ops` on the Mac, as a local git repo with no remote. It contains:
   - `gluetun/compose.yml` and `.env.example` (R2).
   - `ap-vpn/plumb.sh`, `ap-vpn/rollback.sh` and a re-plumb hook unit (R1, R5.2).
   - `pihole/compose.yml`, `pihole/99-pihole.conf` and `pihole/rollback.sh` (R3).
   - `jellyfin/override.conf` (`MemoryHigh=600M`, `MemoryMax=900M`, `Restart=on-failure`, `DOTNET_gcServer=0`, `RequiresMountsFor=/srv/jellyfin`) and `jellyfin/default.env` (data, cache and log dirs under `/srv/jellyfin`). No `DOTNET_GCHeapHardLimit`: a hard heap cap turns memory pressure into .NET crashes, and the cgroup cap is enough.
   - `system/journald.conf.d/size.conf` (`SystemMaxUse=200M`) and `system/daemon.json` (`log-driver json-file`, `max-size 10m`, `max-file 3`, `live-restore true`).
   - `backup/snapshot.sh`, a file-level config snapshot with secrets bundled separately, kept on the NVMe and copied off-box to araminta.
   - `health/healthcheck.sh` plus a timer.
   - `firewall/input.nft` plus `firewall/apply-with-rollback.sh`.
   - `morning/NN-*.sh`, one script per QUEUED item below, each with a written rollback.
   - `RUNBOOK.md` and `LEAKTEST.md`, the latter holding the download gates from ember's Q2 list, used as-is.
2. pirate-dock changes on a local branch on the Mac. Remove the internal Nord service from the active compose. Add `network_mode: service:gluetun`. Make Chromium/noVNC a compose profile that is off by default. Bind ports narrowly. Set container memory limits (FastAPI 256M, Jackett 384M, aria2 256M), an aria2 RPC secret, aria2 `--disk-cache=32M` and IPv6 off. Do not push to the principal's public repo without approval. Build the arm64 image on the Mac with buildx if the Mac's own Docker is available. It will move to the Pi with `docker save | ssh docker load` in the morning, not through a public registry.
3. Read-only checks on the Pi, as the unprivileged user: `ip rule`, `ip route show table all`, `swapon --show`, `cat /proc/swaps`, `dpkg -l unattended-upgrades rpi-swap`, `cat /etc/apt/apt.conf.d/20auto-upgrades`, `docker ps` (names and status only; NOT `docker inspect`, because its output includes the Nord token), `vcgencmd get_throttled`, `systemctl status jellyfin-media-copy`, the copy destination path, and the ownership and mode of a sample of copied files.
4. Copy the scripts into `~/bouldersway-ops` in the agent user's home on the Pi, with plain scp and no sudo, so that each morning item really is one command.
5. Update the vault project with this verdict and PLAN_v1, commit and push. Write the morning handoff.
6. All coding goes through Claude Code CLI, as the draft's fences require.

**Accepted, unmitigated risk tonight.** `apt-daily-upgrade.timer` fires at 06:07 and cannot be stopped without sudo. Check 3 above shows whether it actually does anything. If `unattended-upgrades` is absent or limited to Debian-Security, the risk is negligible. Either way, write the result into the handoff.

**QUEUED for the morning, in this order.** Each item is one command, `sudo ~/bouldersway-ops/morning/NN-name.sh`, unless stated otherwise. Each is gated on the one before it passing.

| # | Item | Gate before running |
|---|---|---|
| M1 | `01-snapshot.sh`: full config backup with sudo, copied off-box | none |
| M2 | `02-apt-hold.sh`: stop `apt-daily-upgrade.timer` until the copy is verified | only if the copy is still running |
| M3 | `03-logs-swap.sh`: journald cap; zram via the existing Raspberry Pi mechanism (R5.3) | `vcgencmd get_throttled` clean |
| M4 | `04-docker-daemon.sh`: daemon.json (log caps, live-restore), then a dockerd restart | M1 done; boulder-vpn is already down, so no loss |
| M5 | `05-gluetun-proof.sh`: `modprobe wireguard` and persist it; fetch the NordLynx key; start gluetun on a disposable bridge; check exit IP and country; stop gluetun and confirm no egress | M4 |
| M6 | `06-ap-swap.sh`: retire boulder-vpn, start gluetun with the veth plumbing, 3-minute auto-rollback timer, test from a phone on the AP, cancel the rollback | M5 passed, someone present, household told |
| M7 | `07-pihole-d2.sh`: Pi-hole container on 127.0.0.1:5335, gravity, dnsmasq drop-in, dig tests | M6 is not required; can run in parallel with M5 |
| M8 | `08-jellyfin.sh`: install the native package, apply the override and env, start it, finish the wizard straight away, create no library | copy finished |
| M9 | `09-jellyfin-library.sh`: check file count and size against the source, fix permissions, add the library, run one manual scan | M8, copy verified |
| M10 | `10-docker-dataroot.sh`: move the Docker data root to `/srv/jellyfin/.docker-data` | someone present, AP downtime warned |
| M11 | `11-pirate-dock.sh`: load the image, start it in the gluetun netns, run every check in LEAKTEST.md, one small lawful test torrent | M6, M10, P2P check (R2 evidence 2) |
| M12 | `12-firewall.sh`: default-deny host input with timed rollback; prove LAN SSH and a Tailscale ping, then cancel the rollback | someone present |
| M13 | attended reboot test (ember's order: mounts, hostapd, dnsmasq, Tailscale, SSH; only then AP internet and downloads) | M1 to M12 |
| M14 | enable the backup and healthcheck timers | M13 |
| P2 | after 7 days of soak: switch FTL upstream to gluetun DNS (R3) and review R2's deciding evidence | soak clean |

---

## R5. What the panel missed

1. **Nobody knows what AP clients are doing right now.** The draft says the AP is "working" and that boulder-vpn was "feeding AP clients through a veth with nft fail-close". But the tunnel has failed all night. Either the household has had no AP internet since the tunnel broke, or someone changed the AP to plain NAT and the fail-close rules are gone. These lead to different morning plans, and the second would mean an unrecorded change is live. Check: `ip rule` and `ip route show table all` tonight without sudo; `nft list ruleset` as M1 step one. The answer goes at the top of the handoff.
2. **Restarting gluetun breaks the plumbing.** A gluetun restart creates a new netns. The host end of the veth into the old netns disappears, and containers running with `network_mode: service:gluetun` keep a namespace that no longer works until they are restarted. No panelist handled this. Fix: a systemd unit or a `docker events` watcher that re-runs `ap-vpn/plumb.sh` and restarts the dependent containers whenever gluetun starts. `live-restore: true` covers dockerd restarts. This is R2's deciding evidence 1.
3. **zram on Raspberry Pi OS trixie.** The `rpi-zram-writeback.timer` together with an active 2G swapfile suggests the Raspberry Pi swap package (`rpi-swap`) is installed. That package manages zram with writeback to a file. Installing `zram-tools` or `systemd-zram-generator` on top (as gemini and deepseek proposed) risks two swap managers fighting. Check the package and its config tonight. Configure zram through that package in M3, and fall back to a generic tool only if it is not present. Since the existing swapfile is on the SD card, give zram the higher priority.
4. **Docker counts as part of the sudo gate** (covered in R4). Related point from ember, kept here: the Nord token has already been handled during debugging. Do not run `docker inspect boulder-vpn` into any log or transcript. Rotate the token in the morning only if it has turned up somewhere it should not be.
5. **NordLynx credentials.** gluetun's Nord WireGuard path needs the private key, which comes from Nord's credentials API in exchange for the token. Neither gemini (who implies gluetun uses the token) nor the draft says this. M5 fetches the key once, stores it root-only, and never commits it.
6. **The copy's failure mode.** If the 06:07 apt run or a brownout kills `jellyfin-media-copy.service`, the morning fix is to re-run the same unit: rsync is idempotent. That only holds if the unit uses `--partial` or the rsync defaults that resume cleanly. Read the unit file tonight (no sudo needed) and note this in the handoff.
7. **The Fire TV path is unknown.** ember noted it. Whether the stick is on the house LAN, on the AP, or reaches Jellyfin over Tailscale decides which firewall exceptions M12 needs. Ask the principal; do not assume.

---

## PLAN_v1 decision table

| Area | Decision | Source |
|---|---|---|
| AP client egress, target | Through the Nord tunnel, fail closed; gateway services stay local | gemini, ember, principal brief; deepseek overruled |
| AP client egress, tonight | Unchanged; current state to be found out (R5.1) | Opus |
| VPN client | One gluetun container, digest-pinned, WireGuard, private key from Nord API, root-only .env | settled decision, all panelists; R5.5 Opus |
| VPN topology | Container netns only; AP over the existing veth pattern; host routing never touched | gemini, deepseek; hy4 and ember overruled |
| Host A2 / A2-prime | Rejected; reopened only on R2 deciding evidence 1, after a 7-day soak, while someone is present | Opus |
| Second gluetun for downloads | Not now; justified only by R2 evidence 2 or 3 | ember (conditional) |
| gluetun restart handling | Re-plumb hook plus dependent restarts; dockerd `live-restore` | Opus (R5.2) |
| Download stack | B2: pirate-dock minus its own VPN, in gluetun netns, Chromium/noVNC off by default, memory limits, aria2 caps and RPC secret | unanimous; caps from ember |
| Download backend | aria2 for now; qBittorrent-nox behind the same API only if evidence shows it is needed | hy4, ember |
| pirate-dock image | Built on the Mac (arm64), loaded over ssh; never built on the Pi | deepseek, gemini |
| Torrent start | QUEUED behind every check in LEAKTEST.md and the P2P category check | draft fence, ember gates |
| Pi-hole mode | D2 as steady state; D1 only if there is a concrete need | deepseek; hy4 and ember partly overruled |
| Pi-hole packaging | Docker, 127.0.0.1:5335 for DNS, UI on the Tailscale address only | gemini option, Opus |
| Pi-hole upstream | Phase 1 Quad9 direct; phase 2 gluetun resolver over the veth | Opus, combining gemini (target) with deepseek and hy4 (now) |
| Host resolver | Always Quad9 direct; never Pi-hole, never the tunnel | gemini, ember |
| Secondary DHCP DNS | Rejected (lets clients bypass Pi-hole) | Opus; deepseek overruled |
| IPv6 | AP IPv4-only; ip6 forward drop on wlan1; IPv6 off in gluetun and aria2 | unanimous |
| Jellyfin | Native apt; installed only after the copy finishes; wizard finished straight away; library only after verification | unanimous; timing from ember |
| Jellyfin limits | MemoryHigh 600M, MemoryMax 900M, workstation GC, no GC heap hard limit, RequiresMountsFor | Opus, from the panel range |
| Jellyfin features | Transcode, HW accel, trickplay, chapter images and realtime monitor all off | unanimous |
| Swap | zram through the existing Raspberry Pi package if present, higher priority than the SD swapfile | Opus (R5.3) |
| Logs | journald 200M; Docker json-file 10m x 3 | unanimous |
| Docker data root | Moved to NVMe before the pirate-dock image goes onto the Pi | ember |
| Host firewall | Default-deny input, named exceptions, applied with timed rollback | deepseek, ember |
| Backups | File-level snapshot (M1), daily timer to araminta after M13 | all panelists |
| Monitoring | Local healthcheck timer to journal; Tailscale presence as off-box heartbeat | ember, deepseek |
| Power | Read throttled state before every heavy step; one heavy job at a time; PSU check is a morning hardware item | unanimous |
| Updates | No upgrades until the copy is verified; afterwards security-only, reboots always attended | deepseek, ember |
| Tonight | Mac repo, scripts, runbook, read-only checks, vault update; no sudo, no Docker writes | Opus (R4) |

## QUEUED items needing the principal's approval

Every item from M1 to M14 and P2 in the R4 table is QUEUED. Bring them to the principal as one list for approval, not as a series of separate prompts. M6, M10, M12 and M13 also need someone present at the box, and household users told beforehand.

Two questions for the principal go with the list:
- Is an AP that is offline whenever the tunnel is down acceptable to the household? If not, a direct SSID will be designed in daylight.
- Where does the Fire TV stick connect from?
