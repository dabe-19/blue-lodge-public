#!/bin/bash
# DESC: Multi-node MQTT Swarm & FIFO-Backed Remote Worker Delegation (/swarm status|delegate|enroll)
# ── George: /swarm Command Suite ─────────────────────────────────────
# Manages multi-node MQTT swarm membership, topology, delegation, and policy.

source "${LODGE_DIR:-$HOME/blue-lodge}/lib/agents/swarm.sh" 2>/dev/null || true

_cmd_swarm() {
    local args="$1"
    local subcmd
    subcmd=$(echo "$args" | awk '{print $1}')
    local rest
    rest=$(echo "$args" | sed 's/^[^ ]* *//')
    [ "$rest" = "$subcmd" ] && rest=""

    case "$subcmd" in
        host|master)
            if [[ "$rest" == *" "* ]] || [ -n "$rest" ]; then
                local _cid _brk _tr _tls _pol
                _cid=$(echo "$rest" | awk '{print $1}')
                _brk=$(echo "$rest" | awk '{print $2}')
                _tr=$(echo "$rest" | awk '{print $3}')
                _tls=$(echo "$rest" | awk '{print $4}')
                _pol=$(echo "$rest" | awk '{print $5}')
                if [[ "$_cid" == *:* ]] && [ -z "$_brk" ]; then
                    swarm_host "$_cid"
                else
                    swarm_peer_host "${_cid:-blue-lodge}" "${_brk:-${MQTT_BROKER:-127.0.0.1:1883}}" "${_tr:-hybrid}" "${_tls:-none}" "${_pol:-ask_operator}"
                fi
            else
                swarm_host "$rest"
            fi
            ;;
        invite)
            local _ttl _brk
            _ttl=$(echo "$rest" | awk '{print $1}')
            _brk=$(echo "$rest" | awk '{print $2}')
            swarm_peer_invite "${_ttl:-900}" "${_brk:-}"
            ;;
        join|worker)
            local arg1 arg2 arg3
            arg1=$(echo "$rest" | awk '{print $1}')
            arg2=$(echo "$rest" | awk '{print $2}')
            arg3=$(echo "$rest" | awk '{print $3}')
            if [[ "$arg1" == lodge-swarm-v1:* ]]; then
                swarm_peer_join "$arg1"
            else
                swarm_join "$arg1" "$arg2" "$arg3"
            fi
            ;;
        recruit)
            local _tn _tout _rsn
            _tn=$(echo "$rest" | awk '{print $1}')
            _tout=$(echo "$rest" | awk '{print $2}')
            if [[ "$_tout" =~ ^[0-9]+$ ]]; then
                _rsn=$(echo "$rest" | cut -d' ' -f3-)
                [ "$_rsn" = "$_tout" ] && _rsn=""
            else
                _tout="120"
                _rsn=$(echo "$rest" | cut -d' ' -f2-)
                [ "$_rsn" = "$_tn" ] && _rsn=""
            fi
            swarm_peer_recruit "$_tn" "${_rsn:-Operator requested swarm collaboration}" "$_tout"
            ;;
        recruits)
            swarm_peer_recruits
            ;;
        accept)
            swarm_peer_accept_recruit "$(echo "$rest" | awk '{print $1}')"
            ;;
        deny)
            local _rid _rsn
            _rid=$(echo "$rest" | awk '{print $1}')
            _rsn=$(echo "$rest" | cut -d' ' -f2-)
            [ "$_rsn" = "$_rid" ] && _rsn="operator_denied"
            swarm_peer_deny_recruit "$_rid" "$_rsn"
            ;;
        clear-cooldown)
            swarm_peer_clear_cooldown "$(echo "$rest" | awk '{print $1}')"
            ;;
        standby)
            swarm_peer_standby "${rest:-operator}"
            ;;
        resume)
            swarm_peer_resume
            ;;
        peer-status)
            swarm_peer_status
            ;;
        daemon)
            local _dact _dcid _dbrk
            _dact=$(echo "$rest" | awk '{print $1}')
            _dcid=$(echo "$rest" | awk '{print $2}')
            _dbrk=$(echo "$rest" | awk '{print $3}')
            case "${_dact:-status}" in
                start)  swarm_daemon_start "$_dcid" "$_dbrk" ;;
                stop)   swarm_daemon_stop ;;
                status) swarm_daemon_status ;;
                *) ui_err "Usage: /swarm daemon <start|stop|status> [cluster_id] [broker]" ;;
            esac
            ;;
        ping)
            swarm_ping "$(echo "$rest" | awk '{print $1}')" "$(echo "$rest" | awk '{print $2}')"
            ;;
        announce)
            swarm_announce
            ;;
        chat)
            swarm_chat_send "$rest" "" "operator"
            ;;
        dm)
            local _to _msg
            _to=$(echo "$rest" | awk '{print $1}')
            _msg=$(echo "$rest" | cut -d' ' -f2-)
            [ "$_msg" = "$_to" ] && _msg=""
            swarm_chat_send "$_msg" "$_to" "operator"
            ;;
        inbox)
            swarm_chat_inbox "${rest:-20}"
            ;;
        dialogue)
            local _dsub _drest
            _dsub=$(echo "$rest" | awk '{print $1}')
            _drest=$(echo "$rest" | sed 's/^[^ ]* *//')
            [ "$_drest" = "$_dsub" ] && _drest=""
            case "${_dsub:-threads}" in
                config)
                    # shellcheck disable=SC2086
                    swarm_dialogue_config $_drest
                    ;;
                threads|list)
                    swarm_dialogue_threads "${_drest:-20}"
                    ;;
                show|view)
                    [ -z "$_drest" ] && { ui_err "Usage: /swarm dialogue show <thread_id>"; return 1; }
                    swarm_dialogue_threads "$(echo "$_drest" | awk '{print $1}')"
                    ;;
                sweep)
                    swarm_dialogue_sweep "$(echo "$_drest" | awk '{print $1}')"
                    ;;
                checkin)
                    swarm_dialogue_checkin "$(echo "$_drest" | awk '{print $1}')" "$(echo "$_drest" | awk '{print $2}')"
                    ;;
                close)
                    swarm_dialogue_close "$(echo "$_drest" | awk '{print $1}')"
                    ;;
                mute)
                    swarm_dialogue_mute "$(echo "$_drest" | awk '{print $1}')"
                    ;;
                approve|approve-memory)
                    swarm_dialogue_approve "$(echo "$_drest" | awk '{print $1}')"
                    ;;
                *)
                    ui_info "Autonomous Swarm Dialogue Controls (v2.4)"
                    ui_dim "  /swarm dialogue config [show | set KEY=VAL ... | reset]"
                    ui_dim "  /swarm dialogue threads [limit]"
                    ui_dim "  /swarm dialogue show <thread_id>"
                    ui_dim "  /swarm dialogue sweep [--force]"
                    ui_dim "  /swarm dialogue checkin [peer|auto] [--force]"
                    ui_dim "  /swarm dialogue close <thread_id>"
                    ui_dim "  /swarm dialogue mute <thread_id>"
                    ui_dim "  /swarm dialogue approve <thread_id>"
                    ;;
            esac
            ;;
        curiosity)
            local _csub _crest
            _csub=$(echo "$rest" | awk '{print $1}')
            _crest=$(echo "$rest" | sed 's/^[^ ]* *//')
            [ "$_crest" = "$_csub" ] && _crest=""
            case "${_csub:-status}" in
                status|info)
                    swarm_curiosity_status
                    ;;
                queue|list)
                    swarm_curiosity_queue "${_crest:-20}"
                    ;;
                mine)
                    swarm_curiosity_mine
                    ;;
                seed)
                    [ -z "$_crest" ] && { ui_err "Usage: /swarm curiosity seed <topic>"; return 1; }
                    swarm_curiosity_seed "$_crest"
                    ;;
                run)
                    local _a1 _a2
                    _a1=$(echo "$_crest" | awk '{print $1}')
                    _a2=$(echo "$_crest" | awk '{print $2}')
                    if [ "$_a1" = "--force" ] || [ "$_a1" = "force" ]; then
                        swarm_curiosity_run "--force" "${_a2:-auto}"
                    else
                        swarm_curiosity_run "${_a2:-}" "${_a1:-auto}"
                    fi
                    ;;
                profile)
                    swarm_curiosity_profile "$(echo "$_crest" | awk '{print $1}')"
                    ;;
                pause)
                    swarm_curiosity_pause
                    ;;
                resume)
                    swarm_curiosity_resume
                    ;;
                traces)
                    swarm_curiosity_traces "${_crest:-20}"
                    ;;
                pace|freq|frequency)
                    # shellcheck disable=SC2086
                    swarm_curiosity_pace $_crest
                    ;;
                *)
                    ui_info "Idle Living & William James Curiosity Engine"
                    ui_dim "  /swarm curiosity status                                        — Show active profile, GPU idle, budget & queue"
                    ui_dim "  /swarm curiosity profile <rhythmic|high_activity|balanced_shift|circadian|off>"
                    ui_dim "  /swarm curiosity pace [interval=S dwell=S budget=N sweep=S cooldown=S checkin=S | reset]"
                    ui_dim "  /swarm curiosity queue [limit]                                 — Inspect pending curiosity sparks & history"
                    ui_dim "  /swarm curiosity mine                                          — Mine recall.db fringe, ops deltas & domain signals"
                    ui_dim "  /swarm curiosity seed <topic>                                  — Inject top-priority operator curiosity spark"
                    ui_dim "  /swarm curiosity run [--force] [peer|auto]                     — Trigger one peer-first (or solo) curiosity cycle"
                    ui_dim "  /swarm curiosity pause | resume                                — Pause or resume idle curiosity scheduler"
                    ui_dim "  /swarm curiosity traces [limit]                                — List grounded LoRA dream traces"
                    ;;
            esac
            ;;
        proposals|proposal)
            local _psub _prest
            _psub=$(echo "$rest" | awk '{print $1}')
            _prest=$(echo "$rest" | sed 's/^[^ ]* *//')
            [ "$_prest" = "$_psub" ] && _prest=""
            case "${_psub:-list}" in
                list|pending|all)
                    local _pf="${_psub}"
                    [ "$_pf" = "list" ] && _pf="${_prest:-all}"
                    [ "$_pf" = "pending" ] && _pf="pending_approval"
                    swarm_proposals_list "$_pf"
                    ;;
                show)
                    swarm_proposals_show "$(echo "$_prest" | awk '{print $1}')"
                    ;;
                accept|approve)
                    local _pk _pw _p2 _p3
                    _pk=$(echo "$_prest" | awk '{print $1}')
                    _p2=$(echo "$_prest" | awk '{print $2}')
                    _p3=$(echo "$_prest" | awk '{print $3}')
                    _pw="$_p2"
                    [ "$_p2" = "--worker" ] && _pw="$_p3"
                    swarm_proposals_accept "$_pk" "$_pw"
                    ;;
                reject|deny)
                    local _pk _pr
                    _pk=$(echo "$_prest" | awk '{print $1}')
                    _pr=$(echo "$_prest" | sed 's/^[^ ]* *//')
                    [ "$_pr" = "$_pk" ] && _pr=""
                    swarm_proposals_reject "$_pk" "$_pr"
                    ;;
                auto)
                    local _av
                    _av=$(echo "$_prest" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')
                    case "$_av" in
                        on|true|1|enable) swarm_proposals_config "auto_remediate_tier_a=true" ;;
                        off|false|0|disable) swarm_proposals_config "auto_remediate_tier_a=false" ;;
                        *) ui_err "Usage: /swarm proposals auto <on|off>"; return 1 ;;
                    esac
                    ;;
                worker)
                    local _wv
                    _wv=$(echo "$_prest" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')
                    case "$_wv" in
                        lodge|agy|auto) swarm_proposals_config "default_worker_backend=${_wv}" ;;
                        *) ui_err "Usage: /swarm proposals worker <lodge|agy|auto>"; return 1 ;;
                    esac
                    ;;
                config)
                    # shellcheck disable=SC2086
                    swarm_proposals_config $_prest
                    ;;
                *)
                    ui_info "Swarm Proposals & Tier A/B Remediation"
                    ui_dim "  /swarm proposals [list|pending|all]                            — List arbitrated proposals & AGY guardrails"
                    ui_dim "  /swarm proposals show <SP-XXXXXX>                              — Inspect proposal details & repro proof"
                    ui_dim "  /swarm proposals accept <SP-XXXXXX> [--worker lodge|agy|auto]  — Approve & launch remediation loop"
                    ui_dim "  /swarm proposals reject <SP-XXXXXX> [reason]                   — Reject proposal & close Gitea issue"
                    ui_dim "  /swarm proposals auto <on|off>                                 — Toggle Tier A autonomous remediation"
                    ui_dim "  /swarm proposals worker <lodge|agy|auto>                       — Set default remediation worker backend"
                    ui_dim "  /swarm proposals config [KEY=VAL ... | reset]                  — Tune AGY/Tier A guardrails"
                    ;;
            esac
            ;;
        offload)
            local _osub _orest
            _osub=$(echo "$rest" | awk '{print $1}')
            _orest=$(echo "$rest" | sed 's/^[^ ]* *//')
            [ "$_orest" = "$_osub" ] && _orest=""
            case "${_osub:-status}" in
                status|matrix)
                    swarm_offload_status
                    ;;
                helper)
                    local _hv
                    _hv=$(echo "$_orest" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')
                    case "$_hv" in
                        on|true|1|enable) swarm_offload_config "idle_helper_enabled=true" ;;
                        off|false|0|disable) swarm_offload_config "idle_helper_enabled=false" ;;
                        *) ui_err "Usage: /swarm offload helper <on|off>"; return 1 ;;
                    esac
                    ;;
                dispatch)
                    local _dv
                    _dv=$(echo "$_orest" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')
                    case "$_dv" in
                        on|true|1|enable) swarm_offload_config "offload_enabled=true" ;;
                        off|false|0|disable) swarm_offload_config "offload_enabled=false" ;;
                        *) ui_err "Usage: /swarm offload dispatch <on|off>"; return 1 ;;
                    esac
                    ;;
                crons)
                    local _cv
                    _cv=$(echo "$_orest" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')
                    case "$_cv" in
                        on|true|1|enable) swarm_offload_config "cron_offload_enabled=true" ;;
                        off|false|0|disable) swarm_offload_config "cron_offload_enabled=false" ;;
                        *) ui_err "Usage: /swarm offload crons <on|off>"; return 1 ;;
                    esac
                    ;;
                enqueue)
                    local _ocls _ocaps _oobj
                    _ocls=$(echo "$_orest" | awk '{print $1}')
                    _ocaps=$(echo "$_orest" | awk '{print $2}')
                    _oobj=$(echo "$_orest" | cut -d' ' -f3-)
                    [ -z "$_ocls" ] || [ -z "$_oobj" ] && { ui_err "Usage: /swarm offload enqueue <class> <caps_csv|-> <objective>"; return 1; }
                    swarm_offload_enqueue "$_ocls" "$_ocaps" "$_oobj"
                    ;;
                config)
                    # shellcheck disable=SC2086
                    swarm_offload_config $_orest
                    ;;
                *)
                    ui_info "Active Idle Peer Offload & Fleet Capability Matrix"
                    ui_dim "  /swarm offload [status|matrix]                                 — Show Fleet Capability Matrix & idle helper states"
                    ui_dim "  /swarm offload helper <on|off>                                 — Volunteer this node's idle GPU for peer work"
                    ui_dim "  /swarm offload dispatch <on|off>                               — Allow offloading stateless work to idle peers"
                    ui_dim "  /swarm offload crons <on|off>                                  — Toggle stateless cron offload canary"
                    ui_dim "  /swarm offload enqueue <class> <caps|-> <objective>            — Queue stateless task for idle work-stealing"
                    ui_dim "  /swarm offload config [KEY=VAL ... | reset]                    — Tune offload quotas, dwell & allowed classes"
                    ;;
            esac
            ;;
        ca-init)
            swarm_ca_init "${rest:-BlueLodge-Swarm-Root-CA}"
            ;;
        ca-status)
            swarm_ca_status
            ;;
        ca-revoke)
            swarm_ca_revoke "$(echo "$rest" | awk '{print $1}')"
            ;;
        rings)
            swarm_rings
            ;;
        ranks)
            swarm_ranks
            ;;
        enroll)
            local target jump node_name mode tier
            target=$(echo "$rest" | awk '{print $1}')
            if [[ "$target" == lodge-swarm-v1:* ]]; then
                swarm_csr_enroll "$target"
            else
                jump=$(echo "$rest" | awk '{print $2}')
                node_name=$(echo "$rest" | awk '{print $3}')
                mode=$(echo "$rest" | awk '{print $4}')
                tier=$(echo "$rest" | awk '{print $5}')
                swarm_enroll_remote "$target" "$jump" "$node_name" "$mode" "$tier"
            fi
            ;;
        status|list|info)
            swarm_status
            ;;
        delegate|run)
            local target_node cmd
            target_node=$(echo "$rest" | awk '{print $1}')
            cmd=$(echo "$rest" | sed 's/^[^ ]* *//')
            [ "$cmd" = "$target_node" ] && cmd=""
            if [ -z "$target_node" ] || [ -z "$cmd" ]; then
                ui_err "Usage: /swarm delegate <node_name> <command>"
                return 1
            fi
            swarm_delegate "$target_node" "$cmd"
            ;;
        policy)
            swarm_policy "$rest"
            ;;
        approve)
            swarm_approve "$rest"
            ;;
        reject)
            swarm_reject "$rest"
            ;;
        triage)
            local target_node issue_num
            target_node=$(echo "$rest" | awk '{print $1}')
            issue_num=$(echo "$rest" | awk '{print $2}')
            if [[ "$target_node" =~ ^[0-9]+$ ]] && [ -z "$issue_num" ]; then
                issue_num="$target_node"
                [ -f "$LODGE_DIR/lib/core/endpoints.sh" ] && source "$LODGE_DIR/lib/core/endpoints.sh" 2>/dev/null || true
                target_node="${REMOTE_NODE_NAME:-${TIER2_NAME:-}}"
                if [ -z "$target_node" ] && [ -f "${GEORGE_DIR:-$LODGE_DIR/.george}/swarm/nodes.json" ]; then
                    target_node=$(jq -r '.[0].node_id // empty' "${GEORGE_DIR:-$LODGE_DIR/.george}/swarm/nodes.json" 2>/dev/null || true)
                fi
                target_node="${target_node:-tier-2}"
            fi
            if [ -z "$issue_num" ]; then
                ui_err "Usage: /swarm triage [node_name] <gitea_issue_number>"
                return 1
            fi
            local gtoken=""
            for gf in "${GEORGE_DIR:-$LODGE_DIR/.george}/gitea.conf" "${GEORGE_DIR:-$LODGE_DIR/.george}/secrets.env"; do
                if [ -f "$gf" ]; then
                    gtoken=$(grep -E '^GITEA_TOKEN=' "$gf" 2>/dev/null | head -1 | cut -d= -f2- | tr -d "\"'")
                    [ -n "$gtoken" ] && break
                fi
            done
            swarm_delegate "$target_node" "bash -c 'source ~/blue-lodge/lib/agents/remote_sentinel.sh && remote_sentinel_triage_issue ${issue_num} ${gtoken}'"
            ;;
        sentinel)
            local sfile="${GEORGE_DIR:-$LODGE_DIR/.george}/swarm/sentinel_reports.jsonl"
            ui_header "Secondary Node Sentinel & Stage-0 Triage Reports"
            if [ -f "$sfile" ] && [ -s "$sfile" ]; then
                tail -n 10 "$sfile" | jq -r '"  [\(.params.timestamp // "now")] [\(.method)] node=\(.params.node_id // "worker") event=\(.params.event_type // ("issue #" + (.params.issue_number|tostring))) -> \((.params.diagnosis // .params.brief // "") | gsub("\n"; " ") | .[0:160])"' 2>/dev/null || tail -n 10 "$sfile"
            else
                ui_dim "  (no sentinel reports recorded yet)"
            fi
            ;;
        leave|disconnect|stop)
            swarm_leave
            ;;
        ""|help)
            ui_info "Blue Lodge Multi-Node MQTT Swarm"
            ui_dim "  /swarm host [broker:port]          — Start master node listener"
            ui_dim "  /swarm ca-init [ca_cn]             — Initialize Automated Swarm CA, broker cert & :8883 mTLS config"
            ui_dim "  /swarm ca-status                   — Show Swarm Root CA SHA-256 pin & issued/revoked certs"
            ui_dim "  /swarm ca-revoke <node_id>         — Revoke a node cert, update CRL + Mosquitto ACL"
            ui_dim "  /swarm rings                       — Show Dual-Ring Topology (own_ring + foreign memberships[K=8])"
            ui_dim "  /swarm ranks                       — Show Blended Tier+Latency Dense Ranks (1..N) & 8B+2B addresses"
            ui_dim "  /swarm enroll <lodge-swarm-v1:...> — CSR mTLS enrollment (private key never leaves node)"
            ui_dim "  /swarm enroll <user@host> [jump] [name] [mode] — Enroll remote SSH node (inference|worker|hybrid)"
            ui_dim "  /swarm join <broker:port> [name]   — Join cluster as a worker node"
            ui_dim "  /swarm status                      — Show connected nodes, GPU vitals, FIFO credits & queue"
            ui_dim "  /swarm delegate <node> <command>   — Delegate task/test execution via FIFO-MQTT bridge"
            ui_dim "  /swarm triage [node] <issue_num>   — Dispatch Stage-0 Gitea Issue Triage to secondary GPU node"
            ui_dim "  /swarm sentinel                    — View recent remote Sentinel & Stage-0 Triage reports"
            ui_dim "  /swarm policy [auto|manual]        — Toggle autonomous Slot 1 execution vs gate"
            ui_dim "  /swarm approve <req_id>            — Approve a queued worker command"
            ui_dim "  /swarm reject <req_id>             — Reject a queued worker command"
            ui_dim "  /swarm dialogue <config|threads|show|sweep|checkin|close|mute|approve> — Autonomous peer dialogue controls"
            ui_dim "  /swarm curiosity <status|profile|queue|mine|seed|run|pause|resume|traces> — Idle Living & William James Curiosity Engine"
            ui_dim "  /swarm leave                       — Disconnect node from swarm"
            ui_dim ""
            ui_dim "Remote command proxy shortcut:"
            ui_dim "  /remote-master <cmd>               — Run command directly on Master node"
            ;;
    esac
}

cmd_swarm() {
    _cmd_swarm "$@"
}

cmd_swarm_delegate() {
    local args="$1"
    _cmd_swarm "delegate $args"
}

if declare -f commands_register &>/dev/null; then
    commands_register "swarm" "Multi-node MQTT Swarm & FIFO Worker Delegation (/swarm status|delegate|enroll)" "cmd_swarm"
    commands_register "swarm_delegate" "Delegate a command or task to a remote worker node via 1-slot FIFO-MQTT bridge" "cmd_swarm_delegate"
fi

