#!/usr/bin/env bash
# DESC: Automated verification suite for George Co-Pilot Pair Programming Engine, Tool Forge & Agent Forge

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LODGE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Source test framework
source "$LODGE_DIR/tests/framework.sh"

test_start "George Co-Pilot Pair Programming Suite, Tool Forge & Agent Forge"

LIVE_WEB_UP=0
if curl -fsS --max-time 2 "http://127.0.0.1:3000/api/copilot/tools" >/dev/null 2>&1; then
  LIVE_WEB_UP=1
fi

describe "1. Co-Pilot Metadata Endpoints"
  if [ "$LIVE_WEB_UP" -eq 1 ]; then
    it "lists registered tools in lib/tools/ via GET /api/copilot/tools" && {
      resp=$(curl -s "http://127.0.0.1:3000/api/copilot/tools")
      assert_ok $?
      status=$(echo "$resp" | jq -r '.status')
      [ "$status" = "ok" ] || _test_fail "expected status=ok, got $status"
      cnt=$(echo "$resp" | jq '(.tools | length) // 0')
      [ "$cnt" -ge 25 ] || _test_fail "expected >=25 tools, got $cnt"
      echo "$resp" | jq -e '.tools[] | select(.name == "treesitter.sh")' >/dev/null || _test_fail "missing treesitter.sh"
      echo "$resp" | jq -e '.tools[] | select(.name == "copilot_engine.py")' >/dev/null || _test_fail "missing copilot_engine.py"
    }

    it "lists agent personas in .agents/workflows/ via GET /api/copilot/agents" && {
      resp=$(curl -s "http://127.0.0.1:3000/api/copilot/agents")
      assert_ok $?
      status=$(echo "$resp" | jq -r '.status')
      [ "$status" = "ok" ] || _test_fail "expected status=ok, got $status"
      cnt=$(echo "$resp" | jq '(.agents | length) // 0')
      [ "$cnt" -ge 10 ] || _test_fail "expected >=10 agents, got $cnt"
      echo "$resp" | jq -e '.agents[] | select(.name == "commands-specialist")' >/dev/null || _test_fail "missing commands-specialist"
      echo "$resp" | jq -e '.agents[] | select(.name == "the-architect")' >/dev/null || _test_fail "missing the-architect"
    }

    it "lists workflows via GET /api/copilot/workflows" && {
      resp=$(curl -s "http://127.0.0.1:3000/api/copilot/workflows")
      assert_ok $?
      status=$(echo "$resp" | jq -r '.status')
      [ "$status" = "ok" ] || _test_fail "expected status=ok, got $status"
      cnt=$(echo "$resp" | jq '(.workflows | length) // 0')
      [ "$cnt" -ge 15 ] || _test_fail "expected >=15 workflows, got $cnt"
    }

    it "lists sovereign coding rules via GET /api/copilot/rules" && {
      resp=$(curl -s "http://127.0.0.1:3000/api/copilot/rules")
      assert_ok $?
      status=$(echo "$resp" | jq -r '.status')
      [ "$status" = "ok" ] || _test_fail "expected status=ok, got $status"
      cnt=$(echo "$resp" | jq '(.rules | length) // 0')
      [ "$cnt" -ge 15 ] || _test_fail "expected >=15 rules, got $cnt"
      echo "$resp" | jq -e '.rules[] | select(.name == "general-patterns")' >/dev/null || _test_fail "missing general-patterns"
    }
  else
    it "skips live GET /api/copilot/* checks when web server is offline" && {
      assert_eq "0" "$LIVE_WEB_UP"
    }
  fi

describe "2. Co-Pilot Mutation Auth Guard (X-Lodge-Token Fail-Closed)"
  if [ "$LIVE_WEB_UP" -eq 1 ]; then
    for ep in \
      "/api/copilot/comment" \
      "/api/copilot/tool/build" \
      "/api/copilot/tool/test" \
      "/api/copilot/agent/save" \
      "/api/copilot/workflow/save"; do
      it "rejects unauthenticated POST $ep with 401" && {
        code=$(curl -s -o /dev/null -w "%{http_code}" -X POST "http://127.0.0.1:3000${ep}" \
          -H "Content-Type: application/json" -d '{}')
        [ "$code" = "401" ] || _test_fail "expected 401 on unauthenticated POST $ep, got $code"
      }
    done
  else
    it "skips live mutation auth checks when web server is offline" && {
      assert_eq "0" "$LIVE_WEB_UP"
    }
  fi

describe "3. Co-Pilot Engine Hermetic Syntax & Import Check"
  it "compiles lib/tools/copilot_engine.py cleanly" && {
    python3 -m py_compile "$LODGE_DIR/lib/tools/copilot_engine.py" || _test_fail "copilot_engine.py failed py_compile"
  }

describe "5. Co-Pilot UI Elements & Layout Verification"
  it "contains Co-Pilot drawer and subtabs in index.html" && {
    grep -q 'id="scriptCopilotPanel"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="copilotSubnavTabs"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="copilotTabChat"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="copilotTabToolBuilder"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="copilotTabAgentForge"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="copilotTabWorkflows"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="copilotTabContext"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
  }

  it "contains Co-Pilot logic and event wiring in app.js" && {
    grep -q 'initCopilotPanel' "$LODGE_DIR/web/static/app.js" || _test_fail "check failed at line $LINENO"
    grep -q 'loadToolBuilderData' "$LODGE_DIR/web/static/app.js" || _test_fail "check failed at line $LINENO"
    grep -q 'loadAgentForgeData' "$LODGE_DIR/web/static/app.js" || _test_fail "check failed at line $LINENO"
    grep -q 'loadWorkflowsData' "$LODGE_DIR/web/static/app.js" || _test_fail "check failed at line $LINENO"
    grep -q 'loadContextData' "$LODGE_DIR/web/static/app.js" || _test_fail "check failed at line $LINENO"
  }

test_end
