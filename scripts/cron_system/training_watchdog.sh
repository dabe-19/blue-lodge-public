#!/usr/bin/env bash
# ── Sovereign Sleep-Cycle & Colab Training Watchdog ──
# INTERVAL: 600
# ENABLED: 1
# DESC: Monitors active Colab/local SVD-32 runs, sends keep-alive heartbeats, auto-resumes 1h disconnects from Drive checkpoints, tears down finished VMs, runs 7-pillar benchmark gates, posts Discord Tier B approval cards, and optionally runs scheduled Sleep-Cycle consolidation.

set -uo pipefail

LODGE_DIR="${LODGE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
GEORGE_DIR="${GEORGE_DIR:-$LODGE_DIR/.george}"
PY="$LODGE_DIR/.venv/bin/python3"
[ ! -x "$PY" ] && PY="python3"
RUNS_PY="$LODGE_DIR/scripts/training/runs.py"
BENCH_PY="$LODGE_DIR/scripts/eval/multiturn_bench.py"
BACKUP_PY="$LODGE_DIR/scripts/training/backup_artifacts.py"

mkdir -p "$GEORGE_DIR/training"

# Atomic non-blocking lock: prevent overlapping 600s cron ticks while a prior tick is
# provisioning a Colab GPU ladder or running a 7-pillar head-to-head benchmark.
LOCK_FILE="$GEORGE_DIR/training/watchdog.lock"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[watchdog] Previous watchdog instance still active — skipping overlapping tick."
    exit 0
fi

_notify_discord() {
    local msg="$1"
    if [ -f "$LODGE_DIR/scripts/monitor/discord_send_report.sh" ]; then
        bash "$LODGE_DIR/scripts/monitor/discord_send_report.sh" "@owner" "$msg" >/dev/null 2>&1 || true
    fi
}

POLICY_JSON=$("$PY" "$RUNS_PY" policy 2>/dev/null || echo '{}')
AUTONOMY_TIER=$(printf '%s' "$POLICY_JSON" | jq -r '.autonomy_tier // "tier_b"')
TIER_A_MIN_DELTA=$(printf '%s' "$POLICY_JSON" | jq -r '.tier_a_min_delta // 3.0')
AUTO_BACKUP_DRIVE=$(printf '%s' "$POLICY_JSON" | jq -r '.auto_backup_drive // false')
AUTO_BACKUP_HF=$(printf '%s' "$POLICY_JSON" | jq -r '.auto_backup_hf // false')
AUTO_BENCH_ON_MERGE=$(printf '%s' "$POLICY_JSON" | jq -r '.auto_benchmark_on_merge // false')
SLEEP_ENABLED=$(printf '%s' "$POLICY_JSON" | jq -r '.sleep_enabled // false')
SLEEP_START_HOUR=$(printf '%s' "$POLICY_JSON" | jq -r '.sleep_start_hour // 2')
SLEEP_END_HOUR=$(printf '%s' "$POLICY_JSON" | jq -r '.sleep_end_hour // 6')
MIN_NEW_SAMPLES=$(printf '%s' "$POLICY_JSON" | jq -r '.min_new_samples // 150')
MIN_CU_BALANCE=$(printf '%s' "$POLICY_JSON" | jq -r '.min_cu_balance // 50')
SLEEP_PLAYBOOK=$(printf '%s' "$POLICY_JSON" | jq -r '.sleep_playbook // "colab_gemma4_31b_svd32.json"')
FORGE_PY="$LODGE_DIR/scripts/training/forge.py"
CREDITS_PY="$LODGE_DIR/scripts/training/check_credits.py"

# 1. Inspect every active running run (Colab keep-alive / collect / auto-resume / SVD-32 merge + gate)
RUNS_JSON=$("$PY" "$RUNS_PY" list 2>/dev/null || echo '[]')
printf '%s' "$RUNS_JSON" | jq -c '.[] | select(.state == "running")' 2>/dev/null | while IFS= read -r row; do
    rname=$(printf '%s' "$row" | jq -r '.name')
    backend=$(printf '%s' "$row" | jq -r '.backend')
    [ -z "$rname" ] && continue

    if [ "$backend" = "colab" ]; then
        echo "[watchdog] Polling Colab run '$rname'..."
        col_out=$("$PY" "$RUNS_PY" collect "$rname" 2>/dev/null || echo '{}')
        if printf '%s' "$col_out" | grep -q "session_disconnected"; then
            echo "[watchdog] Detected Colab disconnect on '$rname' — auto-resuming from Drive checkpoint..."
            "$PY" "$RUNS_PY" resume "$rname" >/dev/null 2>&1 || true
            continue
        fi
        if printf '%s' "$col_out" | grep -q "still_provisioning"; then
            echo "[watchdog] Run '$rname' is actively provisioning a Colab GPU — skipping resume/merge this tick."
            continue
        fi
        new_st=$("$PY" "$RUNS_PY" status "$rname" 2>/dev/null | jq -r '.state // "running"')
        if [ "$new_st" = "done" ]; then
            echo "[watchdog] All tracks complete for '$rname' — running SVD-32 retention fusion..."
            if "$PY" "$RUNS_PY" merge "$rname" >/dev/null 2>&1; then
                if [ "$AUTO_BENCH_ON_MERGE" = "true" ]; then
                    echo "[watchdog] auto_benchmark_on_merge=true — running 7-pillar head-to-head for '$rname'..."
                    if ! "$PY" "$RUNS_PY" benchmark "$rname" --notify-discord >/dev/null 2>&1; then
                        _msg=$(printf '**[Training Forge — Tier B Gate]** Run `%s` finished SVD-32 fusion, but auto-benchmark could not run (check if live inference matches target base model).\n\n**Step 1 (Recommended) — Run 7-Pillar Head-to-Head vs Baseline:**\n• `/train benchmark %s` (or **Forge → Tier B Gate → BENCHMARK H2H**)\n\n**Step 2 — Decide (or override now):**\n• Accept: `/train approve %s`\n• Deny: `/train deny %s`' "$rname" "$rname" "$rname" "$rname")
                        _notify_discord "$_msg"
                    fi
                else
                    _msg=$(printf '**[Training Forge — Tier B Gate]** Run `%s` finished Colab training & SVD-32 fusion and is staged for review!\n\n**Step 1 (Recommended) — Run 7-Pillar Head-to-Head vs Current Best Baseline:**\n• Reply `/train benchmark %s` (or click **BENCHMARK H2H** in **Models → Training Fleet & Gate**)\n  _(Returns full per-pillar scorecard + a second prompt to Accept or Deny)_\n\n**Step 2 — Decide without benchmarking (optional):**\n• Accept now: `/train approve %s`\n• Deny: `/train deny %s`' "$rname" "$rname" "$rname" "$rname")
                    _notify_discord "$_msg"
                fi
            else
                _notify_discord "**[Training Forge]** Run \`${rname}\` finished tracks but SVD-32 merge failed — check Forge logs."
            fi
        fi
    elif [ "$backend" = "local" ]; then
        loc_st=$("$PY" "$RUNS_PY" status "$rname" 2>/dev/null | jq -r '.state // "running"')
        if [ "$loc_st" = "staged_tier_b" ]; then
            _notify_discord "**[Training Forge — Local Sleep Cycle Staged]** Run \`${rname}\` completed local training & SVD-32 fusion! Run \`/train benchmark ${rname}\` or \`/train approve ${rname}\`."
        elif [ "$loc_st" = "failed" ]; then
            _notify_discord "**[Training Forge — Local Run Failed]** Run \`${rname}\` failed — check \`.george/training/runs/${rname}/\` logs."
        fi
    fi
done

# 2. Auto-promote staged candidates ONLY when operator explicitly switched Forge posture to Tier A
if [ "$AUTONOMY_TIER" = "tier_a" ]; then
    printf '%s' "$RUNS_JSON" | jq -c '.[] | select(.gate_status == "pending_approval" and .benchmark != null)' 2>/dev/null | while IFS= read -r row; do
        rname=$(printf '%s' "$row" | jq -r '.name')
        passed=$(printf '%s' "$row" | jq -r '.benchmark.passed // false')
        delta=$(printf '%s' "$row" | jq -r '.benchmark.composite_delta // -999')
        if [ "$passed" = "true" ] && awk -v d="$delta" -v m="$TIER_A_MIN_DELTA" 'BEGIN{exit !(d >= m)}'; then
            echo "[watchdog] Tier A auto-promoting '$rname' (delta=+${delta}% >= ${TIER_A_MIN_DELTA}%)..."
            if "$PY" "$RUNS_PY" approve "$rname" --approver "tier_a_watchdog" >/dev/null 2>&1; then
                _notify_discord "**[Training Forge — Tier A Auto-Promoted]** Candidate \`${rname}\` passed benchmark gate (+${delta}%) and is now active!"
                if [ "$AUTO_BACKUP_DRIVE" = "true" ] || [ "$AUTO_BACKUP_HF" = "true" ]; then
                    tgt="both"
                    [ "$AUTO_BACKUP_DRIVE" = "true" ] && [ "$AUTO_BACKUP_HF" != "true" ] && tgt="drive"
                    [ "$AUTO_BACKUP_HF" = "true" ] && [ "$AUTO_BACKUP_DRIVE" != "true" ] && tgt="hf"
                    "$PY" "$BACKUP_PY" backup --all --target "$tgt" >/dev/null 2>&1 || true
                fi
            fi
        fi
    done
fi

# 3. Stale / Orphaned Colab GPU Guard (prevents idle Compute Unit burn)
SESS_JSON=$("$PY" "$RUNS_PY" colab-sessions --probe 2>/dev/null | tail -n 1 || echo '{}')
STALE_COUNT=$(printf '%s' "$SESS_JSON" | jq -r '.stale_count // 0' 2>/dev/null || echo 0)
if [ "${STALE_COUNT:-0}" -gt 0 ]; then
    STALE_SUMMARY=$(printf '%s' "$SESS_JSON" | jq -r '.sessions[] | select(.stale == true) | "- `\(.endpoint)` (\(.accelerator)) — \(.health): \(.reason)"' 2>/dev/null)
    if [ "$AUTONOMY_TIER" = "tier_a" ]; then
        echo "[watchdog] Tier A auto-culling ${STALE_COUNT} stale Colab GPU(s)..."
        "$PY" "$RUNS_PY" cull-vm --all-stale >/dev/null 2>&1 || true
        _msg=$(printf '**[Training Fleet — Tier A Auto-Culled Stale GPUs]** Terminated %s stale/orphaned Colab VM(s) to save Compute Units:\n%s' "$STALE_COUNT" "$STALE_SUMMARY")
        _notify_discord "$_msg"
    else
        echo "[watchdog] Detected ${STALE_COUNT} stale Colab GPU(s) — posting Tier B cull confirmation to Discord..."
        _msg=$(printf '**[Training Fleet — Tier B Stale GPU Alert]** Detected **%s** stale/orphaned Colab GPU assignment(s) burning Compute Units:\n%s\nApprove cull in **Models → Training Fleet & Gate → CULL VM** or run `/train cull all-stale`.' "$STALE_COUNT" "$STALE_SUMMARY")
        _notify_discord "$_msg"
    fi
fi

# 4. Scheduled Overnight Sleep-Cycle LoRA Consolidation
# Honors policy.json: sleep_enabled, sleep_start_hour..sleep_end_hour, min_new_samples, min_cu_balance.
# Runs at most once per calendar day when no training run is active/staged.
if [ "$SLEEP_ENABLED" = "true" ]; then
    NOW_HOUR=$((10#$(date +%H)))
    TODAY_STAMP=$(date +%Y-%m-%d)
    LAST_SLEEP_FILE="$GEORGE_DIR/training/last_sleep_date"
    LAST_SLEEP=$(cat "$LAST_SLEEP_FILE" 2>/dev/null || echo "")

    IN_WINDOW=0
    if [ "$SLEEP_START_HOUR" -le "$SLEEP_END_HOUR" ]; then
        [ "$NOW_HOUR" -ge "$SLEEP_START_HOUR" ] && [ "$NOW_HOUR" -lt "$SLEEP_END_HOUR" ] && IN_WINDOW=1
    else
        # Overnight wrap (e.g. 23..05)
        { [ "$NOW_HOUR" -ge "$SLEEP_START_HOUR" ] || [ "$NOW_HOUR" -lt "$SLEEP_END_HOUR" ]; } && IN_WINDOW=1
    fi

    ACTIVE_OR_STAGED=$(printf '%s' "$RUNS_JSON" | jq '[.[] | select(.state == "running" or .gate_status == "pending_approval")] | length' 2>/dev/null || echo 0)

    if [ "$IN_WINDOW" -eq 1 ] && [ "$LAST_SLEEP" != "$TODAY_STAMP" ] && [ "${ACTIVE_OR_STAGED:-0}" -eq 0 ]; then
        echo "[watchdog] Sleep window active (${NOW_HOUR}:00 in ${SLEEP_START_HOUR}..${SLEEP_END_HOUR}) — auditing new samples..."
        PANTRY_JSON=$("$PY" "$FORGE_PY" --george-dir "$GEORGE_DIR" pantry --since-last-run --json 2>/dev/null || echo '{}')
        NEW_SAMPLES=$(printf '%s' "$PANTRY_JSON" | jq -r '(.recipes // {} | to_entries | map(.value.available // 0) | add) // 0' 2>/dev/null || echo 0)
        if [ "${NEW_SAMPLES:-0}" -ge "${MIN_NEW_SAMPLES:-150}" ]; then
            echo "[watchdog] Found ${NEW_SAMPLES} new samples (>= ${MIN_NEW_SAMPLES}) — forging Sleep-Cycle dataset with William James dream replay..."
            FORGE_OUT=$("$PY" "$FORGE_PY" --george-dir "$GEORGE_DIR" build --json \
                --focus "persistence,multi-hop,error-recovery,tool-syntax,failure-modes,final-answer" \
                --count 600 --format both --include-journal --since-last-run 2>/dev/null | tail -n 1 || echo '{}')
            FORGE_DIR=$(printf '%s' "$FORGE_OUT" | jq -r '.out // empty' 2>/dev/null || true)
            if [ -n "$FORGE_DIR" ] && [ -f "$FORGE_DIR/sft_train.jsonl" ]; then
                REL_DS=$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], os.path.join(sys.argv[2], "datasets")))' "$FORGE_DIR" "$GEORGE_DIR" 2>/dev/null || basename "$FORGE_DIR")
                PB_PATH="$LODGE_DIR/configs/playbooks/$SLEEP_PLAYBOOK"
                [ ! -f "$PB_PATH" ] && PB_PATH="$LODGE_DIR/configs/playbooks/colab_gemma4_31b_svd32.json"
                SPEC_OUT="$GEORGE_DIR/training/sleep_spec_${TODAY_STAMP}.json"
                RUN_NAME="sleep-${TODAY_STAMP}-svd32"

                # Determine whether compute backend is ready (Colab CU + HF_TOKEN, or local torch)
                ENV_JSON=$("$PY" "$CREDITS_PY" --json 2>/dev/null || echo '{}')
                CU_BAL=$(printf '%s' "$ENV_JSON" | jq -r '.colab.compute_units // 0' 2>/dev/null || echo 0)
                HF_OK=$(printf '%s' "$ENV_JSON" | jq -r '.hf_token.configured // false' 2>/dev/null || echo false)
                LOC_OK=$(printf '%s' "$ENV_JSON" | jq -r '.local_train_env.installed // false' 2>/dev/null || echo false)
                PB_BACKEND=$(jq -r '.backend // "colab"' "$PB_PATH" 2>/dev/null || echo "colab")

                jq --arg rn "$RUN_NAME" --arg ds "$REL_DS" \
                    '.name = $rn | .tracks |= map(.train = (.train | gsub("REPLACE_WITH_FORGE_DIR"; $ds)) | .val = (.val | gsub("REPLACE_WITH_FORGE_DIR"; $ds)))' \
                    "$PB_PATH" > "$SPEC_OUT" 2>/dev/null || true

                CAN_EXEC=0
                SKIP_REASON=""
                if [ "$PB_BACKEND" = "colab" ]; then
                    if [ "$HF_OK" != "true" ]; then
                        SKIP_REASON="HF_TOKEN not configured in .george/keys.conf (required for gated HF base models)"
                    elif ! awk -v b="$CU_BAL" -v m="$MIN_CU_BALANCE" 'BEGIN{exit !(b >= m)}'; then
                        SKIP_REASON="Colab balance (${CU_BAL} CU) below min_cu_balance (${MIN_CU_BALANCE} CU)"
                    else
                        CAN_EXEC=1
                    fi
                elif [ "$PB_BACKEND" = "local" ]; then
                    if [ "$LOC_OK" != "true" ]; then
                        SKIP_REASON="local torch/transformers/peft/trl training packages not installed in .venv"
                    else
                        CAN_EXEC=1
                    fi
                fi

                printf '%s\n' "$TODAY_STAMP" > "$LAST_SLEEP_FILE"
                if [ "$CAN_EXEC" -eq 1 ]; then
                    echo "[watchdog] Dispatching Sleep-Cycle LoRA run '${RUN_NAME}' (${PB_BACKEND})..."
                    if "$PY" "$RUNS_PY" start "$SPEC_OUT" --execute >/dev/null 2>&1; then
                        _notify_discord "**[Sleep-Cycle LoRA Started]** Dispatched \`${RUN_NAME}\` (${PB_BACKEND}, ${NEW_SAMPLES} new samples + William James dream replay). Watchdog will merge via SVD-32 FP16 and stage at Tier B Gate."
                    else
                        _notify_discord "**[Sleep-Cycle LoRA Error]** Failed to start \`${RUN_NAME}\` from \`${SPEC_OUT}\` — inspect Forge logs."
                    fi
                else
                    echo "[watchdog] Sleep-Cycle dataset forged (${FORGE_DIR}) and spec staged (${SPEC_OUT}), but execution deferred: ${SKIP_REASON}"
                    _notify_discord "**[Sleep-Cycle LoRA Ready — Execution Deferred]** Forged fresh dataset (\`${REL_DS}\`, ${NEW_SAMPLES} samples + dream replay) and staged spec \`${SPEC_OUT}\`, but skipped auto-launch: ${SKIP_REASON}."
                fi
            else
                echo "[watchdog] Sleep-Cycle forge produced no sft_train.jsonl — skipping launch."
            fi
        else
            echo "[watchdog] Sleep window active but only ${NEW_SAMPLES}/${MIN_NEW_SAMPLES} new samples — deferring."
        fi
    fi
fi
