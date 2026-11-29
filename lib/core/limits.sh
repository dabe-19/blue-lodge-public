#!/bin/bash
# ── George: Configurable Limits & Levers Engine (2026) ───────────────
# Governs runtime thresholds, turn ceilings, circuit-breaker counts,
# and remediation attempt budgets across the autonomous swarm.

[ -n "${_LIB_LIMITS_LOADED:-}" ] && return 0; _LIB_LIMITS_LOADED=1

LODGE_DIR="${LODGE_DIR:-$HOME/blue-lodge}"
GEORGE_DIR="${GEORGE_DIR:-${LODGE_DIR}/.george}"
LIMITS_CONF="${LIMITS_CONF:-$GEORGE_DIR/configs/limits.conf}"

source "$LODGE_DIR/lib/ui/ui.sh" 2>/dev/null || true

# ── Canonical Defaults ───────────────────────────────────────────────
LIMITS_DEFAULT_MAX_REMEDIATION_ATTEMPTS=5
LIMITS_DEFAULT_WATCHDOG_TIMEOUT=300
LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_FAILURES=5
LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_REPEATS=7
LIMITS_DEFAULT_CIRCUIT_BREAKER_REPEAT_WINDOW=10
LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_TOOL_STREAK=8
LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_PATH_STREAK=7
LIMITS_DEFAULT_FLOW_CONTROL_DEFAULT_CREDITS=5
LIMITS_DEFAULT_ASYNC_TOOL_WATCHDOG_TIMEOUT=120
LIMITS_DEFAULT_INTERLOCK_WEB_SEARCH_MAX=2
LIMITS_DEFAULT_CACHE_LRU_CAPACITY=64
LIMITS_DEFAULT_CACHE_LRU_TTL=3600
LIMITS_DEFAULT_MAX_SUBAGENT_TURNS=200
LIMITS_DEFAULT_MAX_RESEARCH_TURNS=200
LIMITS_DEFAULT_PHYTOLOGY_MAX_STRIKES=3

# Dynamic Context & Task Budget Defaults (131k baseline)
LIMITS_DEFAULT_ACTIVE_CONTEXT_WINDOW=131072
LIMITS_DEFAULT_TIER1_COMPACT_TOKENS=98304
LIMITS_DEFAULT_TIER1_MAX_TOKENS=117964
LIMITS_DEFAULT_LLM_MAX_TOKENS=32768
LIMITS_DEFAULT_AGENT_FILE_READ_MAX_LINES=600
LIMITS_DEFAULT_AGENT_GREP_MAX_LINES=400
LIMITS_DEFAULT_WEB_CONTENT_MAX_CHARS=40000
LIMITS_DEFAULT_RESEARCH_SCRATCHPAD_MAX_CHARS=100000
LIMITS_DEFAULT_AGENT_FILE_EXPAND_CHARS=50000
LIMITS_DEFAULT_AGENT_SOCIAL_RECEIPT_MAX_CHARS=4000
LIMITS_DEFAULT_REACT_MAX_OBSERVATION_CHARS=32000

limits_init() {
    if [ ! -f "$LIMITS_CONF" ] && [ -f "$GEORGE_DIR/limits.conf" ]; then
        LIMITS_CONF="$GEORGE_DIR/limits.conf"
    fi
    mkdir -p "$GEORGE_DIR" "$(dirname "$LIMITS_CONF")" 2>/dev/null || true
    if [ ! -f "$LIMITS_CONF" ]; then
        cat > "$LIMITS_CONF" << EOF
# George Swarm Limits & Levers Configuration
MAX_REMEDIATION_ATTEMPTS=$LIMITS_DEFAULT_MAX_REMEDIATION_ATTEMPTS
WATCHDOG_TIMEOUT=$LIMITS_DEFAULT_WATCHDOG_TIMEOUT
CIRCUIT_BREAKER_MAX_FAILURES=$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_FAILURES
CIRCUIT_BREAKER_MAX_REPEATS=$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_REPEATS
CIRCUIT_BREAKER_REPEAT_WINDOW=$LIMITS_DEFAULT_CIRCUIT_BREAKER_REPEAT_WINDOW
CIRCUIT_BREAKER_MAX_TOOL_STREAK=$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_TOOL_STREAK
CIRCUIT_BREAKER_MAX_PATH_STREAK=$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_PATH_STREAK
FLOW_CONTROL_DEFAULT_CREDITS=$LIMITS_DEFAULT_FLOW_CONTROL_DEFAULT_CREDITS
ASYNC_TOOL_WATCHDOG_TIMEOUT=$LIMITS_DEFAULT_ASYNC_TOOL_WATCHDOG_TIMEOUT
INTERLOCK_WEB_SEARCH_MAX=$LIMITS_DEFAULT_INTERLOCK_WEB_SEARCH_MAX
CACHE_LRU_CAPACITY=$LIMITS_DEFAULT_CACHE_LRU_CAPACITY
CACHE_LRU_TTL=$LIMITS_DEFAULT_CACHE_LRU_TTL
MAX_SUBAGENT_TURNS=$LIMITS_DEFAULT_MAX_SUBAGENT_TURNS
MAX_RESEARCH_TURNS=$LIMITS_DEFAULT_MAX_RESEARCH_TURNS
PHYTOLOGY_MAX_STRIKES=$LIMITS_DEFAULT_PHYTOLOGY_MAX_STRIKES

# Dynamic Context & Task Scaling
ACTIVE_CONTEXT_WINDOW=$LIMITS_DEFAULT_ACTIVE_CONTEXT_WINDOW
TIER1_COMPACT_TOKENS=$LIMITS_DEFAULT_TIER1_COMPACT_TOKENS
TIER1_MAX_TOKENS=$LIMITS_DEFAULT_TIER1_MAX_TOKENS
LLM_MAX_TOKENS=$LIMITS_DEFAULT_LLM_MAX_TOKENS
AGENT_FILE_READ_MAX_LINES=$LIMITS_DEFAULT_AGENT_FILE_READ_MAX_LINES
AGENT_GREP_MAX_LINES=$LIMITS_DEFAULT_AGENT_GREP_MAX_LINES
WEB_CONTENT_MAX_CHARS=$LIMITS_DEFAULT_WEB_CONTENT_MAX_CHARS
RESEARCH_SCRATCHPAD_MAX_CHARS=$LIMITS_DEFAULT_RESEARCH_SCRATCHPAD_MAX_CHARS
AGENT_FILE_EXPAND_CHARS=$LIMITS_DEFAULT_AGENT_FILE_EXPAND_CHARS
AGENT_SOCIAL_RECEIPT_MAX_CHARS=$LIMITS_DEFAULT_AGENT_SOCIAL_RECEIPT_MAX_CHARS
REACT_MAX_OBSERVATION_CHARS=$LIMITS_DEFAULT_REACT_MAX_OBSERVATION_CHARS
EOF
    fi
}

limits_get() {
    local key="$1"
    local default_val="${2:-}"
    limits_init

    # 1. Environment variable override
    if [ -n "${!key+x}" ] && [ -n "${!key}" ]; then
        echo "${!key}"
        return 0
    fi

    # 2. Config file lookup
    if [ -f "$LIMITS_CONF" ]; then
        local line
        line=$(grep "^${key}=" "$LIMITS_CONF" 2>/dev/null | tail -n 1)
        if [ -n "$line" ]; then
            echo "${line#*=}" | tr -d '[:space:]"'"'"
            return 0
        fi
    fi

    # 3. Built-in defaults
    case "$key" in
        MAX_REMEDIATION_ATTEMPTS) echo "$LIMITS_DEFAULT_MAX_REMEDIATION_ATTEMPTS" ;;
        WATCHDOG_TIMEOUT)         echo "$LIMITS_DEFAULT_WATCHDOG_TIMEOUT" ;;
        CIRCUIT_BREAKER_MAX_FAILURES) echo "$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_FAILURES" ;;
        CIRCUIT_BREAKER_MAX_REPEATS) echo "$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_REPEATS" ;;
        CIRCUIT_BREAKER_REPEAT_WINDOW) echo "$LIMITS_DEFAULT_CIRCUIT_BREAKER_REPEAT_WINDOW" ;;
        CIRCUIT_BREAKER_MAX_TOOL_STREAK) echo "$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_TOOL_STREAK" ;;
        CIRCUIT_BREAKER_MAX_PATH_STREAK) echo "$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_PATH_STREAK" ;;
        FLOW_CONTROL_DEFAULT_CREDITS) echo "$LIMITS_DEFAULT_FLOW_CONTROL_DEFAULT_CREDITS" ;;
        ASYNC_TOOL_WATCHDOG_TIMEOUT) echo "$LIMITS_DEFAULT_ASYNC_TOOL_WATCHDOG_TIMEOUT" ;;
        INTERLOCK_WEB_SEARCH_MAX) echo "$LIMITS_DEFAULT_INTERLOCK_WEB_SEARCH_MAX" ;;
        CACHE_LRU_CAPACITY)       echo "$LIMITS_DEFAULT_CACHE_LRU_CAPACITY" ;;
        CACHE_LRU_TTL)            echo "$LIMITS_DEFAULT_CACHE_LRU_TTL" ;;
        MAX_SUBAGENT_TURNS)       echo "$LIMITS_DEFAULT_MAX_SUBAGENT_TURNS" ;;
        MAX_RESEARCH_TURNS)       echo "$LIMITS_DEFAULT_MAX_RESEARCH_TURNS" ;;
        PHYTOLOGY_MAX_STRIKES)    echo "$LIMITS_DEFAULT_PHYTOLOGY_MAX_STRIKES" ;;
        ACTIVE_CONTEXT_WINDOW)    echo "$LIMITS_DEFAULT_ACTIVE_CONTEXT_WINDOW" ;;
        TIER1_COMPACT_TOKENS)     echo "$LIMITS_DEFAULT_TIER1_COMPACT_TOKENS" ;;
        TIER1_MAX_TOKENS)         echo "$LIMITS_DEFAULT_TIER1_MAX_TOKENS" ;;
        LLM_MAX_TOKENS)           echo "$LIMITS_DEFAULT_LLM_MAX_TOKENS" ;;
        AGENT_FILE_READ_MAX_LINES) echo "$LIMITS_DEFAULT_AGENT_FILE_READ_MAX_LINES" ;;
        AGENT_GREP_MAX_LINES)     echo "$LIMITS_DEFAULT_AGENT_GREP_MAX_LINES" ;;
        WEB_CONTENT_MAX_CHARS)    echo "$LIMITS_DEFAULT_WEB_CONTENT_MAX_CHARS" ;;
        RESEARCH_SCRATCHPAD_MAX_CHARS) echo "$LIMITS_DEFAULT_RESEARCH_SCRATCHPAD_MAX_CHARS" ;;
        AGENT_FILE_EXPAND_CHARS)  echo "$LIMITS_DEFAULT_AGENT_FILE_EXPAND_CHARS" ;;
        AGENT_SOCIAL_RECEIPT_MAX_CHARS) echo "$LIMITS_DEFAULT_AGENT_SOCIAL_RECEIPT_MAX_CHARS" ;;
        REACT_MAX_OBSERVATION_CHARS) echo "$LIMITS_DEFAULT_REACT_MAX_OBSERVATION_CHARS" ;;
        *)                        echo "$default_val" ;;
    esac
}

limits_set() {
    local key="$1"
    local val="$2"
    limits_init

    if [ -z "$key" ] || [ -z "$val" ]; then
        ui_err "Usage: limits_set <KEY> <VALUE>" >&2
        return 1
    fi

    case "$key" in
        MAX_REMEDIATION_ATTEMPTS|WATCHDOG_TIMEOUT|CIRCUIT_BREAKER_MAX_FAILURES|CIRCUIT_BREAKER_MAX_REPEATS|CIRCUIT_BREAKER_REPEAT_WINDOW|CIRCUIT_BREAKER_MAX_TOOL_STREAK|CIRCUIT_BREAKER_MAX_PATH_STREAK|FLOW_CONTROL_DEFAULT_CREDITS|ASYNC_TOOL_WATCHDOG_TIMEOUT|INTERLOCK_WEB_SEARCH_MAX|CACHE_LRU_CAPACITY|CACHE_LRU_TTL|MAX_SUBAGENT_TURNS|MAX_RESEARCH_TURNS|PHYTOLOGY_MAX_STRIKES|ACTIVE_CONTEXT_WINDOW|TIER1_COMPACT_TOKENS|TIER1_MAX_TOKENS|LLM_MAX_TOKENS|AGENT_FILE_READ_MAX_LINES|AGENT_GREP_MAX_LINES|WEB_CONTENT_MAX_CHARS|RESEARCH_SCRATCHPAD_MAX_CHARS|AGENT_FILE_EXPAND_CHARS|AGENT_SOCIAL_RECEIPT_MAX_CHARS|REACT_MAX_OBSERVATION_CHARS)
            if ! [[ "$val" =~ ^[0-9]+$ ]]; then
                ui_err "Invalid value for ${key}: expected numeric integer, got '${val}'" >&2
                return 1
            fi
            ;;
    esac

    local tmp="${LIMITS_CONF}.tmp.$$"
    if grep -q "^${key}=" "$LIMITS_CONF" 2>/dev/null; then
        sed "s|^${key}=.*|${key}=${val}|" "$LIMITS_CONF" > "$tmp" && mv "$tmp" "$LIMITS_CONF"
    else
        echo "${key}=${val}" >> "$LIMITS_CONF"
    fi

    export "$key"="$val"
    ui_ok "Limit lever '$key' set to $val" >&2
    return 0
}

# ── Dynamic Context Scaling Governor ──────────────────────────────
# Automatically calculates and cascades proportional limits across
# all task engines (compaction, generation, file reading, grep, web, research, social)
# based on a given context window size (e.g. 65536, 131072, 32768).
limits_scale_for_context() {
    local ctx="${1:-98304}"
    local compact_pct="${2:-85}"
    if ! [[ "$ctx" =~ ^[0-9]+$ ]] || [ "$ctx" -lt 4096 ]; then
        ctx=98304
    fi
    if ! [[ "$compact_pct" =~ ^[0-9]+$ ]] || [ "$compact_pct" -lt 50 ] || [ "$compact_pct" -gt 95 ]; then
        compact_pct=85
    fi

    # 1. Compaction threshold: compact_pct% of context (default 85%)
    local compact_tok=$(( ctx * compact_pct / 100 ))
    # 2. Max generation ceiling: 95% of context
    local max_tok=$(( ctx * 95 / 100 ))
    # 3. LLM agent output token ceiling: min(ctx / 2, 32768)
    local agent_tok=$(( ctx / 2 ))
    [ "$agent_tok" -gt 32768 ] && agent_tok=32768
    [ "$agent_tok" -lt 4096 ] && agent_tok=4096

    # 4. File read line chunk: 100 lines per 16k context, clamped [100, 1000]
    local file_lines=$(( ctx * 100 / 16384 ))
    [ "$file_lines" -lt 100 ] && file_lines=100
    [ "$file_lines" -gt 1000 ] && file_lines=1000

    # 5. Grep line cap: 75 lines per 16k context, clamped [100, 800]
    local grep_lines=$(( ctx * 75 / 16384 ))
    [ "$grep_lines" -lt 100 ] && grep_lines=100
    [ "$grep_lines" -gt 800 ] && grep_lines=800

    # 6. Web content chars: 6000 chars per 16k context, clamped [4000, 48000]
    local web_chars=$(( ctx * 6000 / 16384 ))
    [ "$web_chars" -lt 4000 ] && web_chars=4000
    [ "$web_chars" -gt 48000 ] && web_chars=48000

    # 7. Research scratchpad chars: 20000 chars per 16k context, clamped [24000, 128000]
    local res_chars=$(( ctx * 20000 / 16384 ))
    [ "$res_chars" -lt 24000 ] && res_chars=24000
    [ "$res_chars" -gt 128000 ] && res_chars=128000

    # 8. File expand chars: 10000 chars per 16k context, clamped [10000, 64000]
    local expand_chars=$(( ctx * 10000 / 16384 ))
    [ "$expand_chars" -lt 10000 ] && expand_chars=10000
    [ "$expand_chars" -gt 64000 ] && expand_chars=64000

    # 9. Social receipt chars: 1000 chars per 16k context, clamped [1000, 8000]
    local social_chars=$(( ctx * 1000 / 16384 ))
    [ "$social_chars" -lt 1000 ] && social_chars=1000
    [ "$social_chars" -gt 8000 ] && social_chars=8000

    # 10. ReAct per-observation chars: 4000 chars per 16k context, clamped [16000, 48000]
    local obs_chars=$(( ctx * 4000 / 16384 ))
    [ "$obs_chars" -lt 16000 ] && obs_chars=16000
    [ "$obs_chars" -gt 48000 ] && obs_chars=48000

    # Export to active shell environment
    export ACTIVE_CONTEXT_WINDOW="$ctx"
    export TIER1_CONTEXT="$ctx"
    export TIER1_COMPACT_TOKENS="$compact_tok"
    export TIER1_MAX_TOKENS="$max_tok"
    export ACTIVE_ENDPOINT_CONTEXT="$ctx"
    export ACTIVE_ENDPOINT_COMPACT_TOKENS="$compact_tok"
    export LLM_MAX_TOKENS="$agent_tok"
    export LLM_AGENT_TOKENS="$agent_tok"
    export LLM_ASK_TOKENS="$agent_tok"
    export AGENT_FILE_READ_MAX_LINES="$file_lines"
    export AGENT_GREP_MAX_LINES="$grep_lines"
    export WEB_CONTENT_MAX_CHARS="$web_chars"
    export RESEARCH_SCRATCHPAD_MAX_CHARS="$res_chars"
    export AGENT_FILE_EXPAND_CHARS="$expand_chars"
    export AGENT_SOCIAL_RECEIPT_MAX_CHARS="$social_chars"
    export REACT_MAX_OBSERVATION_CHARS="$obs_chars"

    # Persist levers to limits.conf
    limits_set ACTIVE_CONTEXT_WINDOW "$ctx" >/dev/null 2>&1 || true
    limits_set TIER1_COMPACT_TOKENS "$compact_tok" >/dev/null 2>&1 || true
    limits_set TIER1_MAX_TOKENS "$max_tok" >/dev/null 2>&1 || true
    limits_set LLM_MAX_TOKENS "$agent_tok" >/dev/null 2>&1 || true
    limits_set AGENT_FILE_READ_MAX_LINES "$file_lines" >/dev/null 2>&1 || true
    limits_set AGENT_GREP_MAX_LINES "$grep_lines" >/dev/null 2>&1 || true
    limits_set WEB_CONTENT_MAX_CHARS "$web_chars" >/dev/null 2>&1 || true
    limits_set RESEARCH_SCRATCHPAD_MAX_CHARS "$res_chars" >/dev/null 2>&1 || true
    limits_set AGENT_FILE_EXPAND_CHARS "$expand_chars" >/dev/null 2>&1 || true
    limits_set AGENT_SOCIAL_RECEIPT_MAX_CHARS "$social_chars" >/dev/null 2>&1 || true
    limits_set REACT_MAX_OBSERVATION_CHARS "$obs_chars" >/dev/null 2>&1 || true

    # Synchronize endpoints.conf if present
    local ep_conf="${ENDPOINTS_CONF:-${GEORGE_CONFIG_DIR:-${LODGE_DIR:-.}/.george}/endpoints.conf}"
    if [ -f "$ep_conf" ]; then
        sed -i -E "s|^TIER1_CONTEXT=.*|TIER1_CONTEXT=$ctx|" "$ep_conf" 2>/dev/null || true
        sed -i -E "s|^TIER1_COMPACT_TOKENS=.*|TIER1_COMPACT_TOKENS=$compact_tok|" "$ep_conf" 2>/dev/null || true
        sed -i -E "s|^TIER1_MAX_TOKENS=.*|TIER1_MAX_TOKENS=$max_tok|" "$ep_conf" 2>/dev/null || true
    fi

    ui_ok "Context scaled to ${ctx} tokens. Compaction: ${compact_tok} | Read: ${file_lines} lines | Grep: ${grep_lines} lines | Web: ${web_chars} chars" >&2
}

limits_reset() {
    limits_init
    cat > "$LIMITS_CONF" << EOF
# George Swarm Limits & Levers Configuration
MAX_REMEDIATION_ATTEMPTS=$LIMITS_DEFAULT_MAX_REMEDIATION_ATTEMPTS
WATCHDOG_TIMEOUT=$LIMITS_DEFAULT_WATCHDOG_TIMEOUT
CIRCUIT_BREAKER_MAX_FAILURES=$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_FAILURES
CIRCUIT_BREAKER_MAX_REPEATS=$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_REPEATS
CIRCUIT_BREAKER_REPEAT_WINDOW=$LIMITS_DEFAULT_CIRCUIT_BREAKER_REPEAT_WINDOW
FLOW_CONTROL_DEFAULT_CREDITS=$LIMITS_DEFAULT_FLOW_CONTROL_DEFAULT_CREDITS
ASYNC_TOOL_WATCHDOG_TIMEOUT=$LIMITS_DEFAULT_ASYNC_TOOL_WATCHDOG_TIMEOUT
INTERLOCK_WEB_SEARCH_MAX=$LIMITS_DEFAULT_INTERLOCK_WEB_SEARCH_MAX
CACHE_LRU_CAPACITY=$LIMITS_DEFAULT_CACHE_LRU_CAPACITY
CACHE_LRU_TTL=$LIMITS_DEFAULT_CACHE_LRU_TTL
MAX_SUBAGENT_TURNS=$LIMITS_DEFAULT_MAX_SUBAGENT_TURNS
MAX_RESEARCH_TURNS=$LIMITS_DEFAULT_MAX_RESEARCH_TURNS
PHYTOLOGY_MAX_STRIKES=$LIMITS_DEFAULT_PHYTOLOGY_MAX_STRIKES

# Dynamic Context & Task Scaling
ACTIVE_CONTEXT_WINDOW=$LIMITS_DEFAULT_ACTIVE_CONTEXT_WINDOW
TIER1_COMPACT_TOKENS=$LIMITS_DEFAULT_TIER1_COMPACT_TOKENS
TIER1_MAX_TOKENS=$LIMITS_DEFAULT_TIER1_MAX_TOKENS
LLM_MAX_TOKENS=$LIMITS_DEFAULT_LLM_MAX_TOKENS
AGENT_FILE_READ_MAX_LINES=$LIMITS_DEFAULT_AGENT_FILE_READ_MAX_LINES
AGENT_GREP_MAX_LINES=$LIMITS_DEFAULT_AGENT_GREP_MAX_LINES
WEB_CONTENT_MAX_CHARS=$LIMITS_DEFAULT_WEB_CONTENT_MAX_CHARS
RESEARCH_SCRATCHPAD_MAX_CHARS=$LIMITS_DEFAULT_RESEARCH_SCRATCHPAD_MAX_CHARS
AGENT_FILE_EXPAND_CHARS=$LIMITS_DEFAULT_AGENT_FILE_EXPAND_CHARS
AGENT_SOCIAL_RECEIPT_MAX_CHARS=$LIMITS_DEFAULT_AGENT_SOCIAL_RECEIPT_MAX_CHARS
REACT_MAX_OBSERVATION_CHARS=$LIMITS_DEFAULT_REACT_MAX_OBSERVATION_CHARS
EOF
    export MAX_REMEDIATION_ATTEMPTS="$LIMITS_DEFAULT_MAX_REMEDIATION_ATTEMPTS"
    export WATCHDOG_TIMEOUT="$LIMITS_DEFAULT_WATCHDOG_TIMEOUT"
    export CIRCUIT_BREAKER_MAX_FAILURES="$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_FAILURES"
    export CIRCUIT_BREAKER_MAX_REPEATS="$LIMITS_DEFAULT_CIRCUIT_BREAKER_MAX_REPEATS"
    export CIRCUIT_BREAKER_REPEAT_WINDOW="$LIMITS_DEFAULT_CIRCUIT_BREAKER_REPEAT_WINDOW"
    export FLOW_CONTROL_DEFAULT_CREDITS="$LIMITS_DEFAULT_FLOW_CONTROL_DEFAULT_CREDITS"
    export ASYNC_TOOL_WATCHDOG_TIMEOUT="$LIMITS_DEFAULT_ASYNC_TOOL_WATCHDOG_TIMEOUT"
    export INTERLOCK_WEB_SEARCH_MAX="$LIMITS_DEFAULT_INTERLOCK_WEB_SEARCH_MAX"
    export CACHE_LRU_CAPACITY="$LIMITS_DEFAULT_CACHE_LRU_CAPACITY"
    export CACHE_LRU_TTL="$LIMITS_DEFAULT_CACHE_LRU_TTL"
    export MAX_SUBAGENT_TURNS="$LIMITS_DEFAULT_MAX_SUBAGENT_TURNS"
    export MAX_RESEARCH_TURNS="$LIMITS_DEFAULT_MAX_RESEARCH_TURNS"
    export PHYTOLOGY_MAX_STRIKES="$LIMITS_DEFAULT_PHYTOLOGY_MAX_STRIKES"
    limits_scale_for_context "$LIMITS_DEFAULT_ACTIVE_CONTEXT_WINDOW"
    ui_ok "Limits reset to canonical defaults." >&2
}

limits_list() {
    limits_init
    ui_section "George Swarm Limits & Operational Levers"
    printf "  %-32s %-12s %s\n" "LEVER" "VALUE" "DESCRIPTION"
    printf "  %-32s %-12s %s\n" "--------------------------------" "------------" "----------------------------------------"
    
    local r_att w_to cb_max cb_rep cb_win fc_cred as_to ws_max c_cap c_ttl turns res_turns phyt_str
    r_att=$(limits_get MAX_REMEDIATION_ATTEMPTS)
    w_to=$(limits_get WATCHDOG_TIMEOUT)
    cb_max=$(limits_get CIRCUIT_BREAKER_MAX_FAILURES)
    cb_rep=$(limits_get CIRCUIT_BREAKER_MAX_REPEATS 7)
    cb_win=$(limits_get CIRCUIT_BREAKER_REPEAT_WINDOW 10)
    cb_tool=$(limits_get CIRCUIT_BREAKER_MAX_TOOL_STREAK 8)
    cb_path=$(limits_get CIRCUIT_BREAKER_MAX_PATH_STREAK 7)
    fc_cred=$(limits_get FLOW_CONTROL_DEFAULT_CREDITS 5)
    as_to=$(limits_get ASYNC_TOOL_WATCHDOG_TIMEOUT 120)
    ws_max=$(limits_get INTERLOCK_WEB_SEARCH_MAX 2)
    c_cap=$(limits_get CACHE_LRU_CAPACITY 64)
    c_ttl=$(limits_get CACHE_LRU_TTL 3600)
    turns=$(limits_get MAX_SUBAGENT_TURNS)
    res_turns=$(limits_get MAX_RESEARCH_TURNS)
    phyt_str=$(limits_get PHYTOLOGY_MAX_STRIKES 3)

    local _cyan="${C_CYAN:-}" _reset="${C_RESET:-}" _bold="${C_BOLD:-}"
    local _green="${C_GREEN:-}" _yellow="${C_YELLOW:-}" _blue="${C_BLUE:-}" _magenta="${C_MAGENTA:-}"

    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "MAX_REMEDIATION_ATTEMPTS" "$_reset" "$_bold" "$r_att" "$_reset" "Max auto-remediation PR loops before Tier 3 escalation"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "WATCHDOG_TIMEOUT" "$_reset" "$_bold" "${w_to}s" "$_reset" "Inactivity threshold to terminate hung subagents"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "CIRCUIT_BREAKER_MAX_FAILURES" "$_reset" "$_bold" "$cb_max" "$_reset" "Consecutive tool errors before tripping circuit breaker"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "CIRCUIT_BREAKER_MAX_REPEATS" "$_reset" "$_bold" "$cb_rep" "$_reset" "Consecutive/oscillating action repeats before tripping breaker"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "CIRCUIT_BREAKER_REPEAT_WINDOW" "$_reset" "$_bold" "$cb_win" "$_reset" "Sliding turn window depth for repetition hash checks"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "CIRCUIT_BREAKER_MAX_TOOL_STREAK" "$_reset" "$_bold" "$cb_tool" "$_reset" "Consecutive identical tool invocations before tripping breaker"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "CIRCUIT_BREAKER_MAX_PATH_STREAK" "$_reset" "$_bold" "$cb_path" "$_reset" "Consecutive file path inspections before tripping breaker"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "FLOW_CONTROL_DEFAULT_CREDITS" "$_reset" "$_bold" "$fc_cred" "$_reset" "Initial turn credits before flow pause backpressure"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "ASYNC_TOOL_WATCHDOG_TIMEOUT" "$_reset" "$_bold" "${as_to}s" "$_reset" "Watchdog timeout for background async tool tasks"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "INTERLOCK_WEB_SEARCH_MAX" "$_reset" "$_bold" "$ws_max" "$_reset" "Consecutive web searches before forced fetch/scrape"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "CACHE_LRU_CAPACITY" "$_reset" "$_bold" "$c_cap" "$_reset" "Maximum file-backed pseudo-LRU cache entries"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "CACHE_LRU_TTL" "$_reset" "$_bold" "${c_ttl}s" "$_reset" "Default TTL for cached tool observations"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "MAX_SUBAGENT_TURNS" "$_reset" "$_bold" "$turns" "$_reset" "Default maximum turn ceiling for worker subagents"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "MAX_RESEARCH_TURNS" "$_reset" "$_bold" "$res_turns" "$_reset" "Maximum turn ceiling for deep research loops"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_cyan" "PHYTOLOGY_MAX_STRIKES" "$_reset" "$_bold" "$phyt_str" "$_reset" "Consecutive tissue AST corruption strikes before tripping breaker"

    ui_section "Dynamic Context & Subsystem Budgets"
    local ctx_win c_tok m_tok l_tok fr_lines gr_lines wb_chars rs_chars fe_chars sc_chars
    ctx_win=$(limits_get ACTIVE_CONTEXT_WINDOW 65536)
    c_tok=$(limits_get TIER1_COMPACT_TOKENS 24576)
    m_tok=$(limits_get TIER1_MAX_TOKENS 61440)
    l_tok=$(limits_get LLM_MAX_TOKENS 32768)
    fr_lines=$(limits_get AGENT_FILE_READ_MAX_LINES 500)
    gr_lines=$(limits_get AGENT_GREP_MAX_LINES 300)
    wb_chars=$(limits_get WEB_CONTENT_MAX_CHARS 24000)
    rs_chars=$(limits_get RESEARCH_SCRATCHPAD_MAX_CHARS 80000)
    fe_chars=$(limits_get AGENT_FILE_EXPAND_CHARS 40000)
    sc_chars=$(limits_get AGENT_SOCIAL_RECEIPT_MAX_CHARS 4000)

    printf "  %b%-32s%b %b%-12s%b %s\n" "$_green" "ACTIVE_CONTEXT_WINDOW" "$_reset" "$_bold" "$ctx_win" "$_reset" "Primary slot context window (tokens)"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_green" "TIER1_COMPACT_TOKENS" "$_reset" "$_bold" "$c_tok" "$_reset" "Auto-compaction trigger threshold (75% context)"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_green" "TIER1_MAX_TOKENS" "$_reset" "$_bold" "$m_tok" "$_reset" "Ceiling before hard stop/truncation (90% context)"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_green" "LLM_MAX_TOKENS" "$_reset" "$_bold" "$l_tok" "$_reset" "Max output token generation per agent turn"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_yellow" "AGENT_FILE_READ_MAX_LINES" "$_reset" "$_bold" "$fr_lines" "$_reset" "Max lines per file_read inspection chunk"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_yellow" "AGENT_GREP_MAX_LINES" "$_reset" "$_bold" "$gr_lines" "$_reset" "Max output lines returned by /grep and file_grep"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_blue" "WEB_CONTENT_MAX_CHARS" "$_reset" "$_bold" "$wb_chars" "$_reset" "Web scraping & fetch content extraction cap"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_blue" "RESEARCH_SCRATCHPAD_MAX_CHARS" "$_reset" "$_bold" "$rs_chars" "$_reset" "Deep research scratchpad buffer cap"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_magenta" "AGENT_FILE_EXPAND_CHARS" "$_reset" "$_bold" "$fe_chars" "$_reset" "Auto-expanded file reference character budget"
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_magenta" "AGENT_SOCIAL_RECEIPT_MAX_CHARS" "$_reset" "$_bold" "$sc_chars" "$_reset" "Social & Discord interaction context window"
    local ro_chars
    ro_chars=$(limits_get REACT_MAX_OBSERVATION_CHARS 32000)
    printf "  %b%-32s%b %b%-12s%b %s\n" "$_magenta" "REACT_MAX_OBSERVATION_CHARS" "$_reset" "$_bold" "$ro_chars" "$_reset" "ReAct per-observation character cap"
}
