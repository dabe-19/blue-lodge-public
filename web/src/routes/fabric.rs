//! Multi-Endpoint Registry, Experiment Lab, Sovereign Swarm Lifecycle (Recruit
//! Timeout + Fibonacci Cooldown + mTLS), and Bounded-Peer Priority FIFO Leases.
//!
//! Security posture:
//! - Strictly argv-only subprocess invocation (`python3` stdlib engines); zero shell strings.
//! - Strict allowlist validation on every ID, URL, secret key name, policy, and path.
//! - `Cache-Control: no-store` on all registry, swarm, recruit, and lease responses.
//! - Secrets live exclusively in `.george/keys.conf` (mode 0600); write-only save passes
//!   values via stdin (never argv) and secret-ref listing returns key names only.

use axum::{
    extract::{Path, State},
    http::{header, HeaderMap, HeaderValue, StatusCode},
    response::{IntoResponse, Response},
    Json,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::AsyncWriteExt;

use crate::routes::status::is_http_url;
use crate::state::AppState;

// ── Strict Allowlist Validators ─────────────────────────────────────────────

pub fn valid_id(s: &str) -> bool {
    let s = s.trim();
    !s.is_empty()
        && s.len() <= 64
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

pub fn valid_request_id(s: &str) -> bool {
    let s = s.trim();
    !s.is_empty()
        && s.len() <= 96
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

pub fn valid_secret_ref(s: &str) -> bool {
    let s = s.trim();
    s.len() >= 2
        && s.len() <= 64
        && s.chars().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_')
}

pub fn valid_compute_class(s: &str) -> bool {
    matches!(
        s.trim(),
        "full_compute" | "hybrid_edge" | "thin_client" | "standalone_endpoint"
    )
}

pub fn valid_transport(s: &str) -> bool {
    matches!(s.trim(), "tailscale" | "lan" | "wan" | "radio" | "hybrid")
}

pub fn valid_tls_mode(s: &str) -> bool {
    matches!(s.trim(), "none" | "tls" | "mtls")
}

pub fn valid_recruit_policy(s: &str) -> bool {
    matches!(s.trim(), "ask_operator" | "auto_accept_psk" | "deny_all")
}

pub fn valid_peer_tool_trust(s: &str) -> bool {
    matches!(s.trim(), "full_trust" | "ops_only" | "reputation_gated")
}

pub fn valid_lease_control_action(s: &str) -> bool {
    matches!(s.trim(), "standby" | "resume" | "drain" | "unstick")
}

pub fn valid_cert_path(s: &str) -> bool {
    let s = s.trim();
    if s.is_empty() {
        return true;
    }
    s.len() <= 256
        && !s.contains("..")
        && s.starts_with('/')
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '/' | '.' | '_' | '-'))
}

pub fn valid_broker(s: &str) -> bool {
    let s = s.trim();
    !s.is_empty()
        && s.len() <= 253
        && !s.starts_with('-')
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | ':' | '_' | '/'))
}

pub fn valid_ring_id(s: &str) -> bool {
    let s = s.trim();
    s.len() == 8 && s.chars().all(|c| c.is_ascii_hexdigit())
}

pub fn valid_swarm_addr(s: &str) -> bool {
    let s = s.trim();
    let Some((r, n)) = s.split_once(':') else {
        return false;
    };
    r.len() == 8
        && n.len() == 8
        && r.chars().all(|c| c.is_ascii_hexdigit())
        && n.chars().all(|c| c.is_ascii_hexdigit())
}

pub fn valid_qos_tag(s: &str) -> bool {
    let s = s.trim();
    s.len() == 4 && s.chars().all(|c| c.is_ascii_hexdigit())
}

pub fn valid_dialogue_mode(s: &str) -> bool {
    matches!(s.trim(), "off" | "passive" | "batch_only" | "active")
}

pub fn valid_dialogue_intent(s: &str) -> bool {
    matches!(
        s.trim(),
        "checkin" | "question" | "peer_review" | "debate" | "handoff" | "reflection" | "ack" | "closure"
    )
}

pub fn valid_dialogue_urgency(s: &str) -> bool {
    matches!(s.trim(), "passive" | "batch" | "wake")
}

pub fn valid_dialogue_template(s: &str) -> bool {
    let t = s.trim();
    t.is_empty()
        || matches!(
            t,
            "standup_checkin"
                | "peer_review"
                | "cross_check_intel"
                | "hypothesis_debate"
                | "pre_sleep_reflection"
                | "standby_handoff"
                | "workload_negotiation"
        )
}

pub fn valid_dialogue_tool_name(s: &str) -> bool {
    let t = s.trim();
    if t.len() < 2 || t.len() > 48 {
        return false;
    }
    let body = t.strip_prefix('+').unwrap_or(t);
    !body.is_empty()
        && body
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
}

pub fn valid_dialogue_action(s: &str) -> bool {
    matches!(
        s.trim(),
        "close" | "mute" | "approve_memory" | "sweep" | "checkin"
    )
}

pub fn valid_curiosity_profile(s: &str) -> bool {
    matches!(
        s.trim(),
        "rhythmic" | "high_activity" | "balanced_shift" | "circadian" | "off"
    )
}

pub fn valid_curiosity_action(s: &str) -> bool {
    matches!(s.trim(), "mine" | "run" | "pause" | "resume")
}

pub fn valid_proposal_key(s: &str) -> bool {
    let t = s.trim();
    t.len() == 9
        && t.starts_with("SP-")
        && t[3..].chars().all(|c| matches!(c, '0'..='9' | 'A'..='F'))
}

pub fn valid_proposal_action(s: &str) -> bool {
    matches!(s.trim(), "accept" | "reject")
}

pub fn valid_worker_backend(s: &str) -> bool {
    matches!(s.trim(), "lodge" | "agy" | "auto")
}

pub fn valid_agy_effort(s: &str) -> bool {
    matches!(s.trim(), "low" | "medium" | "high" | "xhigh" | "max")
}

pub fn valid_agy_model(s: &str) -> bool {
    let t = s.trim();
    !t.is_empty()
        && t.len() <= 80
        && t.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-' | '/' | '(' | ')' | ' '))
}

pub fn valid_offload_class(s: &str) -> bool {
    matches!(
        s.trim(),
        "web_research"
            | "code_review"
            | "summarization"
            | "doc_analysis"
            | "backtest_sim"
            | "vision_analysis"
    )
}

pub fn valid_offload_exec_class(s: &str) -> bool {
    matches!(s.trim(), "serial_wait" | "failback")
}

pub fn valid_cap_tag(s: &str) -> bool {
    let t = s.trim();
    t.len() >= 2
        && t.len() <= 48
        && t.chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '_' | '-' | '.'))
}

pub fn valid_topic_tag(s: &str) -> bool {
    let t = s.trim();
    !t.is_empty()
        && t.len() <= 48
        && t.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-'))
}

// ── Response & Subprocess Helpers ───────────────────────────────────────────

fn no_store_json(status: StatusCode, body: Value) -> Response {
    let mut resp = (status, Json(body)).into_response();
    resp.headers_mut().insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static("no-store, max-age=0"),
    );
    resp
}

fn bad_req(msg: &str) -> Response {
    no_store_json(StatusCode::BAD_REQUEST, json!({ "status": "error", "message": msg }))
}

fn python_bin(state: &AppState) -> String {
    let venv_py = state.lodge_dir.join(".venv").join("bin").join("python");
    if venv_py.is_file() {
        venv_py.to_string_lossy().into_owned()
    } else {
        "python3".to_string()
    }
}

async fn run_py_json(
    state: &AppState,
    rel_script: &str,
    args: &[&str],
    stdin_payload: Option<&str>,
    timeout_secs: u64,
) -> Result<Value, (StatusCode, String)> {
    let script = state.lodge_dir.join(rel_script);
    if !script.is_file() {
        return Err((
            StatusCode::INTERNAL_SERVER_ERROR,
            format!("Helper script missing: {}", rel_script),
        ));
    }

    let mut cmd = tokio::process::Command::new(python_bin(state));
    cmd.arg(&script)
        .args(args)
        .env("LODGE_DIR", &state.lodge_dir)
        .env("GEORGE_DIR", &state.george_dir)
        .current_dir(&state.lodge_dir)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);

    if stdin_payload.is_some() {
        cmd.stdin(Stdio::piped());
    } else {
        cmd.stdin(Stdio::null());
    }

    let mut child = cmd.spawn().map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;

    if let Some(payload) = stdin_payload {
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(payload.as_bytes()).await;
            let _ = stdin.shutdown().await;
        }
    }

    let out = tokio::time::timeout(Duration::from_secs(timeout_secs), child.wait_with_output())
        .await
        .map_err(|_| (StatusCode::GATEWAY_TIMEOUT, "Operation timed out".to_string()))?
        .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;

    let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();

    if out.status.success() {
        if stdout.is_empty() {
            return Ok(json!({ "status": "ok" }));
        }
        serde_json::from_str::<Value>(&stdout)
            .map_err(|e| (StatusCode::BAD_GATEWAY, format!("Invalid JSON from helper: {}", e)))
    } else {
        // Check if structured JSON error was printed on stdout/stderr
        if let Ok(v) = serde_json::from_str::<Value>(&stdout) {
            return Ok(v);
        }
        let msg = if !stderr.is_empty() { stderr } else { stdout };
        Err((StatusCode::BAD_REQUEST, msg))
    }
}

// ── Endpoints v2 Registry, Probe, Benchmark, Pin & Experiments ──────────────

pub async fn get_registry(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/core/endpoints_store.py", &["show"], None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct UpsertEndpointPayload {
    pub id: String,
    pub label: Option<String>,
    pub kind: Option<String>,
    pub tier: Option<i32>,
    pub enabled: Option<bool>,
    pub url: String,
    pub advertise_url: Option<String>,
    pub lodge_web_url: Option<String>,
    pub api_format: Option<String>,
    pub model: Option<String>,
    pub ctx: Option<u32>,
    pub hardware: Option<String>,
    pub share_with_swarm: Option<bool>,
    pub capabilities: Option<Vec<String>>,
    pub auth: Option<Value>,
    pub tls: Option<Value>,
    pub concurrency: Option<Value>,
    pub tunnel: Option<Value>,
}

pub async fn upsert_endpoint(
    State(state): State<Arc<AppState>>,
    Json(p): Json<UpsertEndpointPayload>,
) -> Response {
    if !valid_id(&p.id) {
        return bad_req("Endpoint id must start with alphanumeric and contain only [a-zA-Z0-9._-] (max 64)");
    }
    if !is_http_url(p.url.trim()) {
        return bad_req("Endpoint url must be a valid http:// or https:// URL");
    }
    if let Some(ref adv) = p.advertise_url {
        if !adv.trim().is_empty() && !is_http_url(adv.trim()) {
            return bad_req("advertise_url must be a valid http(s):// URL");
        }
    }
    if let Some(ref lwu) = p.lodge_web_url {
        if !lwu.trim().is_empty() && !is_http_url(lwu.trim()) {
            return bad_req("lodge_web_url must be a valid http(s):// URL");
        }
    }
    if let Some(ref auth) = p.auth {
        if let Some(sr) = auth.get("secret_ref").and_then(|v| v.as_str()) {
            if !sr.trim().is_empty() && !valid_secret_ref(sr) {
                return bad_req("auth.secret_ref must be UPPER_SNAKE_CASE [A-Z0-9_]");
            }
        }
        // Reject raw secrets ever being passed in endpoint JSON
        if auth.get("api_key").is_some() || auth.get("token").is_some() || auth.get("secret").is_some() {
            return bad_req("Raw secrets are not allowed in endpoint JSON; save via /api/endpoints/secret-ref and reference by secret_ref");
        }
    }
    if let Some(ref tls) = p.tls {
        for field in ["ca_file", "cert_file", "key_file"] {
            if let Some(path) = tls.get(field).and_then(|v| v.as_str()) {
                if !valid_cert_path(path) {
                    return bad_req(&format!("tls.{} must be an absolute path without '..'", field));
                }
            }
        }
    }

    let ep_obj = json!({
        "id": p.id.trim(),
        "label": p.label.unwrap_or_else(|| p.id.trim().to_string()),
        "kind": p.kind.unwrap_or_else(|| "standalone_shared".to_string()),
        "tier_hint": p.tier.unwrap_or(1),
        "enabled": p.enabled.unwrap_or(true),
        "url": p.url.trim().trim_end_matches('/'),
        "advertise_url": p.advertise_url.unwrap_or_default().trim().trim_end_matches('/').to_string(),
        "lodge_web_url": p.lodge_web_url.unwrap_or_default().trim().trim_end_matches('/').to_string(),
        "provider": p.api_format.unwrap_or_else(|| "openai-compatible".to_string()),
        "model": p.model.unwrap_or_default(),
        "context_window": p.ctx.unwrap_or(16384),
        "hardware": p.hardware.unwrap_or_default(),
        "roles": p.capabilities.unwrap_or_default(),
        "share_with_swarm": p.share_with_swarm.unwrap_or(false),
        "auth": p.auth.unwrap_or_else(|| json!({"type": "none", "secret_ref": ""})),
        "tls": p.tls.unwrap_or_else(|| json!({"ca_file": "", "cert_file": "", "key_file": "", "verify": true})),
        "concurrency": p.concurrency.unwrap_or_else(|| json!({"mode": "exclusive_1slot", "max_slots": 1})),
        "tunnel": p.tunnel,
    });
    let ep_str = ep_obj.to_string();

    match run_py_json(&state, "lib/core/endpoints_store.py", &["upsert", "--json", &ep_str], None, 10).await {
        Ok(_) => match run_py_json(&state, "lib/core/endpoints_store.py", &["show"], None, 10).await {
            Ok(reg) => no_store_json(StatusCode::OK, json!({ "status": "ok", "registry": reg })),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        },
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn delete_endpoint(
    State(state): State<Arc<AppState>>,
    Path(id): Path<String>,
) -> Response {
    if !valid_id(&id) {
        return bad_req("Invalid endpoint id");
    }
    match run_py_json(&state, "lib/core/endpoints_store.py", &["delete", id.trim()], None, 10).await {
        Ok(_) => match run_py_json(&state, "lib/core/endpoints_store.py", &["show"], None, 10).await {
            Ok(reg) => no_store_json(StatusCode::OK, json!({ "status": "ok", "registry": reg })),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        },
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn list_secret_refs(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/core/endpoints_store.py", &["secret-refs"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SaveSecretRefPayload {
    pub key_name: String,
    pub value: String,
}

pub async fn save_secret_ref(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SaveSecretRefPayload>,
) -> Response {
    if !valid_secret_ref(&p.key_name) {
        return bad_req("key_name must be UPPER_SNAKE_CASE [A-Z0-9_] (2-64 chars)");
    }
    if p.value.trim().is_empty() || p.value.len() > 2048 || p.value.contains('\n') || p.value.contains('\r') {
        return bad_req("Secret value must be non-empty single-line (max 2048 chars)");
    }
    // Pass secret value strictly on stdin (never argv!)
    match run_py_json(
        &state,
        "lib/core/endpoints_store.py",
        &["save-secret", p.key_name.trim()],
        Some(p.value.trim()),
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct ProbeBenchPayload {
    pub id: Option<String>,
    pub vision: Option<bool>,
}

pub async fn probe_endpoint_v2(
    State(state): State<Arc<AppState>>,
    Json(p): Json<ProbeBenchPayload>,
) -> Response {
    let args: Vec<&str> = match p.id.as_deref() {
        Some(id) if !id.trim().is_empty() => {
            if !valid_id(id) {
                return bad_req("Invalid endpoint id");
            }
            vec!["probe", id.trim()]
        }
        _ => vec!["probe-all"],
    };
    match run_py_json(&state, "lib/core/endpoint_bench.py", &args, None, 20).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn benchmark_endpoint(
    State(state): State<Arc<AppState>>,
    Json(p): Json<ProbeBenchPayload>,
) -> Response {
    let mut args = vec!["bench"];
    let id_clean: String;
    if let Some(ref id) = p.id {
        if !id.trim().is_empty() {
            if !valid_id(id) {
                return bad_req("Invalid endpoint id");
            }
            id_clean = id.trim().to_string();
            args.push(&id_clean);
        }
    }
    if p.vision.unwrap_or(false) {
        args.push("--vision");
    }
    match run_py_json(&state, "lib/core/endpoint_bench.py", &args, None, 60).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct PinPayload {
    pub id: Option<String>,
}

pub async fn pin_endpoint(
    State(state): State<Arc<AppState>>,
    Json(p): Json<PinPayload>,
) -> Response {
    let args: Vec<&str> = match p.id.as_deref() {
        Some(id) if !id.trim().is_empty() && id.trim() != "clear" => {
            if !valid_id(id) {
                return bad_req("Invalid endpoint id");
            }
            vec!["pin", id.trim()]
        }
        _ => vec!["pin"],
    };
    match run_py_json(&state, "lib/core/endpoints_store.py", &args, None, 5).await {
        Ok(_) => match run_py_json(&state, "lib/core/endpoints_store.py", &["show"], None, 5).await {
            Ok(reg) => no_store_json(StatusCode::OK, json!({ "status": "ok", "registry": reg })),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        },
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct NodeProfilePayload {
    pub compute_class: String,
    pub node_id: Option<String>,
}

pub async fn set_node_profile(
    State(state): State<Arc<AppState>>,
    Json(p): Json<NodeProfilePayload>,
) -> Response {
    if !valid_compute_class(&p.compute_class) {
        return bad_req("compute_class must be full_compute, hybrid_edge, thin_client, or standalone_endpoint");
    }
    let mut obj = json!({ "compute_class": p.compute_class.trim() });
    if let Some(ref n) = p.node_id {
        if !n.trim().is_empty() {
            if !valid_id(n) {
                return bad_req("Invalid node_id");
            }
            obj["node_id"] = json!(n.trim());
        }
    }
    let obj_str = obj.to_string();
    match run_py_json(&state, "lib/core/endpoints_store.py", &["node-profile", "--json", &obj_str], None, 5).await {
        Ok(_) => match run_py_json(&state, "lib/core/endpoints_store.py", &["show"], None, 5).await {
            Ok(reg) => no_store_json(StatusCode::OK, json!({ "status": "ok", "registry": reg })),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        },
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct ExperimentPayload {
    pub name: String,
    pub description: Option<String>,
}

pub async fn save_experiment(
    State(state): State<Arc<AppState>>,
    Json(p): Json<ExperimentPayload>,
) -> Response {
    if !valid_id(&p.name) {
        return bad_req("Experiment name must be alphanumeric/._- (max 64)");
    }
    let desc = p.description.unwrap_or_default();
    match run_py_json(
        &state,
        "lib/core/endpoints_store.py",
        &["exp-save", p.name.trim(), "--label", desc.trim()],
        None,
        5,
    )
    .await
    {
        Ok(_) => match run_py_json(&state, "lib/core/endpoints_store.py", &["show"], None, 5).await {
            Ok(reg) => no_store_json(StatusCode::OK, json!({ "status": "ok", "registry": reg })),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        },
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn activate_experiment(
    State(state): State<Arc<AppState>>,
    Json(p): Json<ExperimentPayload>,
) -> Response {
    if !valid_id(&p.name) {
        return bad_req("Invalid experiment name");
    }
    match run_py_json(
        &state,
        "lib/core/endpoints_store.py",
        &["exp-activate", p.name.trim()],
        None,
        5,
    )
    .await
    {
        Ok(_) => match run_py_json(&state, "lib/core/endpoints_store.py", &["show"], None, 5).await {
            Ok(reg) => no_store_json(StatusCode::OK, json!({ "status": "ok", "registry": reg })),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        },
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn rollback_experiment(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/core/endpoints_store.py", &["exp-rollback"], None, 5).await {
        Ok(_) => match run_py_json(&state, "lib/core/endpoints_store.py", &["show"], None, 5).await {
            Ok(reg) => no_store_json(StatusCode::OK, json!({ "status": "ok", "registry": reg })),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        },
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

// ── Sovereign Peer Swarm & Tier B Recruit Queue (Timeout + Fibonacci) ───────

pub async fn get_swarm_fabric(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_protocol.py", &["status"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmHostPayload {
    pub cluster_id: String,
    pub broker: String,
    pub transport: Option<String>,
    pub tls_mode: Option<String>,
    pub recruit_policy: Option<String>,
    pub ca_file: Option<String>,
    pub cert_file: Option<String>,
    pub key_file: Option<String>,
}

pub async fn swarm_host(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmHostPayload>,
) -> Response {
    if !valid_id(&p.cluster_id) {
        return bad_req("Invalid cluster_id");
    }
    if !valid_broker(&p.broker) {
        return bad_req("Invalid broker host[:port]");
    }
    let tr = p.transport.unwrap_or_else(|| "hybrid".to_string());
    let tls = p.tls_mode.unwrap_or_else(|| "none".to_string());
    let pol = p.recruit_policy.unwrap_or_else(|| "ask_operator".to_string());
    if !valid_transport(&tr) {
        return bad_req("transport must be tailscale, lan, wan, radio, or hybrid");
    }
    if !valid_tls_mode(&tls) {
        return bad_req("tls_mode must be none, tls, or mtls");
    }
    if !valid_recruit_policy(&pol) {
        return bad_req("recruit_policy must be ask_operator, auto_accept_psk, or deny_all");
    }
    let ca = p.ca_file.unwrap_or_default();
    let cert = p.cert_file.unwrap_or_default();
    let key = p.key_file.unwrap_or_default();
    if !valid_cert_path(&ca) || !valid_cert_path(&cert) || !valid_cert_path(&key) {
        return bad_req("TLS certificate paths must be absolute paths without '..'");
    }
    match run_py_json(
        &state,
        "lib/agents/swarm_protocol.py",
        &[
            "host",
            "--cluster-id", p.cluster_id.trim(),
            "--broker", p.broker.trim(),
            "--transport", tr.trim(),
            "--tls-mode", tls.trim(),
            "--recruit-policy", pol.trim(),
            "--ca-file", ca.trim(),
            "--cert-file", cert.trim(),
            "--key-file", key.trim(),
        ],
        None,
        8,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, json!({ "status": "ok", "state": v })),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize, Default)]
pub struct SwarmInvitePayload {
    pub ttl: Option<u32>,
    pub broker: Option<String>,
    pub for_node: Option<String>,
    pub enroll_url: Option<String>,
    pub with_enroll: Option<bool>,
}

pub async fn swarm_invite(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmInvitePayload>,
) -> Response {
    let ttl = p.ttl.unwrap_or(900).clamp(30, 86400).to_string();
    let broker = p.broker.unwrap_or_default();
    if !broker.trim().is_empty() && !valid_broker(&broker) {
        return bad_req("Invalid advertise broker");
    }
    let for_node = p.for_node.unwrap_or_default();
    if !for_node.trim().is_empty() && !valid_id(&for_node) {
        return bad_req("Invalid for_node");
    }
    let enroll_url = p.enroll_url.unwrap_or_default();
    if !enroll_url.trim().is_empty() && !is_http_url(enroll_url.trim()) {
        return bad_req("enroll_url must be a valid http(s):// URL");
    }
    let mut args = vec![
        "invite",
        "--ttl", &ttl,
        "--broker", broker.trim(),
        "--for-node", for_node.trim(),
        "--enroll-url", enroll_url.trim(),
    ];
    if p.with_enroll.unwrap_or(false) {
        args.push("--with-enroll");
    }
    match run_py_json(&state, "lib/agents/swarm_protocol.py", &args, None, 8).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

// ── Automated Swarm CA, CSR Enrollment (/api/swarm/enroll) & Dual-Ring Views ─

pub async fn get_swarm_rings(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_protocol.py", &["rings"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn get_swarm_ranks(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_protocol.py", &["ranks", "--no-persist"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn get_swarm_ca_status(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_ca.py", &["status"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmEnrollCsrPayload {
    pub one_time_token: String,
    pub csr_pem: String,
    pub node_id: String,
    pub compute_class: Option<String>,
}

/// Key-Never-Leaves-Node CSR Enrollment Endpoint.
/// Exempt from `X-Lodge-Token`; authenticated via single-use SHA-256 enrollment token
/// with atomic burn & 10-fail/10-min rate limiting inside `swarm_ca.py enroll-csr`.
pub async fn swarm_enroll_csr(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmEnrollCsrPayload>,
) -> Response {
    let tok = p.one_time_token.trim();
    if tok.len() < 16 || tok.len() > 256 || tok.contains('\n') || tok.contains('\r') {
        return no_store_json(
            StatusCode::FORBIDDEN,
            json!({ "status": "error", "message": "Invalid one_time_token" }),
        );
    }
    if !valid_id(&p.node_id) {
        return bad_req("Invalid node_id");
    }
    let csr = p.csr_pem.trim();
    if csr.len() > 16384 || !csr.contains("BEGIN CERTIFICATE REQUEST") {
        return bad_req("csr_pem must be a valid PEM certificate signing request (<=16KB)");
    }
    let cclass = p.compute_class.unwrap_or_else(|| "full_compute".to_string());
    if !valid_compute_class(&cclass) {
        return bad_req("Invalid compute_class");
    }

    let stdin_json = json!({
        "one_time_token": tok,
        "csr_pem": csr,
        "node_id": p.node_id.trim(),
        "compute_class": cclass.trim(),
    })
    .to_string();

    match run_py_json(
        &state,
        "lib/agents/swarm_ca.py",
        &["enroll-csr", "--stdin"],
        Some(&stdin_json),
        15,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((_code, msg)) => {
            let low = msg.to_lowercase();
            let status = if low.contains("rate limit") {
                StatusCode::TOO_MANY_REQUESTS
            } else if low.contains("token") || low.contains("bound to node") {
                StatusCode::FORBIDDEN
            } else {
                StatusCode::BAD_REQUEST
            };
            no_store_json(status, json!({ "status": "error", "message": msg }))
        }
    }
}

#[derive(Deserialize, Default)]
pub struct SwarmCaInitPayload {
    pub cn: Option<String>,
    pub force: Option<bool>,
    pub extra_sans: Option<Vec<String>>,
}

pub async fn post_swarm_ca_init(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmCaInitPayload>,
) -> Response {
    let cn = p.cn.unwrap_or_else(|| "BlueLodge-Swarm-Root-CA".to_string());
    if !valid_id(&cn) {
        return bad_req("Invalid CA common name");
    }
    let mut init_args = vec!["init-ca", "--cn", cn.trim()];
    if p.force.unwrap_or(false) {
        init_args.push("--force");
    }
    let ca_res = match run_py_json(&state, "lib/agents/swarm_ca.py", &init_args, None, 15).await {
        Ok(v) => v,
        Err((code, msg)) => return no_store_json(code, json!({ "status": "error", "message": msg })),
    };

    let mut broker_args: Vec<String> = vec!["issue-broker".to_string()];
    if let Some(sans) = p.extra_sans {
        for s in sans.into_iter().take(16) {
            let t = s.trim();
            if t.starts_with("IP:") || t.starts_with("DNS:") {
                if t.len() <= 128 && t.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, ':' | '.' | '-')) {
                    broker_args.push("--san".to_string());
                    broker_args.push(t.to_string());
                }
            }
        }
    }
    let broker_refs: Vec<&str> = broker_args.iter().map(|s| s.as_str()).collect();
    let brk_res = match run_py_json(&state, "lib/agents/swarm_ca.py", &broker_refs, None, 15).await {
        Ok(v) => v,
        Err((code, msg)) => return no_store_json(code, json!({ "status": "error", "message": msg })),
    };
    let mosq_res = match run_py_json(&state, "lib/agents/swarm_ca.py", &["write-mosquitto-config"], None, 10).await {
        Ok(v) => v,
        Err((code, msg)) => return no_store_json(code, json!({ "status": "error", "message": msg })),
    };

    no_store_json(
        StatusCode::OK,
        json!({ "status": "ok", "ca": ca_res, "broker": brk_res, "mosquitto": mosq_res }),
    )
}

#[derive(Deserialize)]
pub struct SwarmCaRevokePayload {
    pub node_id: Option<String>,
    pub serial: Option<String>,
}

pub async fn post_swarm_ca_revoke(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmCaRevokePayload>,
) -> Response {
    let node_id = p.node_id.unwrap_or_default();
    let serial = p.serial.unwrap_or_default();
    if node_id.trim().is_empty() && serial.trim().is_empty() {
        return bad_req("Provide node_id or serial to revoke");
    }
    if !node_id.trim().is_empty() && !valid_id(&node_id) {
        return bad_req("Invalid node_id");
    }
    if !serial.trim().is_empty()
        && (serial.trim().len() > 64 || !serial.trim().chars().all(|c| c.is_ascii_hexdigit()))
    {
        return bad_req("Invalid certificate serial");
    }
    match run_py_json(
        &state,
        "lib/agents/swarm_ca.py",
        &["revoke", "--node-id", node_id.trim(), "--serial", serial.trim()],
        None,
        15,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmJoinPayload {
    pub invite: Option<String>,
    pub cluster_id: Option<String>,
    pub broker: Option<String>,
    pub psk: Option<String>,
    pub transport: Option<String>,
    pub tls_mode: Option<String>,
    pub ca_file: Option<String>,
    pub cert_file: Option<String>,
    pub key_file: Option<String>,
    pub foreign: Option<bool>,
    pub auto_start_daemon: Option<bool>,
}

pub async fn swarm_join(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmJoinPayload>,
) -> Response {
    let invite = p.invite.unwrap_or_default();
    let cluster_id = p.cluster_id.unwrap_or_default();
    let broker = p.broker.unwrap_or_default();
    let psk = p.psk.unwrap_or_default();
    let tr = p.transport.unwrap_or_else(|| "hybrid".to_string());
    let tls = p.tls_mode.unwrap_or_else(|| "none".to_string());
    let ca = p.ca_file.unwrap_or_default();
    let cert = p.cert_file.unwrap_or_default();
    let key = p.key_file.unwrap_or_default();
    let foreign = p.foreign.unwrap_or(false);
    let auto_start = p.auto_start_daemon.unwrap_or(false);

    if invite.trim().is_empty() {
        if !valid_id(&cluster_id) || !valid_broker(&broker) {
            return bad_req("Provide either an invite bundle or valid cluster_id + broker");
        }
    }
    if !valid_transport(&tr) || !valid_tls_mode(&tls) {
        return bad_req("Invalid transport or tls_mode");
    }
    if !valid_cert_path(&ca) || !valid_cert_path(&cert) || !valid_cert_path(&key) {
        return bad_req("TLS certificate paths must be absolute paths without '..'");
    }
    // Pass invite/psk strictly via stdin JSON so secrets NEVER appear in subprocess argv (/proc/cmdline)!
    let join_stdin = json!({
        "invite": invite.trim(),
        "cluster_id": cluster_id.trim(),
        "broker": broker.trim(),
        "psk": psk.trim(),
        "transport": tr.trim(),
        "tls_mode": tls.trim(),
        "ca_file": ca.trim(),
        "cert_file": cert.trim(),
        "key_file": key.trim(),
        "foreign": foreign,
    })
    .to_string();

    match run_py_json(
        &state,
        "lib/agents/swarm_protocol.py",
        &["join", "--stdin"],
        Some(&join_stdin),
        20,
    )
    .await
    {
        Ok(v) => {
            let daemon_info = if auto_start {
                manage_swarm_daemon(&state, "restart").ok()
            } else {
                None
            };
            no_store_json(
                StatusCode::OK,
                json!({ "status": "ok", "state": v, "daemon": daemon_info }),
            )
        }
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

// ── Swarm Control-Plane Daemon Lifecycle (start / stop / restart / status) ──

fn swarm_pid_alive(pid: u32) -> bool {
    std::path::Path::new(&format!("/proc/{}", pid)).exists()
}

fn read_swarm_daemon_pid(state: &AppState) -> Option<u32> {
    let p = state.george_dir.join("swarm").join("daemon.pid");
    std::fs::read_to_string(p).ok()?.trim().parse::<u32>().ok()
}

fn stop_swarm_daemon_proc(state: &AppState) {
    let pid_file = state.george_dir.join("swarm").join("daemon.pid");
    if let Some(pid) = read_swarm_daemon_pid(state) {
        if swarm_pid_alive(pid) {
            let pid_str = pid.to_string();
            let _ = std::process::Command::new("pkill")
                .args(["-TERM", "-P", &pid_str])
                .status();
            let _ = std::process::Command::new("kill")
                .args(["-TERM", &pid_str])
                .status();
            std::thread::sleep(Duration::from_millis(200));
        }
    }
    let _ = std::fs::remove_file(pid_file);
}

fn manage_swarm_daemon(state: &AppState, action: &str) -> Result<Value, String> {
    let swarm_dir = state.george_dir.join("swarm");
    std::fs::create_dir_all(&swarm_dir).map_err(|e| e.to_string())?;
    let pid_file = swarm_dir.join("daemon.pid");
    let log_file = swarm_dir.join("daemon.log");

    match action {
        "stop" => {
            stop_swarm_daemon_proc(state);
            Ok(json!({ "status": "ok", "running": false, "pid": null }))
        }
        "start" | "restart" => {
            if action == "restart" {
                stop_swarm_daemon_proc(state);
            } else if let Some(pid) = read_swarm_daemon_pid(state) {
                if swarm_pid_alive(pid) {
                    return Ok(json!({ "status": "ok", "running": true, "pid": pid, "already_running": true }));
                }
            }
            let script = state.lodge_dir.join("lib/agents/swarm_daemon.py");
            if !script.is_file() {
                return Err("lib/agents/swarm_daemon.py missing".to_string());
            }
            let out_f = std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&log_file)
                .map_err(|e| e.to_string())?;
            let err_f = out_f.try_clone().map_err(|e| e.to_string())?;
            let child = std::process::Command::new(python_bin(state))
                .arg(&script)
                .arg("serve")
                .env("LODGE_DIR", &state.lodge_dir)
                .env("GEORGE_DIR", &state.george_dir)
                .current_dir(&state.lodge_dir)
                .stdin(Stdio::null())
                .stdout(Stdio::from(out_f))
                .stderr(Stdio::from(err_f))
                .spawn()
                .map_err(|e| e.to_string())?;
            let new_pid = child.id();
            std::fs::write(&pid_file, format!("{}\n", new_pid)).map_err(|e| e.to_string())?;
            Ok(json!({ "status": "ok", "running": true, "pid": new_pid }))
        }
        _ => Err("action must be start, stop, or restart".to_string()),
    }
}

pub async fn get_swarm_daemon_status(State(state): State<Arc<AppState>>) -> Response {
    let pid = read_swarm_daemon_pid(&state);
    let running = pid.map(swarm_pid_alive).unwrap_or(false);
    no_store_json(
        StatusCode::OK,
        json!({ "status": "ok", "running": running, "pid": if running { pid } else { None } }),
    )
}

#[derive(Deserialize)]
pub struct SwarmDaemonActionPayload {
    pub action: String,
}

pub async fn post_swarm_daemon(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmDaemonActionPayload>,
) -> Response {
    let act = p.action.trim();
    if !matches!(act, "start" | "stop" | "restart") {
        return bad_req("action must be start, stop, or restart");
    }
    match manage_swarm_daemon(&state, act) {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err(msg) => no_store_json(StatusCode::INTERNAL_SERVER_ERROR, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmSyncFleetPayload {
    pub peer: Option<String>,
    pub remote: Option<String>,
    pub branch: Option<String>,
    pub restart_daemon: Option<bool>,
    pub ring_id: Option<String>,
}

fn valid_git_ref(s: &str) -> bool {
    let t = s.trim();
    !t.is_empty()
        && t.len() <= 80
        && !t.starts_with('-')
        && !t.contains("..")
        && !t.starts_with('/')
        && !t.ends_with('/')
        && t.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '/' | '-'))
}

pub async fn post_swarm_sync_fleet(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmSyncFleetPayload>,
) -> Response {
    let peer = p.peer.unwrap_or_else(|| "all".to_string());
    let peer_t = peer.trim();
    if peer_t != "all" && !valid_id(peer_t) {
        return bad_req("Invalid peer node_id (expected 'all' or valid node_id)");
    }
    let remote = p.remote.unwrap_or_else(|| "origin".to_string());
    let branch = p.branch.unwrap_or_else(|| "develop".to_string());
    if !valid_git_ref(&remote) || !valid_git_ref(&branch) {
        return bad_req("Invalid git remote or branch name");
    }
    let ring_id = p.ring_id.unwrap_or_default();
    if !ring_id.trim().is_empty() && !valid_ring_id(ring_id.trim()) {
        return bad_req("Invalid ring_id");
    }
    let mut args: Vec<String> = vec![
        "task-code-sync".into(),
        "--peer".into(), peer_t.into(),
        "--remote".into(), remote.trim().into(),
        "--branch".into(), branch.trim().into(),
        "--wait".into(), "60".into(),
    ];
    if p.restart_daemon == Some(false) {
        args.push("--no-restart".into());
    }
    if !ring_id.trim().is_empty() {
        args.push("--ring-id".into());
        args.push(ring_id.trim().to_uppercase());
    }
    let arg_refs: Vec<&str> = args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 75).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmRecruitPayload {
    pub mode: Option<String>,
    pub from_node: Option<String>,
    pub target_node: Option<String>,
    pub cluster_id: Option<String>,
    pub broker: Option<String>,
    pub reason: Option<String>,
    pub timeout_sec: Option<u32>,
    pub transport: Option<String>,
    pub tls_mode: Option<String>,
}

pub async fn swarm_recruit_receive(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmRecruitPayload>,
) -> Response {
    let mode = p.mode.as_deref().unwrap_or(if p.target_node.is_some() && p.from_node.is_none() { "send" } else { "receive" });
    let timeout = p.timeout_sec.unwrap_or(120).clamp(5, 3600).to_string();
    let reason = p.reason.unwrap_or_else(|| "Operator requested swarm collaboration".to_string());

    if mode == "send" {
        let target = p.target_node.or(p.from_node).unwrap_or_default();
        if !valid_id(&target) {
            return bad_req("Valid target_node required");
        }
        let cid = p.cluster_id.unwrap_or_default();
        if !cid.trim().is_empty() && !valid_id(&cid) {
            return bad_req("Invalid cluster_id");
        }
        let broker = p.broker.unwrap_or_default();
        if !broker.trim().is_empty() && !valid_broker(&broker) {
            return bad_req("Invalid broker");
        }
        return match run_py_json(
            &state,
            "lib/agents/swarm_daemon.py",
            &[
                "recruit-send",
                "--target", target.trim(),
                "--timeout", &timeout,
                "--reason", reason.trim(),
                "--cluster-id", cid.trim(),
                "--broker", broker.trim(),
            ],
            None,
            10,
        )
        .await
        {
            Ok(v) => no_store_json(StatusCode::OK, v),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        };
    }

    let from = p.from_node.or(p.target_node).unwrap_or_default();
    if !valid_id(&from) {
        return bad_req("Valid node_id required");
    }
    let cid = p.cluster_id.unwrap_or_else(|| "blue-lodge".to_string());
    if !valid_id(&cid) {
        return bad_req("Valid cluster_id required");
    }
    let broker = p.broker.unwrap_or_else(|| "127.0.0.1:1883".to_string());
    if !valid_broker(&broker) {
        return bad_req("Valid broker required");
    }
    let tr = p.transport.unwrap_or_else(|| "hybrid".to_string());
    let tls = p.tls_mode.unwrap_or_else(|| "none".to_string());
    match run_py_json(
        &state,
        "lib/agents/swarm_protocol.py",
        &[
            "recruit-receive",
            "--from-node", from.trim(),
            "--cluster-id", cid.trim(),
            "--broker", broker.trim(),
            "--reason", reason.trim(),
            "--timeout", &timeout,
            "--transport", tr.trim(),
            "--tls-mode", tls.trim(),
        ],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmPingPayload {
    pub target_node: String,
    pub wait_sec: Option<u32>,
}

pub async fn swarm_ping_peer(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmPingPayload>,
) -> Response {
    if !valid_id(&p.target_node) {
        return bad_req("Valid target_node required");
    }
    let wait = p.wait_sec.unwrap_or(5).clamp(1, 15).to_string();
    match run_py_json(
        &state,
        "lib/agents/swarm_daemon.py",
        &["ping", "--target", p.target_node.trim(), "--wait", &wait],
        None,
        20,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmChatSendPayload {
    pub message: String,
    pub to: Option<String>,
    pub agent: Option<String>,
}

pub async fn get_swarm_chat(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &["chat-inbox", "--limit", "30"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn post_swarm_chat(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmChatSendPayload>,
) -> Response {
    let msg = p.message.trim();
    if msg.is_empty() || msg.len() > 4096 {
        return bad_req("Message must be 1..4096 characters");
    }
    let to = p.to.unwrap_or_default();
    if !to.trim().is_empty() && !valid_id(&to) {
        return bad_req("Invalid target node_id");
    }
    let agent = p.agent.unwrap_or_else(|| "operator".to_string());
    if !valid_id(&agent) {
        return bad_req("Invalid agent identifier");
    }
    let mut args = vec!["chat-send", "--message", msg, "--agent", agent.trim()];
    if !to.trim().is_empty() {
        args.push("--to");
        args.push(to.trim());
    }
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &args, None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

// ── Phase D: Autonomous Swarm Dialogue Config, Threads & Operator Controls ───

pub async fn get_swarm_dialogue_config(State(state): State<Arc<AppState>>) -> Response {
    let cfg_res = run_py_json(&state, "lib/agents/swarm_daemon.py", &["dialogue-config"], None, 5).await;
    match cfg_res {
        Ok(mut v) => {
            // Attach read-only constructive template metadata from data/prompts/swarm_dialogues.json
            let tpl_path = state.lodge_dir.join("data").join("prompts").join("swarm_dialogues.json");
            if let Ok(raw) = tokio::fs::read_to_string(&tpl_path).await {
                if let Ok(tpl_doc) = serde_json::from_str::<Value>(&raw) {
                    if let Some(obj) = v.as_object_mut() {
                        if let Some(tpls) = tpl_doc.get("templates") {
                            obj.insert("templates".to_string(), tpls.clone());
                        }
                    }
                }
            }
            no_store_json(StatusCode::OK, v)
        }
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize, Default)]
pub struct SwarmDialogueConfigPayload {
    pub reset: Option<bool>,
    pub dialogue_mode: Option<String>,
    pub sweep_interval_sec: Option<i64>,
    pub wake_debounce_sec: Option<i64>,
    pub wake_cooldown_sec: Option<i64>,
    pub checkin_interval_sec: Option<i64>,
    pub max_thread_messages: Option<i64>,
    pub max_react_turns_per_reply: Option<i64>,
    pub reply_timeout_sec: Option<i64>,
    pub daily_turn_budget: Option<i64>,
    pub lease_priority: Option<i64>,
    pub disabled_tools: Option<Vec<String>>,
    pub require_memory_approval: Option<bool>,
    pub discord_summary_on_master_close: Option<bool>,
    pub novelty_overlap_cutoff: Option<f64>,
    pub delegate_sync_grace_sec: Option<i64>,
    pub delegate_await_timeout_sec: Option<i64>,
}

pub async fn post_swarm_dialogue_config(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmDialogueConfigPayload>,
) -> Response {
    if p.reset.unwrap_or(false) {
        return match run_py_json(&state, "lib/agents/swarm_daemon.py", &["dialogue-config", "--reset"], None, 5).await {
            Ok(v) => no_store_json(StatusCode::OK, v),
            Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
        };
    }

    let mut pairs: Vec<String> = Vec::new();
    if let Some(ref m) = p.dialogue_mode {
        if !valid_dialogue_mode(m) {
            return bad_req("dialogue_mode must be off, passive, batch_only, or active");
        }
        pairs.push(format!("dialogue_mode={}", m.trim()));
    }
    if let Some(v) = p.sweep_interval_sec {
        pairs.push(format!("sweep_interval_sec={}", v.clamp(60, 7200)));
    }
    if let Some(v) = p.wake_debounce_sec {
        pairs.push(format!("wake_debounce_sec={}", v.clamp(5, 120)));
    }
    if let Some(v) = p.wake_cooldown_sec {
        pairs.push(format!("wake_cooldown_sec={}", v.clamp(15, 600)));
    }
    if let Some(v) = p.checkin_interval_sec {
        let clamped = if v <= 0 { 0 } else { v.clamp(3600, 86400) };
        pairs.push(format!("checkin_interval_sec={}", clamped));
    }
    if let Some(v) = p.max_thread_messages {
        pairs.push(format!("max_thread_messages={}", v.clamp(2, 32)));
    }
    if let Some(v) = p.max_react_turns_per_reply {
        pairs.push(format!("max_react_turns_per_reply={}", v.clamp(5, 200)));
    }
    if let Some(v) = p.reply_timeout_sec {
        pairs.push(format!("reply_timeout_sec={}", v.clamp(60, 1800)));
    }
    if let Some(v) = p.daily_turn_budget {
        pairs.push(format!("daily_turn_budget={}", v.clamp(0, 200)));
    }
    if let Some(v) = p.lease_priority {
        pairs.push(format!("lease_priority={}", v.clamp(10, 60)));
    }
    if let Some(ref tools) = p.disabled_tools {
        let mut clean: Vec<String> = Vec::new();
        for item in tools.iter().take(64) {
            let t = item.trim().to_lowercase();
            if t.is_empty() {
                continue;
            }
            if !valid_dialogue_tool_name(&t) {
                return bad_req(&format!("Invalid tool or +bundle name in disabled_tools: {}", t));
            }
            clean.push(t);
        }
        pairs.push(format!("disabled_tools={}", clean.join(",")));
    }
    if let Some(v) = p.require_memory_approval {
        pairs.push(format!("require_memory_approval={}", if v { "true" } else { "false" }));
    }
    if let Some(v) = p.discord_summary_on_master_close {
        pairs.push(format!("discord_summary_on_master_close={}", if v { "true" } else { "false" }));
    }
    if let Some(v) = p.novelty_overlap_cutoff {
        if !v.is_finite() {
            return bad_req("novelty_overlap_cutoff must be a finite number");
        }
        pairs.push(format!("novelty_overlap_cutoff={:.3}", v.clamp(0.40, 0.95)));
    }
    if let Some(v) = p.delegate_sync_grace_sec {
        pairs.push(format!("delegate_sync_grace_sec={}", v.clamp(0, 60)));
    }
    if let Some(v) = p.delegate_await_timeout_sec {
        pairs.push(format!("delegate_await_timeout_sec={}", v.clamp(60, 3600)));
    }

    let mut owned_args: Vec<String> = vec!["dialogue-config".to_string()];
    for kv in pairs {
        owned_args.push("--set".to_string());
        owned_args.push(kv);
    }
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn get_swarm_dialogue_threads(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &["dialogue-threads", "--limit", "40"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn get_swarm_dialogue_thread_detail(
    State(state): State<Arc<AppState>>,
    Path(thread_id): Path<String>,
) -> Response {
    if !valid_id(&thread_id) {
        return bad_req("Invalid thread_id");
    }
    match run_py_json(
        &state,
        "lib/agents/swarm_daemon.py",
        &["dialogue-threads", "--thread-id", thread_id.trim()],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmDialogueSendPayload {
    pub message: String,
    pub to: Option<String>,
    pub thread_id: Option<String>,
    pub intent: Option<String>,
    pub urgency: Option<String>,
    pub expects_reply: Option<bool>,
    pub max_thread_messages: Option<i64>,
    pub topic_tag: Option<String>,
    pub template: Option<String>,
    pub context_refs: Option<Vec<String>>,
    pub ring_id: Option<String>,
}

pub async fn post_swarm_dialogue_send(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmDialogueSendPayload>,
) -> Response {
    let msg = p.message.trim();
    if msg.is_empty() || msg.len() > 4096 {
        return bad_req("Message must be 1..4096 characters");
    }
    let to = p.to.unwrap_or_default();
    if !to.trim().is_empty() && !valid_id(&to) {
        return bad_req("Invalid target peer node_id");
    }
    let tid = p.thread_id.unwrap_or_default();
    if !tid.trim().is_empty() && !valid_id(&tid) {
        return bad_req("Invalid thread_id");
    }
    let intent = p.intent.unwrap_or_else(|| "question".to_string());
    if !valid_dialogue_intent(&intent) {
        return bad_req("Invalid dialogue intent");
    }
    let urgency = p.urgency.unwrap_or_else(|| "batch".to_string());
    if !valid_dialogue_urgency(&urgency) {
        return bad_req("urgency must be passive, batch, or wake");
    }
    let template = p.template.unwrap_or_default();
    if !valid_dialogue_template(&template) {
        return bad_req("Unknown dialogue template");
    }
    let ring_id = p.ring_id.unwrap_or_default();
    if !ring_id.trim().is_empty() && !valid_ring_id(&ring_id) {
        return bad_req("Invalid ring_id (expected 8 hex chars)");
    }
    let topic_tag = p.topic_tag.unwrap_or_else(|| "general".to_string());
    let clean_tag = topic_tag.trim();
    if !clean_tag.is_empty() && (clean_tag.len() > 48 || !clean_tag.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))) {
        return bad_req("topic_tag must be <=48 alphanumeric/._- characters");
    }

    let mut owned_args: Vec<String> = vec![
        "chat-send".to_string(),
        "--message".to_string(),
        msg.to_string(),
        "--agent".to_string(),
        "operator".to_string(),
        "--intent".to_string(),
        intent.trim().to_string(),
        "--urgency".to_string(),
        urgency.trim().to_string(),
    ];
    if !to.trim().is_empty() {
        owned_args.push("--to".to_string());
        owned_args.push(to.trim().to_string());
    }
    if !tid.trim().is_empty() {
        owned_args.push("--thread-id".to_string());
        owned_args.push(tid.trim().to_string());
    }
    if !template.trim().is_empty() {
        owned_args.push("--template".to_string());
        owned_args.push(template.trim().to_string());
    }
    if !clean_tag.is_empty() {
        owned_args.push("--topic-tag".to_string());
        owned_args.push(clean_tag.to_string());
    }
    if let Some(m) = p.max_thread_messages {
        owned_args.push("--max-messages".to_string());
        owned_args.push(m.clamp(2, 32).to_string());
    }
    if p.expects_reply == Some(false) {
        owned_args.push("--no-reply".to_string());
    }
    if !ring_id.trim().is_empty() {
        owned_args.push("--ring-id".to_string());
        owned_args.push(ring_id.trim().to_string());
    }
    if let Some(refs) = p.context_refs {
        for r in refs.into_iter().take(12) {
            let rt = r.trim();
            if !rt.is_empty() && rt.len() <= 200 && !rt.contains('\n') && !rt.contains('\r') {
                owned_args.push("--context-ref".to_string());
                owned_args.push(rt.to_string());
            }
        }
    }

    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 12).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmDialogueActionPayload {
    pub action: String,
    pub thread_id: Option<String>,
    pub peer: Option<String>,
    pub force: Option<bool>,
}

pub async fn post_swarm_dialogue_action(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmDialogueActionPayload>,
) -> Response {
    let act = p.action.trim();
    if !valid_dialogue_action(act) {
        return bad_req("action must be close, mute, approve_memory, sweep, or checkin");
    }
    let mut owned_args: Vec<String> = Vec::new();
    match act {
        "close" | "mute" | "approve_memory" => {
            let tid = p.thread_id.unwrap_or_default();
            if !valid_id(&tid) {
                return bad_req("Valid thread_id required for close/mute/approve_memory");
            }
            let subcmd = match act {
                "close" => "dialogue-close",
                "mute" => "dialogue-mute",
                _ => "dialogue-approve-memory",
            };
            owned_args.push(subcmd.to_string());
            owned_args.push("--thread-id".to_string());
            owned_args.push(tid.trim().to_string());
        }
        "sweep" => {
            owned_args.push("dialogue-sweep".to_string());
            if p.force.unwrap_or(false) {
                owned_args.push("--force".to_string());
            }
        }
        "checkin" => {
            owned_args.push("dialogue-checkin".to_string());
            if let Some(ref peer) = p.peer {
                let pt = peer.trim();
                if !pt.is_empty() && pt != "auto" {
                    if !valid_id(pt) {
                        return bad_req("Invalid peer node_id");
                    }
                    owned_args.push("--peer".to_string());
                    owned_args.push(pt.to_string());
                }
            }
            if p.force.unwrap_or(false) {
                owned_args.push("--force".to_string());
            }
        }
        _ => return bad_req("Unsupported dialogue action"),
    }

    let timeout_secs = if act == "sweep" { 60 } else { 20 };
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, timeout_secs).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

// ── Idle Living & William James Curiosity Engine API ────────────────────────

pub async fn get_swarm_curiosity(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &["curiosity-status"], None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmCuriosityProfilePayload {
    pub profile: String,
}

pub async fn post_swarm_curiosity_profile(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmCuriosityProfilePayload>,
) -> Response {
    let prof = p.profile.trim();
    if !valid_curiosity_profile(prof) {
        return bad_req("profile must be rhythmic, high_activity, balanced_shift, circadian, or off");
    }
    match run_py_json(
        &state,
        "lib/agents/swarm_daemon.py",
        &["curiosity-profile", "--profile", prof],
        None,
        10,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmCuriositySeedPayload {
    pub topic: String,
    pub template: Option<String>,
    pub peer: Option<String>,
    pub topic_tag: Option<String>,
    pub context_refs: Option<Vec<String>>,
}

pub async fn post_swarm_curiosity_seed(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmCuriositySeedPayload>,
) -> Response {
    let topic = p.topic.trim();
    if topic.is_empty() || topic.len() > 1600 {
        return bad_req("topic must be 1..1600 characters");
    }
    let tpl = p.template.unwrap_or_else(|| "hypothesis_debate".to_string());
    if !valid_dialogue_template(&tpl) {
        return bad_req("Invalid curiosity dialogue template");
    }
    let peer = p.peer.unwrap_or_else(|| "auto".to_string());
    let peer_t = peer.trim();
    if !peer_t.is_empty() && peer_t != "auto" && !valid_id(peer_t) {
        return bad_req("Invalid peer node_id");
    }
    let tag = p.topic_tag.unwrap_or_else(|| "curiosity".to_string());
    let tag_t = tag.trim();
    if !tag_t.is_empty() && !valid_topic_tag(tag_t) {
        return bad_req("topic_tag must be [a-zA-Z0-9_-] (1..48 chars)");
    }

    let mut owned_args: Vec<String> = vec![
        "curiosity-seed".to_string(),
        format!("--topic={}", topic),
        "--template".to_string(),
        if tpl.trim().is_empty() { "hypothesis_debate".to_string() } else { tpl.trim().to_string() },
        "--peer".to_string(),
        if peer_t.is_empty() { "auto".to_string() } else { peer_t.to_string() },
        "--topic-tag".to_string(),
        if tag_t.is_empty() { "curiosity".to_string() } else { tag_t.to_string() },
    ];
    if let Some(refs) = p.context_refs {
        for r in refs.into_iter().take(10) {
            let rt = r.trim();
            if !rt.is_empty() && rt.len() <= 200 && !rt.contains('\n') && !rt.contains('\r') {
                owned_args.push(format!("--context-ref={}", rt));
            }
        }
    }
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmCuriosityActionPayload {
    pub action: String,
    pub peer: Option<String>,
    pub force: Option<bool>,
}

pub async fn post_swarm_curiosity_action(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmCuriosityActionPayload>,
) -> Response {
    let act = p.action.trim();
    if !valid_curiosity_action(act) {
        return bad_req("action must be mine, run, pause, or resume");
    }
    let mut owned_args: Vec<String> = Vec::new();
    match act {
        "mine" => owned_args.push("curiosity-mine".to_string()),
        "pause" => owned_args.push("curiosity-pause".to_string()),
        "resume" => owned_args.push("curiosity-resume".to_string()),
        "run" => {
            owned_args.push("curiosity-run".to_string());
            if let Some(ref peer) = p.peer {
                let pt = peer.trim();
                if !pt.is_empty() && pt != "auto" {
                    if !valid_id(pt) {
                        return bad_req("Invalid peer node_id");
                    }
                    owned_args.push("--peer".to_string());
                    owned_args.push(pt.to_string());
                }
            }
            if p.force.unwrap_or(false) {
                owned_args.push("--force".to_string());
            }
        }
        _ => return bad_req("Unsupported curiosity action"),
    }
    let timeout_secs = if act == "run" { 65 } else { 15 };
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, timeout_secs).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmCuriosityPacePayload {
    pub interval_sec: Option<i64>,
    pub dwell_sec: Option<i64>,
    pub daily_budget: Option<i64>,
    pub sweep_sec: Option<i64>,
    pub wake_cooldown_sec: Option<i64>,
    pub checkin_sec: Option<i64>,
    pub reset: Option<bool>,
}

pub async fn post_swarm_curiosity_pace(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmCuriosityPacePayload>,
) -> Response {
    let mut owned_args: Vec<String> = vec!["curiosity-pace".to_string()];
    if p.reset.unwrap_or(false) {
        owned_args.push("--reset".to_string());
    } else {
        if let Some(v) = p.interval_sec {
            if !(0..=86400).contains(&v) {
                return bad_req("interval_sec must be 0..=86400");
            }
            owned_args.push("--interval-sec".to_string());
            owned_args.push(v.to_string());
        }
        if let Some(v) = p.dwell_sec {
            if !(0..=7200).contains(&v) {
                return bad_req("dwell_sec must be 0..=7200");
            }
            owned_args.push("--dwell-sec".to_string());
            owned_args.push(v.to_string());
        }
        if let Some(v) = p.daily_budget {
            if !(0..=200).contains(&v) {
                return bad_req("daily_budget must be 0..=200");
            }
            owned_args.push("--daily-budget".to_string());
            owned_args.push(v.to_string());
        }
        if let Some(v) = p.sweep_sec {
            if !(60..=14400).contains(&v) {
                return bad_req("sweep_sec must be 60..=14400");
            }
            owned_args.push("--sweep-sec".to_string());
            owned_args.push(v.to_string());
        }
        if let Some(v) = p.wake_cooldown_sec {
            if !(15..=3600).contains(&v) {
                return bad_req("wake_cooldown_sec must be 15..=3600");
            }
            owned_args.push("--wake-cooldown-sec".to_string());
            owned_args.push(v.to_string());
        }
        if let Some(v) = p.checkin_sec {
            if !(0..=86400).contains(&v) {
                return bad_req("checkin_sec must be 0..=86400");
            }
            owned_args.push("--checkin-sec".to_string());
            owned_args.push(v.to_string());
        }
    }
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn get_swarm_proposals(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &["proposals-list", "--limit", "40"], None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmProposalsConfigPayload {
    pub enabled: Option<bool>,
    pub auto_remediate_tier_a: Option<bool>,
    pub tier_a_require_repro: Option<bool>,
    pub tier_a_max_per_day: Option<i64>,
    pub default_worker_backend: Option<String>,
    pub canonical_gitea_owner: Option<String>,
    pub agy_enabled: Option<bool>,
    pub agy_model: Option<String>,
    pub agy_max_runs_per_day: Option<i64>,
    pub agy_cooldown_sec: Option<i64>,
    pub agy_timeout_sec: Option<i64>,
    pub agy_effort: Option<String>,
    pub agy_sandbox_exec: Option<bool>,
    pub reset: Option<bool>,
}

pub async fn post_swarm_proposals_config(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmProposalsConfigPayload>,
) -> Response {
    let mut owned_args: Vec<String> = vec!["proposals-config".to_string()];
    if p.reset.unwrap_or(false) {
        owned_args.push("--reset".to_string());
    } else {
        if let Some(v) = p.enabled {
            owned_args.push("--set".to_string());
            owned_args.push(format!("enabled={}", v));
        }
        if let Some(v) = p.auto_remediate_tier_a {
            owned_args.push("--set".to_string());
            owned_args.push(format!("auto_remediate_tier_a={}", v));
        }
        if let Some(v) = p.tier_a_require_repro {
            owned_args.push("--set".to_string());
            owned_args.push(format!("tier_a_require_repro={}", v));
        }
        if let Some(v) = p.tier_a_max_per_day {
            if !(0..=20).contains(&v) {
                return bad_req("tier_a_max_per_day must be 0..=20");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("tier_a_max_per_day={}", v));
        }
        if let Some(ref wb) = p.default_worker_backend {
            if !valid_worker_backend(wb) {
                return bad_req("default_worker_backend must be lodge, agy, or auto");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("default_worker_backend={}", wb.trim()));
        }
        if let Some(ref own) = p.canonical_gitea_owner {
            let ot = own.trim();
            if ot != "auto" && !valid_id(ot) {
                return bad_req("canonical_gitea_owner must be 'auto' or a valid node_id");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("canonical_gitea_owner={}", ot));
        }
        if let Some(v) = p.agy_enabled {
            owned_args.push("--set".to_string());
            owned_args.push(format!("agy_enabled={}", v));
        }
        if let Some(ref m) = p.agy_model {
            let mt = m.trim();
            if !mt.is_empty() {
                if !valid_agy_model(mt) {
                    return bad_req("agy_model must be 1..=80 safe model slug chars");
                }
                owned_args.push("--set".to_string());
                owned_args.push(format!("agy_model={}", mt));
            }
        }
        if let Some(v) = p.agy_max_runs_per_day {
            if !(0..=25).contains(&v) {
                return bad_req("agy_max_runs_per_day must be 0..=25");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("agy_max_runs_per_day={}", v));
        }
        if let Some(v) = p.agy_cooldown_sec {
            if !(0..=86400).contains(&v) {
                return bad_req("agy_cooldown_sec must be 0..=86400");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("agy_cooldown_sec={}", v));
        }
        if let Some(v) = p.agy_timeout_sec {
            if !(120..=3600).contains(&v) {
                return bad_req("agy_timeout_sec must be 120..=3600");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("agy_timeout_sec={}", v));
        }
        if let Some(ref eff) = p.agy_effort {
            if !valid_agy_effort(eff) {
                return bad_req("agy_effort must be low, medium, high, xhigh, or max");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("agy_effort={}", eff.trim()));
        }
        if let Some(v) = p.agy_sandbox_exec {
            owned_args.push("--set".to_string());
            owned_args.push(format!("agy_sandbox_exec={}", v));
        }
    }
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmProposalActionPayload {
    pub key: String,
    pub action: String,
    pub worker_backend: Option<String>,
    pub agy_model: Option<String>,
    pub reason: Option<String>,
}

pub async fn post_swarm_proposals_action(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmProposalActionPayload>,
) -> Response {
    let key = p.key.trim().to_uppercase();
    if !valid_proposal_key(&key) {
        return bad_req("key must match SP-XXXXXX (6 uppercase hex chars)");
    }
    let act = p.action.trim();
    if !valid_proposal_action(act) {
        return bad_req("action must be accept or reject");
    }
    let mut owned_args: Vec<String> = Vec::new();
    match act {
        "accept" => {
            owned_args.push("proposals-accept".to_string());
            owned_args.push("--key".to_string());
            owned_args.push(key);
            owned_args.push("--approved-by".to_string());
            owned_args.push("web".to_string());
            if let Some(ref wb) = p.worker_backend {
                let wt = wb.trim();
                if !wt.is_empty() {
                    if !valid_worker_backend(wt) {
                        return bad_req("worker_backend must be lodge, agy, or auto");
                    }
                    owned_args.push("--worker".to_string());
                    owned_args.push(wt.to_string());
                }
            }
            if let Some(ref m) = p.agy_model {
                let mt = m.trim();
                if !mt.is_empty() {
                    if !valid_agy_model(mt) {
                        return bad_req("agy_model must be 1..=80 safe model slug chars");
                    }
                    owned_args.push("--model".to_string());
                    owned_args.push(mt.to_string());
                }
            }
        }
        "reject" => {
            owned_args.push("proposals-reject".to_string());
            owned_args.push("--key".to_string());
            owned_args.push(key);
            owned_args.push("--rejected-by".to_string());
            owned_args.push("web".to_string());
            if let Some(ref r) = p.reason {
                let rt = r.trim();
                if !rt.is_empty() {
                    if rt.len() > 400 || rt.contains('\n') || rt.contains('\r') {
                        return bad_req("reason must be <= 400 single-line chars");
                    }
                    owned_args.push(format!("--reason={}", rt));
                }
            }
        }
        _ => return bad_req("Unsupported proposal action"),
    }
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 25).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn get_swarm_offload(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &["offload-status"], None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmOffloadConfigPayload {
    pub offload_enabled: Option<bool>,
    pub idle_helper_enabled: Option<bool>,
    pub cron_offload_enabled: Option<bool>,
    pub prefer_local_when_idle: Option<bool>,
    pub allowed_helper_classes: Option<Vec<String>>,
    pub min_idle_sec_to_help: Option<i64>,
    pub max_helper_tasks_per_day: Option<i64>,
    pub max_offloads_per_day: Option<i64>,
    pub default_execution_class: Option<String>,
    pub reset: Option<bool>,
}

pub async fn post_swarm_offload_config(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmOffloadConfigPayload>,
) -> Response {
    let mut owned_args: Vec<String> = vec!["offload-config".to_string()];
    if p.reset.unwrap_or(false) {
        owned_args.push("--reset".to_string());
    } else {
        if let Some(v) = p.offload_enabled {
            owned_args.push("--set".to_string());
            owned_args.push(format!("offload_enabled={}", v));
        }
        if let Some(v) = p.idle_helper_enabled {
            owned_args.push("--set".to_string());
            owned_args.push(format!("idle_helper_enabled={}", v));
        }
        if let Some(v) = p.cron_offload_enabled {
            owned_args.push("--set".to_string());
            owned_args.push(format!("cron_offload_enabled={}", v));
        }
        if let Some(v) = p.prefer_local_when_idle {
            owned_args.push("--set".to_string());
            owned_args.push(format!("prefer_local_when_idle={}", v));
        }
        if let Some(ref classes) = p.allowed_helper_classes {
            let mut clean: Vec<String> = Vec::new();
            for c in classes.iter().take(12) {
                if !valid_offload_class(c) {
                    return bad_req("Invalid offload workload class in allowed_helper_classes");
                }
                clean.push(c.trim().to_string());
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("allowed_helper_classes={}", clean.join(",")));
        }
        if let Some(v) = p.min_idle_sec_to_help {
            if !(30..=7200).contains(&v) {
                return bad_req("min_idle_sec_to_help must be 30..=7200");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("min_idle_sec_to_help={}", v));
        }
        if let Some(v) = p.max_helper_tasks_per_day {
            if !(0..=100).contains(&v) {
                return bad_req("max_helper_tasks_per_day must be 0..=100");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("max_helper_tasks_per_day={}", v));
        }
        if let Some(v) = p.max_offloads_per_day {
            if !(0..=100).contains(&v) {
                return bad_req("max_offloads_per_day must be 0..=100");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("max_offloads_per_day={}", v));
        }
        if let Some(ref ec) = p.default_execution_class {
            if !valid_offload_exec_class(ec) {
                return bad_req("default_execution_class must be serial_wait or failback");
            }
            owned_args.push("--set".to_string());
            owned_args.push(format!("default_execution_class={}", ec.trim()));
        }
    }
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct SwarmOffloadEnqueuePayload {
    pub objective: String,
    pub workload_class: Option<String>,
    pub require_caps: Option<Vec<String>>,
    pub execution_class: Option<String>,
}

pub async fn post_swarm_offload_enqueue(
    State(state): State<Arc<AppState>>,
    Json(p): Json<SwarmOffloadEnqueuePayload>,
) -> Response {
    let obj = p.objective.trim();
    if obj.is_empty() || obj.len() > 2000 {
        return bad_req("objective must be 1..2000 characters");
    }
    let wc = p.workload_class.unwrap_or_else(|| "web_research".to_string());
    if !valid_offload_class(&wc) {
        return bad_req("Invalid workload_class");
    }
    let ec = p.execution_class.unwrap_or_else(|| "failback".to_string());
    if !valid_offload_exec_class(&ec) {
        return bad_req("execution_class must be serial_wait or failback");
    }
    let mut owned_args: Vec<String> = vec![
        "offload-enqueue".to_string(),
        "--workload-class".to_string(),
        wc.trim().to_string(),
        "--execution-class".to_string(),
        ec.trim().to_string(),
        format!("--objective={}", obj),
    ];
    if let Some(caps) = p.require_caps {
        let mut clean: Vec<String> = Vec::new();
        for c in caps.into_iter().take(10) {
            let ct = c.trim().to_lowercase();
            if ct.is_empty() {
                continue;
            }
            if !valid_cap_tag(&ct) {
                return bad_req("Invalid capability tag in require_caps");
            }
            clean.push(ct);
        }
        if !clean.is_empty() {
            owned_args.push("--require-cap".to_string());
            owned_args.push(clean.join(","));
        }
    }
    let arg_refs: Vec<&str> = owned_args.iter().map(|s| s.as_str()).collect();
    match run_py_json(&state, "lib/agents/swarm_daemon.py", &arg_refs, None, 10).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn get_swarm_recruits(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_protocol.py", &["recruits"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct RecruitActionPayload {
    pub request_id: Option<String>,
    pub from_node: Option<String>,
    pub reason: Option<String>,
}

pub async fn swarm_recruit_accept(
    State(state): State<Arc<AppState>>,
    Json(p): Json<RecruitActionPayload>,
) -> Response {
    let rid = p.request_id.unwrap_or_default();
    if !valid_request_id(&rid) {
        return bad_req("Valid request_id required");
    }
    match run_py_json(
        &state,
        "lib/agents/swarm_protocol.py",
        &["recruit-accept", "--request-id", rid.trim()],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn swarm_recruit_deny(
    State(state): State<Arc<AppState>>,
    Json(p): Json<RecruitActionPayload>,
) -> Response {
    let rid = p.request_id.unwrap_or_default();
    if !valid_request_id(&rid) {
        return bad_req("Valid request_id required");
    }
    let reason = p.reason.unwrap_or_else(|| "operator_denied".to_string());
    match run_py_json(
        &state,
        "lib/agents/swarm_protocol.py",
        &["recruit-deny", "--request-id", rid.trim(), "--reason", reason.trim()],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn swarm_recruit_clear_cooldown(
    State(state): State<Arc<AppState>>,
    Json(p): Json<RecruitActionPayload>,
) -> Response {
    let node = p.from_node.unwrap_or_default();
    if !valid_id(&node) {
        return bad_req("Valid from_node required");
    }
    match run_py_json(
        &state,
        "lib/agents/swarm_protocol.py",
        &["recruit-clear-cooldown", "--from-node", node.trim()],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize, Default)]
pub struct StandbyPayload {
    pub reason: Option<String>,
}

pub async fn swarm_standby(
    State(state): State<Arc<AppState>>,
    Json(p): Json<StandbyPayload>,
) -> Response {
    let reason = p.reason.unwrap_or_else(|| "operator".to_string());
    match run_py_json(
        &state,
        "lib/agents/swarm_protocol.py",
        &["standby", "--reason", reason.trim()],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, json!({ "status": "ok", "state": v })),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn swarm_resume(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_protocol.py", &["resume"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, json!({ "status": "ok", "state": v })),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn swarm_leave(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/agents/swarm_protocol.py", &["leave"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, json!({ "status": "ok", "state": v })),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct PeerTrustPayload {
    pub policy: String,
}

pub async fn set_swarm_peer_trust(
    State(state): State<Arc<AppState>>,
    Json(p): Json<PeerTrustPayload>,
) -> Response {
    if !valid_peer_tool_trust(&p.policy) {
        return bad_req("policy must be full_trust, ops_only, or reputation_gated");
    }
    match run_py_json(
        &state,
        "lib/agents/swarm_protocol.py",
        &["set-peer-trust", "--policy", p.policy.trim()],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, json!({ "status": "ok", "state": v })),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

// ── Live Bounded-Peer Priority FIFO Leases (UI + Direct HTTP Peers) ─────────

pub async fn get_ipc_leases(State(state): State<Arc<AppState>>) -> Response {
    match run_py_json(&state, "lib/ipc/lease_manager.py", &["status-all"], None, 5).await {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct LeaseAcquirePayload {
    pub endpoint_id: String,
    pub node_id: Option<String>,
    pub task_id: Option<String>,
    pub priority: Option<i32>,
    pub ttl_sec: Option<u32>,
    pub wait_timeout_sec: Option<u32>,
    pub allow_spillover: Option<bool>,
    pub compute_class: Option<String>,
    pub transport: Option<String>,
    pub ring_id: Option<String>,
    pub sender_rank: Option<u32>,
    pub swarm_addr: Option<String>,
    pub qos_tag: Option<String>,
}

fn header_str(headers: &HeaderMap, name: &str) -> Option<String> {
    headers
        .get(name)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

pub async fn acquire_ipc_lease(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(p): Json<LeaseAcquirePayload>,
) -> Response {
    if !valid_id(&p.endpoint_id) {
        return bad_req("Invalid endpoint_id");
    }
    let node_id = p
        .node_id
        .or_else(|| header_str(&headers, "x-lodge-node-id"))
        .unwrap_or_else(|| "http-peer".to_string());
    if !valid_id(&node_id) {
        return bad_req("Invalid node_id");
    }
    let task_id = p
        .task_id
        .or_else(|| header_str(&headers, "x-lodge-task-id"))
        .unwrap_or_else(|| "http-task".to_string());
    if !valid_request_id(&task_id) {
        return bad_req("Invalid task_id");
    }
    let prio = p
        .priority
        .or_else(|| header_str(&headers, "x-lodge-priority").and_then(|s| s.parse().ok()))
        .unwrap_or(50)
        .clamp(0, 1000)
        .to_string();
    let ttl = p.ttl_sec.unwrap_or(120).clamp(10, 3600).to_string();
    let wait_t = p.wait_timeout_sec.unwrap_or(60).clamp(1, 600).to_string();
    let cclass = p
        .compute_class
        .or_else(|| header_str(&headers, "x-lodge-compute-class"))
        .unwrap_or_else(|| "full_compute".to_string());
    if !valid_compute_class(&cclass) {
        return bad_req("Invalid compute_class");
    }
    let transport = p.transport.unwrap_or_else(|| "http".to_string());
    let ring_id = p.ring_id.unwrap_or_default();
    if !ring_id.trim().is_empty() && !valid_ring_id(&ring_id) {
        return bad_req("Invalid ring_id (expected 8 hex chars)");
    }
    let swarm_addr = p
        .swarm_addr
        .or_else(|| header_str(&headers, "x-lodge-swarm-addr"))
        .unwrap_or_default();
    if !swarm_addr.trim().is_empty() && !valid_swarm_addr(&swarm_addr) {
        return bad_req("Invalid X-Lodge-Swarm-Addr (expected RRRRRRRR:NNNNNNNN)");
    }
    let qos_tag = p
        .qos_tag
        .or_else(|| header_str(&headers, "x-lodge-swarm-qos"))
        .unwrap_or_default();
    if !qos_tag.trim().is_empty() && !valid_qos_tag(&qos_tag) {
        return bad_req("Invalid X-Lodge-Swarm-QoS (expected 4 hex chars)");
    }
    let sender_rank = p.sender_rank.unwrap_or(0).min(15).to_string();

    let mut args = vec![
        "acquire",
        "--endpoint", p.endpoint_id.trim(),
        "--node", node_id.trim(),
        "--task", task_id.trim(),
        "--priority", &prio,
        "--ttl", &ttl,
        "--wait-timeout", &wait_t,
        "--compute-class", cclass.trim(),
        "--transport", transport.trim(),
        "--ring-id", ring_id.trim(),
        "--sender-rank", &sender_rank,
        "--swarm-addr", swarm_addr.trim(),
        "--qos-tag", qos_tag.trim(),
    ];
    if p.allow_spillover.unwrap_or(false) {
        args.push("--allow-spillover");
    }

    match run_py_json(&state, "lib/ipc/lease_manager.py", &args, None, 8).await {
        Ok(v) => {
            let decision = v.get("decision").and_then(|d| d.as_str()).unwrap_or("");
            let status = if v.get("granted").and_then(|g| g.as_bool()).unwrap_or(false) {
                StatusCode::OK
            } else if matches!(decision, "UNKNOWN_RING" | "HOP_TTL_EXHAUSTED" | "RING_ADDR_MISMATCH") {
                StatusCode::FORBIDDEN
            } else {
                StatusCode::CONFLICT
            };
            no_store_json(status, v)
        }
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct LeaseRefPayload {
    pub endpoint_id: String,
    pub lease_id: Option<String>,
    pub node_id: Option<String>,
    pub task_id: Option<String>,
    pub ttl_sec: Option<u32>,
}

pub async fn renew_ipc_lease(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(p): Json<LeaseRefPayload>,
) -> Response {
    if !valid_id(&p.endpoint_id) {
        return bad_req("Invalid endpoint_id");
    }
    let lid = p
        .lease_id
        .or_else(|| header_str(&headers, "x-lodge-lease-id"))
        .unwrap_or_default();
    let nid = p
        .node_id
        .or_else(|| header_str(&headers, "x-lodge-node-id"))
        .unwrap_or_default();
    let tid = p
        .task_id
        .or_else(|| header_str(&headers, "x-lodge-task-id"))
        .unwrap_or_default();
    let ttl = p.ttl_sec.unwrap_or(120).clamp(10, 3600).to_string();
    match run_py_json(
        &state,
        "lib/ipc/lease_manager.py",
        &[
            "renew",
            "--endpoint", p.endpoint_id.trim(),
            "--lease-id", lid.trim(),
            "--node", nid.trim(),
            "--task", tid.trim(),
            "--ttl", &ttl,
        ],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

pub async fn release_ipc_lease(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(p): Json<LeaseRefPayload>,
) -> Response {
    if !valid_id(&p.endpoint_id) {
        return bad_req("Invalid endpoint_id");
    }
    let lid = p
        .lease_id
        .or_else(|| header_str(&headers, "x-lodge-lease-id"))
        .unwrap_or_default();
    let nid = p
        .node_id
        .or_else(|| header_str(&headers, "x-lodge-node-id"))
        .unwrap_or_default();
    let tid = p
        .task_id
        .or_else(|| header_str(&headers, "x-lodge-task-id"))
        .unwrap_or_default();
    match run_py_json(
        &state,
        "lib/ipc/lease_manager.py",
        &[
            "release",
            "--endpoint", p.endpoint_id.trim(),
            "--lease-id", lid.trim(),
            "--node", nid.trim(),
            "--task", tid.trim(),
        ],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[derive(Deserialize)]
pub struct LeaseControlPayload {
    pub endpoint_id: String,
    pub action: String,
    pub reason: Option<String>,
}

pub async fn control_ipc_lease(
    State(state): State<Arc<AppState>>,
    Json(p): Json<LeaseControlPayload>,
) -> Response {
    if !valid_id(&p.endpoint_id) {
        return bad_req("Invalid endpoint_id");
    }
    if !valid_lease_control_action(&p.action) {
        return bad_req("action must be standby, resume, drain, or unstick");
    }
    let reason = p.reason.unwrap_or_default();
    match run_py_json(
        &state,
        "lib/ipc/lease_manager.py",
        &[
            p.action.trim(),
            "--endpoint", p.endpoint_id.trim(),
            "--reason", reason.trim(),
        ],
        None,
        5,
    )
    .await
    {
        Ok(v) => no_store_json(StatusCode::OK, v),
        Err((code, msg)) => no_store_json(code, json!({ "status": "error", "message": msg })),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_ids_and_secret_refs() {
        assert!(valid_id("george-home"));
        assert!(valid_id("tier1.local_0"));
        assert!(!valid_id(""));
        assert!(!valid_id("-bad"));
        assert!(!valid_id("bad;id"));
        assert!(valid_secret_ref("OPENROUTER_API_KEY"));
        assert!(!valid_secret_ref("openrouter_key"));
        assert!(!valid_secret_ref("KEY;RM"));
    }

    #[test]
    fn validates_4class_and_security_enums() {
        assert!(valid_compute_class("full_compute"));
        assert!(valid_compute_class("hybrid_edge"));
        assert!(valid_compute_class("thin_client"));
        assert!(valid_compute_class("standalone_endpoint"));
        assert!(!valid_compute_class("unknown"));
        assert!(valid_tls_mode("mtls"));
        assert!(!valid_tls_mode("sslv2"));
        assert!(valid_recruit_policy("ask_operator"));
        assert!(!valid_recruit_policy("yolo"));
        assert!(valid_cert_path("/etc/lodge/certs/client.pem"));
        assert!(!valid_cert_path("/etc/lodge/../../etc/shadow"));
        assert!(!valid_cert_path("relative/path.pem"));
        assert!(valid_ring_id("A3F10C22"));
        assert!(!valid_ring_id("A3F10C2"));
        assert!(!valid_ring_id("ZZZZZZZZ"));
        assert!(valid_swarm_addr("A3F10C22:7B14C901"));
        assert!(!valid_swarm_addr("A3F10C22-7B14C901"));
        assert!(valid_qos_tag("1223"));
        assert!(!valid_qos_tag("12234"));
    }

    #[test]
    fn validates_dialogue_allowlists() {
        assert!(valid_dialogue_mode("active"));
        assert!(valid_dialogue_mode("batch_only"));
        assert!(!valid_dialogue_mode("yolo"));
        assert!(valid_dialogue_intent("peer_review"));
        assert!(valid_dialogue_intent("closure"));
        assert!(!valid_dialogue_intent("exec"));
        assert!(valid_dialogue_urgency("wake"));
        assert!(valid_dialogue_urgency("batch"));
        assert!(valid_dialogue_urgency("passive"));
        assert!(!valid_dialogue_urgency("urgent"));
        assert!(valid_dialogue_template("hypothesis_debate"));
        assert!(valid_dialogue_template(""));
        assert!(!valid_dialogue_template("evil_tpl"));
        assert!(valid_dialogue_tool_name("bash_exec"));
        assert!(valid_dialogue_tool_name("+crypto"));
        assert!(!valid_dialogue_tool_name("bash_exec;rm"));
        assert!(!valid_dialogue_tool_name("UPPER"));
        assert!(valid_dialogue_action("approve_memory"));
        assert!(valid_dialogue_action("close"));
        assert!(!valid_dialogue_action("drop_table"));
        assert!(valid_curiosity_profile("rhythmic"));
        assert!(valid_curiosity_profile("high_activity"));
        assert!(valid_curiosity_profile("balanced_shift"));
        assert!(valid_curiosity_profile("circadian"));
        assert!(valid_curiosity_profile("off"));
        assert!(!valid_curiosity_profile("hyperdrive"));
        assert!(valid_curiosity_action("mine"));
        assert!(valid_curiosity_action("run"));
        assert!(valid_curiosity_action("pause"));
        assert!(valid_curiosity_action("resume"));
        assert!(!valid_curiosity_action("exec"));
        assert!(valid_topic_tag("mqtt_failback"));
        assert!(!valid_topic_tag("bad;tag"));
        assert!(valid_proposal_key("SP-A1B2C3"));
        assert!(!valid_proposal_key("SP-a1b2c3"));
        assert!(!valid_proposal_key("P-A1B2C3"));
        assert!(valid_proposal_action("accept"));
        assert!(valid_proposal_action("reject"));
        assert!(!valid_proposal_action("merge"));
        assert!(valid_worker_backend("lodge"));
        assert!(valid_worker_backend("agy"));
        assert!(valid_worker_backend("auto"));
        assert!(!valid_worker_backend("root"));
        assert!(valid_agy_effort("medium"));
        assert!(valid_agy_effort("xhigh"));
        assert!(valid_agy_effort("max"));
        assert!(!valid_agy_effort("ultra"));
        assert!(valid_agy_model("gemini-4-neon-high"));
        assert!(valid_agy_model("Orchestrator (Neon)"));
        assert!(!valid_agy_model(""));
        assert!(!valid_agy_model("gemini-4-neon-high;rm -rf /"));
        assert!(valid_offload_class("web_research"));
        assert!(valid_offload_class("backtest_sim"));
        assert!(valid_offload_class("vision_analysis"));
        assert!(!valid_offload_class("sdr"));
        assert!(valid_offload_exec_class("serial_wait"));
        assert!(valid_offload_exec_class("failback"));
        assert!(!valid_offload_exec_class("force"));
        assert!(valid_cap_tag("web_search"));
        assert!(!valid_cap_tag("BAD;CAP"));
    }
}
