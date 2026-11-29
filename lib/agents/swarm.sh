#!/bin/bash
# ── George: Multi-Node Swarm & MQTT Coordination Engine (2026) ────────
# Provides distributed REPL coordination across heterogeneous nodes:
#   - MCP JSON-RPC 2.0 wire protocol over MQTT pub/sub
#   - Master-Worker hierarchy with remote-master proxy execution
#   - POSIX SIGUSR1 non-blocking TUI push notification
#   - Slot 1 background execution with configurable operator gate
#   - Git remote branch synchronization for code delegation
#
# Pure POSIX shell — requires mosquitto-clients and jq.

[ -n "${_LIB_SWARM_LOADED:-}" ] && return 0; _LIB_SWARM_LOADED=1

LODGE_DIR="${LODGE_DIR:-$HOME/blue-lodge}"
GEORGE_DIR="${GEORGE_DIR:-${LODGE_DIR}/.george}"
SWARM_DIR="${SWARM_DIR:-$GEORGE_DIR/swarm}"
SWARM_REGISTRY="${SWARM_REGISTRY:-$SWARM_DIR/nodes.json}"
SWARM_CONFIG="${SWARM_CONFIG:-$SWARM_DIR/swarm.conf}"
SWARM_QUEUE_FILE="${SWARM_QUEUE_FILE:-$SWARM_DIR/queue.json}"

source "$LODGE_DIR/lib/ui/ui.sh" 2>/dev/null || true
source "$LODGE_DIR/lib/comms/mqtt.sh" 2>/dev/null || true
source "$LODGE_DIR/lib/ipc/fifo_ipc.sh" 2>/dev/null || true
source "$LODGE_DIR/lib/ipc/mqtt_fifo_bridge.sh" 2>/dev/null || true
source "$LODGE_DIR/lib/sys/remote.sh" 2>/dev/null || true

# ── Swarm Defaults ───────────────────────────────────────────────────
SWARM_ROLE="${SWARM_ROLE:-none}"          # master | worker | none
SWARM_NODE_ID="${SWARM_NODE_ID:-}"
SWARM_NODE_MODE="${SWARM_NODE_MODE:-hybrid}" # inference | worker | hybrid
SWARM_CLUSTER_ID="${SWARM_CLUSTER_ID:-blue-lodge}"
SWARM_REQUIRE_APPROVAL="${SWARM_REQUIRE_APPROVAL:-0}" # 0 = auto in Slot 1, 1 = manual operator gate
SWARM_LISTENER_PID=""

# ── Init & State Management ──────────────────────────────────────────
swarm_init() {
    mkdir -p "$SWARM_DIR" 2>/dev/null || true

    if [ ! -f "$SWARM_REGISTRY" ] || [ ! -s "$SWARM_REGISTRY" ]; then
        echo "[]" > "$SWARM_REGISTRY"
    fi

    if [ ! -f "$SWARM_QUEUE_FILE" ] || [ ! -s "$SWARM_QUEUE_FILE" ]; then
        echo "[]" > "$SWARM_QUEUE_FILE"
    fi

    # Load persistent config if present
    if [ -f "$SWARM_CONFIG" ]; then
        while IFS='=' read -r key val; do
            [[ "$key" =~ ^[[:space:]]*# ]] && continue
            [[ -z "$key" ]] && continue
            key=$(echo "$key" | tr -d '[:space:]')
            val=$(echo "$val" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | tr -d '"' | tr -d "'")
            [ -z "${!key+x}" ] || [ -z "${!key}" ] && printf -v "$key" '%s' "$val"
        done < "$SWARM_CONFIG"
    fi

    if [ -z "$SWARM_NODE_ID" ]; then
        SWARM_NODE_ID="node-$RANDOM"
    fi
}

swarm_save_config() {
    mkdir -p "$SWARM_DIR" 2>/dev/null || true
    cat << EOF > "$SWARM_CONFIG"
# Blue Lodge Swarm Configuration
SWARM_ROLE="$SWARM_ROLE"
SWARM_NODE_ID="$SWARM_NODE_ID"
SWARM_NODE_MODE="${SWARM_NODE_MODE:-hybrid}"
SWARM_CLUSTER_ID="$SWARM_CLUSTER_ID"
SWARM_REQUIRE_APPROVAL="$SWARM_REQUIRE_APPROVAL"
MQTT_BROKER="${MQTT_BROKER:-127.0.0.1:1883}"
EOF
}

# ── JSON-RPC 2.0 Framing Helpers ──────────────────────────────────────
swarm_rpc_req() {
    local req_id="$1"
    local method="$2"
    local params_json="${3:-}"
    [ -z "$params_json" ] && params_json="{}"
    jq -n -c \
        --arg id "$req_id" \
        --arg m "$method" \
        --arg p "$params_json" \
        '{"jsonrpc":"2.0", "id":$id, "method":$m, "params":($p | try fromjson catch {})}'
}

swarm_rpc_resp() {
    local req_id="$1"
    local result_json="${2:-}"
    [ -z "$result_json" ] && result_json="{}"
    jq -n -c \
        --arg id "$req_id" \
        --arg res "$result_json" \
        '{"jsonrpc":"2.0", "id":$id, "result":($res | try fromjson catch {})}'
}

swarm_rpc_err() {
    local req_id="$1"
    local code="${2:-500}"
    local message="$3"
    jq -n -c \
        --arg id "$req_id" \
        --arg c "$code" \
        --arg msg "$message" \
        '{"jsonrpc":"2.0", "id":$id, "error":{"code":($c | tonumber? // 500), "message":$msg}}'
}

swarm_rpc_chunk() {
    local req_id="$1"
    local text="$2"
    jq -n -c \
        --arg id "$req_id" \
        --arg t "$text" \
        '{"jsonrpc":"2.0", "method":"repl/chunk", "params":{"id":$id, "text":$t}}'
}

# ── TUI Push Notification Signaling (POSIX SIGUSR1) ───────────────────
swarm_notify_operator() {
    local message="$1"
    local repl_pid_file="$SWARM_DIR/.repl.pid"

    if [ -f "$repl_pid_file" ]; then
        local rpid
        rpid=$(cat "$repl_pid_file" 2>/dev/null)
        if [ -n "$rpid" ] && kill -0 "$rpid" 2>/dev/null; then
            # Write alert badge to swarm notification file for the trap handler
            echo "$message" > "$SWARM_DIR/.pending_notice"
            kill -SIGUSR1 "$rpid" 2>/dev/null || true
            return 0
        fi
    fi

    # Fallback to direct TTY or stderr
    if [ -w "/dev/tty" ]; then
        printf "\n\033[1;36m🔔 [SWARM]\033[0m %s\n" "$message" > /dev/tty 2>/dev/null || true
    fi
}

# ── Master Host Mode ─────────────────────────────────────────────────
swarm_host() {
    local broker="${1:-${MQTT_BROKER:-127.0.0.1:1883}}"
    swarm_init

    mqtt_setup "$broker" 2>/dev/null || true
    if ! mqtt_available; then
        ui_err "mosquitto-clients required for swarm. Install with: sudo apt install mosquitto-clients"
        return 1
    fi

    SWARM_ROLE="master"
    local _self_id="${LODGE_NODE_NAME:-$(hostname -s 2>/dev/null || echo lodge-node)}"
    [ "$_self_id" = "master" ] && _self_id="$(hostname -s 2>/dev/null || echo lodge-node)"
    SWARM_NODE_ID="$_self_id"
    swarm_save_config

    # Record coordinator in registry using real node_id (never hardcoded "master")
    local now_ts
    now_ts=$(date '+%Y-%m-%d %H:%M:%S')
    local tmp_reg="${SWARM_REGISTRY}.tmp.$$"
    jq --arg id "$SWARM_NODE_ID" \
       --arg role "master" \
       --arg host "$(hostname)" \
       --arg tier "${ACTIVE_TIER:-1}" \
       --arg ts "$now_ts" \
       '(map(select(.id != $id and .id != "master"))) + [{id:$id, role:$role, mode:"coordinator", host:$host, tier:$tier, status:"ONLINE", updated_at:$ts}]' \
       "$SWARM_REGISTRY" > "$tmp_reg" 2>/dev/null && mv "$tmp_reg" "$SWARM_REGISTRY"

    # Start Master background listener
    swarm_start_master_listener 1

    # Also ensure FIFO-MQTT bridges are running for any already-registered worker nodes
    local wids
    wids=$(jq -r '.[] | select(.role == "worker") | .id' "$SWARM_REGISTRY" 2>/dev/null)
    local wid
    for wid in $wids; do
        [ -n "$wid" ] && mqtt_fifo_master_bridge_start "$wid" "$broker" 1
    done

    ui_ok "Master node active on broker $broker"
    ui_dim "  Cluster ID:   $SWARM_CLUSTER_ID"
    ui_dim "  To join a worker node:"
    ui_dim "    /swarm join $broker <node_name>"
    return 0
}

_swarm_master_listener_loop() {
    swarm_init
    while true; do
        _mqtt_build_args
        mosquitto_sub "${_MQTT_ARGS[@]}" -t "george/master/inbox" 2>/dev/null | while read -r line; do
            [ -z "$line" ] && continue
            _swarm_master_handle_message "$line"
        done
        sleep 2
    done
}

swarm_start_master_listener() {
    local force_restart="${1:-0}"
    local pid_file="$SWARM_DIR/master_listener.pid"
    if [ -f "$pid_file" ]; then
        local old_pid
        old_pid=$(cat "$pid_file" 2>/dev/null)
        if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
            if [ "$force_restart" != "1" ]; then
                return 0
            fi
            pkill -TERM -P "$old_pid" 2>/dev/null || true
            kill -TERM "$old_pid" 2>/dev/null || true
            rm -f "$pid_file" 2>/dev/null
        fi
    fi

    if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1 && \
       [ -f "$HOME/.config/systemd/user/george-master-listener.service" ]; then
        if [ "$force_restart" = "1" ]; then
            systemctl --user restart george-master-listener.service >/dev/null 2>&1 || true
        elif ! systemctl --user is-active --quiet george-master-listener.service 2>/dev/null; then
            systemctl --user start george-master-listener.service >/dev/null 2>&1 || true
        fi
        local spid
        spid=$(systemctl --user show -p MainPID --value george-master-listener.service 2>/dev/null || echo "")
        [ -n "$spid" ] && [ "$spid" != "0" ] && echo "$spid" > "$pid_file"
        return 0
    fi

    if command -v systemd-run >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
        systemctl --user stop george-master-listener.service 2>/dev/null || true
        systemctl --user reset-failed george-master-listener.service 2>/dev/null || true
        systemd-run --user --unit=george-master-listener \
            --property=Restart=always --property=RestartSec=3 \
            --setenv=LODGE_DIR="$LODGE_DIR" --setenv=GEORGE_DIR="$GEORGE_DIR" \
            bash -c "source ${LODGE_DIR}/lib/agents/swarm.sh && _swarm_master_listener_loop" >/dev/null 2>&1 || true
        local spid
        spid=$(systemctl --user show -p MainPID --value george-master-listener.service 2>/dev/null || echo "")
        [ -n "$spid" ] && [ "$spid" != "0" ] && echo "$spid" > "$pid_file"
        return 0
    fi

    # Launch resilient background subscriber for george/master/inbox
    (
        for _fd in /proc/$BASHPID/fd/*; do
            _fd="${_fd##*/}"
            [[ "$_fd" =~ ^[0-9]+$ ]] && [ "$_fd" -gt 2 ] && eval "exec ${_fd}>&-" 2>/dev/null || true
        done
        while true; do
            _mqtt_build_args
            mosquitto_sub "${_MQTT_ARGS[@]}" -t "george/master/inbox" 2>/dev/null | while read -r line; do
                [ -z "$line" ] && continue
                _swarm_master_handle_message "$line"
            done
            sleep 2
        done
    ) </dev/null >/dev/null 2>&1 &
    local listener_pid=$!
    disown "$listener_pid" 2>/dev/null || true
    echo "$listener_pid" > "$pid_file"
}

_swarm_master_handle_message() {
    local raw_json="$1"
    local method req_id
    method=$(echo "$raw_json" | jq -r '.method // empty' 2>/dev/null)
    req_id=$(echo "$raw_json" | jq -r '.id // empty' 2>/dev/null)

    case "$method" in
        node/join)
            local nid nhost ntier ngpu nmode nmodel
            nid=$(echo "$raw_json" | jq -r '.params.node_id // empty')
            nhost=$(echo "$raw_json" | jq -r '.params.host // "unknown"')
            ntier=$(echo "$raw_json" | jq -r '.params.tier // "2"')
            ngpu=$(echo "$raw_json" | jq -r '.params.gpu // "none"')
            nmode=$(echo "$raw_json" | jq -r '.params.mode // "hybrid"')
            nmodel=$(echo "$raw_json" | jq -r '.params.model // ""')
            [ -z "$nid" ] && return

            local fchan
            fchan=$(_mqtt_bridge_chan_id "$nid" "node")
            local ts
            ts=$(date '+%Y-%m-%d %H:%M:%S')
            local tmp_reg="${SWARM_REGISTRY}.tmp.$$"
            jq --arg id "$nid" --arg h "$nhost" --arg t "$ntier" --arg g "$ngpu" \
               --arg m "$nmode" --arg mod "$nmodel" --arg fc "$fchan" --arg ts "$ts" '
                (map(select(.id != $id))) + [{
                    id:$id, role:"worker", mode:$m, host:$h, tier:$t,
                    gpu:$g, model:$mod, fifo_channel:$fc, status:"ONLINE", updated_at:$ts
                }]
            ' "$SWARM_REGISTRY" > "$tmp_reg" 2>/dev/null && mv "$tmp_reg" "$SWARM_REGISTRY"

            # Open Master-side FIFO-MQTT bridge with 1-slot credit flow control
            if [ "$nmode" != "inference" ]; then
                mqtt_fifo_master_bridge_start "$nid" "${MQTT_BROKER:-127.0.0.1:1883}" 1
                ipc_flow_resume "$fchan" >/dev/null 2>&1 || true
                ipc_flow_unstick "$fchan" >/dev/null 2>&1 || true
            fi

            # Send ack back to worker inbox
            local ack_msg
            ack_msg=$(swarm_rpc_resp "$req_id" "{\"status\":\"JOINED\", \"cluster\":\"$SWARM_CLUSTER_ID\", \"master\":\"master\", \"fifo_channel\":\"$fchan\"}")
            mqtt_publish "george/node/$nid/inbox" "$ack_msg"

            swarm_notify_operator "Worker '$nid' ($nmode) joined from $nhost (Tier $ntier, GPU: $ngpu, FIFO: $fchan)"
            ;;

        node/leave)
            local nid
            nid=$(echo "$raw_json" | jq -r '.params.node_id // empty')
            if [ -n "$nid" ]; then
                local tmp_reg="${SWARM_REGISTRY}.tmp.$$"
                jq --arg id "$nid" 'map(if .id == $id then .status = "OFFLINE" else . end)' \
                    "$SWARM_REGISTRY" > "$tmp_reg" 2>/dev/null && mv "$tmp_reg" "$SWARM_REGISTRY"
                local fchan
                fchan=$(_mqtt_bridge_chan_id "$nid" "node")
                ipc_flow_pause "$fchan" >/dev/null 2>&1 || true
                swarm_notify_operator "Worker '$nid' disconnected from swarm"
            fi
            ;;

        repl/exec)
            local from_node cmd
            from_node=$(echo "$raw_json" | jq -r '.params.from // empty')
            cmd=$(echo "$raw_json" | jq -r '.params.command // empty')
            [ -z "$from_node" ] || [ -z "$cmd" ] && return

            if [ "${SWARM_REQUIRE_APPROVAL:-0}" -eq 1 ]; then
                # Queue request for operator approval
                local ts
                ts=$(date '+%Y-%m-%d %H:%M:%S')
                local tmp_q="${SWARM_QUEUE_FILE}.tmp.$$"
                jq --arg id "$req_id" --arg from "$from_node" --arg c "$cmd" --arg ts "$ts" '
                    . += [{id:$id, from:$from, command:$c, status:"PENDING_APPROVAL", timestamp:$ts}]
                ' "$SWARM_QUEUE_FILE" > "$tmp_q" 2>/dev/null && mv "$tmp_q" "$SWARM_QUEUE_FILE"

                swarm_notify_operator "Worker '$from_node' requested: '$cmd' [/swarm approve $req_id]"
            else
                # Autonomous execution in Slot 1
                swarm_notify_operator "Worker '$from_node' executing: '$cmd' in Slot 1"
                _swarm_execute_remote_command "$req_id" "$from_node" "$cmd" &
            fi
            ;;

        sentinel/report)
            local snode sev_id sev_type sdiag
            snode=$(echo "$raw_json" | jq -r '.params.node_id // "worker"')
            sev_id=$(echo "$raw_json" | jq -r '.params.event_id // empty')
            sev_type=$(echo "$raw_json" | jq -r '.params.event_type // "anomaly"')
            sdiag=$(echo "$raw_json" | jq -r '.params.diagnosis // ""')
            mkdir -p "$SWARM_DIR" 2>/dev/null
            echo "$raw_json" >> "$SWARM_DIR/sentinel_reports.jsonl" 2>/dev/null
            swarm_notify_operator "[SENTINEL:${snode}] Triaged '${sev_type}' (${sev_id}): ${sdiag:0:180}"
            ;;

        sentinel/issue_triage)
            local snode sinum stitle
            snode=$(echo "$raw_json" | jq -r '.params.node_id // "worker"')
            sinum=$(echo "$raw_json" | jq -r '.params.issue_number // 0')
            stitle=$(echo "$raw_json" | jq -r '.params.title // ""')
            mkdir -p "$SWARM_DIR" 2>/dev/null
            echo "$raw_json" >> "$SWARM_DIR/sentinel_reports.jsonl" 2>/dev/null
            swarm_notify_operator "[STAGE-0 TRIAGE:${snode}] Completed pre-remediation brief for Gitea Issue #${sinum} (${stitle})"
            ;;
    esac
}

_swarm_execute_remote_command() {
    local req_id="$1"
    local from_node="$2"
    local cmd="$3"
    local stream_topic="george/node/$from_node/stream"
    local inbox_topic="george/node/$from_node/inbox"

    # Stream starting header
    local chunk_start
    chunk_start=$(swarm_rpc_chunk "$req_id" "[Master: Executing '$cmd' in Slot 1...]\n")
    mqtt_publish "$stream_topic" "$chunk_start"

    # Execute command (slash command or react task)
    local out_tmp
    out_tmp=$(mktemp)
    local exit_code=0

    if [[ "$cmd" == /* ]]; then
        # Slash command dispatch
        (
            export LODGE_NONINTERACTIVE=1
            export ACTIVE_TIER=1
            commands_dispatch "$cmd" "$LODGE_DIR"
        ) > "$out_tmp" 2>&1
        exit_code=$?
    else
        # Natural language prompt via react_run (non-interactive)
        (
            export LODGE_NONINTERACTIVE=1
            export ACTIVE_TIER=1
            react_run "$cmd" "$LODGE_DIR" "${SWARM_MAX_TURNS:-${AGENT_MAX_TURNS:-200}}" 1 "swarm_${req_id}" "default"
        ) > "$out_tmp" 2>&1
        exit_code=$?
    fi

    # Stream output lines
    while IFS= read -r line || [ -n "$line" ]; do
        local chunk
        chunk=$(swarm_rpc_chunk "$req_id" "$line\n")
        mqtt_publish "$stream_topic" "$chunk"
    done < "$out_tmp"
    rm -f "$out_tmp" 2>/dev/null

    # Send completion result
    local res_payload
    res_payload=$(swarm_rpc_resp "$req_id" "{\"exit_code\":$exit_code, \"status\":\"DONE\"}")
    mqtt_publish "$inbox_topic" "$res_payload"
}

# ── Worker Join Mode ─────────────────────────────────────────────────
swarm_join() {
    local broker="${1:-${MQTT_BROKER:-127.0.0.1:1883}}"
    local node_name="${2:-$(hostname -s 2>/dev/null || echo "worker-$RANDOM")}"
    local node_mode="${3:-${SWARM_NODE_MODE:-hybrid}}"
    swarm_init

    mqtt_setup "$broker" 2>/dev/null || true
    if ! mqtt_available; then
        ui_err "mosquitto-clients required for swarm. Install with: sudo apt install mosquitto-clients"
        return 1
    fi

    SWARM_ROLE="worker"
    SWARM_NODE_ID="$node_name"
    SWARM_NODE_MODE="$node_mode"
    swarm_save_config

    # Start Worker background listener and FIFO-MQTT worker bridge
    swarm_start_worker_listener "$node_name" "$broker" "$node_mode"

    # Dynamically detect GPU & loaded model
    local req_id="join-$RANDOM"
    local gpu_info="none"
    local active_model=""
    if [ -f "$LODGE_DIR/lib/sys/remote_node_probe.py" ]; then
        local probe_out
        probe_out=$(python3 "$LODGE_DIR/lib/sys/remote_node_probe.py" 2>/dev/null)
        if [ -n "$probe_out" ]; then
            gpu_info=$(echo "$probe_out" | jq -r '.hardware_summary // "none"' 2>/dev/null)
            active_model=$(echo "$probe_out" | jq -r '.llama_server.active_model_name // ""' 2>/dev/null)
        fi
    fi
    if [ "$gpu_info" = "none" ] || [ -z "$gpu_info" ]; then
        command -v nvidia-smi &>/dev/null && gpu_info=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1)
        [ -z "$gpu_info" ] && command -v rocm-smi &>/dev/null && gpu_info="AMD ROCm GPU"
    fi

    local join_params
    join_params=$(jq -n -c \
        --arg nid "$node_name" \
        --arg host "$(hostname)" \
        --arg tier "${ACTIVE_TIER:-2}" \
        --arg gpu "${gpu_info:-none}" \
        --arg mode "$node_mode" \
        --arg model "$active_model" \
        '{"node_id":$nid, "host":$host, "tier":$tier, "gpu":$gpu, "mode":$mode, "model":$model}')

    local join_msg
    join_msg=$(swarm_rpc_req "$req_id" "node/join" "$join_params")
    mqtt_publish "george/master/inbox" "$join_msg"

    ui_ok "Joined swarm on $broker as '$node_name' (mode=$node_mode)"
    ui_dim "  Master target: george/master/inbox"
    ui_dim "  Run command remotely on master:"
    ui_dim "    /remote-master <cmd>"
    return 0
}

swarm_start_worker_listener() {
    local node_name="$1"
    local broker="${2:-${MQTT_BROKER:-127.0.0.1:1883}}"
    local node_mode="${3:-${SWARM_NODE_MODE:-hybrid}}"

    # Start FIFO-MQTT worker bridge (opens worker_in & worker_out FIFOs + LWT status)
    if declare -f mqtt_fifo_worker_bridge_start &>/dev/null; then
        mqtt_fifo_worker_bridge_start "$node_name" "$broker" "$node_mode"
    fi

    local pid_file="$SWARM_DIR/worker_listener.pid"
    if [ -f "$pid_file" ]; then
        local old_pid
        old_pid=$(cat "$pid_file" 2>/dev/null)
        [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null && return 0
    fi

    (
        trap 'kill $(jobs -p) 2>/dev/null; exit 0' TERM INT EXIT

        # 1. Legacy RPC inbox subscriber (`george/node/$node_name/inbox`)
        (
            while true; do
                _mqtt_build_args
                mosquitto_sub "${_MQTT_ARGS[@]}" -t "george/node/$node_name/inbox" 2>/dev/null | while read -r line; do
                    [ -z "$line" ] && continue
                    _swarm_worker_handle_message "$line"
                done
                sleep 2
            done
        ) &

        # 2. FIFO-backed task consumer: reads from `worker_in` FIFO channel, executes task,
        #    and writes result to `worker_out` FIFO channel (which grants 1 credit back to Master).
        (
            while ipc_channel_is_open "worker_in"; do
                local frame=""
                if frame=$(ipc_recv "worker_in" 3 "" "" 1 2>/dev/null); then
                    [ -z "$frame" ] && continue
                    _swarm_worker_handle_fifo_frame "$frame"
                fi
            done
        ) &

        wait
    ) </dev/null >/dev/null 2>&1 &
    local listener_pid=$!
    disown "$listener_pid" 2>/dev/null || true
    echo "$listener_pid" > "$pid_file"
}

_swarm_worker_handle_fifo_frame() {
    local frame="$1"
    local fuuid cmd branch sync_repo
    fuuid=$(printf '%s' "$frame" | jq -r '.uuid // empty' 2>/dev/null)
    cmd=$(printf '%s' "$frame" | jq -r '.payload.command // .payload.text // empty' 2>/dev/null)
    branch=$(printf '%s' "$frame" | jq -r '.payload.branch // empty' 2>/dev/null)
    sync_repo=$(printf '%s' "$frame" | jq -r '.payload.sync_repo // "0"' 2>/dev/null)
    [ -z "$cmd" ] && return 0

    _mqtt_bridge_parse_broker "${MQTT_BROKER:-127.0.0.1:1883}"

    # Mark worker BUSY on MQTT status topic while executing in Slot 1
    local busy_msg
    busy_msg=$(jq -nc --arg id "$SWARM_NODE_ID" --arg u "$fuuid" --arg h "$(hostname)" \
        '{node_id:$id, status:"BUSY", active_task:$u, host:$h}')
    mosquitto_pub -h "$_MB_HOST" -p "$_MB_PORT" \
        -t "george/swarm/nodes/${SWARM_NODE_ID}/status" -r -q 1 \
        -m "$busy_msg" 2>/dev/null || true

    # Optional git sync before running task
    if [ "$sync_repo" = "1" ] && git -C "$LODGE_DIR" rev-parse --is-inside-work-tree &>/dev/null; then
        git -C "$LODGE_DIR" fetch --all -q 2>/dev/null || true
    fi

    local work_dir="$LODGE_DIR"
    local wt_dir=""
    if [ -n "$branch" ] && git -C "$LODGE_DIR" rev-parse --is-inside-work-tree &>/dev/null; then
        wt_dir="$LODGE_DIR/.george/workspaces/swarm_${fuuid}"
        mkdir -p "$(dirname "$wt_dir")" 2>/dev/null
        if git -C "$LODGE_DIR" worktree add -q -B "$branch" "$wt_dir" 2>/dev/null; then
            work_dir="$wt_dir"
        fi
    fi

    # Stream start chunk to Master
    local chunk_start
    chunk_start=$(swarm_rpc_chunk "$fuuid" "[Worker $SWARM_NODE_ID: Executing '$cmd'...]\n")
    mqtt_publish "george/master/stream" "$chunk_start" 2>/dev/null || true

    local start_ms end_ms elapsed_ms
    start_ms=$(date +%s%3N 2>/dev/null || date +%s)
    local out_tmp
    out_tmp=$(mktemp)
    local exit_code=0
    (
        export LODGE_NONINTERACTIVE=1
        export LLAMA_CPP_URL="${LLAMA_CPP_URL:-http://127.0.0.1:8080}"
        cd "$work_dir" && bash -c "$cmd"
    ) > "$out_tmp" 2>&1
    exit_code=$?
    end_ms=$(date +%s%3N 2>/dev/null || date +%s)
    elapsed_ms=$((end_ms - start_ms))

    # Stream output lines to Master stream topic
    while IFS= read -r line || [ -n "$line" ]; do
        local chunk
        chunk=$(swarm_rpc_chunk "$fuuid" "$line\n")
        mqtt_publish "george/master/stream" "$chunk" 2>/dev/null || true
    done < "$out_tmp"

    local out_text
    out_text=$(head -c 32768 "$out_tmp" 2>/dev/null)
    rm -f "$out_tmp" 2>/dev/null

    if [ -n "$wt_dir" ] && [ -d "$wt_dir" ]; then
        git -C "$LODGE_DIR" worktree remove --force "$wt_dir" 2>/dev/null || rm -rf "$wt_dir"
        git -C "$LODGE_DIR" worktree prune 2>/dev/null || true
    fi

    # Build result JSON and write to `worker_out` FIFO channel (pumped to george/swarm/results/<id>)
    local res_json
    res_json=$(jq -nc \
        --arg node "$SWARM_NODE_ID" \
        --arg uuid "$fuuid" \
        --arg cmd "$cmd" \
        --arg out "$out_text" \
        --argjson ec "$exit_code" \
        --argjson ms "$elapsed_ms" \
        '{node:$node, uuid:$uuid, command:$cmd, exit_code:$ec, elapsed_ms:$ms, status:"DONE", output:$out}')
    ipc_send "worker_out" "RESULT" "$res_json" "$fuuid" 10 >/dev/null 2>&1 || true

    # Restore worker status to ONLINE
    local online_msg
    online_msg=$(jq -nc --arg id "$SWARM_NODE_ID" --arg m "${SWARM_NODE_MODE:-hybrid}" --arg h "$(hostname)" \
        '{node_id:$id, status:"ONLINE", mode:$m, host:$h}')
    mosquitto_pub -h "$_MB_HOST" -p "$_MB_PORT" \
        -t "george/swarm/nodes/${SWARM_NODE_ID}/status" -r -q 1 \
        -m "$online_msg" 2>/dev/null || true
}

_swarm_worker_handle_message() {
    local raw_json="$1"
    local method req_id
    method=$(echo "$raw_json" | jq -r '.method // empty' 2>/dev/null)
    req_id=$(echo "$raw_json" | jq -r '.id // empty' 2>/dev/null)

    case "$method" in
        task/spawn)
            local cmd task_branch
            cmd=$(echo "$raw_json" | jq -r '.params.command // empty')
            task_branch=$(echo "$raw_json" | jq -r '.params.branch // empty')
            [ -z "$cmd" ] && return

            # Route through local worker_in FIFO if open so credit flow control is respected
            if ipc_channel_is_open "worker_in"; then
                local task_body
                task_body=$(jq -nc --arg c "$cmd" --arg b "$task_branch" '{command:$c, branch:$b}')
                ipc_send "worker_in" "TASK" "$task_body" "$req_id" 10 >/dev/null 2>&1 && return
            fi
            _swarm_worker_execute_delegated "$req_id" "$cmd" "$task_branch" &
            ;;
    esac
}

_swarm_worker_execute_delegated() {
    local req_id="$1"
    local cmd="$2"
    local branch="${3:-}"
    local stream_topic="george/master/stream"
    local inbox_topic="george/master/inbox"

    local work_dir="$LODGE_DIR"
    local wt_dir=""
    if [ -n "$branch" ] && git -C "$LODGE_DIR" rev-parse --is-inside-work-tree &>/dev/null; then
        wt_dir="$LODGE_DIR/.george/workspaces/swarm_${req_id}"
        mkdir -p "$(dirname "$wt_dir")" 2>/dev/null
        if git -C "$LODGE_DIR" worktree add -q -b "$branch" "$wt_dir" 2>/dev/null; then
            work_dir="$wt_dir"
        fi
    fi

    # Stream initial ack
    local chunk_start
    chunk_start=$(swarm_rpc_chunk "$req_id" "[Worker $SWARM_NODE_ID: Running '$cmd'...]\n")
    mqtt_publish "$stream_topic" "$chunk_start"

    # Execute
    local out_tmp
    out_tmp=$(mktemp)
    local exit_code=0
    (
        export LODGE_NONINTERACTIVE=1
        cd "$work_dir" && bash -c "$cmd"
    ) > "$out_tmp" 2>&1
    exit_code=$?

    # Stream output
    while IFS= read -r line || [ -n "$line" ]; do
        local chunk
        chunk=$(swarm_rpc_chunk "$req_id" "$line\n")
        mqtt_publish "$stream_topic" "$chunk"
    done < "$out_tmp"
    rm -f "$out_tmp" 2>/dev/null

    # Clean worktree if used
    if [ -n "$wt_dir" ] && [ -d "$wt_dir" ]; then
        git -C "$LODGE_DIR" worktree remove --force "$wt_dir" 2>/dev/null || rm -rf "$wt_dir"
        git -C "$LODGE_DIR" worktree prune 2>/dev/null || true
    fi

    # Return result
    local res_payload
    res_payload=$(swarm_rpc_resp "$req_id" "{\"node\":\"$SWARM_NODE_ID\", \"exit_code\":$exit_code, \"status\":\"DONE\"}")
    mqtt_publish "$inbox_topic" "$res_payload"
}

# ── Remote-Master Proxy (Worker -> Master) ───────────────────────────
swarm_remote_exec() {
    local cmd="$1"
    swarm_init

    if [ "$SWARM_ROLE" != "worker" ]; then
        ui_warn "Not currently configured as a worker node. Run: /swarm join <broker>"
        return 1
    fi

    local req_id="rexec-$RANDOM-$(date +%s)"
    local stream_topic="george/node/$SWARM_NODE_ID/stream"
    local inbox_topic="george/node/$SWARM_NODE_ID/inbox"

    local exec_params
    exec_params=$(jq -n -c \
        --arg from "$SWARM_NODE_ID" \
        --arg c "$cmd" \
        '{"from":$from, "command":$c}')

    local exec_msg
    exec_msg=$(swarm_rpc_req "$req_id" "repl/exec" "$exec_params")

    ui_dim "Routing '$cmd' to Master node via MQTT..."

    # Launch subscriber on stream and inbox topics synchronously until completion
    _mqtt_build_args

    # Publish request to Master inbox
    mqtt_publish "george/master/inbox" "$exec_msg"

    # Listen to stream chunks and final completion frame
    local timeout=90
    local start_ts
    start_ts=$(date +%s)

    mosquitto_sub "${_MQTT_ARGS[@]}" -t "$stream_topic" -t "$inbox_topic" 2>/dev/null | while read -r line; do
        [ -z "$line" ] && continue
        local method msg_id
        method=$(echo "$line" | jq -r '.method // empty' 2>/dev/null)
        msg_id=$(echo "$line" | jq -r '.id // empty' 2>/dev/null)

        if [ "$msg_id" = "$req_id" ]; then
            if [ "$method" = "repl/chunk" ]; then
                local txt
                txt=$(echo "$line" | jq -r '.params.text // empty')
                printf "%b" "$txt"
            elif echo "$line" | jq -e '.result' >/dev/null 2>&1; then
                local code
                code=$(echo "$line" | jq -r '.result.exit_code // 0')
                if [ "$code" -eq 0 ]; then
                    ui_ok "Remote execution complete (exit 0)."
                else
                    ui_warn "Remote execution completed with exit $code."
                fi
                break
            fi
        fi

        local now
        now=$(date +%s)
        if [ $((now - start_ts)) -gt "$timeout" ]; then
            ui_err "Remote-master execution timed out (${timeout}s)."
            break
        fi
    done
}

# ── Master Task Delegation via FIFO-Backed MQTT Bridge ───────────────
swarm_delegate() {
    local target_node="$1"
    local cmd="$2"
    local timeout="${3:-180}"
    swarm_init

    if [ "$SWARM_ROLE" != "master" ]; then
        # Auto-initialize master role if local broker is reachable
        swarm_host "${MQTT_BROKER:-127.0.0.1:1883}" >/dev/null 2>&1 || {
            ui_err "Task delegation is only supported from the Master node."
            return 1
        }
    fi

    # Check node in registry
    local node_entry
    node_entry=$(jq -c --arg n "$target_node" '.[] | select(.id == $n)' "$SWARM_REGISTRY" 2>/dev/null | head -1)
    if [ -z "$node_entry" ]; then
        ui_err "Worker node '$target_node' not found in swarm registry. Run /swarm status"
        return 1
    fi

    local node_mode
    node_mode=$(echo "$node_entry" | jq -r '.mode // "hybrid"')
    if [ "$node_mode" = "inference" ]; then
        ui_err "Node '$target_node' is configured in pure 'inference' mode (no repo/task worker)."
        return 1
    fi

    local task_json
    task_json=$(jq -nc --arg c "$cmd" '{command:$c}')

    ui_dim "Delegating '$cmd' to $target_node via FIFO-MQTT bridge (1-slot credit flow control)..."
    local res_frame
    if res_frame=$(mqtt_fifo_dispatch_task "$target_node" "$task_json" "$timeout"); then
        local out_txt exit_code elapsed_ms
        out_txt=$(printf '%s' "$res_frame" | jq -r '.payload.output // empty' 2>/dev/null)
        exit_code=$(printf '%s' "$res_frame" | jq -r '.payload.exit_code // 0' 2>/dev/null)
        elapsed_ms=$(printf '%s' "$res_frame" | jq -r '.payload.elapsed_ms // 0' 2>/dev/null)
        [ -n "$out_txt" ] && printf "%s\n" "$out_txt"
        if [ "${exit_code:-0}" -eq 0 ]; then
            ui_ok "Delegated task complete on $target_node (exit 0, ${elapsed_ms}ms)."
            return 0
        else
            ui_warn "Delegated task completed on $target_node with exit $exit_code (${elapsed_ms}ms)."
            return "$exit_code"
        fi
    else
        ui_err "Delegated task to $target_node timed out or failed."
        return 1
    fi
}

# ── Remote Node Enrollment (Master -> Remote SSH Node) ───────────────
# Enrolls a remote SSH node into the Blue Lodge architecture in one of three modes:
#   - inference : Pure OpenAI/Ollama inference endpoint (no repo clone or MQTT worker)
#   - worker    : Clones/syncs ~/blue-lodge and starts the FIFO-MQTT worker daemon
#   - hybrid    : Both Tier inference endpoint AND FIFO-MQTT worker daemon (Default)
# Usage: swarm_enroll_remote [ssh_target] [jump_host] [node_name] [mode] [tier]
swarm_enroll_remote() {
    local target="${1:-$REMOTE_SSH_TARGET}"
    local jump="${2:-$REMOTE_JUMP_HOST}"
    local node_name="${3:-}"
    local mode="${4:-${REMOTE_NODE_MODE:-hybrid}}"
    local tier="${5:-${REMOTE_NODE_TIER:-2}}"

    [ -z "$target" ] && { ui_err "Usage: /swarm enroll <user@host> [jump_host] [node_name] [inference|worker|hybrid]"; return 1; }
    case "$mode" in
        inference|worker|hybrid) ;;
        *) ui_err "Invalid mode '$mode'. Must be: inference, worker, or hybrid."; return 1 ;;
    esac

    REMOTE_SSH_TARGET="$target"
    [ -n "$jump" ] && [ "$jump" != "-" ] && REMOTE_JUMP_HOST="$jump"
    REMOTE_NODE_MODE="$mode"
    REMOTE_NODE_TIER="$tier"
    [ -n "$node_name" ] && REMOTE_NODE_NAME="$node_name"
    _remote_save_config

    # 1. Ensure Master swarm host is active on local Mosquitto broker
    swarm_init
    if [ "$SWARM_ROLE" != "master" ]; then
        swarm_host "${MQTT_BROKER:-127.0.0.1:1883}" >/dev/null 2>&1 || true
    else
        swarm_start_master_listener 1
    fi

    # 2. Establish bidirectional SSH tunnel (-L inference, -R 1883 MQTT, -R 3088 Gitea)
    ui_info "Establishing bidirectional SSH tunnel to $target${REMOTE_JUMP_HOST:+ (via $REMOTE_JUMP_HOST)}..."
    if ! remote_connect "$target"; then
        ui_err "Failed to establish SSH tunnel to $target"
        return 1
    fi

    # 3. Discover remote hardware & models
    local disc
    disc=$(remote_discover_node "$target" "$REMOTE_JUMP_HOST" 2>/dev/null)
    local rhost rgpu rmodel
    rhost=$(echo "$disc" | jq -r '.hostname // "remote-node"' 2>/dev/null)
    rgpu=$(echo "$disc" | jq -r '.hardware_summary // "none"' 2>/dev/null)
    rmodel=$(echo "$disc" | jq -r '.llama_server.active_model_name // ""' 2>/dev/null)
    [ -z "$node_name" ] && node_name="${REMOTE_NODE_NAME:-$rhost}"
    REMOTE_NODE_NAME="$node_name"
    _remote_save_config

    if [ "$mode" = "inference" ]; then
        # Record in swarm registry as inference-only node
        local ts
        ts=$(date '+%Y-%m-%d %H:%M:%S')
        local tmp_reg="${SWARM_REGISTRY}.tmp.$$"
        jq --arg id "$node_name" --arg h "$rhost" --arg t "$tier" --arg g "$rgpu" \
           --arg mod "$rmodel" --arg ts "$ts" '
            (map(select(.id != $id))) + [{
                id:$id, role:"worker", mode:"inference", host:$h, tier:$t,
                gpu:$g, model:$mod, fifo_channel:null, status:"ONLINE", updated_at:$ts
            }]
        ' "$SWARM_REGISTRY" > "$tmp_reg" 2>/dev/null && mv "$tmp_reg" "$SWARM_REGISTRY"
        ui_ok "Enrolled '$node_name' ($rhost) in pure INFERENCE mode (Tier $tier: $rmodel on $rgpu)"
        return 0
    fi

    # 4. Sync ~/blue-lodge repository to remote worker over SSH / reverse Gitea tunnel
    ui_info "Synchronizing ~/blue-lodge repository to $node_name ($target)..."
    local bundle_file
    bundle_file=$(mktemp "${TMPDIR:-/tmp}/blue-lodge-sync.XXXXXX.bundle")
    git -C "$LODGE_DIR" bundle create "$bundle_file" HEAD main 2>/dev/null || \
        git -C "$LODGE_DIR" bundle create "$bundle_file" HEAD 2>/dev/null

    local scp_args=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -P "${REMOTE_SSH_PORT:-22}")
    [ -f "$REMOTE_SSH_KEY" ] && scp_args+=(-i "$REMOTE_SSH_KEY")
    [ -n "${REMOTE_JUMP_HOST:-}" ] && [ "$REMOTE_JUMP_HOST" != "$target" ] && scp_args+=(-J "$REMOTE_JUMP_HOST")

    scp "${scp_args[@]}" "$bundle_file" "${target}:/tmp/blue-lodge-sync.bundle" >/dev/null 2>&1
    rm -f "$bundle_file" 2>/dev/null

    # Also sync the latest uncommitted worker runtime scripts (fifo_ipc.sh, mqtt_fifo_bridge.sh, swarm.sh, remote_node_probe.py)
    _remote_exec "
set -e
if [ ! -d ~/blue-lodge/.git ]; then
    rm -rf ~/blue-lodge
    git clone -q /tmp/blue-lodge-sync.bundle ~/blue-lodge 2>/dev/null || true
    cd ~/blue-lodge
    git checkout -B main 2>/dev/null || true
else
    cd ~/blue-lodge
    git fetch -q /tmp/blue-lodge-sync.bundle HEAD:refs/remotes/origin/master_sync 2>/dev/null || true
    git reset --hard refs/remotes/origin/master_sync 2>/dev/null || true
fi
git -C ~/blue-lodge remote set-url origin http://127.0.0.1:3088/george/blue-lodge.git 2>/dev/null || \
    git -C ~/blue-lodge remote add origin http://127.0.0.1:3088/george/blue-lodge.git 2>/dev/null || true
rm -f /tmp/blue-lodge-sync.bundle
    mkdir -p ~/blue-lodge/lib/ipc ~/blue-lodge/lib/agents ~/blue-lodge/lib/sys ~/blue-lodge/lib/comms ~/blue-lodge/commands
" >/dev/null 2>&1

    scp "${scp_args[@]}" \
        "$LODGE_DIR/lib/ipc/fifo_ipc.sh" \
        "$LODGE_DIR/lib/ipc/mqtt_fifo_bridge.sh" \
        "${target}:~/blue-lodge/lib/ipc/" >/dev/null 2>&1
    scp "${scp_args[@]}" \
        "$LODGE_DIR/lib/comms/mqtt.sh" \
        "${target}:~/blue-lodge/lib/comms/" >/dev/null 2>&1
    scp "${scp_args[@]}" \
        "$LODGE_DIR/lib/agents/swarm.sh" \
        "$LODGE_DIR/lib/agents/remote_sentinel.sh" \
        "${target}:~/blue-lodge/lib/agents/" >/dev/null 2>&1
    scp "${scp_args[@]}" \
        "$LODGE_DIR/lib/sys/remote_node_probe.py" \
        "$LODGE_DIR/lib/sys/remote.sh" \
        "${target}:~/blue-lodge/lib/sys/" >/dev/null 2>&1
    scp "${scp_args[@]}" \
        "$LODGE_DIR/commands/swarm.sh" \
        "${target}:~/blue-lodge/commands/" >/dev/null 2>&1

    # 5. Record worker in Master SWARM_REGISTRY and start Master-side FIFO-MQTT bridge
    local fchan
    fchan=$(_mqtt_bridge_chan_id "$node_name" "node")
    local ts
    ts=$(date '+%Y-%m-%d %H:%M:%S')
    local tmp_reg="${SWARM_REGISTRY}.tmp.$$"
    jq --arg id "$node_name" --arg h "$rhost" --arg t "$tier" --arg g "$rgpu" \
       --arg m "$mode" --arg mod "$rmodel" --arg fc "$fchan" --arg ts "$ts" '
        (map(select(.id != $id))) + [{
            id:$id, role:"worker", mode:$m, host:$h, tier:$t,
            gpu:$g, model:$mod, fifo_channel:$fc, status:"ONLINE", updated_at:$ts
        }]
    ' "$SWARM_REGISTRY" > "$tmp_reg" 2>/dev/null && mv "$tmp_reg" "$SWARM_REGISTRY"

    mqtt_fifo_master_bridge_stop "$node_name" --keep-channels >/dev/null 2>&1 || true
    mqtt_fifo_master_bridge_start "$node_name" "${MQTT_BROKER:-127.0.0.1:1883}" 1

    # 6. Configure and start Worker daemon + Autonomous Sentinel on remote node (connecting to 127.0.0.1:1883 reverse tunnel)
    ui_info "Starting FIFO-MQTT worker daemon & Autonomous Sentinel on $node_name (mode=$mode)..."
    _remote_exec "
export PATH=\"\$HOME/.local/bin:\$PATH\"
export LD_LIBRARY_PATH=\"\$HOME/.local/lib/mosquitto\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}\"
export LODGE_DIR=\"\$HOME/blue-lodge\"
export GEORGE_DIR=\"\$HOME/blue-lodge/.george\"
export MQTT_BROKER=\"127.0.0.1:1883\"
export REMOTE_SENTINEL_NODE_ID=\"${node_name}\"
cd ~/blue-lodge
source lib/agents/swarm.sh
source lib/agents/remote_sentinel.sh 2>/dev/null || true
remote_sentinel_stop >/dev/null 2>&1 || true
swarm_leave >/dev/null 2>&1 || true
killall -9 mosquitto_sub 2>/dev/null || true
sleep 0.5
swarm_join \"127.0.0.1:1883\" \"${node_name}\" \"${mode}\"
remote_sentinel_start >/dev/null 2>&1 || true
" || {
        ui_err "Failed to start worker listener on $node_name"
        return 1
    }

    sleep 1
    ipc_flow_resume "$fchan" >/dev/null 2>&1 || true
    ipc_flow_unstick "$fchan" >/dev/null 2>&1 || true
    ui_ok "Remote node '$node_name' enrolled in '${mode}' mode and linked via FIFO-MQTT mesh!"
    return 0
}

# ── Status & Cluster Management ──────────────────────────────────────
swarm_status() {
    swarm_init
    ui_header "Blue Lodge Multi-Node Swarm"
    printf "  Cluster:   %s\n" "$SWARM_CLUSTER_ID"
    printf "  Role:      %s\n" "$SWARM_ROLE"
    printf "  Node ID:   %s\n" "$SWARM_NODE_ID"
    printf "  Broker:    %s\n" "${MQTT_BROKER:-127.0.0.1:1883}"
    local pol="Auto (Slot 1)"
    [ "${SWARM_REQUIRE_APPROVAL:-0}" -eq 1 ] && pol="Manual Approval Gate"
    printf "  Policy:    %s\n\n" "$pol"

    ui_step "Registered Nodes:"
    if [ -f "$SWARM_REGISTRY" ] && [ -s "$SWARM_REGISTRY" ]; then
        jq -r '.[] | "  - [\(.role | ascii_upcase):\(.mode // "hybrid")] \(.id) @ \(.host) (Tier \(.tier // "1"), GPU: \(.gpu // "none")\(.model | if . and . != "" then ", Model: " + . else "" end)\(.fifo_channel | if . and . != "" then ", FIFO: " + . else "" end)) — \(.status)"' "$SWARM_REGISTRY" 2>/dev/null || echo "  (none)"
    else
        echo "  (none)"
    fi

    # Show FIFO channel flow control telemetry for worker channels
    local wchans
    wchans=$(jq -r '.[] | select(.fifo_channel != null and .fifo_channel != "") | .fifo_channel' "$SWARM_REGISTRY" 2>/dev/null)
    if [ -n "$wchans" ]; then
        printf "\n"
        ui_step "FIFO-MQTT Flow Control Channels:"
        local wc
        for wc in $wchans; do
            if ipc_channel_is_open "$wc"; then
                local st_json cred win bp qd
                st_json=$(ipc_status "$wc" 2>/dev/null)
                cred=$(echo "$st_json" | jq -r '.credits // 0')
                win=$(echo "$st_json" | jq -r '.window_size // 1')
                bp=$(echo "$st_json" | jq -r '.backpressure // false')
                qd=$(echo "$st_json" | jq -r '.queue_depth // 0')
                printf "  - %-20s credits=%s/%s  backpressure=%-5s  queued=%s\n" "$wc" "$cred" "$win" "$bp" "$qd"
            else
                printf "  - %-20s CLOSED\n" "$wc"
            fi
        done
    fi

    if [ "${SWARM_REQUIRE_APPROVAL:-0}" -eq 1 ] && [ -f "$SWARM_QUEUE_FILE" ]; then
        local pending
        pending=$(jq -r '.[] | select(.status == "PENDING_APPROVAL") | "  - [REQ \(.id)] from \(.from): \(.command) (\(.timestamp))"' "$SWARM_QUEUE_FILE" 2>/dev/null)
        if [ -n "$pending" ]; then
            printf "\n"
            ui_step "Pending Approval Queue:"
            echo "$pending"
            ui_dim "  Approve with: /swarm approve <id>"
        fi
    fi
}

swarm_policy() {
    local mode="$1"
    swarm_init
    case "$mode" in
        auto|autonomous)
            SWARM_REQUIRE_APPROVAL=0
            swarm_save_config
            ui_ok "Swarm execution policy: Autonomous (Slot 1)"
            ;;
        manual|gate|approve)
            SWARM_REQUIRE_APPROVAL=1
            swarm_save_config
            ui_ok "Swarm execution policy: Manual Operator Approval Gate"
            ;;
        *)
            ui_info "Usage: /swarm policy [auto|manual]"
            ;;
    esac
}

swarm_approve() {
    local req_id="$1"
    swarm_init
    [ -z "$req_id" ] && { ui_err "Usage: /swarm approve <id>"; return 1; }

    local req_entry
    req_entry=$(jq -r --arg id "$req_id" '.[] | select(.id == $id and .status == "PENDING_APPROVAL")' "$SWARM_QUEUE_FILE" 2>/dev/null)
    if [ -z "$req_entry" ]; then
        ui_err "Pending request '$req_id' not found in queue."
        return 1
    fi

    local from_node cmd
    from_node=$(echo "$req_entry" | jq -r '.from')
    cmd=$(echo "$req_entry" | jq -r '.command')

    # Update queue status
    local tmp_q="${SWARM_QUEUE_FILE}.tmp.$$"
    jq --arg id "$req_id" 'map(if .id == $id then .status = "APPROVED" else . end)' \
        "$SWARM_QUEUE_FILE" > "$tmp_q" 2>/dev/null && mv "$tmp_q" "$SWARM_QUEUE_FILE"

    ui_ok "Approved request '$req_id' from $from_node: '$cmd'"
    _swarm_execute_remote_command "$req_id" "$from_node" "$cmd" &
}

swarm_reject() {
    local req_id="$1"
    swarm_init
    [ -z "$req_id" ] && { ui_err "Usage: /swarm reject <id>"; return 1; }

    local req_entry
    req_entry=$(jq -r --arg id "$req_id" '.[] | select(.id == $id and .status == "PENDING_APPROVAL")' "$SWARM_QUEUE_FILE" 2>/dev/null)
    [ -z "$req_entry" ] && { ui_err "Pending request '$req_id' not found."; return 1; }

    local from_node
    from_node=$(echo "$req_entry" | jq -r '.from')

    local tmp_q="${SWARM_QUEUE_FILE}.tmp.$$"
    jq --arg id "$req_id" 'map(if .id == $id then .status = "REJECTED" else . end)' \
        "$SWARM_QUEUE_FILE" > "$tmp_q" 2>/dev/null && mv "$tmp_q" "$SWARM_QUEUE_FILE"

    # Send rejection error to worker
    local err_payload
    err_payload=$(swarm_rpc_err "$req_id" 403 "Request rejected by Master operator.")
    mqtt_publish "george/node/$from_node/inbox" "$err_payload"

    ui_ok "Rejected request '$req_id'."
}

swarm_leave() {
    swarm_init
    if [ "$SWARM_ROLE" = "worker" ]; then
        local leave_msg
        leave_msg=$(swarm_rpc_req "leave-$RANDOM" "node/leave" "{\"node_id\":\"$SWARM_NODE_ID\"}")
        mqtt_publish "george/master/inbox" "$leave_msg" 2>/dev/null || true
        if declare -f mqtt_fifo_worker_bridge_stop &>/dev/null; then
            mqtt_fifo_worker_bridge_stop "$SWARM_NODE_ID" "${MQTT_BROKER:-127.0.0.1:1883}"
        fi
    fi

    # Kill background listeners
    for pid_file in "$SWARM_DIR"/master_listener.pid "$SWARM_DIR"/worker_listener.pid; do
        if [ -f "$pid_file" ]; then
            local lpid
            lpid=$(cat "$pid_file" 2>/dev/null)
            if [ -n "$lpid" ]; then
                pkill -TERM -P "$lpid" 2>/dev/null || true
                kill "$lpid" 2>/dev/null || true
            fi
            rm -f "$pid_file" 2>/dev/null
        fi
    done

    SWARM_ROLE="none"
    swarm_save_config
    swarm_peer_leave >/dev/null 2>&1 || true
    ui_ok "Swarm node '$SWARM_NODE_ID' disconnected and listeners stopped."
}

# ── Sovereign Peer Swarm v2 (HMAC-SHA256 + mTLS + Recruit Cooldown + Standby) ──
_swarm_proto_py() {
    if [ -x "${LODGE_DIR}/.venv/bin/python" ]; then
        printf '%s' "${LODGE_DIR}/.venv/bin/python"
    else
        printf '%s' "python3"
    fi
}

_swarm_publish_signed() {
    local topic="$1"
    local json_body="$2"
    local retain="${3:-0}"
    local _py signed
    _py=$(_swarm_proto_py)
    signed=$(GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_protocol.py" sign --json "$json_body" 2>/dev/null) || return 1
    if declare -f _mqtt_build_args &>/dev/null && command -v mosquitto_pub &>/dev/null; then
        _mqtt_build_args
        local -a _pargs=("${_MQTT_ARGS[@]}" -t "$topic" -q 1 -m "$signed")
        [ "$retain" = "1" ] && _pargs+=(-r)
        mosquitto_pub "${_pargs[@]}" >/dev/null 2>&1 || true
    fi
}

swarm_peer_host() {
    local cluster_id="${1:-blue-lodge}"
    local broker="${2:-${MQTT_BROKER:-127.0.0.1:1883}}"
    local transport="${3:-hybrid}"
    local tls_mode="${4:-none}"
    local policy="${5:-ask_operator}"
    local _py
    _py=$(_swarm_proto_py)
    GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_protocol.py" host \
        --cluster-id "$cluster_id" --broker "$broker" \
        --transport "$transport" --tls-mode "$tls_mode" --recruit-policy "$policy"
}

swarm_peer_invite() {
    local ttl="${1:-900}"
    local broker="${2:-}"
    local _py
    _py=$(_swarm_proto_py)
    local -a _args=("$_py" "$LODGE_DIR/lib/agents/swarm_protocol.py" invite --ttl "$ttl")
    [ -n "$broker" ] && _args+=(--broker "$broker")
    GEORGE_DIR="$GEORGE_DIR" "${_args[@]}"
}

swarm_peer_join() {
    local invite_or_broker="${1:-}"
    local cluster_id="${2:-}"
    local psk="${3:-}"
    local _py
    _py=$(_swarm_proto_py)
    if [[ "$invite_or_broker" == lodge-swarm-v1:* ]]; then
        GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_protocol.py" join --invite "$invite_or_broker"
    else
        GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_protocol.py" join \
            --broker "$invite_or_broker" --cluster-id "${cluster_id:-blue-lodge}" --psk "$psk"
    fi
}

swarm_peer_recruit() {
    local target_node="$1"
    local reason="${2:-Operator requested swarm collaboration}"
    local timeout_s="${3:-120}"
    [ -z "$target_node" ] && { ui_err "Usage: swarm_peer_recruit <target_node> [reason] [timeout_sec]"; return 1; }
    local _py st cluster broker transport tls_mode node_id
    _py=$(_swarm_proto_py)
    st=$(GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_protocol.py" status 2>/dev/null)
    cluster=$(printf '%s' "$st" | jq -r '.state.cluster_id // empty')
    broker=$(printf '%s' "$st" | jq -r '.state.broker // empty')
    transport=$(printf '%s' "$st" | jq -r '.state.transport // "hybrid"')
    tls_mode=$(printf '%s' "$st" | jq -r '.state.tls_mode // "none"')
    node_id=$(printf '%s' "$st" | jq -r '.state.node_id // "lodge-node"')
    [ -z "$cluster" ] && { ui_err "Not hosting/joined to a swarm cluster"; return 1; }
    local req_json
    req_json=$(jq -nc \
        --arg from "$node_id" --arg to "$target_node" --arg cl "$cluster" \
        --arg br "$broker" --arg rsn "$reason" --arg tr "$transport" \
        --arg tls "$tls_mode" --argjson tout "$timeout_s" \
        '{type:"recruit",from_node:$from,target_node:$to,cluster_id:$cl,broker:$br,reason:$rsn,transport:$tr,tls_mode:$tls,timeout_sec:$tout}')
    _swarm_publish_signed "lodge/swarm/${cluster}/recruit/${target_node}" "$req_json" 0
    printf '%s\n' "$req_json"
}

swarm_peer_recruits() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" recruits
}

swarm_peer_accept_recruit() {
    local req_id="$1"
    [ -z "$req_id" ] && { ui_err "Usage: swarm_peer_accept_recruit <request_id>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" recruit-accept --request-id "$req_id"
}

swarm_peer_deny_recruit() {
    local req_id="$1"
    local reason="${2:-operator_denied}"
    [ -z "$req_id" ] && { ui_err "Usage: swarm_peer_deny_recruit <request_id> [reason]"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" recruit-deny --request-id "$req_id" --reason "$reason"
}

swarm_peer_clear_cooldown() {
    local from_node="$1"
    [ -z "$from_node" ] && { ui_err "Usage: swarm_peer_clear_cooldown <from_node>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" recruit-clear-cooldown --from-node "$from_node"
}

swarm_peer_standby() {
    local reason="${1:-operator}"
    local _py
    _py=$(_swarm_proto_py)
    local out
    out=$(GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_protocol.py" standby --reason "$reason")
    # Put local shared endpoint slots in STANDBY as well
    if [ -f "$LODGE_DIR/lib/ipc/lease_manager.py" ]; then
        local _eps
        _eps=$(GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/core/endpoints_store.py" show 2>/dev/null | jq -r '.endpoints | to_entries[] | select(.value.kind == "local_managed") | .key' 2>/dev/null || true)
        local _eid
        for _eid in $_eps; do
            GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/ipc/lease_manager.py" standby --endpoint "$_eid" --reason "$reason" >/dev/null 2>&1 || true
        done
    fi
    printf '%s\n' "$out"
}

swarm_peer_resume() {
    local _py
    _py=$(_swarm_proto_py)
    local out
    out=$(GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_protocol.py" resume)
    if [ -f "$LODGE_DIR/lib/ipc/lease_manager.py" ]; then
        local _eps
        _eps=$(GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/core/endpoints_store.py" show 2>/dev/null | jq -r '.endpoints | to_entries[] | select(.value.kind == "local_managed") | .key' 2>/dev/null || true)
        local _eid
        for _eid in $_eps; do
            GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/ipc/lease_manager.py" resume --endpoint "$_eid" >/dev/null 2>&1 || true
        done
    fi
    printf '%s\n' "$out"
}

swarm_peer_leave() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" leave
}

swarm_peer_status() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" status
}

# ── Sovereign Swarm Control-Plane & Agent-Mesh Daemon Helpers ─────────
swarm_daemon_start() {
    local cluster_id="${1:-}"
    local broker="${2:-}"
    local _py pid_file log_file
    _py=$(_swarm_proto_py)
    mkdir -p "$GEORGE_DIR/swarm"
    pid_file="$GEORGE_DIR/swarm/daemon.pid"
    log_file="$GEORGE_DIR/swarm/daemon.log"
    if [ -f "$pid_file" ]; then
        local old_pid
        old_pid=$(cat "$pid_file" 2>/dev/null || true)
        if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
            ui_ok "Swarm control-plane daemon already running (pid=$old_pid)"
            return 0
        fi
    fi
    local -a _args=("$_py" "$LODGE_DIR/lib/agents/swarm_daemon.py" serve)
    [ -n "$cluster_id" ] && _args+=(--cluster-id "$cluster_id")
    [ -n "$broker" ] && _args+=(--broker "$broker")
    GEORGE_DIR="$GEORGE_DIR" LODGE_DIR="$LODGE_DIR" nohup "${_args[@]}" >> "$log_file" 2>&1 </dev/null &
    local dpid=$!
    echo "$dpid" > "$pid_file"
    ui_ok "Started swarm control-plane & agent-mesh daemon (pid=$dpid, log=$log_file)"
}

swarm_daemon_stop() {
    local pid_file="$GEORGE_DIR/swarm/daemon.pid"
    if [ -f "$pid_file" ]; then
        local dpid
        dpid=$(cat "$pid_file" 2>/dev/null || true)
        if [ -n "$dpid" ]; then
            pkill -TERM -P "$dpid" 2>/dev/null || true
            kill -TERM "$dpid" 2>/dev/null || true
        fi
        rm -f "$pid_file"
        ui_ok "Stopped swarm control-plane daemon"
    else
        ui_dim "Swarm control-plane daemon not running"
    fi
}

swarm_daemon_status() {
    local pid_file="$GEORGE_DIR/swarm/daemon.pid"
    if [ -f "$pid_file" ]; then
        local dpid
        dpid=$(cat "$pid_file" 2>/dev/null || true)
        if [ -n "$dpid" ] && kill -0 "$dpid" 2>/dev/null; then
            echo "RUNNING pid=$dpid"
            return 0
        fi
    fi
    echo "STOPPED"
    return 1
}

swarm_ping() {
    local target="$1"
    local wait_s="${2:-5}"
    [ -z "$target" ] && { ui_err "Usage: /swarm ping <node_id> [wait_sec]"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" ping --target "$target" --wait "$wait_s"
}

swarm_announce() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" announce
}

swarm_chat_send() {
    local msg="$1"
    local to_node="${2:-}"
    local agent="${3:-antigravity}"
    [ -z "$msg" ] && { ui_err "Usage: /swarm chat <message>"; return 1; }
    local -a _args=("$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" chat-send --message "$msg" --agent "$agent")
    [ -n "$to_node" ] && _args+=(--to "$to_node")
    GEORGE_DIR="$GEORGE_DIR" "${_args[@]}"
}

swarm_chat_inbox() {
    local limit="${1:-20}"
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" chat-inbox --limit "$limit"
}

# ── Swarm v2.3 Dual-Ring, Blended Ranking & Automated Swarm CA Helpers ───────
swarm_ca_init() {
    local cn="${1:-BlueLodge-Swarm-Root-CA}"
    local _py
    _py=$(_swarm_proto_py)
    GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_ca.py" init-ca --cn "$cn" && \
    GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_ca.py" issue-broker && \
    GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_ca.py" write-mosquitto-config
}

swarm_ca_status() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_ca.py" status
}

swarm_ca_revoke() {
    local target="$1"
    [ -z "$target" ] && { ui_err "Usage: /swarm ca-revoke <node_id>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_ca.py" revoke --node-id "$target"
}

swarm_csr_enroll() {
    local invite_tok="$1"
    [ -z "$invite_tok" ] && { ui_err "Usage: /swarm enroll <lodge-swarm-v1:...>"; return 1; }
    printf '{"invite":"%s"}' "$invite_tok" | \
        GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" join --stdin
}

swarm_rings() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" rings
}

swarm_ranks() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_protocol.py" ranks
}

# ── Swarm v2.4 Autonomous Peer Dialogue Helpers ──────────────────────────────
swarm_dialogue_config() {
    local sub="${1:-show}"
    shift 2>/dev/null || true
    local _py
    _py=$(_swarm_proto_py)
    case "$sub" in
        reset)
            GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-config --reset
            ;;
        set)
            local -a _args=("$_py" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-config)
            local _kv
            for _kv in "$@"; do
                [ -n "$_kv" ] && _args+=(--set "$_kv")
            done
            GEORGE_DIR="$GEORGE_DIR" "${_args[@]}"
            ;;
        show|"")
            GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-config
            ;;
        *)
            if [[ "$sub" == *=* ]]; then
                local -a _args=("$_py" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-config --set "$sub")
                local _kv
                for _kv in "$@"; do
                    [ -n "$_kv" ] && _args+=(--set "$_kv")
                done
                GEORGE_DIR="$GEORGE_DIR" "${_args[@]}"
            else
                ui_err "Usage: /swarm dialogue config [show | set KEY=VAL ... | reset]"
                return 1
            fi
            ;;
    esac
}

swarm_dialogue_threads() {
    local arg1="${1:-20}"
    local _py
    _py=$(_swarm_proto_py)
    if [[ "$arg1" =~ ^[0-9]+$ ]]; then
        GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-threads --limit "$arg1"
    else
        GEORGE_DIR="$GEORGE_DIR" "$_py" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-threads --thread-id "$arg1"
    fi
}

swarm_dialogue_sweep() {
    local flag="${1:-}"
    local -a _args=("$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-sweep)
    [ "$flag" = "--force" ] || [ "$flag" = "force" ] && _args+=(--force)
    GEORGE_DIR="$GEORGE_DIR" "${_args[@]}"
}

swarm_dialogue_checkin() {
    local peer="${1:-auto}"
    local flag="${2:-}"
    local -a _args=("$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-checkin --peer "$peer")
    [ "$flag" = "--force" ] || [ "$flag" = "force" ] && _args+=(--force)
    GEORGE_DIR="$GEORGE_DIR" "${_args[@]}"
}

swarm_dialogue_close() {
    local tid="$1"
    [ -z "$tid" ] && { ui_err "Usage: /swarm dialogue close <thread_id>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-close --thread-id "$tid"
}

swarm_dialogue_mute() {
    local tid="$1"
    [ -z "$tid" ] && { ui_err "Usage: /swarm dialogue mute <thread_id>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-mute --thread-id "$tid"
}

swarm_dialogue_approve() {
    local tid="$1"
    [ -z "$tid" ] && { ui_err "Usage: /swarm dialogue approve <thread_id>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" dialogue-approve-memory --thread-id "$tid"
}

# ── Idle Living & William James Curiosity Engine Controls ────────────────────
swarm_curiosity_status() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-status
}

swarm_curiosity_queue() {
    local limit="${1:-20}"
    [[ "$limit" =~ ^[0-9]+$ ]] || limit=20
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-queue --limit "$limit"
}

swarm_curiosity_mine() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-mine
}

swarm_curiosity_seed() {
    local topic="$1"
    local tpl="${2:-hypothesis_debate}"
    local peer="${3:-auto}"
    [ -z "$topic" ] && { ui_err "Usage: /swarm curiosity seed <topic>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-seed \
        --topic="$topic" --template "$tpl" --peer "$peer"
}

swarm_curiosity_run() {
    local flag="${1:-}"
    local peer="${2:-auto}"
    local -a _args=("$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-run --peer "$peer")
    [ "$flag" = "--force" ] || [ "$flag" = "force" ] && _args+=(--force)
    GEORGE_DIR="$GEORGE_DIR" "${_args[@]}"
}

swarm_curiosity_profile() {
    local prof="$1"
    [ -z "$prof" ] && { ui_err "Usage: /swarm curiosity profile <rhythmic|high_activity|balanced_shift|circadian|off>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-profile --profile "$prof"
}

swarm_curiosity_pause() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-pause
}

swarm_curiosity_resume() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-resume
}

swarm_curiosity_traces() {
    local limit="${1:-20}"
    [[ "$limit" =~ ^[0-9]+$ ]] || limit=20
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" curiosity-traces --limit "$limit"
}

swarm_curiosity_pace() {
    local -a args=(curiosity-pace)
    local tok k v
    for tok in "$@"; do
        case "$tok" in
            reset|--reset) args+=(--reset) ;;
            interval=*|interval_sec=*) args+=(--interval-sec "${tok#*=}") ;;
            dwell=*|dwell_sec=*) args+=(--dwell-sec "${tok#*=}") ;;
            budget=*|daily_budget=*) args+=(--daily-budget "${tok#*=}") ;;
            sweep=*|sweep_sec=*) args+=(--sweep-sec "${tok#*=}") ;;
            cooldown=*|wake_cooldown=*) args+=(--wake-cooldown-sec "${tok#*=}") ;;
            checkin=*|checkin_sec=*) args+=(--checkin-sec "${tok#*=}") ;;
        esac
    done
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" "${args[@]}"
}

swarm_proposals_list() {
    local status="${1:-all}" limit="${2:-30}"
    [[ "$limit" =~ ^[0-9]+$ ]] || limit=30
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" proposals-list --status "$status" --limit "$limit"
}

swarm_proposals_show() {
    local key="$1"
    [ -z "$key" ] && { ui_err "Usage: /swarm proposals show <SP-XXXXXX>"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" proposals-show --key "$key"
}

swarm_proposals_accept() {
    local key="$1" worker="${2:-}" model="${3:-}"
    [ -z "$key" ] && { ui_err "Usage: /swarm proposals accept <SP-XXXXXX> [lodge|agy|auto] [agy_model]"; return 1; }
    local -a args=(proposals-accept --key "$key" --approved-by "cli")
    [ -n "$worker" ] && args+=(--worker "$worker")
    [ -n "$model" ] && args+=(--model "$model")
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" "${args[@]}"
}

swarm_proposals_reject() {
    local key="$1"; shift || true
    local reason="${*:-Rejected via CLI}"
    [ -z "$key" ] && { ui_err "Usage: /swarm proposals reject <SP-XXXXXX> [reason]"; return 1; }
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" proposals-reject --key "$key" --reason "$reason" --rejected-by "cli"
}

swarm_proposals_config() {
    local -a args=(proposals-config)
    local tok
    for tok in "$@"; do
        if [ "$tok" = "reset" ] || [ "$tok" = "--reset" ]; then
            args+=(--reset)
        elif [[ "$tok" == *=* ]]; then
            args+=(--set "$tok")
        fi
    done
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" "${args[@]}"
}

swarm_offload_status() {
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" offload-status
}

swarm_offload_config() {
    local -a args=(offload-config)
    local tok
    for tok in "$@"; do
        if [ "$tok" = "reset" ] || [ "$tok" = "--reset" ]; then
            args+=(--reset)
        elif [[ "$tok" == *=* ]]; then
            args+=(--set "$tok")
        fi
    done
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" "${args[@]}"
}

swarm_offload_enqueue() {
    local wclass="${1:-web_research}" caps="${2:-web_search}"
    shift 2 2>/dev/null || true
    local obj="$*"
    [ -z "$obj" ] && { ui_err "Usage: /swarm offload enqueue <class> <caps_csv> <objective>"; return 1; }
    local -a args=(offload-enqueue --workload-class "$wclass" --objective "$obj")
    [ -n "$caps" ] && [ "$caps" != "-" ] && args+=(--require-cap "$caps")
    GEORGE_DIR="$GEORGE_DIR" "$(_swarm_proto_py)" "$LODGE_DIR/lib/agents/swarm_daemon.py" "${args[@]}"
}

# ── Non-Blocking Post-Merge Swarm Fleet Auto-Sync ────────────────────────────
# Triggered after a verified PR merge into `develop`. Runs detached in the background
# so an offline or WIP-dirty peer NEVER stalls a PR merge:
# 1) Mirrors local `develop` -> `origin/develop` (FF-only, never --force) if ahead.
# 2) Dispatches zero-touch `task-code-sync --peer all --branch develop` over mTLS MQTT.
#    Peers with dirty tracked WIP safely decline (`dirty_working_tree`) on their side.
# Disable anytime with SWARM_AUTO_SYNC_ON_MERGE=0.
swarm_auto_sync_fleet_async() {
    local branch="${1:-develop}"
    local reason="${2:-pr_merge}"
    [ "${SWARM_AUTO_SYNC_ON_MERGE:-1}" = "0" ] && return 0
    [ "$branch" = "develop" ] || return 0

    local gdir="${GEORGE_DIR:-$LODGE_DIR/.george}"
    local state_f="$gdir/swarm/state.json"
    [ -f "$state_f" ] || return 0
    local role
    role=$(jq -r '.role // "solo"' "$state_f" 2>/dev/null || echo "solo")
    [ "$role" = "solo" ] || [ "$role" = "standby" ] && return 0

    local log_f="$gdir/swarm/auto_sync.log"
    local py_bin
    py_bin=$(_swarm_proto_py)
    local daemon_py="${SWARM_AUTO_SYNC_DAEMON_PY:-$LODGE_DIR/lib/agents/swarm_daemon.py}"
    [ -f "$daemon_py" ] || return 0

    mkdir -p "$gdir/swarm" 2>/dev/null || true
    (
        _ts=$(date '+%Y-%m-%d %H:%M:%S')
        echo "[$_ts] [AUTO-SYNC] Triggered (reason=$reason branch=$branch)" >> "$log_f"
        if [ "${SWARM_AUTO_SYNC_SKIP_GIT_PUSH:-0}" != "1" ]; then
            # Reconcile local develop, active ecotype/<node>, gitea, and origin in lockstep first
            # so peer commits on origin/develop never cause a non-fast-forward push rejection.
            declare -f pr_sync_develop_remotes &>/dev/null || source "$LODGE_DIR/lib/agents/pr.sh" 2>/dev/null || true
            if declare -f pr_sync_develop_remotes &>/dev/null; then
                pr_sync_develop_remotes "$LODGE_DIR" >> "$log_f" 2>&1 || true
            fi
            if git -C "$LODGE_DIR" remote get-url origin >/dev/null 2>&1; then
                _loc=$(git -C "$LODGE_DIR" rev-parse "refs/heads/$branch" 2>/dev/null || true)
                _rem=$(git -C "$LODGE_DIR" rev-parse "refs/remotes/origin/$branch" 2>/dev/null || true)
                if [ -n "$_loc" ] && [ "$_loc" != "$_rem" ]; then
                    if ! git -C "$LODGE_DIR" push --no-verify origin "$branch" >> "$log_f" 2>&1; then
                        echo "[$_ts] [AUTO-SYNC] WARN: origin/$branch push failed; skipping remote peer code_sync" >> "$log_f"
                        exit 0
                    fi
                fi
            fi
        fi
        _res=$(GEORGE_DIR="$gdir" "$py_bin" "$daemon_py" task-code-sync --peer all --remote origin --branch "$branch" --wait 45 2>&1)
        echo "[$_ts] [AUTO-SYNC] Result: $_res" >> "$log_f"
        if printf '%s' "$_res" | jq -e 'any(.results[]?; .web_rebuild_recommended == true)' >/dev/null 2>&1; then
            _peers=$(printf '%s' "$_res" | jq -r '[.results[]? | select(.web_rebuild_recommended == true) | (.executor // .peer)] | join(",")' 2>/dev/null)
            echo "[$_ts] [AUTO-SYNC] NOTICE: web Rust/UI changed — george-web rebuild recommended on peer(s): ${_peers}" >> "$log_f"
        fi
    ) </dev/null >/dev/null 2>&1 &
    return 0
}
