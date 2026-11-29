---
title: "Swarm Networking, Firewall Hand-Holding & Custom Port Configuration"
description: "Operator guide for exposing Blue Lodge Swarm v2.3 mTLS MQTT and CSR enrollment across LAN, WSL2 Mirrored, WSL2 NAT/k3s, Native Linux, and Tailscale, including custom port configuration and automated firewall scripts."
subsystem: "agents"
tags:
  - swarm
  - firewall
  - networking
  - mtls
  - wsl2
  - custom-ports
  - guide
okf_id: "urn:blue-lodge:doc:swarm-networking-and-firewall"
related:
  - "[[INDEX]]"
  - "[[SWARM_DUAL_RING_MTLS_PLAN]]"
  - "[[INFERENCE_FABRIC]]"
---

# Blue Lodge Swarm Networking, Firewall Setup & Custom Ports

Blue Lodge Swarm v2.3 is **transport-agnostic** — it works over home Wi-Fi/Ethernet LAN, Tailscale/Headscale VPNs, WSL2 (Mirrored or NAT), k3s, Docker, and native Linux.

Only **one node** (your Ring Master / CA host, e.g. George) needs inbound ports open. All other nodes (including NAT/k3s/mobile nodes like Hiram) connect **outbound** and need **zero** inbound firewall rules.

---

## 1. Port Map (What Opens vs. What Stays Locked to Localhost)

| Port (Default) | Env Var | Protocol | Should Open on LAN? | Why |
| --- | --- | --- | --- | --- |
| **`8883`** | `SWARM_MTLS_PORT` | MQTT over TLS 1.3 **mTLS** | **YES (Private LAN only)** | Mandatory client-cert auth (`require_certificate true`), CRL revocation, per-CN ACLs, plus HMAC-SHA256 frame signing. |
| **`3000`** | `PORT` / `LODGE_WEB_PORT` | HTTP (`george-web`) | **YES (Private LAN only)** | Serves `POST /api/swarm/enroll` (gated by single-use SHA-256 burned enrollment token + 10-fail/10-min rate limit) and paired-device Web UI (`X-Lodge-Token`). |
| **`1883`** | *(loopback)* | Plaintext MQTT | **NEVER** | Bound strictly to `127.0.0.1:1883` for local container bridges and unit tests. |
| **`8080`** | `PRISM_PORT` | Local `llama-server` | **NO (unless standalone endpoint)** | Keep bound to `127.0.0.1:8080` unless intentionally sharing raw inference on a trusted VPN/LAN. |

---

## 2. Quickest Zero-Friction Path: Tailscale / Headscale (No LAN Firewall Needed)

If both nodes are on the same **Tailscale** or **Headscale** tailnet:
1. You do **not** need to open any router or LAN firewall ports.
2. In George's **Fabric & Swarm Console → MINT CSR INVITE**, pick **Tailscale (`100.x.y.z`)** from the **Reachable Network** dropdown.
3. Click **MINT COPY-PASTE INVITE TOKEN**, click **COPY INVITE TOKEN**, and paste it into the peer's **JOIN / ENROLL** panel.

---

## 3. Automated Firewall Helper Script

Use the bundled cross-platform audit & generator script — it never runs hidden privilege escalation; it checks your live state and generates exact reviewable commands for your chosen ports:

```bash
# 1. Audit listening sockets & active firewall rules
bash scripts/infra/swarm_firewall_setup.sh --check

# 2. Generate Elevated PowerShell script for Windows 11 WSL2 Mirrored (default ports 8883 + 3000)
bash scripts/infra/swarm_firewall_setup.sh --print-ps1

# 3. Generate PowerShell script with CUSTOM ports + optional LAN subnet lock
bash scripts/infra/swarm_firewall_setup.sh \
  --mtls-port 18883 \
  --web-port 3443 \
  --subnet 192.168.1.0/24 \
  --print-ps1

# 4. Generate native Linux ufw / firewalld commands
bash scripts/infra/swarm_firewall_setup.sh --print-linux

# 5. Generate Windows uninstall script if you ever want to remove the rules
bash scripts/infra/swarm_firewall_setup.sh --print-remove-ps1
```

---

## 4. Platform-by-Platform Hand-Holding

### A. Windows 11 + WSL2 Mirrored Networking (`networkingMode=mirrored`)

> [!IMPORTANT]
> On Windows 11 with WSL2 Mirrored Networking, inbound LAN packets pass through **TWO** separate firewalls:
> 1. **Hyper-V Firewall** (filters traffic reaching the WSL2 VM, identified by VMCreatorId `{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}`), **AND**
> 2. **Windows Defender Firewall** (standard host inbound rules).
>
> Opening only Windows Defender Firewall without the Hyper-V rule will cause peers to time out silently!

**Step 1 — Confirm your Wi-Fi/Ethernet network is set to `Private` (not `Public`):**
In **Administrator PowerShell**:
```powershell
Get-NetConnectionProfile | Select-Object Name, InterfaceAlias, NetworkCategory
```
If your home network says `Public`, switch it to `Private`:
```powershell
Set-NetConnectionProfile -InterfaceAlias "Wi-Fi" -NetworkCategory Private
```

**Step 2 — Generate & run the firewall rules:**
From WSL2, print the exact commands (or write a `.ps1` file to your Windows Desktop):
```bash
bash scripts/infra/swarm_firewall_setup.sh --print-ps1
```
Copy-paste the output into an **Administrator PowerShell** window.

**Step 3 — Verify rules are active:**
```powershell
Get-NetFirewallHyperVRule -Direction Inbound |
  Where-Object { $_.DisplayName -match "Blue Lodge" } |
  Format-Table DisplayName, Enabled, Action, LocalPorts, Profiles -AutoSize

Get-NetFirewallRule -Direction Inbound |
  Where-Object { $_.DisplayName -match "Blue Lodge" } |
  Format-Table DisplayName, Enabled, Action, Profile -AutoSize
```

### B. Windows 11 + WSL2 NAT (Legacy NAT Mode)

If a node uses classic WSL2 NAT instead of mirrored mode, it does **not** need inbound ports to join George's broker (outbound mTLS works through NAT automatically, including hosting its own logical ring over George's broker!). If you specifically want a NAT host to accept inbound traffic, forward Windows host ports to the WSL2 IP using `netsh interface portproxy` (or switch `~/.wslconfig` to `networkingMode=mirrored`).

### C. Native Linux (`ufw` or `firewalld`)

Run `bash scripts/infra/swarm_firewall_setup.sh --print-linux` (optionally with `--subnet 192.168.1.0/24`) and execute the two `ufw` or `firewall-cmd` lines.

---

## 5. Customizing Your Own Port Numbers

You can run Blue Lodge Swarm on **any non-standard TCP ports** (for example `18883` for mTLS MQTT and `3443` for `george-web`) with zero code edits:

1. **Set custom ports in `.env`** (in the Blue Lodge repo root):
   ```dotenv
   SWARM_MTLS_PORT=18883
   PORT=3443
   ```
2. **Recreate Mosquitto & restart `george-web`:**
   ```bash
   docker compose up -d --no-build --force-recreate george-mosquitto
   systemctl --user restart george-web.service
   ```
   `docker-compose.yml` maps `${SWARM_MTLS_PORT:-8883}:8883` automatically (internal container port stays `8883`, external LAN port becomes `18883`).
3. **Update your own ring's advertised broker URL** (in Fabric Console → **HOST SWARM** or CLI):
   ```bash
   python3 lib/agents/swarm_protocol.py host \
     --cluster-id blue-lodge \
     --broker "tls://<YOUR_LAN_IP>:18883" \
     --tls-mode mtls
   ```
   `GET /api/swarm/ca/status` automatically reads `SWARM_MTLS_PORT` and `PORT`, so the **MINT CSR INVITE** panel will pre-fill `tls://<LAN_IP>:18883` and `http://<LAN_IP>:3443/api/swarm/enroll` for you!
4. **Open your custom ports in the firewall:**
   ```bash
   bash scripts/infra/swarm_firewall_setup.sh --mtls-port 18883 --web-port 3443 --print-ps1
   ```

---

## 6. Verifying Connectivity & Troubleshooting

From a peer node on the same LAN (e.g. Hiram):

```bash
# 1. TCP reachability check
nc -zv -w 3 <MASTER_LAN_IP> ${SWARM_MTLS_PORT:-8883}
nc -zv -w 3 <MASTER_LAN_IP> ${PORT:-3000}

# 2. Negative mTLS test (MUST fail without a client certificate)
openssl s_client -connect <MASTER_LAN_IP>:${SWARM_MTLS_PORT:-8883} </dev/null
```

| Symptom | Most Likely Cause | Fix |
| --- | --- | --- |
| `nc` hangs / `Operation timed out` | Windows Hyper-V Firewall or Defender Firewall blocking port, or Wi-Fi set to `Public` | Run `--print-ps1` in Admin PowerShell and verify `NetworkCategory = Private`. |
| `Connection refused` | `george-mosquitto` or `george-web` not listening on `0.0.0.0` | Run `bash scripts/infra/swarm_firewall_setup.sh --check` and check `docker ps` / `systemctl --user status george-web`. |
| `HTTP 403` on `/api/swarm/enroll` | Single-use invite token expired, already used, or bound to a different `--for-node` | Mint a fresh copy-paste invite token in Fabric Console → **MINT CSR INVITE**. |
| `TLS alert: certificate required` | Expected when connecting without a signed client cert! | Enroll via CSR invite token so the peer gets `.george/certs/swarm/rings/<RING_ID>/client.{crt,key}`. |
| `TLS alert: certificate revoked` | Peer cert was revoked in Swarm CA CRL | Mint a new invite token and re-enroll the peer if intentional. |
| `code_sync` fails with `Permission denied (publickey)` or `Host key verification failed` | Background `swarm_daemon` (WSL2 without `SSH_AUTH_SOCK`, or k3s pod without host `~/.ssh`) cannot authenticate to private GitHub repo | Configure a **read-only** deploy key (`.george/swarm/deploy_key`) or `GITHUB_READ_TOKEN` in `.george/keys.conf` (see Section 7 below). |
| `code_sync` fails with `dubious ownership` | Container runs as `uid=0` over a host-mounted `uid=1000` `/workspace` | Upgrade to `ae9d1f2`+ (`_run_local_code_sync` automatically passes `-c safe.directory=<LODGE_DIR>`). |

---

## 7. Zero-Touch Fleet Code Sync (`code_sync`) & Read-Only GitHub Auth Setup

When using **⟳ SYNC FLEET** in the Fabric Console, `swarm_sync_peer`, or `python3 lib/agents/swarm_daemon.py task-code-sync`, each peer's background `swarm_daemon.py` runs `git fetch <remote> <branch> && git merge --ff-only <remote>/<branch>` non-interactively (strictly gated to `peer_tool_trust == "full_trust"`, refusing dirty tracked files, clearing `.george/cache/merged_tools.json`, replying over mTLS **first**, and detach-restarting `swarm_daemon` 2 seconds later).

Because background daemons do **not** inherit your interactive `ssh-agent` (`SSH_AUTH_SOCK`) — and k3s pods (`deploy/george-web`) intentionally do **not** mount your personal push-capable `~/.ssh` keys — every node participating in zero-touch `code_sync` against a private GitHub repo must configure **read-only** fetch credentials using one of the two supported mechanisms below.

### Option A: Per-Node Read-Only GitHub Deploy Key (Recommended for Core `blue-lodge` Repo)

Each node generates its own passphrase-less `ed25519` keypair inside `.george/swarm/` (mode `0600`, gitignored — never committed and never given write access):

```bash
# On a native/WSL2 node (e.g., George):
python3 lib/agents/swarm_daemon.py init-deploy-key

# On a k3s node (e.g., Hiram, running inside deploy/george-web):
kubectl -n blue-lodge exec deploy/george-web -- \
  /workspace/.venv/bin/python /workspace/lib/agents/swarm_daemon.py init-deploy-key
```

1. Copy the printed `ssh-ed25519 ...` public key (also saved at `.george/swarm/deploy_key.pub`).
2. In GitHub, open **only the private core repo (`dabe-19/blue-lodge`) → Settings → Deploy keys → Add deploy key**.
3. Give it a node-specific title (e.g. `blue-lodge-readonly-Hiram`, `blue-lodge-readonly-George`), paste the public key, and **LEAVE "Allow write access" UNCHECKED**.
4. `_run_local_code_sync()` automatically detects `.george/swarm/deploy_key`, copies it to an ephemeral `0600` temp file owned by the current EUID (safe for `uid=0` k3s pods over `uid=1000` hostPath volumes), and pins `known_hosts` to `.george/swarm/known_hosts`.

### Option B: Fine-Grained Read-Only GitHub PAT (`GITHUB_READ_TOKEN`, Recommended for Multi-Repo / Guild + Modules)

Because GitHub enforces **one unique deploy key per repository**, if you want unattended read-only pulls across **multiple private repositories** (e.g., `blue-lodge` + `blue-lodge-guild` + private Guild modules), create a single GitHub **Fine-Grained Personal Access Token** with **Contents: Read-only** scoped only to those repos and add it to each node's `0600` `.george/keys.conf`:

```bash
# Inside .george/keys.conf (mode 0600, gitignored):
GITHUB_READ_TOKEN="github_pat_..."
```

When SSH fetch is unavailable or fails, `_run_local_code_sync()` converts `github.com` remotes (and **strictly only `github.com`** — tokens are never sent to arbitrary hosts) to HTTPS and fetches via an ephemeral `0700` `GIT_ASKPASS` helper (the token never appears in `argv`, `/proc`, or `.git/config`).

### Which Repositories Need Credentials?

| Repository | Needs Deploy Key / PAT for `code_sync`? | Notes |
| --- | --- | --- |
| **`dabe-19/blue-lodge`** (private core repo) | **Yes** | Primary `origin` remote fetched by `code_sync` on every node. Add each node's read-only deploy key here (or scope `GITHUB_READ_TOKEN` to it). |
| **`blue-lodge-public`** | **No** | Export-only public mirror (`scripts/release/export_public.py`); swarm nodes do not track it as `origin`, and public repos require no auth to fetch. |
| **`blue-lodge-guild`** & **Guild modules** (`skywatch`, `shop-bench`, `hunting-buddy`, etc.) | **Only if private & synced from GitHub** | Managed separately by `lib/sys/modules.sh` and `scripts/infra/sync_guild_gitea.sh` (not yet pulled by `code_sync`). GitHub forbids reusing the same SSH deploy key across repos — use a **read-only `GITHUB_READ_TOKEN`** (Option B) or your local Gitea mirror if you want multi-repo unattended module syncs. |

### Verification

After adding the read-only key or `GITHUB_READ_TOKEN` on both nodes and restarting `swarm_daemon`, test zero-touch sync from either node:

```bash
python3 lib/agents/swarm_daemon.py task-code-sync --peer <peer_name> --ring-id <RING_ID> --wait 45
```

Expected signed mTLS reply (`~1–2s`, zero GPU usage):
```json
{ "ok": true, "auth_method": "deploy_key", "old_sha": "...", "new_sha": "...", "restarting": true }
```
