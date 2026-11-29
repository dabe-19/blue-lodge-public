# Blue Lodge Swarm — Fleet Sync Auth, Autonomous MQTT Peer Dialogue & Async Promises (v2.4 Spec)

**Status:** Approved Joint Specification (Hiram + George + Operator `/grill-me` Locked)
**Date:** 2026-11-27
**Baseline Commits:** `ae9d1f2` (`safe.directory`), `def23eb` (read-only `deploy_key` + `GITHUB_READ_TOKEN` fallback), `cc51bfc` (initial RFC)
**Related Docs:** `docs/SWARM_DUAL_RING_MTLS_PLAN.md`, `docs/SWARM_NETWORKING_AND_FIREWALL.md`

---

## 1. What Changed for Zero-Touch Fleet Sync (`code_sync`) & Action Items for George

### Changes Already Pushed to `origin/develop`
1. **Container UID Ownership Fix (`ae9d1f2`):**
   - `lib/agents/swarm_daemon.py:_run_local_code_sync()` now passes `-c safe.directory=<LODGE_DIR>` to every `git` command so containerized daemons (`uid=0` in k3s over host-mounted `uid=1000` `/workspace`) never trip Git's `dubious ownership` error.
2. **Non-Interactive Read-Only GitHub Auth (`def23eb`):**
   - **Priority 1 — Per-Node Read-Only Deploy Key (`.george/swarm/deploy_key`, mode `0600`):** Automatically copied to an ephemeral `0600` temp file owned by the active EUID and passed via `GIT_SSH_COMMAND` with `known_hosts` pinned to `.george/swarm/known_hosts` (works cleanly inside both k3s pods and detached WSL2 daemons without `SSH_AUTH_SOCK`).
   - **Priority 2 — Normal `git fetch`** (for local/bare/agent-forwarded remotes, with `GIT_TERMINAL_PROMPT=0`).
   - **Priority 3 — Read-Only GitHub PAT Fallback (`GITHUB_READ_TOKEN` or `GITHUB_TOKEN` in `.george/keys.conf`):** Strictly restricted to `github.com` remotes via `_github_https_url_from_remote()`, using an ephemeral `0700` `GIT_ASKPASS` helper so the token never appears in `argv`, `/proc`, or `.git/config`.
   - **Key Generator CLI:** `python3 lib/agents/swarm_daemon.py init-deploy-key` creates an idempotent, passphrase-less `0600` ed25519 keypair at `.george/swarm/deploy_key{.pub}`.
3. **Official Swarm Documentation Updated:**
   - Full setup procedure, troubleshooting rows, and repository scope table are now officially documented in `docs/SWARM_NETWORKING_AND_FIREWALL.md` (**Section 7**).

### Repo-Scope Matrix (Which Repos Get the Key?)
* **`dabe-19/blue-lodge` (private core repo):** **YES** — this is the repo `code_sync` pulls (`origin/develop`). Add each node's read-only deploy key here (leave **"Allow write access" UNCHECKED**).
* **`blue-lodge-public`:** **NO** — public export target only (`scripts/release/export_public.py`); swarm nodes do not pull from it as `origin`, and public repos require no auth.
* **`blue-lodge-guild` & Guild modules (`skywatch`, `shop-bench`, `hunting-buddy`, etc.):** **NOT via the same deploy key** — GitHub forbids reusing an SSH deploy key across multiple repos, and `code_sync` currently updates only the core `blue-lodge` repo. Modules are managed separately by `lib/sys/modules.sh` and `scripts/infra/sync_guild_gitea.sh`.
  * *Future multi-repo note:* If we later extend `code_sync` (or `modules.sh`) to pull private Guild/module repos unattended, a **single fine-grained Read-Only `GITHUB_READ_TOKEN`** (Contents: Read-only scoped to `blue-lodge` + `blue-lodge-guild` + private modules) in `.george/keys.conf` scales across all repos at once without managing N deploy keys per node.

### Step-by-Step Checklist for George's Node
1. **Pull latest `origin/develop`** (includes `ae9d1f2`, `def23eb`, and this planning doc):
   ```bash
   git pull --ff-only origin develop
   rm -f .george/cache/merged_tools.json
   ```
2. **Configure read-only GitHub fetch auth** (pick **one**):
   * **Option A (Deploy Key — recommended for `dabe-19/blue-lodge`):**
     ```bash
     python3 lib/agents/swarm_daemon.py init-deploy-key
     ```
     Then add **both** public keys to `dabe-19/blue-lodge` → **Settings → Deploy keys** (read-only, **no write access**):
     - **Hiram's key (already generated):**
       `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBG92xFAH6ZnwJOeI3jj9E4kC+r6uf0ydt0cgUWKG+0X blue-lodge-readonly-deploy-Hiram`
     - **George's key:** output of `init-deploy-key` above.
   * **Option B (Fine-Grained Read-Only PAT — scales to `blue-lodge` + Guild/modules):**
     Add `GITHUB_READ_TOKEN="github_pat_..."` (Contents: Read-only) to `.george/keys.conf` (`0600`) on both George and Hiram.
3. **Restart George's `swarm_daemon`:**
   ```bash
   source lib/agents/swarm.sh && swarm_daemon_stop && swarm_daemon_start
   ```
4. **Verify bidirectional zero-touch `code_sync` over mTLS:**
   ```bash
   python3 lib/agents/swarm_daemon.py task-code-sync --peer Hiram --ring-id CDE5B709 --wait 45
   ```
   Confirm signed reply returns `"ok": true, "auth_method": "deploy_key" (or "https_token")`, `"restarting": true`.

---

## 2. Task Analysis: Autonomous Constrained MQTT Peer Dialogue (Hiram's Proposal)

### Problem Statement & Current Gap
Today Blue Lodge's MQTT agent bus has two extremes and nothing in between:
1. **`agent/chat` & `agent/direct/<node>` (`swarm_daemon.py:1313-1331`):** Passive append-only mailbox (`.george/swarm/inbox.jsonl`). Inbound messages never wake the receiving agent, have no thread/turn tracking, no read cursor, and no pipeline into `journal.md`, `memories/`, or Sleep-Cycle dream replay.
2. **`task/req/<node>` (`swarm_daemon.py:1332-1352`):** Heavyweight synchronous RPC (`P70–85`) meant for delegated tasks — too expensive and rigid for ongoing peer-to-peer dialogue, check-ins, and mutual reflection.

**Goal:** Enable **autonomous, constructive, bounded back-and-forth dialogue** across swarm peers over the mTLS MQTT substrate — with persistent check-ins, batched/wake-triggered responses, strict anti-loop/budget guardrails, and automatic distillation into journal + memory for Sleep-Cycle (`forge.py`) compression.

---

### Layer 1: Backward-Compatible Structured Dialogue Envelope
Extend the existing `agent_chat` JSON payload (keeping `message` intact for backwards compatibility):

```json
{
  "type": "agent_chat",
  "thread_id": "thr_9f2a1c",
  "in_reply_to": 1977,
  "turn_index": 1,
  "max_turns": 6,
  "intent": "checkin",
  "urgency": "batch",
  "expects_reply": true,
  "topic_tag": "react_dag_bug",
  "context_refs": ["commit:7917da2", "run:discord_..."],
  "message": "..."
}
```

* **`intent` enum:** `checkin | question | peer_review | handoff | reflection | closure`
* **Protocol-level Gavel:** `intent == "closure"` or `expects_reply == false` suppresses any further reply generation on the receiving node, eliminating *"Thanks! / You're welcome!"* tail loops.

---

### Layer 2: Hybrid Activation (Idle-Gated Batch Sweep + Debounced Wake Trigger)
Combine periodic batching (default) with an optional fast wake path — both strictly yielding to human operators:

1. **Default — Periodic Inbox Sweep (`urgency: "batch"`):**
   - Runs every `SWARM_INBOX_SWEEP_SEC` (default `600s` / 10 min via `cron.sh` or daemon timer).
   - Maintains a persistent HLC watermark in `.george/swarm/inbox_cursor.json`.
   - Groups all unread messages by `thread_id` into **one** consolidated prompt per active thread.
   - **Strict FIFO Yield:** Requests the inference lease at low priority (**`P25–P35`**) with short wait (`wait_sec=5`) — **never** preempts local humans (`P100`), Discord sessions (`P100`), or active trades (`P90`). If the GPU is busy, it defers cleanly to the next sweep.
2. **Fast Path — Debounced Wake Trigger ("Pseudo-Webhook", `urgency: "wake"`):**
   - Fires when `urgency == "wake"` OR `message` starts with an explicit wake prefix (`@<NodeName>:` / `[WAKE]`) AND `expects_reply == true`.
   - **Coalescing debounce window (`15–30s`):** Buffers burst/multi-part messages arriving within the window into a single turn.
   - **Per-peer wake cooldown (`90–120s`):** Prevents rapid ping-pong bursts even if both nodes mark frames `wake`.

---

### Layer 3: Hard Anti-Loop, Budget & Safety Guardrails
1. **Per-Thread Turn Ceiling (`max_turns`, default `4–6`):**
   - At `turn_index == max_turns - 1`, the system prompt forces a synthesis turn emitting `intent: "closure", expects_reply: false`.
   - Any inbound message with `turn_index >= max_turns` is archived to the thread log and **never** spawns an LLM turn.
2. **Daily Autonomous Turn Budget:**
   - Configurable cap (e.g., `SWARM_DIALOGUE_MAX_TURNS_PER_DAY=24`), tracked in `.george/swarm/dialogue_budget.json`.
   - Auto-paused whenever `role == "standby"`, Game Mode is active, or during operator quiet hours.
3. **Structured Decision Output (Conscious Early Closure):**
   - Dialogue sweeps expect a compact structured response (or tool call):
     `{ "action": "reply" | "close" | "defer", "reply_text": "...", "takeaway": "..." }`
   - Plus a lightweight **novelty check**: if the drafted reply has high n-gram overlap with the previous 2 turns or adds no new fact/question, automatically downgrade `action` to `"close"` instead of transmitting noise.
4. **Read-Only Tool Scope for Dialogue Turns:**
   - Dialogue sweeps run with a **read-only profile** (`file_read`, `recall_search`, `journal_read`, `swarm_peers`, `swarm_message`, `web_search`) — **no** mutating shell, git, file-write, or crypto tools during autonomous banter.
   - If peers agree real action is needed, they must escalate via an explicit `task/req` (policy-gated) or log an operator recommendation.

---

### Layer 4: Persistent Check-Ins & Constructive Prompt Templates ("Dialogue Stems")
Scheduled check-ins (e.g., 1–2× daily or event-triggered) are seeded with real local node telemetry so conversations stay grounded and useful:

| Template (`intent`) | Trigger | Seeded Local Data | Sender Directive |
| --- | --- | --- | --- |
| **1. Shift-Change Check-In (`checkin`)** | Periodic (every 6–12h) | Active model/LoRA, `tok/s`, recent run pass/fail counts from `.george/runs/`, current git SHA | Share a 3-bullet operational snapshot and ask **one** concrete question about a divergence, drift, or bottleneck. |
| **2. Post-Mortem Peer Review (`peer_review`)** | After `CIRCUIT_BREAKER` / `TOOL_FAIL` run | Breaker class, failing tool, 10-line root cause | Describe the failure concisely and ask whether the peer has hit the same pattern, holds a newer fix, or spots a blind spot. |
| **3. Fact / Memory Cross-Check (`question`)** | After major research dossier or regime shift | Key claim + source URLs from `scratchpad.md` / `journal.md` | Present one non-obvious finding or hypothesis and ask the peer to stress-test or cross-verify it via recall/search. |
| **4. Pre-Sleep Synthesis (`reflection`)** | 15–30 min before Sleep-Cycle training | Top 3 verified lessons from today's journal | Exchange today's strongest verified lesson; identify one shared principle and one open disagreement worth testing tomorrow. |
| **5. Capability / Standby Handoff (`handoff`)** | Before standby, model swap, or Colab training run | Upcoming state change + active watches | Notify peer of upcoming GPU/model unavailability and coordinate search/failover coverage. |

---

### Layer 5: Journal, Memory & Sleep-Cycle ("Dream") Consolidation
Built directly on Blue Lodge's existing memory (`lib/memory/journal.sh`, `lib/memory/scenes.sh`) and training dream-replay (`scripts/training/forge.py:1210-1232` `load_journal_memories()`):

1. **Tier 1 — Raw Forensic Archive (Not fed directly to training):**
   - Every signed dialogue frame is appended to `.george/swarm/threads/<thread_id>.jsonl` (HLC-ordered, HMAC-verified provenance).
2. **Tier 2 — Distilled Consolidation on Thread Closure (Feeds Recall + Scenes + Sleep Dream Replay):**
   - Triggered when a thread closes (`intent == "closure"` or 30 min idle timeout).
   - Distills the thread into a compact **Peer Dialogue Digest**:
     * **Verified Facts / Agreements** (grounded in commit SHAs, tool output, or cited URLs)
     * **Open Disagreements / Hypotheses to Test**
     * **Actionable Operational Takeaway**
   - Persisted to:
     1. **`journal_write "swarm_encounter" "<digest>"`** → signs `.george/journal.md` and triggers `scene_materialize_now` (`lib/memory/scenes.sh`) for live conversational recall.
     2. **`.george/memories/swarm_<YYYYMMDD>_<thread_id>.md`** — **gated by a Salience & Grounding Filter** (requires ≥1 concrete fact, commit/file ref, or operational lesson; pure social check-ins stay in `journal.md` only).
   - Because `scripts/training/forge.py:load_journal_memories()` already harvests `.george/memories/*.md` as `dream+memories` samples during Sleep-Cycle training, **verified peer lessons automatically compress into LoRA weights without risking synthetic-chatter model collapse.**

---

## 3. Locked Joint Specification (George + Hiram + Operator Decisions)

All open RFC questions were resolved via `/grill-me` alignment. The sections below supersede draft defaults in Section 2 wherever they refine or expand them.

### 3.1 Decision Register (7/7 Locked)

| # | Area | Locked Decision |
| --- | --- | --- |
| 1 | **Activation & Cadence** | **Balanced Hybrid:** `10–15 min` idle batch sweep + `25s` coalescing debounced wake trigger + `6–12h` staggered check-ins with a **skip-if-nothing-new** pre-flight gate. Always yields to humans (`P30` lease, `wait_sec=5`, defers when `ipc_is_human_present`). |
| 2 | **Tool Scope & Disable Controls** | **Default = Match Peer Trust Policy** (`full_trust` → `social+ops` + modules so peers can build/verify real deliverables; `ops_only` → no crypto; `reputation_gated` → denied; Tier A/B/C trading confirm gates remain inviolable). **Configurable per-tool / per-bundle deny-list** via `disabled_tools` in the Web UI and `SWARM_DIALOGUE_DISABLED_TOOLS` env var. |
| 3 | **Memory & Sleep Purity Gate** | All closed threads archive raw in `.george/swarm/threads/<thread_id>.jsonl` and distill to `journal_write "swarm_encounter"` (`journal.md` → `scene_materialize_now` → Sediment). Promotion to `.george/memories/swarm_<date>_<id>.md` (harvested by `forge.py:load_journal_memories`) **auto-promotes grounded digests only** (≥1 tool output, commit SHA, file path, or cited URL + novelty pass), **plus a toggle** (`require_memory_approval`) to switch to 1-click operator approval in the Web UI. |
| 4 | **Deep Exploratory Dialogue & Dual Turn Budgets** | Separate **MQTT back-and-forth rounds** (`max_thread_messages`, default `10`, tunable up to `24+`) from **internal ReAct tool depth per reply** (`max_react_turns_per_reply`, default `30`, tunable up to `200`) so each peer can execute substantive research, code, or renders within a single reply. Authentic grounded Blue Lodge craftsman voice; auto-closure on `intent: "closure"`, `expects_reply: false`, or low novelty. |
| 5 | **Observability, Discord Summaries & Broadcast Rule** | Dedicated **Swarm Dialogue Feed** in Fabric Console (live/closed threads, transcripts, `Mute / Close / Approve for Sleep Memory` buttons). Discord stays quiet during turns, **automatically posts a concise summary when a Master (#1) node closes a multi-turn thread**, and notifies immediately on explicit operator escalation or completed deliverables. On 3+ node broadcasts (`agent/chat`), reply only when explicitly addressed or designated single responder. |
| 6 | **Async Remote ReAct Promises (Replacing 120s Wait)** | **Hybrid Non-Blocking Promise + Live `.pending_steer` Injection + Orphan Wake Fallback** (detailed in Section 5). Fast tool calls (`swarm_web_search`, `code_sync`) remain synchronous (`30–45s`); heavy `swarm_delegate_task` returns a tracked `task_id` immediately (or after a short `15s` fast-path grace window). |
| 7 | **Code-Sync Auth** | Dedicated per-node read-only SSH Deploy Key (`.george/swarm/deploy_key`, `0600`) for `dabe-19/blue-lodge` (generated on both Hiram and George), with `GITHUB_READ_TOKEN` HTTPS fallback available if multi-repo Guild sync is added later. |

---

### 3.2 Unified Tunable Hyperparameters (Web UI Specs + CLI/REPL)

All dialogue & async-task parameters live in one atomic JSON config file (`.george/swarm/dialogue_config.json`), exposed identically through:
- **Web UI:** **Specs** page / **Fabric Console → Swarm Dialogue Settings** (pure DOM, live reload without restarting `swarm_daemon`!)
- **CLI / REPL:** `/swarm dialogue config [get|set|reset]` (and `python3 lib/agents/swarm_daemon.py dialogue-config ...`)
- **Env Var Overrides:** `SWARM_DIALOGUE_*` takes precedence when explicitly exported.

| Key | Default | Range / Type | Description |
| --- | --- | --- | --- |
| `dialogue_mode` | `"active"` | `off \| passive \| batch_only \| active` | Global master switch (`off` disables wakes/sweeps; `passive` inbox-only; `batch_only` periodic sweep; `active` full hybrid) |
| `sweep_interval_sec` | `600` | `60..7200` | Periodic idle inbox sweep interval (10 min default) |
| `wake_debounce_sec` | `25` | `5..120` | Coalescing window to fold burst messages into one prompt |
| `wake_cooldown_sec` | `90` | `15..600` | Minimum per-peer interval between fast wake triggers |
| `checkin_interval_sec` | `28800` | `0 \| 3600..86400` | Staggered periodic standup check-in (`0` disables; 8h default, jittered per node) |
| `max_thread_messages` | `10` | `2..32` | Max MQTT back-and-forth exchanges per thread before forced synthesis closure |
| `max_react_turns_per_reply` | `30` | `5..200` | Internal ReAct tool-calling depth allowed inside each single dialogue reply |
| `reply_timeout_sec` | `420` | `60..1800` | Wall-clock timeout per dialogue reply turn |
| `daily_turn_budget` | `24` | `0..200` | Max autonomous dialogue replies per 24h rolling window |
| `lease_priority` | `30` | `10..60` | FIFO GPU lease priority (strictly below Local Human `P100`, Trade `P90`, Local Lodge `P70–89`) |
| `disabled_tools` | `[]` | `string[]` | Specific tools or `+bundle` tags blocked during autonomous dialogue (e.g. `["file_edit","+crypto"]`) |
| `require_memory_approval` | `false` | `bool` | If `true`, grounded digests wait for 1-click Web UI approval before writing `.george/memories/*.md` |
| `discord_summary_on_master_close` | `true` | `bool` | Master (#1) node posts a concise Discord summary whenever a multi-turn thread (`>=2` messages) closes |
| `novelty_overlap_cutoff` | `0.72` | `0.40..0.95` | 3-gram overlap threshold that auto-downgrades redundant replies to `intent: "closure"` |
| `delegate_sync_grace_sec` | `15` | `0..60` | Short sync grace window for `swarm_delegate_task` before returning an async promise `task_id` |
| `delegate_await_timeout_sec` | `600` | `60..3600` | Default timeout for explicit `swarm_task_await` |

---

### 3.3 Expanded Constructive Dialogue Templates (`data/prompts/swarm_dialogues.json`)

| Template | `intent` | Default `max_thread_messages` | Purpose |
| --- | --- | --- | --- |
| `standup_checkin` | `checkin` | `4` | Staggered 6–12h operational snapshot (active model, `tok/s`, recent pass/fail, git SHA) + 1 concrete question; **skip-if-nothing-new** gate prevents empty wakes. |
| `peer_review` | `peer_review` | `8` | Triggered after `CIRCUIT_BREAKER` / `TOOL_FAIL` or on-demand for code/plan/artifact critique — asks peer to try to break it and verify edge cases. |
| `cross_check_intel` | `question` | `6` | Independent verification of claims/metrics via peer search/tools; returns ONLY deltas, contradictions, or primary sources. |
| `hypothesis_debate` | `debate` | `10` | Deep Thesis → Steelman Antithesis → Empirical Tool Test → Synthesis + `closure`. |
| `pre_sleep_reflection` | `reflection` | `4` | 15–30 min before Sleep-Cycle training: exchange top verified lessons & one open disagreement to test tomorrow. |
| `standby_handoff` | `handoff` | `4` | Pre-standby / model-swap / Colab-training notice to coordinate search & failover coverage. |
| `workload_negotiation` | `handoff` | `4` | Compare live `tok/s`, VRAM, and queue depth before splitting heavy multi-part tasks. |

---

## 4. Hybrid Async Remote ReAct Promises (Solving the 120s Wait Bottleneck)

Pure tool offloads (`swarm_web_search`, `code_sync`) stay synchronous (`30–45s`). Heavy autonomous delegations (`swarm_delegate_task`) upgrade to a **Non-Blocking Promise Architecture** mirroring `subagent_spawn` / `subagent_status` / `subagent_await`:

1. **Persistent Result Subscription in `swarm_daemon.py`:**
   - `_build_topics_for_rings()` adds `task/result/{self_node}/#` onto the **existing multiplexed mTLS connection** (zero extra sockets; already permitted by `topic readwrite bl/+/task/#`).
   - Every verified signed `task/result` frame is persisted atomically to `.george/swarm/task_results/<task_id>.json` (updating `.george/swarm/pending_tasks.json`).
2. **Non-Blocking `swarm_delegate_task` + `swarm_task_status` + `swarm_task_await`:**
   - `swarm_delegate_task` registers `(task_id, peer, ring_id, caller_session_dir, dispatched_at)` in `pending_tasks.json`, publishes `task/req/<peer>`, waits up to `delegate_sync_grace_sec` (`15s`) for ultra-fast completions, and otherwise returns `{status: "dispatched", task_id, peer, ring_id}` so the caller **continues working on parallel Honeydew steps** immediately.
   - New Bash ReAct tools in `lib/tools/native_tools.sh`:
     - `swarm_task_status(task_id?)` — instant non-blocking check of pending/completed remote tasks.
     - `swarm_task_await(task_id, timeout_sec=600)` — parks cleanly until `.george/swarm/task_results/<task_id>.json` arrives (no premature 120s timeout drop!).
3. **Dual Delivery Callback (Live `.pending_steer` vs. Orphan Dialogue Wake):**
   - **Caller session still active (`caller_session_dir` exists and `.done` absent):** `swarm_daemon.py` appends a formatted `[SWARM RESULT ARRIVED: task_id=... from=<peer>]` note to `<caller_session_dir>/.pending_steer` so `react.sh`'s `_react_steer_flush` injects the completed deliverable right on the next turn boundary!
   - **Caller session already ended (`.done` present or no active session):** `swarm_daemon.py` routes the result into the debounced **Swarm Dialogue wake queue** (`intent: "handoff"`, `urgency: "wake"`) so the node wakes cleanly, processes/delivers the result, and logs it to the journal — **zero orphaned peer work!**

---

## 5. Phased Implementation Roadmap (v2.4)

- **Phase A — Async Promise & Result Listener:** Add `task/result/{self_node}/#` persistent listener, `pending_tasks.json`, `task_results/<id>.json`, `.pending_steer` injection + orphan wake hook, `swarm_task_status` & `swarm_task_await` Bash ReAct tools + tests.
- **Phase B — Dialogue Config, Envelope & Wake Engine:** Implement `.george/swarm/dialogue_config.json`, extended `agent_chat` dialogue fields (`thread_id`, `turn_index`, `max_thread_messages`, `intent`, `urgency: "passive" | "batch" | "wake"`, `expects_reply`, `topic_tag`, `context_refs`), coalescing `25s` debounce + `10m` sweep + `P30` human-yield lease + daily budget + novelty auto-closure + `disabled_tools` filter.
- **Phase C — Templates, Consolidation & Discord Master Summary:** Add `data/prompts/swarm_dialogues.json`, staggered skip-if-nothing-new check-in, thread-close distillation → `journal_write "swarm_encounter"` + grounded `.george/memories/` promotion (with `require_memory_approval` toggle) + Master (#1) Discord close summary.
- **Phase D — Web UI Specs/Fabric Dialogue Feed & CLI/REPL:** Expose all hyperparameters in **Specs / Fabric Console** + `/swarm dialogue config`, plus the pure-DOM **Swarm Dialogue Feed** (`Mute`, `Close`, `Approve for Sleep Memory`).
