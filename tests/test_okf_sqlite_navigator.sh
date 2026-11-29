#!/bin/bash
# ── Test Suite: OKF Dynamic Codebase Graph & SQLite FTS5 BM25 Navigator ──────

source "$(dirname "$0")/framework.sh"
LODGE_DIR="$(cd "$(dirname "$0")/.." && pwd)"

test_start "OKF Codebase Graph, AST File Explorer & SQLite BM25 Navigator"

describe "1. Python OKF SQLite Indexer CLI & Database Schema"
  it "indexes OKF graph into .george/recall.db" && {
    out=$(python3 "$LODGE_DIR/lib/tools/okf_sqlite_indexer.py" --index 2>&1)
    assert_ok $?
    assert_contains "$out" "[OKF INDEXER] Indexed"
    assert_contains "$out" "symbols"
  }

  it "returns valid stats via --stats CLI" && {
    out=$(python3 "$LODGE_DIR/lib/tools/okf_sqlite_indexer.py" --stats --json 2>&1)
    assert_ok $?
    total=$(echo "$out" | jq '.total_modules // 0')
    [ "$total" -gt 300 ] || _test_fail "check failed at line $LINENO"
    subs=$(echo "$out" | jq '(.subsystem_breakdown | length) // 0')
    [ "$subs" -ge 10 ] || _test_fail "check failed at line $LINENO"
  }

  it "executes CLI FTS5 BM25 search for 'fifo'" && {
    out=$(python3 "$LODGE_DIR/lib/tools/okf_sqlite_indexer.py" --search "fifo" 2>&1)
    assert_ok $?
    assert_contains "$out" "fifo_ipc.sh"
    assert_contains "$out" "Asynchronous FIFO IPC"
  }

  it "executes CLI FTS5 BM25 search with subsystem filter" && {
    out=$(python3 "$LODGE_DIR/lib/tools/okf_sqlite_indexer.py" --search "router" --subsystem "tools" 2>&1)
    assert_ok $?
    assert_contains "$out" "event_router.sh"
  }

LIVE_WEB_UP=0
if curl -fsS --max-time 2 "http://127.0.0.1:3000/api/okf/graph" >/dev/null 2>&1; then
  LIVE_WEB_UP=1
fi

describe "2. Backend File Hierarchy Scanner (/api/files/list)"
  if [ "$LIVE_WEB_UP" -eq 1 ]; then
    FILES_LIST_RESP=$(curl -s "http://127.0.0.1:3000/api/files/list")
    it "scans all refactored subdirectories recursively" && {
      count=$(echo "$FILES_LIST_RESP" | jq '.total_files // 0')
      [ "$count" -gt 500 ] || _test_fail "expected >500 files, got $count"
    }

    it "returns lib subdirectories including lib/ipc, lib/tools, lib/core" && {
      echo "$FILES_LIST_RESP" | jq -e '.files[] | select(.path == "lib/ipc/fifo_ipc.sh")' >/dev/null || _test_fail "missing lib/ipc/fifo_ipc.sh"
      echo "$FILES_LIST_RESP" | jq -e '.files[] | select(.path == "lib/tools/event_router.sh")' >/dev/null || _test_fail "missing lib/tools/event_router.sh"
      echo "$FILES_LIST_RESP" | jq -e '.files[] | select(.path == "lib/core/react.sh")' >/dev/null || _test_fail "missing lib/core/react.sh"
    }

    it "includes AST exports count and categories in file metadata" && {
      cat=$(echo "$FILES_LIST_RESP" | jq -r '.files[] | select(.path == "lib/ipc/fifo_ipc.sh") | .category')
      [ -n "$cat" ] && [ "$cat" != "null" ] || _test_fail "missing category for fifo_ipc.sh"
      exp_count=$(echo "$FILES_LIST_RESP" | jq -r '.files[] | select(.path == "lib/ipc/fifo_ipc.sh") | .exports_count')
      [ "$exp_count" -gt 0 ] || _test_fail "expected exports_count > 0, got $exp_count"
    }

    it "provides hierarchical directory tree object" && {
      tree_type=$(echo "$FILES_LIST_RESP" | jq -r '.tree.type')
      [ "$tree_type" = "directory" ] || _test_fail "expected tree.type=directory, got $tree_type"
      echo "$FILES_LIST_RESP" | jq -e '.tree.children[] | select(.name == "lib")' >/dev/null || _test_fail "missing lib in directory tree"
    }
  else
    it "skips live /api/files/list checks when web server is offline" && {
      assert_eq "0" "$LIVE_WEB_UP"
    }
  fi

describe "3. OKF Graph and BM25 Endpoints (/api/okf/*)"
  if [ "$LIVE_WEB_UP" -eq 1 ]; then
    it "serves OKF JSON-LD graph via /api/okf/graph" && {
      resp=$(curl -s "http://127.0.0.1:3000/api/okf/graph")
      assert_ok $?
      status=$(echo "$resp" | jq -r '.status')
      [ "$status" = "ok" ] || _test_fail "expected status=ok, got $status"
      nodes=$(echo "$resp" | jq '.nodes_count // 0')
      [ "$nodes" -gt 300 ] || _test_fail "expected >300 nodes, got $nodes"
    }

    it "performs BM25 search via /api/okf/search?q=fifo" && {
      resp=$(curl -s "http://127.0.0.1:3000/api/okf/search?q=fifo")
      assert_ok $?
      echo "$resp" | jq -e '.results[] | select(.name == "fifo_ipc.sh")' >/dev/null || _test_fail "fifo_ipc.sh not found in /api/okf/search?q=fifo results"
      score=$(echo "$resp" | jq -r '.results[0].bm25_score')
      [ -n "$score" ] && [ "$score" != "null" ] || _test_fail "missing bm25_score on top result"
    }

    it "filters by subsystem via /api/okf/search?subsystem=tools" && {
      resp=$(curl -s "http://127.0.0.1:3000/api/okf/search?subsystem=tools&limit=20")
      assert_ok $?
      # every hit must belong to the requested subsystem (result ranking is data-dependent)
      echo "$resp" | jq -e '(.results | length) > 0 and all(.results[]; (.subsystem // .subsystem_name // "") | test("tools"))' >/dev/null || _test_fail "subsystem filter returned foreign or no results"
    }

    it "protects POST /api/okf/reindex behind X-Lodge-Token (or succeeds when token supplied)" && {
      if [ -n "${LODGE_API_TOKEN:-}" ]; then
        resp=$(curl -s -X POST -H "X-Lodge-Token: ${LODGE_API_TOKEN}" "http://127.0.0.1:3000/api/okf/reindex")
        st=$(echo "$resp" | jq -r '.status')
        [ "$st" = "ok" ] || _test_fail "expected status=ok with token, got $st"
      else
        code=$(curl -s -o /dev/null -w "%{http_code}" -X POST "http://127.0.0.1:3000/api/okf/reindex")
        [ "$code" = "401" ] || _test_fail "expected unauthenticated POST /api/okf/reindex to fail closed with 401, got $code"
      fi
    }
  else
    it "skips live /api/okf/* HTTP checks when web server is offline" && {
      assert_eq "0" "$LIVE_WEB_UP"
    }
  fi

describe "4. SQLite Query Studio OKF Database Integration"
  it "supports direct SQL queries against okf_modules" && {
    total=$(sqlite3 "$RECALL_DB" "SELECT count(*) FROM okf_modules;")
    [ "${total:-0}" -gt 300 ] || _test_fail "expected >300 okf_modules rows in sandbox DB, got ${total:-0}"
  }

  it "supports BM25 keyword search against okf_modules_fts" && {
    cnt=$(sqlite3 "$RECALL_DB" "SELECT count(*) FROM okf_modules_fts WHERE okf_modules_fts MATCH 'fifo';")
    [ "${cnt:-0}" -gt 0 ] || _test_fail "expected >0 okf_modules_fts matches for fifo, got ${cnt:-0}"
  }

describe "5. Workbench UI Structure & File Explorer Assets"
  it "includes OKF navigator tab and subpane in index.html" && {
    grep -q 'data-sub="okf"' "$LODGE_DIR/web/static/index.html" || _test_fail "OKF chronicle tab button missing"
    grep -q 'id="subpane-okf"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="okfBm25SearchInput"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="okfModuleList"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
  }

  it "includes sidebar mode switchers in index.html" && {
    grep -q 'id="btnSidebarModeCat"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
    grep -q 'id="btnSidebarModeTree"' "$LODGE_DIR/web/static/index.html" || _test_fail "check failed at line $LINENO"
  }

  it "includes OKF navigator controller and openVimFile in app.js" && {
    grep -q 'loadOkfNavigator' "$LODGE_DIR/web/static/app.js" || _test_fail "check failed at line $LINENO"
    grep -q 'window.openVimFile' "$LODGE_DIR/web/static/app.js" || _test_fail "check failed at line $LINENO"
    grep -q 'renderTreeNode' "$LODGE_DIR/web/static/app.js" || _test_fail "check failed at line $LINENO"
  }

  it "includes sidebar tree and OKF navigator CSS in app.css" && {
    grep -q '\.sidebar-mode-switcher' "$LODGE_DIR/web/static/app.css" || _test_fail "check failed at line $LINENO"
    grep -q '\.sidebar-tree-folder' "$LODGE_DIR/web/static/app.css" || _test_fail "check failed at line $LINENO"
    grep -q '\.okf-module-card' "$LODGE_DIR/web/static/app.css" || _test_fail "check failed at line $LINENO"
    grep -q '\.okf-badge-score' "$LODGE_DIR/web/static/app.css" || _test_fail "check failed at line $LINENO"
  }

test_end
