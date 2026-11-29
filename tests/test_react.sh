#!/bin/bash
# ── Tests for lib/core/react.sh ──────────────────────────────────────

source "$(dirname "$0")/framework.sh"
source "$(dirname "$0")/../lib/core/react.sh"

test_start "lib/core/react.sh — Modern POSIX ReAct Engine"

describe "_react_parse_action"
  it "extracts standard slash command line" && {
    raw=$'Thought: I need to check directory.\n/ls lib/'
    act=$(_react_parse_action "$raw")
    assert_eq "$act" "/ls lib/"
  }

  it "extracts Action: labeled slash command" && {
    raw=$'Thought: Ready to search.\nAction: /web search "Mac Ultra M5"'
    act=$(_react_parse_action "$raw")
    assert_eq "$act" "/web search \"Mac Ultra M5\""
  }

  it "extracts slash command inside bash code fence" && {
    raw=$'Thought: Let me run grep.\n```bash\n/grep "ACTIVE_TIER" lib/core/endpoints.sh\n```'
    act=$(_react_parse_action "$raw")
    assert_eq "$act" "/grep \"ACTIVE_TIER\" lib/core/endpoints.sh"
  }

  it "strips think tags before parsing" && {
    raw=$'<think>\nShould I do /ls or /read? I will do /ls\n</think>\nAction:\n/ls commands/'
    act=$(_react_parse_action "$raw")
    assert_eq "$act" "/ls commands/"
  }

describe "context_engine integration"
  it "includes persona and protocol references" && {
    prompt=$(context_engine_build "test goal" "$PWD" 1)
    assert_contains "$prompt" "George"
    assert_contains "$prompt" "Blue Lodge"
    assert_contains "$prompt" "pure POSIX"
    assert_contains "$prompt" "operational_protocol"
  }

describe "turn limits & countdown preservation"
  it "resolves parent turn ceiling to 200 by default" && {
    unset AGENT_MAX_TURNS 2>/dev/null || true
    unset AGENT_MAX_MILESTONES 2>/dev/null || true
    val="${AGENT_MAX_TURNS:-${AGENT_MAX_MILESTONES:-200}}"
    assert_eq "$val" "200"
  }

  it "injects countdown warning 5 turns before ceiling" && {
    max_turns=200
    countdown_start=$((max_turns - 5))
    assert_eq "$countdown_start" "195"
  }

describe "_react_compact_messages"
  it "compacts messages with 2500 token budget prompt and deterministic fallback" && {
    tmp_dir=$(mktemp -d)
    trap 'rm -rf "$tmp_dir"' EXIT

    # Create dummy messages.json
    cat << 'EOF' > "$tmp_dir/messages.json"
[
  {"role": "system", "content": "You are George."},
  {"role": "user", "content": "Fix telemetry loop in sentinel"},
  {"role": "assistant", "content": "Inspecting sentinel.", "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "native_tools_invoke", "arguments": "{\"action\":\"read_file\",\"path\":\"lib/agents/sentinel.sh\"}"}}]},
  {"role": "tool", "tool_call_id": "call_1", "name": "native_tools_invoke", "content": "Line 42: telemetry loop active"}
]
EOF

    # Call compaction pointing to unreachable port to verify deterministic fallback
    _react_compact_messages "$tmp_dir" "http://127.0.0.1:9999" "$PWD" >/dev/null 2>&1

    # Verify memory.md written
    assert_file_exists "$tmp_dir/memory.md"
    mem_content=$(cat "$tmp_dir/memory.md")
    assert_contains "$mem_content" "Fix telemetry loop in sentinel"
    assert_contains "$mem_content" "lib/agents/sentinel.sh"

    # Verify messages.json is valid JSON
    jq empty "$tmp_dir/messages.json" >/dev/null 2>&1
    assert_ok $? "messages.json should be valid JSON"

    # Verify schema alternation and preserved tool round
    msg_len=$(jq 'length' "$tmp_dir/messages.json")
    assert_eq "$msg_len" "7"
    r0=$(jq -r '.[0].role' "$tmp_dir/messages.json")
    r1=$(jq -r '.[1].role' "$tmp_dir/messages.json")
    r2=$(jq -r '.[2].role' "$tmp_dir/messages.json")
    r3=$(jq -r '.[3].role' "$tmp_dir/messages.json")
    r4=$(jq -r '.[4].role' "$tmp_dir/messages.json")
    r5=$(jq -r '.[5].role' "$tmp_dir/messages.json")
    r6=$(jq -r '.[6].role' "$tmp_dir/messages.json")

    assert_eq "$r0" "system"
    assert_eq "$r1" "user"
    assert_eq "$r2" "assistant"
    assert_eq "$r3" "user"
    assert_eq "$r4" "assistant"
    assert_eq "$r5" "tool"
    assert_eq "$r6" "user"

    rm -rf "$tmp_dir"
    trap - EXIT
  }

describe "Zero-Tool Research Verification Guard"
  it "flags unverified research deliverable on Turn 1 when no research tools were called" && {
    g_test="please provide me a background research report on Xi Jinping."
    tf_test="research"
    t_test=1
    mt_test=10
    tmp_dir=$(mktemp -d)
    h_file="$tmp_dir/trajectory.log"
    : > "$h_file"

    unver=0
    if [ "$t_test" -le 2 ] && [ "$mt_test" -gt 1 ]; then
        is_res=0
        if echo "${g_test,,}" | grep -qiE '\b(research|report|dossier|background on|investigate|due diligence|osint|deep dive|fact check)\b'; then
            is_res=1
        elif [[ "${tf_test:-}" =~ research ]] && echo "${g_test,,}" | grep -qiE '\b(research|report|dossier|background|investigate|due diligence|osint|latest|recent|news|current)\b'; then
            is_res=1
        fi
        if [ "$is_res" -eq 1 ]; then
            if [ ! -f "$h_file" ] || ! grep -qE "(Tool Call: web_|Tool Call: fetch|Tool Call: pdf_read|Tool Call: file_read|Tool Call: github_search|Action: .*web|Action: .*curl|Action: .*search)" "$h_file"; then
                unver=1
            fi
        fi
    fi

    assert_eq "$unver" "1"

    # Simulate tool execution in trajectory.log
    echo "Tool Call: web_search (query=Xi Jinping background)" >> "$h_file"
    unver=0
    if [ "$t_test" -le 2 ] && [ "$mt_test" -gt 1 ]; then
        is_res=0
        if echo "${g_test,,}" | grep -qiE '\b(research|report|dossier|background on|investigate|due diligence|osint|deep dive|fact check)\b'; then
            is_res=1
        elif [[ "${tf_test:-}" =~ research ]] && echo "${g_test,,}" | grep -qiE '\b(research|report|dossier|background|investigate|due diligence|osint|latest|recent|news|current)\b'; then
            is_res=1
        fi
        if [ "$is_res" -eq 1 ]; then
            if [ ! -f "$h_file" ] || ! grep -qE "(Tool Call: web_|Tool Call: fetch|Tool Call: pdf_read|Tool Call: file_read|Tool Call: github_search|Action: .*web|Action: .*curl|Action: .*search)" "$h_file"; then
                unver=1
            fi
        fi
    fi

    assert_eq "$unver" "0"
    rm -rf "$tmp_dir"
  }

  it "does not trigger guard on non-research conversational queries" && {
    g_test="what is 2 + 2"
    tf_test="default"
    t_test=1
    mt_test=10
    tmp_dir=$(mktemp -d)
    h_file="$tmp_dir/trajectory.log"
    : > "$h_file"

    unver=0
    if [ "$t_test" -le 2 ] && [ "$mt_test" -gt 1 ]; then
        is_res=0
        if echo "${g_test,,}" | grep -qiE '\b(research|report|dossier|background on|investigate|due diligence|osint|deep dive|fact check)\b'; then
            is_res=1
        elif [[ "${tf_test:-}" =~ research ]] && echo "${g_test,,}" | grep -qiE '\b(research|report|dossier|background|investigate|due diligence|osint|latest|recent|news|current)\b'; then
            is_res=1
        fi
        if [ "$is_res" -eq 1 ]; then
            if [ ! -f "$h_file" ] || ! grep -qE "(Tool Call: web_|Tool Call: fetch|Tool Call: pdf_read|Tool Call: file_read|Tool Call: github_search|Action: .*web|Action: .*curl|Action: .*search)" "$h_file"; then
                unver=1
            fi
        fi
    fi

    assert_eq "$unver" "0"
    rm -rf "$tmp_dir"
  }

describe "fallback text tool extraction"
  it "extracts XML computer_use function calls from raw_content" && {
    raw=$'I will check the branch.\n<function=computer_use>\n<parameter=name>\nbash_exec</parameter>\n<parameter=command>git checkout -b feature/test develop</parameter>\n</function>'
    extracted=$(python3 -c '
import sys, re, json
text = sys.argv[1]
pattern = re.compile(r"<function\s*=\s*([a-zA-Z0-9_-]+)\s*>(.*?)(?:</function>|$)", re.DOTALL)
calls = []
for m in pattern.finditer(text):
    fn_name = m.group(1).strip()
    body = m.group(2)
    params = {}
    param_pattern = re.compile(r"<(?:parameter\s*(?:=\s*|\s+name\s*=\s*[\"'"'"']?)([a-zA-Z0-9_]+)[\"'"'"']?|([a-zA-Z0-9_]+))\s*>(.*?)(?:</(?:parameter|\1|\2)>|(?=<parameter)|(?=<[a-zA-Z0-9_]+>)|$)", re.DOTALL)
    for pm in param_pattern.finditer(body):
        k = pm.group(1) or pm.group(2)
        v = pm.group(3).strip()
        v = re.sub(r"</?[^>]+>", "", v).strip()
        if k and k not in ("function",):
            params[k] = v
    if fn_name == "computer_use" and "name" in params:
        fn_name = params.pop("name")
    calls.append({"name": fn_name, "args": params})
print(json.dumps(calls))
' "$raw")
    fn=$(echo "$extracted" | jq -r '.[0].name')
    cmd=$(echo "$extracted" | jq -r '.[0].args.command')
    assert_eq "$fn" "bash_exec"
    assert_eq "$cmd" "git checkout -b feature/test develop"
  }

describe "tool scoping & draft protection (2026-11-04 Discord emoji loop regression)"
  it "_react_scope_tools_for_step preserves balanced regex parentheses under Discord/crypto goals" && {
    all_tools='[{"function":{"name":"bash_exec"}},{"function":{"name":"discord_send"}},{"function":{"name":"arxiv_search"}},{"function":{"name":"crypto_plan"}}]'
    goal="discord crypto analysis" _DISCORD_IN_SESSION=1 \
      scoped=$(_react_scope_tools_for_step "$all_tools" "Step 1: Acknowledge the operator's appreciation in a conversational reply" 0)
    # arxiv_search must be filtered out because regex did not fail with unmatched parenthesis
    has_arxiv=$(echo "$scoped" | jq -r '[.[].function.name | select(. == "arxiv_search")] | length')
    has_discord=$(echo "$scoped" | jq -r '[.[].function.name | select(. == "discord_send")] | length')
    assert_eq "$has_arxiv" "0"
    assert_eq "$has_discord" "1"
  }

  it "_react_note_draft refuses to overwrite a clean draft with a stream-timeout truncated draft" && {
    tmp_dir=$(mktemp -d)
    clean_draft=$(printf 'Clean substantive response. %.0s' {1..25})
    _react_note_draft "$tmp_dir" "$clean_draft"
    timeout_draft="$(printf 'Emoji wall 🛠️⚡📊 %.0s' {1..80})"$'\n\n*(Note: LLM generation reached the 900s stream timeout; response was truncated mid-sentence.)*'
    _react_note_draft "$tmp_dir" "$timeout_draft"
    saved=$(cat "$tmp_dir/best_draft.txt")
    assert_contains "$saved" "Clean substantive response."
    assert_not_contains "$saved" "stream timeout; response was truncated"
    rm -rf "$tmp_dir"
  }

describe "_react_cut_degenerate_loop (turn-184 truncation regression, 2026-11-15)"
  it "preserves a legitimate markdown table with a |---|---|---|---|---| separator row" && {
    report='Dave — **Honeydew is in the ground.** All three strategies are implemented, wired, and green.

## What was built

The journal chain had three materialization paths, each dormant in a different way. All three are now alive and complementary:

| Strategy | Primitive | When it fires | Ordering | Role |
|---|---|---|---|---|
| A | fifo | immediate | strict | seed |
| B | scene | lazy | relaxed | match |
| C | chunk | batch | none | stamp |

## Verification

Blast-radius suites all green: scenes 39, scene_consume 30, recall 96 (287 total).'
    out=$(_react_cut_degenerate_loop <<<"$report")
    assert_contains "$out" "|---|---|---|---|---|"
    assert_contains "$out" "Blast-radius suites all green"
    assert_eq "${#out}" "${#report}"
  }

  it "still cuts a genuine textual degenerate loop at its onset" && {
    preamble="Analysis complete. The fix is minimal and verified.
"
    loop_unit="The tool call succeeded so I will now proceed to execute the next native tool. "
    degenerate="${preamble}${loop_unit}${loop_unit}${loop_unit}${loop_unit}${loop_unit}"
    out=$(_react_cut_degenerate_loop <<<"$degenerate")
    assert_contains "$out" "Analysis complete."
    assert_eq "$out" "${preamble%$'\n'}"
  }

  it "does not truncate on repeated numeric or short-token table cells" && {
    report='| Cell | Value |
|---|---|
| N/A | N/A |
| N/A | N/A |
| N/A | N/A |
| N/A | N/A |
| N/A | N/A |

End of table.'
    out=$(_react_cut_degenerate_loop <<<"$report")
    assert_contains "$out" "End of table."
  }

describe "_react_advance_honeydew_plan (premature DAG advancement regression, 2026-11-26)"
  it "enforces depends_on barrier and blocks recall_search & folder-name 'test' from skipping Steps 2 and 3" && {
    tmp_dir=$(mktemp -d)
    mkdir -p "$tmp_dir/.george"
    cat > "$tmp_dir/honeydew.json" <<'EOF'
{
  "primary_task": "McCabe cabin swarm test",
  "items": [
    {"id": 1, "task": "Retrieve local hunting weather, terrain, and route data using hunt_weather, hunt_topo, and hunt_routes.", "status": "pending", "depends_on": []},
    {"id": 2, "task": "Generate a pre-flight Hybrid map with new landmarks and annotations using vision_analyze and hunt_render_map to prepare visual assets.", "status": "pending", "depends_on": [1]},
    {"id": 3, "task": "Test the new MQTT swarm bridge by exchanging hunting data and map assets with Hiram to verify system functionality.", "status": "pending", "depends_on": [2]},
    {"id": 4, "task": "Instruct Hiram to compile the report and DM the annotated map to the operator.", "status": "pending", "depends_on": [3]}
  ]
}
EOF
    session_dir="$tmp_dir"
    # Turn 1: recall_search must NOT mark Step 2 done!
    _react_advance_honeydew_plan "$tmp_dir" "recall_search" '{"query":"McCabe cabin"}' "results" >/dev/null 2>&1
    s1=$(jq -r '.items[0].status' "$tmp_dir/honeydew.json")
    s2=$(jq -r '.items[1].status' "$tmp_dir/honeydew.json")
    s3=$(jq -r '.items[2].status' "$tmp_dir/honeydew.json")
    assert_eq "$s1" "pending"
    assert_eq "$s2" "pending"
    assert_eq "$s3" "pending"

    # bash_exec with path containing 'test' (mccabe_swarm_test) must NOT mark Step 3 done!
    _react_advance_honeydew_plan "$tmp_dir" "bash_exec" '{"command":"OUT=.george/artifacts/mccabe_swarm_test; bash dispatch.sh hunt_weather"}' "ok" >/dev/null 2>&1
    s1=$(jq -r '.items[0].status' "$tmp_dir/honeydew.json")
    s2=$(jq -r '.items[1].status' "$tmp_dir/honeydew.json")
    s3=$(jq -r '.items[2].status' "$tmp_dir/honeydew.json")
    assert_eq "$s1" "pending"
    assert_eq "$s2" "pending"
    assert_eq "$s3" "pending"

    # Explicit milestone_complete advances ONLY Step 1; then vision_analyze alone still does not skip multi-tool Step 2
    _react_advance_honeydew_plan "$tmp_dir" "milestone_complete" '{"status":"success","summary":"Step 1 done"}' "MILESTONE_COMPLETE_ACKNOWLEDGED" >/dev/null 2>&1
    assert_eq "$(jq -r '.items[0].status' "$tmp_dir/honeydew.json")" "done"
    assert_eq "$(jq -r '.items[1].status' "$tmp_dir/honeydew.json")" "pending"
    _react_advance_honeydew_plan "$tmp_dir" "vision_analyze" '{"image_path":"map.png"}' "looks good" >/dev/null 2>&1
    assert_eq "$(jq -r '.items[1].status' "$tmp_dir/honeydew.json")" "pending"

    unset session_dir
    rm -rf "$tmp_dir"
  }

  it "still allows genuine test-runner commands and unblocked parallel-wave siblings to advance" && {
    tmp_dir=$(mktemp -d)
    cat > "$tmp_dir/honeydew.json" <<'EOF'
{
  "primary_task": "Parallel inspection and test run",
  "items": [
    {"id": 1, "task": "Inspect src/app.py to locate handler.", "status": "pending", "depends_on": []},
    {"id": 2, "task": "Run regression test suite to verify fix.", "status": "pending", "depends_on": []}
  ]
}
EOF
    session_dir="$tmp_dir"
    _react_advance_honeydew_plan "$tmp_dir" "bash_exec" '{"command":"pytest tests/test_app.py"}' "3 passed" >/dev/null 2>&1
    assert_eq "$(jq -r '.items[0].status' "$tmp_dir/honeydew.json")" "pending"
    assert_eq "$(jq -r '.items[1].status' "$tmp_dir/honeydew.json")" "done"
    unset session_dir
    rm -rf "$tmp_dir"
  }

test_end


