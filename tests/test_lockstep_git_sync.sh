#!/usr/bin/env bash
# Hermetic tests for lockstep git sync across develop, ecotype/<node>, gitea, and origin
# (lib/agents/pr.sh:pr_sync_develop_remotes & lib/agents/swarm_daemon.py:_run_local_code_sync).
set -uo pipefail
TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$TEST_DIR/framework.sh"
LODGE_DIR="$GEORGE_TEST_REPO"
PY="${LODGE_DIR}/.venv/bin/python"; [ -x "$PY" ] || PY=python3

source "$LODGE_DIR/lib/ui/ui.sh" 2>/dev/null || true
source "$LODGE_DIR/lib/agents/pr.sh"

_git_init_ident() {
    local d="$1"
    git -C "$d" config user.name "George Test"
    git -C "$d" config user.email "george@example.test"
}

_setup_mesh() {
    local root="$1"
    mkdir -p "$root/gitea.git" "$root/origin.git" "$root/work" "$root/george_dir"
    git init --bare -b develop "$root/gitea.git" >/dev/null 2>&1
    git init --bare -b develop "$root/origin.git" >/dev/null 2>&1
    git init -b develop "$root/work" >/dev/null 2>&1
    _git_init_ident "$root/work"
    echo "base-v1" > "$root/work/base.txt"
    git -C "$root/work" add base.txt
    git -C "$root/work" commit -m "initial base" >/dev/null 2>&1
    git -C "$root/work" remote add gitea "$root/gitea.git"
    git -C "$root/work" remote add origin "$root/origin.git"
    git -C "$root/work" push gitea develop >/dev/null 2>&1
    git -C "$root/work" push origin develop >/dev/null 2>&1
    git -C "$root/work" checkout -b ecotype/george >/dev/null 2>&1
    git -C "$root/work" push gitea ecotype/george >/dev/null 2>&1
    git -C "$root/work" push origin ecotype/george >/dev/null 2>&1
}

_commit_on_bare_develop() {
    local bare="$1" fname="$2" content="$3" msg="$4"
    local tmp
    tmp=$(mktemp -d)
    git clone -b develop "$bare" "$tmp/c" >/dev/null 2>&1
    _git_init_ident "$tmp/c"
    printf '%s\n' "$content" > "$tmp/c/$fname"
    git -C "$tmp/c" add "$fname"
    git -C "$tmp/c" commit -m "$msg" >/dev/null 2>&1
    git -C "$tmp/c" push origin develop >/dev/null 2>&1
    local sha
    sha=$(git -C "$tmp/c" rev-parse HEAD)
    rm -rf "$tmp"
    echo "$sha"
}

test_start "lockstep_git_sync"

describe "Scenario 1: Gitea remediation PR merge syncs develop, ecotype/george, gitea, and origin in lockstep"
TMP1=$(mktemp -d)
_setup_mesh "$TMP1"
REM_SHA=$(_commit_on_bare_develop "$TMP1/gitea.git" "swarm_dialogue.py" "def fixed(): return True" "fix(remediation): SP-E2D407")
GEORGE_DIR="$TMP1/george_dir" PR_SYNC_ALLOW_IN_TESTS=1 pr_sync_develop_remotes "$TMP1/work"

assert_eq "$(git -C "$TMP1/work" rev-parse refs/heads/develop)" "$REM_SHA" "local develop advanced to gitea/develop"
assert_eq "$(git -C "$TMP1/origin.git" rev-parse refs/heads/develop)" "$REM_SHA" "origin/develop pushed in lockstep"
assert_eq "$(git -C "$TMP1/work" rev-parse HEAD)" "$REM_SHA" "checked-out ecotype/george fast-forwarded to remediation fix"
test -f "$TMP1/work/swarm_dialogue.py"; assert_ok $? "working copy contains merged remediation file"
assert_eq "$(git -C "$TMP1/gitea.git" rev-parse refs/heads/ecotype/george)" "$REM_SHA" "gitea/ecotype/george mirrored"
assert_eq "$(git -C "$TMP1/origin.git" rev-parse refs/heads/ecotype/george)" "$REM_SHA" "origin/ecotype/george mirrored"
rm -rf "$TMP1"

describe "Scenario 2: Diverged gitea/develop + origin/develop + ecotype-local commit converge cleanly without ecotype leakage"
TMP2=$(mktemp -d)
_setup_mesh "$TMP2"
# Ecotype-only commit on ecotype/george (must NEVER leak onto develop)
echo "george-only" > "$TMP2/work/ecotype_note.txt"
git -C "$TMP2/work" add ecotype_note.txt
git -C "$TMP2/work" commit -m "chore(ecotype): local george note" >/dev/null 2>&1
# Independent commits on gitea/develop (George PR) and origin/develop (Hiram fix)
_commit_on_bare_develop "$TMP2/gitea.git" "george_fix.py" "g = 1" "fix: george remediation" >/dev/null
_commit_on_bare_develop "$TMP2/origin.git" "hiram_fix.py" "h = 2" "fix: hiram pr_sweep guard" >/dev/null

GEORGE_DIR="$TMP2/george_dir" PR_SYNC_ALLOW_IN_TESTS=1 pr_sync_develop_remotes "$TMP2/work"

DEV_SHA=$(git -C "$TMP2/work" rev-parse refs/heads/develop)
assert_eq "$(git -C "$TMP2/gitea.git" rev-parse refs/heads/develop)" "$DEV_SHA" "gitea/develop matches reconciled develop"
assert_eq "$(git -C "$TMP2/origin.git" rev-parse refs/heads/develop)" "$DEV_SHA" "origin/develop matches reconciled develop"
git -C "$TMP2/work" cat-file -e "${DEV_SHA}:george_fix.py" 2>/dev/null; assert_ok $? "reconciled develop contains george_fix.py"
git -C "$TMP2/work" cat-file -e "${DEV_SHA}:hiram_fix.py" 2>/dev/null; assert_ok $? "reconciled develop contains hiram_fix.py"
git -C "$TMP2/work" cat-file -e "${DEV_SHA}:ecotype_note.txt" 2>/dev/null; assert_fail $? "ecotype-only file never leaks onto develop"
test -f "$TMP2/work/george_fix.py"; assert_ok $? "ecotype/george has george_fix.py"
test -f "$TMP2/work/hiram_fix.py"; assert_ok $? "ecotype/george has hiram_fix.py"
test -f "$TMP2/work/ecotype_note.txt"; assert_ok $? "ecotype/george preserves ecotype_note.txt"
ECO_SHA=$(git -C "$TMP2/work" rev-parse HEAD)
assert_eq "$(git -C "$TMP2/gitea.git" rev-parse refs/heads/ecotype/george)" "$ECO_SHA" "gitea/ecotype/george mirrored after 3-way sync"
assert_eq "$(git -C "$TMP2/origin.git" rev-parse refs/heads/ecotype/george)" "$ECO_SHA" "origin/ecotype/george mirrored after 3-way sync"
rm -rf "$TMP2"

describe "Scenario 3: Dirty tracked working tree is preserved untouched while develop still syncs"
TMP3=$(mktemp -d)
_setup_mesh "$TMP3"
echo "dirty-wip" >> "$TMP3/work/base.txt"
DEV_NEW=$(_commit_on_bare_develop "$TMP3/gitea.git" "clean_fix.py" "ok = True" "fix: clean")
OLD_ECO=$(git -C "$TMP3/work" rev-parse HEAD)
GEORGE_DIR="$TMP3/george_dir" PR_SYNC_ALLOW_IN_TESTS=1 pr_sync_develop_remotes "$TMP3/work"

assert_eq "$(git -C "$TMP3/work" rev-parse HEAD)" "$OLD_ECO" "dirty ecotype/george HEAD untouched"
assert_contains "$(cat "$TMP3/work/base.txt")" "dirty-wip" "dirty tracked WIP preserved"
assert_eq "$(git -C "$TMP3/work" rev-parse refs/heads/develop)" "$DEV_NEW" "refs/heads/develop still synced cleanly"
assert_eq "$(git -C "$TMP3/origin.git" rev-parse refs/heads/develop)" "$DEV_NEW" "origin/develop still pushed cleanly"
rm -rf "$TMP3"

describe "Scenario 4 & 5: swarm_daemon._run_local_code_sync handles ecotype 3-way merge and aborts on real conflict"
TMP4=$(mktemp -d)
_setup_mesh "$TMP4"
git -C "$TMP4/work" checkout -b ecotype/hiram >/dev/null 2>&1
echo "hiram-local" > "$TMP4/work/hiram_only.txt"
git -C "$TMP4/work" add hiram_only.txt
git -C "$TMP4/work" commit -m "chore(ecotype): hiram local" >/dev/null 2>&1
_commit_on_bare_develop "$TMP4/origin.git" "fleet_fix.py" "fleet = 1" "fix: fleet update" >/dev/null

SYNC_OK=$("$PY" - "$LODGE_DIR" "$TMP4/work" "$TMP4/george_dir" <<'PY'
import json, os, sys
from pathlib import Path
lodge_dir, work_dir, gdir = sys.argv[1], sys.argv[2], sys.argv[3]
os.environ["LODGE_DIR"] = work_dir
os.environ["GEORGE_DIR"] = gdir
sys.path.insert(0, os.path.join(lodge_dir, "lib", "agents"))
import swarm_daemon as sd
sd.LODGE_DIR = Path(work_dir)
res = sd._run_local_code_sync(remote="origin", branch="develop", restart_daemon=False)
print(json.dumps(res))
PY
)
assert_eq "$(echo "$SYNC_OK" | jq -r '.ok')" "true" "ecotype/hiram code_sync succeeded via clean 3-way merge"
test -f "$TMP4/work/fleet_fix.py"; assert_ok $? "ecotype/hiram working tree got fleet_fix.py"
test -f "$TMP4/work/hiram_only.txt"; assert_ok $? "ecotype/hiram kept hiram_only.txt"

# Now create a real line conflict on base.txt
echo "hiram-conflict-line" > "$TMP4/work/base.txt"
git -C "$TMP4/work" add base.txt
git -C "$TMP4/work" commit -m "ecotype conflict edit" >/dev/null 2>&1
_commit_on_bare_develop "$TMP4/origin.git" "base.txt" "develop-conflict-line" "develop conflict edit" >/dev/null

SYNC_CONFLICT=$("$PY" - "$LODGE_DIR" "$TMP4/work" "$TMP4/george_dir" <<'PY'
import json, os, sys
from pathlib import Path
lodge_dir, work_dir, gdir = sys.argv[1], sys.argv[2], sys.argv[3]
os.environ["LODGE_DIR"] = work_dir
os.environ["GEORGE_DIR"] = gdir
sys.path.insert(0, os.path.join(lodge_dir, "lib", "agents"))
import swarm_daemon as sd
sd.LODGE_DIR = Path(work_dir)
res = sd._run_local_code_sync(remote="origin", branch="develop", restart_daemon=False)
print(json.dumps(res))
PY
)
assert_eq "$(echo "$SYNC_CONFLICT" | jq -r '.ok')" "false" "real conflict rejected safely"
assert_eq "$(echo "$SYNC_CONFLICT" | jq -r '.error')" "merge_conflict" "error reports merge_conflict"
test -f "$TMP4/work/.git/MERGE_HEAD"; assert_fail $? "MERGE_HEAD cleanly aborted on conflict"
rm -rf "$TMP4"

test_end
