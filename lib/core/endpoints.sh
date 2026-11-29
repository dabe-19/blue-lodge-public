#!/bin/bash
# ── George: Multi-Tier Inference Endpoints & Hardware Ladder ──────────────
# Manages the 4-tier hardware ladder (Frontier, Workhorse, Legacy, Edge),
# fast cached health probing, strict cascading fallback, and downward subagent inventory.

[ -n "${_LIB_ENDPOINTS_LOADED:-}" ] && return 0; _LIB_ENDPOINTS_LOADED=1

LODGE_DIR="${LODGE_DIR:-$HOME/blue-lodge}"
GEORGE_DIR="${GEORGE_DIR:-${LODGE_DIR}/.george}"
ENDPOINTS_CONF="${ENDPOINTS_CONF:-$GEORGE_DIR/endpoints.conf}"
ENDPOINTS_JSON="${ENDPOINTS_JSON:-$GEORGE_DIR/endpoints.json}"
[ -f "$LODGE_DIR/lib/ui/ui.sh" ] && source "$LODGE_DIR/lib/ui/ui.sh"

_endpoints_py() {
    if [ -x "$LODGE_DIR/.venv/bin/python" ]; then
        echo "$LODGE_DIR/.venv/bin/python"
    else
        echo "python3"
    fi
}

# ── Probe Cache Table (key=tier, value="status:timestamp") ───────────
declare -A _ENDPOINT_PROBE_CACHE 2>/dev/null || true
_PROBE_CACHE_TTL=5  # cache health probe for 5 seconds

# ── Load Configuration ──────────────────────────────────────────────
endpoints_init() {
    if [ -f "$ENDPOINTS_CONF" ]; then
        local _key _val
        while IFS='=' read -r _key _val; do
            [[ "$_key" =~ ^[[:space:]]*# ]] && continue
            [[ -z "$_key" ]] && continue
            _key=$(echo "$_key" | tr -d '[:space:]')
            _val=$(echo "$_val" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//')
            # Only set if not already defined in environment
            if [ -z "${!_key+x}" ]; then
                printf -v "$_key" '%s' "$_val"
            fi
        done < "$ENDPOINTS_CONF"
    fi

    # Ensure research graph functions stay synchronized across multi-phase sweeps
    if [ -f "$LODGE_DIR/lib/tools/research_graph.sh" ] && [ -n "${_LIB_RESEARCH_GRAPH_LOADED:-}" ]; then
        _LIB_RESEARCH_GRAPH_LOADED="" source "$LODGE_DIR/lib/tools/research_graph.sh" 2>/dev/null || true
    fi

    # Model- and hardware-agnostic fallback defaults (live probe & endpoints.conf provide actual values)
    TIER3_NAME="${TIER3_NAME:-tier-3}"
    TIER3_URL="${TIER3_URL:-}"
    TIER3_MODEL="${TIER3_MODEL:-}"
    TIER3_HARDWARE="${TIER3_HARDWARE:-}"
    TIER3_CONTEXT="${TIER3_CONTEXT:-65536}"
    TIER3_ROLES="${TIER3_ROLES:-planning,synthesis,deep_coding,audit}"
    TIER3_ENABLED="${TIER3_ENABLED:-0}"
    TIER3_MAX_TOKENS="${TIER3_MAX_TOKENS:-60000}"
    TIER3_COMPACT_TOKENS="${TIER3_COMPACT_TOKENS:-45000}"
    TIER3_TIMEOUT="${TIER3_TIMEOUT:-300}"
    TIER3_TEMPERATURE="${TIER3_TEMPERATURE:-0.6}"
    TIER3_TOP_P="${TIER3_TOP_P:-0.95}"

    TIER1_NAME="${TIER1_NAME:-tier-1}"
    TIER1_URL="${TIER1_URL:-http://127.0.0.1:8080}"
    if [ -n "${KUBERNETES_SERVICE_HOST:-}" ]; then
        case "$TIER1_URL" in
            http://127.0.0.1:8080|http://localhost:8080|http://llm.localhost*|https://llm.localhost*)
                TIER1_URL="http://george-inference:8080"
                ;;
        esac
    fi
    TIER1_MODEL="${TIER1_MODEL:-}"
    TIER1_HARDWARE="${TIER1_HARDWARE:-}"
    TIER1_CONTEXT="${TIER1_CONTEXT:-65536}"
    TIER1_ROLES="${TIER1_ROLES:-architecture,planning,tools,testing,coding,vision,multimodal,fast_tools,web_scrape,batch_grep,subagents,code_review}"
    TIER1_ENABLED="${TIER1_ENABLED:-1}"
    TIER1_MAX_TOKENS="${TIER1_MAX_TOKENS:-58982}"
    TIER1_COMPACT_TOKENS="${TIER1_COMPACT_TOKENS:-49152}"
    TIER1_TIMEOUT="${TIER1_TIMEOUT:-900}"
    TIER1_TEMPERATURE="${TIER1_TEMPERATURE:-1.0}"
    TIER1_TOP_P="${TIER1_TOP_P:-0.95}"

    TIER2_NAME="${TIER2_NAME:-tier-2}"
    TIER2_URL="${TIER2_URL:-http://127.0.0.1:18080}"
    TIER2_MODEL="${TIER2_MODEL:-}"
    TIER2_HARDWARE="${TIER2_HARDWARE:-}"
    TIER2_CONTEXT="${TIER2_CONTEXT:-16384}"
    TIER2_ROLES="${TIER2_ROLES:-sdr_summary}"
    TIER2_ENABLED="${TIER2_ENABLED:-0}"
    TIER2_MAX_TOKENS="${TIER2_MAX_TOKENS:-14745}"
    TIER2_COMPACT_TOKENS="${TIER2_COMPACT_TOKENS:-12288}"
    TIER2_TIMEOUT="${TIER2_TIMEOUT:-900}"
    TIER2_TEMPERATURE="${TIER2_TEMPERATURE:-0.7}"
    TIER2_TOP_P="${TIER2_TOP_P:-0.95}"

    TIER0_NAME="${TIER0_NAME:-tier-0}"
    TIER0_URL="${TIER0_URL:-http://127.0.0.1:11434}"
    TIER0_MODEL="${TIER0_MODEL:-}"
    TIER0_HARDWARE="${TIER0_HARDWARE:-}"
    TIER0_CONTEXT="${TIER0_CONTEXT:-8192}"
    TIER0_ROLES="${TIER0_ROLES:-offgrid_fallback}"
    TIER0_ENABLED="${TIER0_ENABLED:-1}"
    TIER0_MAX_TOKENS="${TIER0_MAX_TOKENS:-7000}"
    TIER0_COMPACT_TOKENS="${TIER0_COMPACT_TOKENS:-5000}"
    TIER0_TIMEOUT="${TIER0_TIMEOUT:-180}"
    TIER0_TEMPERATURE="${TIER0_TEMPERATURE:-0.2}"
    TIER0_TOP_P="${TIER0_TOP_P:-0.9}"

    # Objective-to-Endpoint Routing Policies (comma-separated tier numbers or node names, optional ':idle' qualifier)
    # Sensitive reasoning/coding/subagent/phytology turns stay on Tier 1 (27B dense) / Tier 3;
    # Tier 2 (Gemma E4B) is dedicated to SDR transcription and explicit lightweight tasks.
    OBJECTIVE_INTERACTIVE="${OBJECTIVE_INTERACTIVE:-3,1,0}"
    OBJECTIVE_REMEDIATION="${OBJECTIVE_REMEDIATION:-1,3}"
    OBJECTIVE_PR_REVIEW="${OBJECTIVE_PR_REVIEW:-1,3}"
    OBJECTIVE_EVALUATOR="${OBJECTIVE_EVALUATOR:-1,3}"
    OBJECTIVE_ADVISOR="${OBJECTIVE_ADVISOR:-1,3}"
    OBJECTIVE_SDR_SUMMARY="${OBJECTIVE_SDR_SUMMARY:-2}"
    OBJECTIVE_SUBAGENTS="${OBJECTIVE_SUBAGENTS:-1,3}"
    OBJECTIVE_CLONE_WORKER="${OBJECTIVE_CLONE_WORKER:-1,3}"
    OBJECTIVE_PHYTOLOGY="${OBJECTIVE_PHYTOLOGY:-1,3}"
    ENDPOINTS_LOCK_ROLES="${ENDPOINTS_LOCK_ROLES:-1}"

    # Sync node compute class from endpoints.json v2 if present and not overridden by env
    if [ -z "${LODGE_COMPUTE_CLASS:-}" ] && [ -f "$ENDPOINTS_JSON" ] && command -v jq &>/dev/null; then
        LODGE_COMPUTE_CLASS=$(jq -r '.node_profile.compute_class // "full_compute"' "$ENDPOINTS_JSON" 2>/dev/null || echo "full_compute")
        export LODGE_COMPUTE_CLASS
    fi
    LODGE_COMPUTE_CLASS="${LODGE_COMPUTE_CLASS:-full_compute}"
}

# ── Objective-to-Endpoint Resolution & Assignment ────────────────────
# Returns 0 and prints "<tier>|<name>|<url>|<model>" for the first matching online
# (and optionally idle) tier in the objective's routing policy.
# Usage: endpoints_resolve_for_objective <objective_name>
endpoints_resolve_for_objective() {
    local obj_raw="${1:-interactive}"
    endpoints_init
    [ -f "$LODGE_DIR/lib/ipc/fifo_ipc.sh" ] && source "$LODGE_DIR/lib/ipc/fifo_ipc.sh" 2>/dev/null || true

    local obj_upper
    obj_upper=$(echo "$obj_raw" | tr '[:lower:]-' '[:upper:]_' | tr -cd 'A-Z0-9_')
    local var_name="OBJECTIVE_${obj_upper}"
    local spec="${!var_name:-}"
    if [ -z "$spec" ]; then
        spec="${OBJECTIVE_INTERACTIVE:-3,1,0}"
    fi

    local IFS=','
    local tokens=($spec)
    local tok target_id req_idle matched_tier t name_var url_var model_var
    for tok in "${tokens[@]}"; do
        tok=$(echo "$tok" | tr -d '[:space:]')
        [ -z "$tok" ] && continue
        req_idle=0
        if [[ "$tok" == *:idle ]]; then
            req_idle=1
            target_id="${tok%:idle}"
        else
            target_id="$tok"
        fi

        matched_tier=""
        if [[ "$target_id" =~ ^[0123]$ ]]; then
            matched_tier="$target_id"
        else
            for t in 3 1 2 0; do
                name_var="TIER${t}_NAME"
                if [ "${!name_var:-}" = "$target_id" ]; then
                    matched_tier="$t"
                    break
                fi
            done
        fi
        [ -z "$matched_tier" ] && continue

        if [ "$req_idle" -eq 1 ]; then
            if declare -f ipc_tier_is_idle &>/dev/null; then
                ipc_tier_is_idle "$matched_tier" || continue
            fi
            url_var="TIER${matched_tier}_URL"
            local t_url="${!url_var:-}"
            if [ -n "$t_url" ]; then
                local slots_json
                slots_json=$(curl -sf -m 1 "${t_url%/}/slots" 2>/dev/null || true)
                if [ -n "$slots_json" ]; then
                    local is_proc
                    is_proc=$(echo "$slots_json" | jq -r '.[0].is_processing // false' 2>/dev/null)
                    [ "$is_proc" = "true" ] && continue
                fi
            fi
        fi

        if endpoints_probe "$matched_tier"; then
            name_var="TIER${matched_tier}_NAME"
            url_var="TIER${matched_tier}_URL"
            model_var="TIER${matched_tier}_MODEL"
            echo "${matched_tier}|${!name_var:-tier-${matched_tier}}|${!url_var:-}|${!model_var:-}"
            return 0
        fi
    done

    return 1
}

# Persists an objective routing policy to endpoints.conf and updates in-memory state.
# Usage: endpoints_assign_objective <objective_name> <spec>
endpoints_assign_objective() {
    local obj_raw="${1:-}"
    local spec="${2:-}"
    [ -z "$obj_raw" ] || [ -z "$spec" ] && return 1
    endpoints_init

    local obj_upper
    obj_upper=$(echo "$obj_raw" | tr '[:lower:]-' '[:upper:]_' | tr -cd 'A-Z0-9_')
    [ -z "$obj_upper" ] && return 1
    local full_key="OBJECTIVE_${obj_upper}"

    # Validate spec characters (alphanumeric, comma, colon, dash, underscore, dot)
    if [[ ! "$spec" =~ ^[A-Za-z0-9_,:.-]+$ ]]; then
        return 1
    fi

    printf -v "$full_key" '%s' "$spec"
    export "${full_key}=${spec}"

    mkdir -p "$(dirname "$ENDPOINTS_CONF")"
    [ -f "$ENDPOINTS_CONF" ] || touch "$ENDPOINTS_CONF"

    python3 - "$ENDPOINTS_CONF" "$full_key" "$spec" << 'PYEOF'
import sys, os, re

conf_path, full_key, spec = sys.argv[1], sys.argv[2], sys.argv[3]
lines = []
if os.path.exists(conf_path):
    with open(conf_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

escaped = spec.replace('"', '')
new_line = f'{full_key}="{escaped}"\n'
replaced = False
out = []
for line in lines:
    m = re.match(r"^\s*(?:export\s+)?(OBJECTIVE_[A-Z0-9_]+)\s*=", line)
    if m and m.group(1) == full_key:
        out.append(new_line)
        replaced = True
    else:
        out.append(line)

if not replaced:
    out.append(new_line)

tmp = conf_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.writelines(out)
os.replace(tmp, conf_path)
PYEOF
    return 0
}

# Emits JSON object mapping each objective to its configured spec and currently resolved endpoint.
endpoints_objectives_json() {
    endpoints_init
    local objs=(INTERACTIVE REMEDIATION PR_REVIEW EVALUATOR ADVISOR SDR_SUMMARY SUBAGENTS CLONE_WORKER PHYTOLOGY)
    local json="{}"
    local o var_name spec resolved r_tier r_name r_url r_model
    for o in "${objs[@]}"; do
        var_name="OBJECTIVE_${o}"
        spec="${!var_name:-}"
        local o_lower
        o_lower=$(echo "$o" | tr '[:upper:]' '[:lower:]')
        resolved=$(endpoints_resolve_for_objective "$o_lower" 2>/dev/null || true)
        if [ -n "$resolved" ]; then
            IFS='|' read -r r_tier r_name r_url r_model <<< "$resolved"
            json=$(echo "$json" | jq -c \
                --arg k "$o_lower" \
                --arg spec "$spec" \
                --arg rt "$r_tier" \
                --arg rn "$r_name" \
                --arg ru "$r_url" \
                --arg rm "$r_model" \
                '.[$k] = {spec: $spec, resolved_tier: ($rt|tonumber), resolved_name: $rn, resolved_url: $ru, resolved_model: $rm}' 2>/dev/null || echo "$json")
        else
            json=$(echo "$json" | jq -c \
                --arg k "$o_lower" \
                --arg spec "$spec" \
                '.[$k] = {spec: $spec, resolved_tier: null, resolved_name: null, resolved_url: null, resolved_model: null}' 2>/dev/null || echo "$json")
        fi
    done
    echo "$json"
}

# ── Update a Tier in endpoints.conf & In-Memory State ───────────────
# Usage: endpoints_update_tier <tier_num> KEY=VAL [KEY=VAL ...]
# Supported keys: NAME, URL, MODEL, HARDWARE, CONTEXT, ROLES, ENABLED, MODE
endpoints_update_tier() {
    local tier="$1"
    shift || return 1
    [[ "$tier" =~ ^[0123]$ ]] || return 1
    mkdir -p "$(dirname "$ENDPOINTS_CONF")"
    [ -f "$ENDPOINTS_CONF" ] || touch "$ENDPOINTS_CONF"

    local kv k v full_key
    for kv in "$@"; do
        k="${kv%%=*}"
        v="${kv#*=}"
        [ -z "$k" ] && continue
        full_key="TIER${tier}_${k}"
        printf -v "$full_key" '%s' "$v"
        export "${full_key}=${v}"

        if [ "$k" = "CONTEXT" ] && [[ "$v" =~ ^[0-9]+$ ]] && [ "$v" -gt 0 ]; then
            local max_t=$(( v * 90 / 100 ))
            local comp_t=$(( v * 75 / 100 ))
            printf -v "TIER${tier}_MAX_TOKENS" '%s' "$max_t"
            printf -v "TIER${tier}_COMPACT_TOKENS" '%s' "$comp_t"
            export "TIER${tier}_MAX_TOKENS=${max_t}"
            export "TIER${tier}_COMPACT_TOKENS=${comp_t}"
        fi
    done

    python3 - "$ENDPOINTS_CONF" "$tier" "$@" << 'PYEOF'
import sys, os, re

conf_path = sys.argv[1]
tier = sys.argv[2]
updates = {}
for arg in sys.argv[3:]:
    if "=" in arg:
        k, v = arg.split("=", 1)
        updates[f"TIER{tier}_{k}"] = v
        if k == "CONTEXT" and v.isdigit() and int(v) > 0:
            ctx = int(v)
            updates[f"TIER{tier}_MAX_TOKENS"] = str(int(ctx * 0.90))
            updates[f"TIER{tier}_COMPACT_TOKENS"] = str(int(ctx * 0.75))

lines = []
if os.path.exists(conf_path):
    with open(conf_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

seen = set()
out = []
numeric_keys = {"CONTEXT", "ENABLED", "MAX_TOKENS", "COMPACT_TOKENS", "TIMEOUT", "TEMPERATURE", "TOP_P"}

def fmt_val(full_k, val):
    suffix = full_k.split("_", 1)[1] if "_" in full_k else ""
    if suffix in numeric_keys and re.match(r"^[0-9.]+$", str(val)):
        return f"{full_k}={val}\n"
    escaped = str(val).replace('"', '')
    return f'{full_k}="{escaped}"\n'

for line in lines:
    m = re.match(r"^\s*(?:export\s+)?(TIER[0-3]_[A-Z0-9_]+)\s*=", line)
    if m and m.group(1) in updates:
        k = m.group(1)
        out.append(fmt_val(k, updates[k]))
        seen.add(k)
    else:
        out.append(line)

for k, v in updates.items():
    if k not in seen:
        out.append(fmt_val(k, v))

tmp = conf_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.writelines(out)
os.replace(tmp, conf_path)
PYEOF
    unset "_ENDPOINT_PROBE_CACHE[$tier]" 2>/dev/null || true
    return 0
}

# ── Dynamically Sync Tier Model & Context from Live Endpoint ────────
endpoints_sync_tier_from_live() {
    local tier="$1"
    [[ "$tier" =~ ^[0123]$ ]] || return 1
    local url_var="TIER${tier}_URL"
    local url="${!url_var:-}"
    [ -z "$url" ] && return 1

    local live_ctx="" live_mid=""
    local props
    props=$(curl -sf --connect-timeout 1 --max-time 2 "${url%/}/props" 2>/dev/null || true)
    if [ -n "$props" ]; then
        live_ctx=$(echo "$props" | jq -r '.default_generation_settings.n_ctx // .n_ctx // empty' 2>/dev/null)
        local mp
        mp=$(echo "$props" | jq -r '.model_path // empty' 2>/dev/null)
        if [ -n "$mp" ]; then
            live_mid=$(basename "$mp" .gguf)
        fi
    fi

    if [ -z "$live_mid" ] || [ "$live_mid" = "base" ]; then
        local models
        models=$(curl -sf --connect-timeout 1 --max-time 2 "${url%/}/v1/models" 2>/dev/null || true)
        if [ -n "$models" ]; then
            local mid
            mid=$(echo "$models" | jq -r '.data[0].id // .models[0].name // empty' 2>/dev/null)
            [ -n "$mid" ] && live_mid=$(basename "$mid" .gguf)
            if [ -z "$live_ctx" ]; then
                live_ctx=$(echo "$models" | jq -r '.data[0].meta.n_ctx // empty' 2>/dev/null)
            fi
        fi
    fi

    if [ "$live_mid" = "base" ] && [[ "$url" == *"127.0.0.1:8080"* || "$url" == *"localhost:8080"* ]]; then
        local real_base
        real_base=$(readlink "${MODELS_DIR:-$HOME/models}/active/current/base.gguf" 2>/dev/null || true)
        [ -n "$real_base" ] && live_mid=$(basename "$real_base" .gguf)
    fi

    local args=()
    [ -n "$live_mid" ] && args+=("MODEL=$live_mid")
    [ -n "$live_ctx" ] && [[ "$live_ctx" =~ ^[0-9]+$ ]] && [ "$live_ctx" -gt 0 ] && args+=("CONTEXT=$live_ctx")
    if [ ${#args[@]} -gt 0 ]; then
        endpoints_update_tier "$tier" "${args[@]}"
    fi
    return 0
}


# ── Fast Health Probing with Cache ──────────────────────────────────
# Returns 0 if online, 1 if offline.
endpoints_probe() {
    local tier="$1"
    local enabled_var="TIER${tier}_ENABLED"
    local url_var="TIER${tier}_URL"
    [ -z "${!enabled_var+x}" ] && endpoints_init

    [ "${!enabled_var:-0}" -ne 1 ] && return 1

    local url="${!url_var:-}"
    [ -z "$url" ] && return 1

    # Check cache
    local now
    now=$(date +%s)
    local cached="${_ENDPOINT_PROBE_CACHE[$tier]:-}"
    if [ -n "$cached" ]; then
        local c_status="${cached%%:*}"
        local c_time="${cached##*:}"
        if [ $((now - c_time)) -lt "$_PROBE_CACHE_TTL" ]; then
            [ "$c_status" -eq 0 ] && return 0 || return 1
        fi
    fi

    # Probe HTTP endpoint with sub-second / 1.5s max-time
    local is_online=1
    if [ "$tier" -eq 0 ] && [[ "$url" == *":11434"* ]]; then
        # Ollama endpoint
        if curl -sf --max-time 1.5 "${url}/api/tags" &>/dev/null; then
            is_online=0
        fi
    else
        # llama-server endpoint
        if curl -sf --max-time 1.5 "${url}/health" 2>/dev/null | grep -qE '"status"|"ok"'; then
            is_online=0
        elif curl -sf --max-time 1.5 "${url}/v1/models" &>/dev/null; then
            is_online=0
        fi
    fi

    _ENDPOINT_PROBE_CACHE["$tier"]="${is_online}:${now}"
    return "$is_online"
}

# ── Dynamic Vision Tower Probing & Routing ──────────────────────────
declare -g -A _ENDPOINT_VISION_CACHE 2>/dev/null || declare -A _ENDPOINT_VISION_CACHE 2>/dev/null || true

# Returns 0 if the endpoint URL supports vision/multimodal, 1 otherwise
endpoints_probe_vision() {
    local url="${1:-${ACTIVE_ENDPOINT_URL:-${LLAMA_CPP_URL:-}}}"
    [ -z "$url" ] && return 1

    local now url_key
    now=$(date +%s)
    url_key=$(echo "$url" | tr -cd 'a-zA-Z0-9')
    local cached="${_ENDPOINT_VISION_CACHE[$url_key]:-}"
    if [ -n "$cached" ]; then
        local c_status="${cached%%:*}"
        local c_time="${cached##*:}"
        if [ $((now - c_time)) -lt "$_PROBE_CACHE_TTL" ]; then
            [ "$c_status" -eq 0 ] && return 0 || return 1
        fi
    fi

    local has_vision=1
    local models_json
    models_json=$(curl -sf --max-time 2.0 "${url}/v1/models" 2>/dev/null || true)
    if [ -n "$models_json" ]; then
        if echo "$models_json" | jq -e '.models[]?.capabilities[]? | select(. == "multimodal")' &>/dev/null; then
            has_vision=0
        fi
    fi

    _ENDPOINT_VISION_CACHE["$url_key"]="${has_vision}:${now}"
    return "$has_vision"
}

# Dynamically finds the best available endpoint with an active Vision Tower.
# Checks active endpoint first, then cascades through enabled tiers (1 -> 3 -> 2 -> 0).
endpoints_find_vision_endpoint() {
    endpoints_init

    # 1. If active endpoint already has vision, use it directly
    if [ -n "${ACTIVE_ENDPOINT_URL:-}" ] && endpoints_probe_vision "$ACTIVE_ENDPOINT_URL"; then
        echo "$ACTIVE_ENDPOINT_URL"
        return 0
    fi

    # 2. Search enabled tiers in priority order: Tier 1 -> Tier 3 -> Tier 2 -> Tier 0
    local candidates=(1 3 2 0)
    local t
    for t in "${candidates[@]}"; do
        local enabled_var="TIER${t}_ENABLED"
        local url_var="TIER${t}_URL"
        if [ "${!enabled_var:-0}" -eq 1 ] && [ -n "${!url_var:-}" ]; then
            if endpoints_probe "$t" && endpoints_probe_vision "${!url_var}"; then
                echo "${!url_var}"
                return 0
            fi
        fi
    done

    return 1
}

# ── Strict Cascading Fallback ───────────────────────────────────────
# Cascades from highest tier to lowest: Tier 3 -> Tier 1 -> Tier 2 -> Tier 0.
# Sets ACTIVE_TIER and companion variables. Returns 0 if an endpoint is found.
endpoints_cascade() {
    endpoints_init

    local requested="${1:-${ACTIVE_TIER:-}}"
    local candidates=()
    local _interactive_tiers=()
    local _ifs_bak="$IFS"
    IFS=','
    local _tok
    for _tok in ${OBJECTIVE_INTERACTIVE:-3,1,0}; do
        _tok="${_tok%:idle}"
        _tok=$(echo "$_tok" | tr -d '[:space:]')
        if [[ "$_tok" =~ ^[0123]$ ]]; then
            _interactive_tiers+=("$_tok")
        fi
    done
    IFS="$_ifs_bak"
    [ ${#_interactive_tiers[@]} -eq 0 ] && _interactive_tiers=(3 1 0)

    if [ -n "$requested" ]; then
        candidates=("$requested")
        local _tier_opt
        for _tier_opt in "${_interactive_tiers[@]}"; do
            [ "$_tier_opt" != "$requested" ] && candidates+=("$_tier_opt")
        done
    else
        candidates=("${_interactive_tiers[@]}")
    fi

    local t
    for t in "${candidates[@]}"; do
        if endpoints_probe "$t"; then
            ACTIVE_TIER="$t"
            local name_var="TIER${t}_NAME"
            local url_var="TIER${t}_URL"
            local model_var="TIER${t}_MODEL"
            local ctx_var="TIER${t}_CONTEXT"
            local roles_var="TIER${t}_ROLES"
            local max_var="TIER${t}_MAX_TOKENS"
            local compact_var="TIER${t}_COMPACT_TOKENS"
            local timeout_var="TIER${t}_TIMEOUT"
            local temp_var="TIER${t}_TEMPERATURE"
            local topp_var="TIER${t}_TOP_P"

            ACTIVE_ENDPOINT_NAME="${!name_var}"
            ACTIVE_ENDPOINT_URL="${!url_var}"
            ACTIVE_ENDPOINT_MODEL="${!model_var}"
            ACTIVE_ENDPOINT_CONTEXT="${!ctx_var}"
            ACTIVE_ENDPOINT_ROLES="${!roles_var}"
            ACTIVE_ENDPOINT_MAX_TOKENS="${!max_var}"
            ACTIVE_ENDPOINT_COMPACT_TOKENS="${!compact_var}"
            export ACTIVE_ENDPOINT_TIMEOUT="${!timeout_var:-900}"
            ACTIVE_ENDPOINT_TEMPERATURE="${!temp_var:-${AGENT_LLM_TEMPERATURE:-0.2}}"
            ACTIVE_ENDPOINT_TOP_P="${!topp_var:-0.95}"
            # Dynamically synchronize real context length and model ID from live server
            if [ -n "$ACTIVE_ENDPOINT_URL" ]; then
                local live_props
                live_props=$(curl -sf --connect-timeout 1 --max-time 1.5 "$ACTIVE_ENDPOINT_URL/props" 2>/dev/null || true)
                if [ -n "$live_props" ]; then
                    local live_ctx
                    live_ctx=$(echo "$live_props" | jq -r '.default_generation_settings.n_ctx // empty' 2>/dev/null)
                    [ -n "$live_ctx" ] && [ "$live_ctx" -gt 0 ] 2>/dev/null && ACTIVE_ENDPOINT_CONTEXT="$live_ctx"
                fi
                local live_models
                live_models=$(curl -sf --connect-timeout 1 --max-time 1.5 "$ACTIVE_ENDPOINT_URL/v1/models" 2>/dev/null || true)
                if [ -n "$live_models" ]; then
                    local live_mid
                    live_mid=$(echo "$live_models" | jq -r '.data[0].id // empty' 2>/dev/null)
                    [ -n "$live_mid" ] && ACTIVE_ENDPOINT_MODEL=$(basename "$live_mid" .gguf)
                fi
            fi
            if [ -n "$ACTIVE_ENDPOINT_MODEL" ]; then
                export LODGE_MODEL="$ACTIVE_ENDPOINT_MODEL"
                export LODGE_MODEL_PRIMARY="$ACTIVE_ENDPOINT_MODEL"
            fi
            if [ -n "$ACTIVE_ENDPOINT_URL" ]; then
                export LLAMA_CPP_URL="$ACTIVE_ENDPOINT_URL"
            fi
            if declare -f limits_scale_for_context &>/dev/null; then
                limits_scale_for_context "$ACTIVE_ENDPOINT_CONTEXT" 2>/dev/null || true
            fi
            return 0
        fi
    done

    ACTIVE_TIER=""
    ACTIVE_ENDPOINT_NAME=""
    ACTIVE_ENDPOINT_URL=""
    ACTIVE_ENDPOINT_MODEL=""
    export ACTIVE_ENDPOINT_TIMEOUT="900"
    ACTIVE_ENDPOINT_TEMPERATURE="0.2"
    ACTIVE_ENDPOINT_TOP_P="0.95"
    return 1
}

# ── Downward Subagent Inventory ─────────────────────────────────────
# Returns available online tiers strictly BELOW current_tier.
# Formatted as JSON array for direct model consumption / tool context.
endpoints_get_downward_inventory() {
    local parent_tier="${1:-$ACTIVE_TIER}"
    parent_tier="${parent_tier:-1}"

    endpoints_init
    # Full hardware ladder: the inventory reports EVERY reachable tier strictly
    # below the parent (hierarchy: 3 -> 1 -> 2 -> 0). The is_lower gate below
    # still filters by parent; do NOT derive candidates from OBJECTIVE_* specs,
    # because role repurposing (e.g. Tier 2 dedicated SDR worker) must not hide
    # reachable nodes from the subagent inventory.
    local candidates=(3 1 2 0)
    local results=()
    local t

    for t in "${candidates[@]}"; do
        # Only tiers strictly lower in the hierarchy order (or worker roles)
        # Note: Hierarchy order is Tier 3 (Frontier) -> Tier 1 (Workhorse) -> Tier 2 (Legacy GPU) -> Tier 0 (Edge)
        local is_lower=0
        case "$parent_tier" in
            3) [ "$t" -eq 1 ] || [ "$t" -eq 2 ] || [ "$t" -eq 0 ] && is_lower=1 ;;
            1) [ "$t" -eq 2 ] || [ "$t" -eq 0 ] && is_lower=1 ;;
            2) [ "$t" -eq 0 ] && is_lower=1 ;;
            0) is_lower=0 ;;
        esac

        if [ "$is_lower" -eq 1 ] && endpoints_probe "$t"; then
            local name_var="TIER${t}_NAME"
            local url_var="TIER${t}_URL"
            local model_var="TIER${t}_MODEL"
            local ctx_var="TIER${t}_CONTEXT"
            local roles_var="TIER${t}_ROLES"

            results+=("{\"tier\":$t,\"name\":\"${!name_var}\",\"model\":\"${!model_var}\",\"context\":${!ctx_var},\"roles\":\"${!roles_var}\"}")
        fi
    done

    if [ ${#results[@]} -eq 0 ]; then
        echo "[]"
    else
        local IFS=','
        echo "[${results[*]}]"
    fi
}

# ── Query Specific Tier Info ────────────────────────────────────────
# Usage: endpoints_get_tier_info <tier_number> <field_name>
endpoints_get_tier_info() {
    local tier="$1"
    local field="$2"
    local var_name="TIER${tier}_${field}"
    echo "${!var_name:-}"
}

# ── Endpoints Status Table & JSON ───────────────────────────────────
endpoints_status_table() {
    endpoints_cascade >/dev/null 2>&1 || endpoints_init
    [ -f "$LODGE_DIR/lib/ipc/fifo_ipc.sh" ] && source "$LODGE_DIR/lib/ipc/fifo_ipc.sh" 2>/dev/null || true
    if declare -f ui_section &>/dev/null; then
        ui_section "Inference Hardware Ladder (4 Tiers)"
    else
        printf "\n── Inference Hardware Ladder (4 Tiers) ──\n"
    fi

    local candidates=(3 1 2 0)
    local t
    for t in "${candidates[@]}"; do
        local name_var="TIER${t}_NAME"
        local url_var="TIER${t}_URL"
        local model_var="TIER${t}_MODEL"
        local ctx_var="TIER${t}_CONTEXT"
        local enabled_var="TIER${t}_ENABLED"

        local name="${!name_var:-tier-$t}"
        local url="${!url_var:-N/A}"
        local model="${!model_var:-default}"
        local ctx="${!ctx_var:-8192}"
        local enabled="${!enabled_var:-0}"

        local status_str="${C_RED}OFFLINE${C_RESET}"
        local slot_str="${C_DIM}N/A${C_RESET}"
        local mark="  "
        if [ "$enabled" -eq 1 ]; then
            local t_start t_end latency_ms="?"
            t_start=$(date +%s%3N 2>/dev/null || date +%s)
            if endpoints_probe "$t"; then
                t_end=$(date +%s%3N 2>/dev/null || date +%s)
                latency_ms=$((t_end - t_start))
                [ "$latency_ms" -lt 0 ] && latency_ms=0
                status_str="${C_GREEN}ONLINE${C_RESET} (${latency_ms}ms)"
                if declare -f ipc_tier_is_idle &>/dev/null; then
                    if ipc_tier_is_idle "$t"; then
                        slot_str="${C_GREEN}IDLE${C_RESET} (FIFO ready)"
                    else
                        slot_str="${C_YELLOW}BUSY/PAUSED${C_RESET} (FIFO held)"
                    fi
                fi
            fi
        else
            status_str="${C_DIM}DISABLED${C_RESET}"
        fi

        if [ -n "${ACTIVE_TIER:-}" ] && [ "$t" = "$ACTIVE_TIER" ]; then
            mark="${C_CYAN}● ${C_RESET}"
        fi

        printf " %bTier %s [%s]%b\n" "$mark" "$t" "$name" "$([ -n "${ACTIVE_TIER:-}" ] && [ "$t" = "$ACTIVE_TIER" ] && echo " ${C_CYAN}← ACTIVE${C_RESET}" || echo "")"
        printf "    URL:     %s\n" "$url"
        printf "    Model:   %s (%s ctx)\n" "$model" "$ctx"
        printf "    Status:  %b  |  FIFO Slot: %b\n" "$status_str" "$slot_str"
        echo ""
    done

    if declare -f ui_section &>/dev/null; then
        ui_section "Objective Routing Policies"
    else
        printf "── Objective Routing Policies ──\n"
    fi
    local objs=(INTERACTIVE REMEDIATION PR_REVIEW EVALUATOR ADVISOR SDR_SUMMARY SUBAGENTS CLONE_WORKER PHYTOLOGY)
    local o var_name spec resolved r_tier r_name r_url r_model o_lower
    for o in "${objs[@]}"; do
        var_name="OBJECTIVE_${o}"
        spec="${!var_name:-}"
        o_lower=$(echo "$o" | tr '[:upper:]' '[:lower:]')
        resolved=$(endpoints_resolve_for_objective "$o_lower" 2>/dev/null || true)
        if [ -n "$resolved" ]; then
            IFS='|' read -r r_tier r_name r_url r_model <<< "$resolved"
            printf "  %-16s %-16s → %bTier %s [%s]%b (%s)\n" "$o_lower" "[$spec]" "${C_GREEN}" "$r_tier" "$r_name" "${C_RESET}" "$r_model"
        else
            printf "  %-16s %-16s → %b(unresolved / offline)%b\n" "$o_lower" "[$spec]" "${C_DIM}" "${C_RESET}"
        fi
    done
    echo ""
}

endpoints_status_json() {
    endpoints_cascade >/dev/null 2>&1 || endpoints_init
    [ -f "$LODGE_DIR/lib/ipc/fifo_ipc.sh" ] && source "$LODGE_DIR/lib/ipc/fifo_ipc.sh" 2>/dev/null || true
    local candidates=(3 1 2 0)
    local t
    local json="[]"
    for t in "${candidates[@]}"; do
        local name_var="TIER${t}_NAME" url_var="TIER${t}_URL" model_var="TIER${t}_MODEL" ctx_var="TIER${t}_CONTEXT" enabled_var="TIER${t}_ENABLED" hw_var="TIER${t}_HARDWARE"
        local online=false
        endpoints_probe "$t" && online=true
        local active=false
        [ -n "${ACTIVE_TIER:-}" ] && [ "$t" = "$ACTIVE_TIER" ] && active=true
        local fifo_idle=true
        if declare -f ipc_tier_is_idle &>/dev/null; then
            ipc_tier_is_idle "$t" || fifo_idle=false
        fi

        json=$(echo "$json" | jq -c \
            --arg t "$t" \
            --arg name "${!name_var:-tier-$t}" \
            --arg url "${!url_var:-N/A}" \
            --arg model "${!model_var:-default}" \
            --arg hw "${!hw_var:-}" \
            --arg ctx "${!ctx_var:-8192}" \
            --arg en "${!enabled_var:-0}" \
            --argjson online "$online" \
            --argjson active "$active" \
            --argjson fifo_idle "$fifo_idle" \
            '. += [{tier: ($t|tonumber), name: $name, url: $url, model: $model, hardware: $hw, context: ($ctx|tonumber), enabled: (($en|tonumber) == 1), online: $online, active: $active, fifo_idle: $fifo_idle}]' 2>/dev/null || echo "$json")
    done
    echo "$json"
}

# ═══════════════════════════════════════════════════════════════════════════
# v2 Named Multi-Endpoint Store & 4-Class Node Fabric Integration
# ═══════════════════════════════════════════════════════════════════════════

endpoints_probe_named() {
    local ep_id="$1"
    local timeout="${2:-3}"
    local py; py=$(_endpoints_py)
    local out
    out=$(GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoint_bench.py" probe "$ep_id" --timeout "$timeout" 2>/dev/null || echo '{}')
    [ "$(echo "$out" | jq -r '.online // false' 2>/dev/null)" = "true" ]
}

endpoints_select_named() {
    local ep_id="$1"
    local no_probe="${2:-}"
    local py; py=$(_endpoints_py)
    local raw
    raw=$(GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" get "$ep_id" 2>/dev/null || echo '{}')
    if [ "$(echo "$raw" | jq -r '.status // "error"' 2>/dev/null)" != "ok" ]; then
        return 1
    fi
    local ep_json
    ep_json=$(echo "$raw" | jq -c '.endpoint')
    if [ "$no_probe" != "--no-probe" ]; then
        endpoints_probe_named "$ep_id" 3 || return 1
    fi

    export ACTIVE_ENDPOINT_ID="$ep_id"
    export ACTIVE_ENDPOINT_NAME="$(echo "$ep_json" | jq -r '.label // .id')"
    export ACTIVE_ENDPOINT_KIND="$(echo "$ep_json" | jq -r '.kind // "standalone_shared"')"
    export ACTIVE_ENDPOINT_PROVIDER="$(echo "$ep_json" | jq -r '.provider // "llama.cpp"')"
    export ACTIVE_ENDPOINT_URL="$(echo "$ep_json" | jq -r '.url // ""')"
    export ACTIVE_ENDPOINT_MODEL="$(echo "$ep_json" | jq -r '.model // ""')"
    export ACTIVE_ENDPOINT_CONTEXT="$(echo "$ep_json" | jq -r '.context_window // 32768')"
    export ACTIVE_ENDPOINT_MAX_TOKENS="$(echo "$ep_json" | jq -r '.max_tokens // 24576')"
    export ACTIVE_ENDPOINT_COMPACT_TOKENS="$(echo "$ep_json" | jq -r '.compact_tokens // 20000')"
    export ACTIVE_ENDPOINT_TIMEOUT="$(echo "$ep_json" | jq -r '.timeout // 900')"
    export ACTIVE_ENDPOINT_TEMPERATURE="$(echo "$ep_json" | jq -r '.temperature // 0.7')"
    export ACTIVE_ENDPOINT_TOP_P="$(echo "$ep_json" | jq -r '.top_p // 0.95')"
    export ACTIVE_ENDPOINT_AUTH_SECRET_REF="$(echo "$ep_json" | jq -r '.auth.secret_ref // ""')"
    export ACTIVE_ENDPOINT_TLS_CA="$(echo "$ep_json" | jq -r '.tls.ca_file // ""')"
    export ACTIVE_ENDPOINT_TLS_CERT="$(echo "$ep_json" | jq -r '.tls.cert_file // ""')"
    export ACTIVE_ENDPOINT_TLS_KEY="$(echo "$ep_json" | jq -r '.tls.key_file // ""')"
    export ACTIVE_ENDPOINT_LODGE_WEB_URL="$(echo "$ep_json" | jq -r '.lodge_web_url // ""')"
    export ACTIVE_ENDPOINT_CONCURRENCY_MODE="$(echo "$ep_json" | jq -r '.concurrency.mode // "exclusive_1slot"')"
    export ACTIVE_ENDPOINT_MAX_SLOTS="$(echo "$ep_json" | jq -r '.concurrency.max_slots // 1')"
    export ACTIVE_ENDPOINT_LEASE_TRANSPORT="$(echo "$ep_json" | jq -r '.concurrency.lease_transport // "auto"')"
    export ACTIVE_ENDPOINT_ARBITER_NODE="$(echo "$ep_json" | jq -r '.concurrency.arbiter_node // ""')"
    local _th
    _th=$(echo "$ep_json" | jq -r '.tier_hint // ""')
    [ -n "$_th" ] && export ACTIVE_TIER="$_th"
    [ -n "$ACTIVE_ENDPOINT_URL" ] && export LLAMA_CPP_URL="$ACTIVE_ENDPOINT_URL"
    if [ -n "$ACTIVE_ENDPOINT_MODEL" ]; then
        export LODGE_MODEL="$ACTIVE_ENDPOINT_MODEL"
        export LODGE_MODEL_PRIMARY="$ACTIVE_ENDPOINT_MODEL"
    fi
    if declare -f limits_scale_for_context &>/dev/null; then
        limits_scale_for_context "$ACTIVE_ENDPOINT_CONTEXT" 2>/dev/null || true
    fi
    return 0
}

endpoints_resolve_v2() {
    local obj="${1:-interactive}"
    local probe_flag="${2:-}"
    local py; py=$(_endpoints_py)
    local online_arg=()
    if [ "$probe_flag" = "--probe" ]; then
        local online_csv
        online_csv=$(GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoint_bench.py" probe-all --timeout 2 2>/dev/null \
            | jq -r '[.results[]? | select(.online == true) | .id] | join(",")' 2>/dev/null || true)
        online_arg=(--online "$online_csv")
    fi
    local res
    res=$(GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" resolve "$obj" "${online_arg[@]}" 2>/dev/null || echo '{}')
    local eid
    eid=$(echo "$res" | jq -r '.endpoint_id // empty' 2>/dev/null)
    [ -n "$eid" ] || return 1
    local ekind eurl emod
    ekind=$(echo "$res" | jq -r '.endpoint.kind // "standalone_shared"')
    eurl=$(echo "$res" | jq -r '.endpoint.url // ""')
    emod=$(echo "$res" | jq -r '.endpoint.model // ""')
    printf '%s|%s|%s|%s\n' "$eid" "$ekind" "$eurl" "$emod"
    return 0
}

endpoints_registry_json() {
    local py; py=$(_endpoints_py)
    GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" show 2>/dev/null
}

endpoints_bench() {
    local ep_id="$1"; shift || true
    local py; py=$(_endpoints_py)
    GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoint_bench.py" bench "$ep_id" "$@"
}

endpoints_pin() {
    local ep_id="${1:-}"
    local py; py=$(_endpoints_py)
    if [ -n "$ep_id" ]; then
        GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" pin "$ep_id"
    else
        GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" pin
    fi
}

endpoints_experiment() {
    local action="${1:-list}"; shift || true
    local py; py=$(_endpoints_py)
    case "$action" in
        save)         GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" exp-save "$@" ;;
        activate|use) GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" exp-activate "$@" ;;
        rollback)     GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" exp-rollback ;;
        *)            GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" "$py" "$LODGE_DIR/lib/core/endpoints_store.py" show | jq '{active_experiment, session_pin, experiments}' ;;
    esac
}
