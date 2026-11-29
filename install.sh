#!/bin/bash
# ═══════════════════════════════════════════════════════════════
# George (Blue Lodge) — Installation Script
# ═══════════════════════════════════════════════════════════════
# Run: bash install.sh
# Installs George, configures Ollama model, sets up shell.
set -euo pipefail

# ── Error trap: print what failed so the user can troubleshoot ──
_install_error() {
    local exit_code=$?
    local line_no=$1
    echo ""
    printf " \033[38;5;203m✗ Install failed at line %s (exit code %s)\033[0m\n" "$line_no" "$exit_code"
    printf " \033[2mCommand: %s\033[0m\n" "$BASH_COMMAND"
    printf " \033[2mLODGE_DIR=%s\033[0m\n" "${LODGE_DIR:-unset}"
    printf " \033[2mRe-run with: bash -x install.sh  (for full trace)\033[0m\n"
    echo ""
}
trap '_install_error $LINENO' ERR

# Detect where this script lives — install relative to clone location
# Always use the script's actual directory (ignore stale LODGE_DIR from prior installs)
_SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LODGE_DIR="$_SCRIPT_DIR"
GEORGE_DIR="${GEORGE_DIR:-$LODGE_DIR/.george}"

# ── Early cleanup: remove stale Blue Lodge config from ALL shell RC files ────
# This MUST run before anything else — a stale LODGE_DIR in .bashrc/.zshrc
# from a prior install to a different directory will break git, SSH, and aliases.
# We clean both files unconditionally so moving the install dir always works.
for _rc_file in "$HOME/.bashrc" "$HOME/.zshrc"; do
    if [ -f "$_rc_file" ] && grep -q '# ── Blue Lodge' "$_rc_file" 2>/dev/null; then
        sed -i '/# ── Blue Lodge/,/alias lghelp/d' "$_rc_file" 2>/dev/null
        sed -i '/# ── Blue Lodge Cloud Provider/,/^export [A-Z_]*_API_KEY=/d' "$_rc_file" 2>/dev/null || true
        sed -i '/^$/N;/^\n$/d' "$_rc_file" 2>/dev/null
    fi
done

BLUE='\033[38;5;33m'
GREEN='\033[38;5;114m'
YELLOW='\033[38;5;221m'
RED='\033[38;5;203m'
DIM='\033[2m'
BOLD='\033[1m'
RESET='\033[0m'

info()  { printf " ${BLUE}●${RESET} %s\n" "$1"; }
ok()    { printf " ${GREEN}✓${RESET} %s\n" "$1"; }
warn()  { printf " ${YELLOW}⚠${RESET} %s\n" "$1"; }
err()   { printf " ${RED}✗${RESET} %s\n" "$1"; }

# ── Source Common Module ──────────────────────────────────────
source "$_SCRIPT_DIR/install/common.sh"

SELECTED_PROFILE=""
CUSTOM_MODELS_DIR=""
LEGACY_MODE=0

while [ $# -gt 0 ]; do
    case "$1" in
        --profile)
            SELECTED_PROFILE="$2"
            shift 2
            ;;
        --models-dir)
            CUSTOM_MODELS_DIR="$2"
            shift 2
            ;;
        --legacy)
            LEGACY_MODE=1
            shift
            ;;
        --help|-h)
            echo "Usage: bash install.sh [options]"
            echo ""
            echo "Options:"
            echo "  --profile <profile>    Select profile: compute_node, workstation, api_server, mobile"
            echo "  --models-dir <path>    Specify custom GGUF models storage directory (default: ~/models)"
            echo "  --legacy               Run traditional monolithic installer"
            echo "  --help, -h             Show this help message"
            exit 0
            ;;
        *)
            shift
            ;;
    esac
done

detect_environment

if [ -z "$SELECTED_PROFILE" ] && [ -t 0 ] && [ "$LEGACY_MODE" -eq 0 ]; then
    echo ""
    echo -e "${BOLD}═══════════════════════════════════════════════════════════${RESET}"
    echo -e "${BOLD}  Blue Lodge — Deployment Profile Selector${RESET}"
    echo -e "${BOLD}═══════════════════════════════════════════════════════════${RESET}"
    echo "  Select deployment profile for this machine:"
    echo ""
    echo "  [1] Sovereign High-Power Compute Node (Dual-GPU RTX 4090/3090, 27B+ MTP, PRISM, Training Forge)"
    echo "  [2] Developer Workstation (WSL2 / Linux / macOS, 8B–14B models, Local UI)"
    echo "  [3] Headless Model API Server (Dedicated PRISM daemon serving /v1/chat/completions)"
    echo "  [4] Mobile / Edge Node (Termux / PRoot / iSH, 2B–4B edge models)"
    echo "  [5] Traditional Monolithic / All-In-One Legacy Installation"
    echo ""

    default_choice=2
    if [ "$GPU_COUNT" -ge 2 ] || [ "$VRAM_TOTAL_MB" -ge 20000 ]; then
        default_choice=1
    elif [ "$IS_TERMUX" -eq 1 ] || [ "$IS_PROOT" -eq 1 ] || [ "$IS_ISH" -eq 1 ]; then
        default_choice=4
    fi

    printf "  Enter selection [1-5, default: %s]: " "$default_choice"
    read -r user_choice
    user_choice="${user_choice:-$default_choice}"

    case "$user_choice" in
        1) SELECTED_PROFILE="compute_node" ;;
        2) SELECTED_PROFILE="workstation" ;;
        3) SELECTED_PROFILE="api_server" ;;
        4) SELECTED_PROFILE="mobile" ;;
        5) LEGACY_MODE=1 ;;
        *) SELECTED_PROFILE="workstation" ;;
    esac
fi

if [ -n "$SELECTED_PROFILE" ]; then
    case "$SELECTED_PROFILE" in
        compute_node)
            export CUSTOM_MODELS_DIR
            bash "$_SCRIPT_DIR/install/profile_compute_node.sh"
            exit 0
            ;;
        workstation)
            export CUSTOM_MODELS_DIR
            bash "$_SCRIPT_DIR/install/profile_workstation.sh"
            exit 0
            ;;
        api_server)
            export CUSTOM_MODELS_DIR
            bash "$_SCRIPT_DIR/install/profile_api_server.sh"
            exit 0
            ;;
        mobile)
            export CUSTOM_MODELS_DIR
            bash "$_SCRIPT_DIR/install/profile_mobile.sh"
            exit 0
            ;;
    esac
fi

# In legacy mode, ensure the model directory is also set up
setup_model_directory "$CUSTOM_MODELS_DIR" "$LODGE_DIR"

# ── Detect environment ────────────────────────────────────────
IS_TERMUX=0
IS_PROOT=0
IS_ISH=0
if [ -n "${TERMUX_VERSION:-}" ] || [ -d "/data/data/com.termux" ]; then
    IS_TERMUX=1
fi
# Detect proot-distro: uid 0 (proot fakes root), /host-rootfs, or PROOT_TMP_DIR.
# Inside proot, termux-api commands hang forever — must NOT enable LODGE_TERMUX_API.
if [ "$(id -u)" = "0" ] || [ -d /host-rootfs ] || [ -n "${PROOT_TMP_DIR:-}" ]; then
    IS_PROOT=1
fi
# Detect iSH (Alpine Linux on iOS/iPadOS).
# iSH exposes /proc/ish/version; fallback: Alpine + i686 arch.
# No Ollama/llama-server possible — cloud providers only.
if [ -f /proc/ish/version ] || ([ -f /etc/os-release ] && grep -qi 'alpine' /etc/os-release 2>/dev/null && [ "$(uname -m)" = "i686" ]); then
    IS_ISH=1
fi

# Detect macOS / Mac.
# macOS can't run Ollama or llama-server locally in this Bash agent context,
# but CAN use remote inference nodes (SSH tunnel to a GPU server or Ollama host).
IS_MACOS=0
if [ "$(uname -s)" = "Darwin" ]; then
    IS_MACOS=1
fi

# ── Write shell config IMMEDIATELY after cleanup ─────────────
# This MUST happen before any fallible step (Ollama, model, etc.)
# so the config is never left in a stripped-but-not-rewritten state.
_lodge_shell_block() {
    local termux_line
    local ollama_models_line
    if [ "$IS_TERMUX" -eq 1 ] && [ "$IS_PROOT" -eq 0 ]; then
        termux_line='export LODGE_TERMUX_API=1        # Termux-API enabled (native Termux)'
        ollama_models_line='# export OLLAMA_MODELS="\$HOME/.ollama/models"  # Native Termux (default is correct)'
    else
        termux_line='# export LODGE_TERMUX_API=1      # Uncomment in native Termux for phone features'
        # Inside proot, $HOME=/root/ but Ollama models live in Termux-native home.
        # Without this, 'ollama serve' from proot sees zero models.
        if [ -d "/data/data/com.termux/files/home/.ollama/models" ]; then
            ollama_models_line='export OLLAMA_MODELS="/data/data/com.termux/files/home/.ollama/models"  # proot→Termux path'
        elif [ -d "/usr/share/ollama/.ollama/models" ]; then
            ollama_models_line='export OLLAMA_MODELS="/usr/share/ollama/.ollama/models" # Linux systemd path'
        else
            ollama_models_line='# export OLLAMA_MODELS=          # Set if Ollama models are at a non-default path'
        fi
    fi
    cat << SHELLEOF

# ── Blue Lodge ─────────────────────────────────────────────
export LODGE_DIR="$LODGE_DIR"
# Models: pick your own in the web UI (Models) or with /models. Only set these for an Ollama backend.
# export LODGE_MODEL_PRIMARY="<ollama-model-name>"
# export LODGE_MODEL_SECONDARY="<ollama-model-name>"
export PATH="\$HOME/.local/bin:\$HOME/.cargo/bin:\$PATH"
$termux_line
$ollama_models_line

# Aliases
alias lodge="\$LODGE_DIR/lodge"
alias lg="lodge"                    # Quick alias
alias lgi="lodge /init"             # Scaffold project
alias lgf="lodge /fix"              # Fix errors
alias lgt="lodge /test"             # Run tests
alias lgb="lodge /build"            # Build project
alias lgc="lodge /commit"           # Smart commit
alias lgp="lodge /push"             # Push to GitHub
alias lgs="lodge /status"           # Agent status
alias lgm="lodge /memory"           # Show memory
alias lgx="lodge /sandbox"          # Sandbox management
alias lgcl="lodge /clone"           # Clone repo
alias lghelp="lodge /help"          # Show help
SHELLEOF
}

_rc_written=0
for _rc_file in "$HOME/.zshrc" "$HOME/.bashrc"; do
    if [ -f "$_rc_file" ]; then
        _lodge_shell_block >> "$_rc_file"
        _rc_written=1
    fi
done

echo ""
printf " ${BOLD}⌂ George Installer${RESET}\n"
if [ "$IS_ISH" -eq 1 ]; then
    printf " ${DIM}Detected: iSH (Alpine Linux on iOS) — cloud/remote only${RESET}\n"
elif [ "$IS_MACOS" -eq 1 ]; then
    printf " ${DIM}Detected: macOS — cloud/remote inference mode${RESET}\n"
elif [ "$IS_TERMUX" -eq 1 ]; then
    printf " ${DIM}Detected: Termux (native Android)${RESET}\n"
fi
echo ""

# ── 1. Check dependencies ────────────────────────────────────
info "Checking dependencies..."

MISSING=()
command -v curl &>/dev/null  || MISSING+=("curl")
command -v jq   &>/dev/null  || MISSING+=("jq")
command -v awk  &>/dev/null  || MISSING+=("gawk")
command -v git  &>/dev/null  || MISSING+=("git")
command -v sqlite3 &>/dev/null || MISSING+=("sqlite3")
command -v rg &>/dev/null    || MISSING+=("ripgrep")
command -v python3 &>/dev/null || MISSING+=("python3")
(command -v mosquitto_pub &>/dev/null && command -v mosquitto_sub &>/dev/null) || MISSING+=("mosquitto-clients")
command -v openssl &>/dev/null || MISSING+=("openssl")
command -v ssh-keygen &>/dev/null || MISSING+=("openssh-client")

if [ ${#MISSING[@]} -gt 0 ]; then
    warn "Missing: ${MISSING[*]}"
    info "Installing..."
    if [ "$IS_MACOS" -eq 1 ]; then
        # macOS: use Homebrew
        if command -v brew &>/dev/null; then
            local_pkgs=()
            for dep in "${MISSING[@]}"; do
                case "$dep" in
                    python3) local_pkgs+=("python") ;;
                    mosquitto-clients) local_pkgs+=("mosquitto") ;;
                    openssh-client) local_pkgs+=("openssh") ;;
                    *) local_pkgs+=("$dep") ;;
                esac
            done
            brew install "${local_pkgs[@]}" 2>/dev/null || warn "Some brew installs failed"
        else
            warn "Homebrew not found — install from https://brew.sh then run install.sh again"
            warn "Or install manually: ${MISSING[*]}"
        fi
    elif [ "$IS_ISH" -eq 1 ] || command -v apk &>/dev/null; then
        # iSH / Alpine: use apk
        local_pkgs=()
        for dep in "${MISSING[@]}"; do
            case "$dep" in
                sqlite3) local_pkgs+=("sqlite") ;;
                openssh-client) local_pkgs+=("openssh-keygen") ;;
                *) local_pkgs+=("$dep") ;;
            esac
        done
        apk add --no-cache "${local_pkgs[@]}"
    elif [ "$IS_TERMUX" -eq 1 ] && [ "$IS_PROOT" -eq 0 ]; then
        # Native Termux package names (enables full Swarm v2.4 mTLS + Dialogue + code_sync!)
        local_pkgs=()
        for dep in "${MISSING[@]}"; do
            case "$dep" in
                sqlite3) local_pkgs+=("sqlite") ;;
                python3) local_pkgs+=("python") ;;
                mosquitto-clients) local_pkgs+=("mosquitto") ;;
                openssl) local_pkgs+=("openssl-tool") ;;
                openssh-client) local_pkgs+=("openssh") ;;
                *) local_pkgs+=("$dep") ;;
            esac
        done
        pkg install -y "${local_pkgs[@]}"
    elif command -v apt &>/dev/null; then
        if [ "$(id -u)" = "0" ]; then
            apt update -qq && apt install -y -qq "${MISSING[@]}"
        else
            sudo apt update -qq && sudo apt install -y -qq "${MISSING[@]}"
        fi
    elif command -v pkg &>/dev/null; then
        pkg install -y "${MISSING[@]}"
    else
        err "Cannot auto-install. Please install: ${MISSING[*]}"
        exit 1
    fi
fi
ok "Dependencies ready (including core Swarm v2.4 binaries)"

# Auto-seed .george/ecotype_manifest.json based on detected platform/capabilities (non-destructive)
if command -v python3 &>/dev/null && [ -f "$LODGE_DIR/lib/core/ecotype_probe.py" ]; then
    LODGE_DIR="$LODGE_DIR" GEORGE_DIR="${GEORGE_CONFIG_DIR:-$LODGE_DIR/.george}" \
        python3 "$LODGE_DIR/lib/core/ecotype_probe.py" auto-seed >/dev/null 2>&1 || true
fi

# ── 1b. Optional: PDF text extraction ────────────────────────
# pdftotext (poppler-utils) lets /web read PDF documents.
# Without it, George falls back to strings(1) — functional but
# lower fidelity. Skip to keep the install minimal.
if ! command -v pdftotext &>/dev/null; then
    printf "\n"
    info "Optional: pdftotext enables high-quality PDF text extraction."
    info "Without it, /web will still read PDFs using strings (basic fallback)."
    printf "  Install poppler-utils for better PDF support? [y/N] "
    read -r _install_poppler
    if [[ "$_install_poppler" =~ ^[Yy] ]]; then
        if [ "$IS_MACOS" -eq 1 ] && command -v brew &>/dev/null; then
            brew install poppler 2>/dev/null || warn "poppler install failed — will use fallback"
        elif [ "$IS_ISH" -eq 1 ] || command -v apk &>/dev/null; then
            apk add --no-cache poppler-utils 2>/dev/null || warn "poppler-utils install failed — will use fallback"
        elif [ "$IS_PROOT" -eq 1 ] && command -v apt &>/dev/null; then
            # proot-distro Ubuntu: apt works, pkg does not
            apt install -y -qq poppler-utils 2>/dev/null || warn "poppler-utils install failed — will use fallback"
        elif [ "$IS_TERMUX" -eq 1 ] && [ "$IS_PROOT" -eq 0 ]; then
            pkg install -y poppler 2>/dev/null || warn "poppler install failed — will use fallback"
        elif command -v apt &>/dev/null; then
            if [ "$(id -u)" = "0" ]; then
                apt install -y -qq poppler-utils 2>/dev/null || warn "poppler-utils install failed — will use fallback"
            elif command -v sudo &>/dev/null; then
                sudo apt install -y -qq poppler-utils 2>/dev/null || warn "poppler-utils install failed — will use fallback"
            else
                warn "poppler-utils install failed — no root/sudo privileges"
            fi
        elif command -v pkg &>/dev/null; then
            pkg install -y poppler-utils 2>/dev/null || warn "poppler-utils install failed — will use fallback"
        else
            warn "No supported package manager — install poppler-utils manually for PDF support"
        fi
    else
        info "Skipped — PDFs will use strings(1) fallback"
    fi
fi

# ── 1c. Rust Toolchain & Tree-sitter AST Intelligence CLI ───
if ! command -v tree-sitter &>/dev/null; then
    printf "\n"
    info "Installing tree-sitter AST CLI via Rust toolchain..."
    if ! command -v cc &>/dev/null && ! command -v gcc &>/dev/null; then
        if command -v apt &>/dev/null; then
            if [ "$(id -u)" = "0" ]; then
                apt update -qq 2>/dev/null && apt install -y -qq build-essential 2>/dev/null || true
            elif command -v sudo &>/dev/null; then
                sudo apt update -qq 2>/dev/null && sudo apt install -y -qq build-essential 2>/dev/null || true
            fi
        fi
    fi
    if ! command -v cargo &>/dev/null; then
        info "Rust toolchain not found. Installing via rustup..."
        curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
        [ -f "$HOME/.cargo/env" ] && source "$HOME/.cargo/env"
        export PATH="$HOME/.cargo/bin:$PATH"
    fi
    if command -v cargo &>/dev/null; then
        info "Running: cargo install tree-sitter-cli --locked"
        cargo install tree-sitter-cli --locked 2>/dev/null || warn "cargo install tree-sitter-cli failed; falling back to prebuilt binary"
    fi

    # Fallback to prebuilt binary across Linux (x86_64, aarch64/arm64) and macOS if cargo failed
    if ! command -v tree-sitter &>/dev/null; then
        local _ts_arch=""
        case "$(uname -m)" in
            x86_64|amd64)  _ts_arch="x64" ;;
            aarch64|arm64) _ts_arch="arm64" ;;
        esac
        local _ts_os=""
        case "$(uname -s)" in
            Linux)  _ts_os="linux" ;;
            Darwin) _ts_os="macos" ;;
        esac

        if [ -n "$_ts_arch" ] && [ -n "$_ts_os" ]; then
            local_ts_dir="$HOME/.local/bin"
            mkdir -p "$local_ts_dir"
            local _ts_url="https://github.com/tree-sitter/tree-sitter/releases/download/v0.26.7/tree-sitter-${_ts_os}-${_ts_arch}.gz"
            if curl -fsSL "$_ts_url" 2>/dev/null | gzip -d > "$local_ts_dir/tree-sitter" 2>/dev/null; then
                chmod +x "$local_ts_dir/tree-sitter"
                export PATH="$local_ts_dir:$PATH"
            fi
        fi
    fi

    if command -v tree-sitter &>/dev/null; then
        ok "tree-sitter $(tree-sitter --version 2>/dev/null || echo '') installed"
    else
        warn "tree-sitter CLI not installed; built-in POSIX awk/sed fallback active"
    fi
fi

# ── 1c. Optional: MQTT pub/sub messaging ─────────────────────
# mosquitto-clients (mosquitto_pub + mosquitto_sub) are small C
# binaries (~200 KB total) that give George MQTT capabilities.
# No Python, Node.js, or Java — pure C with only libc + libssl.
if ! command -v mosquitto_pub &>/dev/null; then
    printf "\n"
    info "Optional: mosquitto-clients enables MQTT pub/sub messaging."
    info "Without it, /mqtt commands will not be available."
    printf "  Install mosquitto-clients for MQTT support? [y/N] "
    read -r _install_mqtt
    if [[ "$_install_mqtt" =~ ^[Yy] ]]; then
        if [ "$IS_MACOS" -eq 1 ] && command -v brew &>/dev/null; then
            brew install mosquitto 2>/dev/null || warn "mosquitto-clients install failed"
        elif [ "$IS_ISH" -eq 1 ] || command -v apk &>/dev/null; then
            apk add --no-cache mosquitto-clients 2>/dev/null || warn "mosquitto-clients install failed"
        elif [ "$IS_PROOT" -eq 1 ] && command -v apt &>/dev/null; then
            apt install -y -qq mosquitto-clients 2>/dev/null || warn "mosquitto-clients install failed"
        elif [ "$IS_TERMUX" -eq 1 ] && [ "$IS_PROOT" -eq 0 ]; then
            pkg install -y mosquitto 2>/dev/null || warn "mosquitto install failed"
        elif command -v apt &>/dev/null; then
            if [ "$(id -u)" = "0" ]; then
                apt install -y -qq mosquitto-clients 2>/dev/null || warn "mosquitto-clients install failed"
            elif command -v sudo &>/dev/null; then
                sudo apt install -y -qq mosquitto-clients 2>/dev/null || warn "mosquitto-clients install failed"
            else
                warn "mosquitto-clients install failed — no root/sudo privileges"
            fi
        elif command -v pkg &>/dev/null; then
            pkg install -y mosquitto-clients 2>/dev/null || warn "mosquitto-clients install failed"
        else
            warn "No supported package manager — install mosquitto-clients manually for MQTT support"
        fi
    else
        info "Skipped — /mqtt commands will not be available"
    fi
fi

# ── 1c-2. Optional: Hugging Face Hub & Storage Bucket Sync ───
# huggingface-hub>=1.5.0 enables downloading gated base models and archiving
# promoted SVD-32 LoRA adapters to private Hugging Face repos or Storage Buckets.
if [ -x "$LODGE_DIR/.venv/bin/python" ] && ! "$LODGE_DIR/.venv/bin/python" -c "import huggingface_hub" >/dev/null 2>&1; then
    printf "\n"
    info "Optional: huggingface-hub enables Model Hub downloads and private HF Repo/Bucket adapter backups."
    info "Without it, local inference and Google Drive backups still work normally."
    printf "  Install optional huggingface-hub (>=1.5.0) into .venv? [y/N] "
    read -r _install_hf
    if [[ "$_install_hf" =~ ^[Yy] ]]; then
        if command -v uv &>/dev/null; then
            (cd "$LODGE_DIR" && uv pip install --python "$LODGE_DIR/.venv/bin/python" "huggingface-hub>=1.5.0") \
                && ok "huggingface-hub installed into .venv (pyproject extra: [hf])" \
                || warn "huggingface-hub install failed — install later via: uv sync --extra hf"
        else
            "$LODGE_DIR/.venv/bin/python" -m pip install -q "huggingface-hub>=1.5.0" \
                && ok "huggingface-hub installed into .venv" \
                || warn "huggingface-hub install failed — install later via: uv sync --extra hf"
        fi
    else
        info "Skipped — install anytime later with: uv sync --extra hf (or --extra train)"
    fi
fi

# ── 1d. Termux extras (gawk, procps, bc) ─────────────────────
# Termux ships mawk by default which has NUL byte issues.
# procps provides 'free' for vitals. bc for location math.
# Skip in proot-distro — these are standard Ubuntu packages.
if [ "$IS_TERMUX" -eq 1 ] && [ "$IS_PROOT" -eq 0 ]; then
    TERMUX_EXTRAS=()
    command -v gawk &>/dev/null || TERMUX_EXTRAS+=("gawk")
    command -v free &>/dev/null || TERMUX_EXTRAS+=("procps")
    command -v bc   &>/dev/null || TERMUX_EXTRAS+=("bc")
    if [ ${#TERMUX_EXTRAS[@]} -gt 0 ]; then
        info "Installing Termux extras: ${TERMUX_EXTRAS[*]}"
        pkg install -y "${TERMUX_EXTRAS[@]}"
    fi
    # Install termux-api if Termux:API app is present
    if [ ! -f "${PREFIX:-/data/data/com.termux/files/usr}/bin/termux-battery-status" ]; then
        info "Installing termux-api (phone integration)..."
        pkg install -y termux-api 2>/dev/null || warn "termux-api install failed — install manually: pkg install termux-api"
    fi
fi

# ── 1d. iSH extras (gawk, coreutils, grep, sed, bash) ────────
# iSH ships BusyBox with minimal tool variants. George needs
# GNU grep (-oE), GNU awk, GNU date, readlink, bash 4+, etc.
if [ "$IS_ISH" -eq 1 ]; then
    ISH_EXTRAS=()
    # bash 4+ for associative arrays, namerefs
    command -v bash &>/dev/null || ISH_EXTRAS+=("bash")
    # GNU grep for -oE (extended regex)
    command -v gawk &>/dev/null || ISH_EXTRAS+=("gawk")
    # GNU coreutils for readlink -f, mktemp, date, etc.
    command -v readlink &>/dev/null || ISH_EXTRAS+=("coreutils")
    # GNU grep — BusyBox grep lacks -oP
    grep --version 2>&1 | grep -q "GNU" || ISH_EXTRAS+=("grep")
    # GNU sed for in-place editing
    sed --version 2>&1 | grep -q "GNU" || ISH_EXTRAS+=("sed")
    if [ ${#ISH_EXTRAS[@]} -gt 0 ]; then
        info "Installing iSH extras: ${ISH_EXTRAS[*]}"
        apk add --no-cache "${ISH_EXTRAS[@]}" 2>/dev/null || warn "Some iSH extras failed — install manually: apk add ${ISH_EXTRAS[*]}"
    fi

    # iSH doesn't mount /dev/fd — Bash process substitution (<(...))
    # requires it. Create the symlink so while-read loops work.
    if [ ! -e /dev/fd ]; then
        if [ -d /proc/self/fd ]; then
            ln -sf /proc/self/fd /dev/fd 2>/dev/null && ok "/dev/fd symlinked (needed for Bash)" \
                || warn "/dev/fd missing — some recall features may not work"
        else
            warn "/dev/fd and /proc/self/fd missing — process substitution unavailable"
            warn "Some features (recall indexing) may use fallback paths"
        fi
    fi
fi

# ── 2. Backend Selection ─────────────────────────────────────
# Present a unified menu of inference backend options based on
# the detected platform. Users pick how George will run LLM calls.
_OLLAMA_AVAILABLE=0
_INSTALL_BACKEND=""      # local-ollama | local-llama | remote | cloud
_REMOTE_SSH_INPUT=""     # user@host if remote chosen

echo ""
printf " ${BOLD}How should George run LLM inference?${RESET}\n"
echo ""

if [ "$IS_ISH" -eq 1 ]; then
    # iSH: no local binaries — remote or cloud only
    printf "   ${BLUE}1)${RESET}  Cloud only       ${DIM}(Google, Groq, OpenAI, etc. — free tiers available)${RESET}\n"
    printf "   ${BLUE}2)${RESET}  Remote + Cloud   ${DIM}(SSH tunnel to GPU server + cloud API fallback)${RESET}\n"
    echo ""
    printf " ${YELLOW}→${RESET} Choose [1-2, default: 1]: "
    read -r _backend_choice
    case "${_backend_choice:-1}" in
        2) _INSTALL_BACKEND="remote-cloud" ;;
        *) _INSTALL_BACKEND="cloud"  ;;
    esac
elif [ "$IS_MACOS" -eq 1 ]; then
    # macOS: Ollama runs natively, remote and cloud also available
    printf "   ${BLUE}1)${RESET}  Local Ollama     ${DIM}(runs natively on macOS — install via Homebrew)${RESET}\n"
    printf "   ${BLUE}2)${RESET}  Remote + Cloud   ${DIM}(SSH tunnel to GPU server + cloud API fallback)${RESET}\n"
    printf "   ${BLUE}3)${RESET}  Cloud only       ${DIM}(Google, Groq, OpenAI, etc. — free tiers available)${RESET}\n"
    echo ""
    # Pre-select if Ollama is already installed
    _mac_default="3"
    command -v ollama &>/dev/null && _mac_default="1"
    printf " ${YELLOW}→${RESET} Choose [1-3, default: ${_mac_default}]: "
    read -r _backend_choice
    case "${_backend_choice:-$_mac_default}" in
        1) _INSTALL_BACKEND="local-ollama" ;;
        2) _INSTALL_BACKEND="remote-cloud" ;;
        *) _INSTALL_BACKEND="cloud"  ;;
    esac
else
    # Linux / Termux: full menu
    printf "   ${BLUE}1)${RESET}  Standard install  ${DIM}(Ollama + llama.cpp locally — recommended)${RESET}\n"
    printf "   ${BLUE}2)${RESET}  Remote + Cloud    ${DIM}(SSH tunnel to GPU server + cloud API — no local models)${RESET}\n"
    printf "   ${BLUE}3)${RESET}  Cloud only        ${DIM}(Google, Groq, OpenAI, etc. — free tiers available)${RESET}\n"
    echo ""
    # Pre-select based on what's already present
    _linux_default="1"
    printf " ${YELLOW}→${RESET} Choose [1-3, default: ${_linux_default}]: "
    read -r _backend_choice
    case "${_backend_choice:-$_linux_default}" in
        2) _INSTALL_BACKEND="remote-cloud" ;;
        3) _INSTALL_BACKEND="cloud"  ;;
        *) _INSTALL_BACKEND="standard" ;;
    esac
fi

# ── Execute backend selection ─────────────────────────────────
case "$_INSTALL_BACKEND" in
    standard|local-ollama)
        if command -v ollama &>/dev/null; then
            _OLLAMA_AVAILABLE=1
            ok "Ollama already installed"
        elif [ "$IS_MACOS" -eq 1 ]; then
            if command -v brew &>/dev/null; then
                info "Installing Ollama via Homebrew..."
                brew install ollama && _OLLAMA_AVAILABLE=1 && ok "Ollama installed"
            else
                warn "Homebrew not found — install Ollama from https://ollama.com"
                info "After installing, re-run this script."
            fi
        elif [ "$IS_TERMUX" -eq 1 ]; then
            info "Downloading Ollama for Termux (ARM64)..."
            OLLAMA_VER=$(curl -sf https://api.github.com/repos/ollama/ollama/releases/latest | jq -r '.tag_name' 2>/dev/null || echo "v0.6.2")
            OLLAMA_URL="https://github.com/ollama/ollama/releases/download/${OLLAMA_VER}/ollama-linux-arm64.tgz"
            mkdir -p "$HOME/.local/bin"
            curl -fSL "$OLLAMA_URL" | tar xz -C "$HOME/.local/bin/" 2>/dev/null \
                || curl -fSL "https://github.com/ollama/ollama/releases/download/${OLLAMA_VER}/ollama-linux-arm64" -o "$HOME/.local/bin/ollama"
            chmod +x "$HOME/.local/bin/ollama"
            export PATH="$HOME/.local/bin:$PATH"
            command -v ollama &>/dev/null && _OLLAMA_AVAILABLE=1 && ok "Ollama installed"
        else
            info "Installing Ollama..."
            curl -fsSL https://ollama.com/install.sh | sh || {
                warn "Ollama install failed ($(uname -m) may not be supported)"
            }
            command -v ollama &>/dev/null && _OLLAMA_AVAILABLE=1 && ok "Ollama installed"
        fi
        [ "$_OLLAMA_AVAILABLE" -eq 0 ] && warn "Ollama not available — run: lodge /provider use google"
        ;;

    remote-cloud)
        echo ""
        printf " ${BOLD}Remote GPU Node Setup${RESET}\n"
        printf " ${DIM}George will SSH-tunnel to a remote server running Ollama or llama-server.${RESET}\n"
        printf " ${DIM}You can complete full setup later with: lodge /remote setup user@host${RESET}\n"
        echo ""
        printf " Enter the SSH target (user@host), or press Enter to configure later: "
        read -r _REMOTE_SSH_INPUT
        if [ -n "$_REMOTE_SSH_INPUT" ] && ! _install_is_valid_ssh_target "$_REMOTE_SSH_INPUT"; then
            warn "Invalid SSH target format. Expected user@host — skipping remote config"
            _REMOTE_SSH_INPUT=""
        fi
        if [ -n "$_REMOTE_SSH_INPUT" ]; then
            # Persist minimal remote config so lodge startup finds it
            mkdir -p "$GEORGE_DIR"
            cat > "$GEORGE_DIR/remote.conf" << REMEOF
# George remote inference config (initial setup)
# Complete with: lodge /remote setup $_REMOTE_SSH_INPUT
REMOTE_SSH_TARGET=${_REMOTE_SSH_INPUT}
REMOTE_SSH_PORT=22
REMOTE_SSH_KEY=${GEORGE_DIR}/ssh/id_ed25519
REMOTE_OLLAMA_PORT=11434
REMOTE_LLAMACPP_PORT=8080
REMOTE_LOCAL_OLLAMA_PORT=11434
REMOTE_LOCAL_LLAMACPP_PORT=8080
REMOTE_FORWARD_HOST=localhost
REMOTE_JUMP_HOST=
REMEOF
            chmod 600 "$GEORGE_DIR/remote.conf"
            ok "Remote target saved: $_REMOTE_SSH_INPUT"
            info "Complete setup after install: lodge /remote setup $_REMOTE_SSH_INPUT"
        else
            info "Skipped — configure later: lodge /remote setup user@gpu-server"
        fi
        ;;

    cloud)
        # Cloud provider setup — handled in section 2b below
        info "Cloud provider selected — configuring next..."
        ;;
esac

# ── 2a. Optional add-ons for standard installs ───────────────
# Standard/local installs can optionally add remote and cloud.
if [ "$_INSTALL_BACKEND" = "standard" ] || [ "$_INSTALL_BACKEND" = "local-ollama" ]; then
    printf "\n"
    printf " ${DIM}Also set up a remote GPU node for offloading? (can configure later) [y/N]${RESET} "
    read -r _want_remote
    if [[ "$_want_remote" =~ ^[Yy] ]]; then
        printf " Enter the SSH target (user@host): "
        read -r _REMOTE_SSH_INPUT
        if [ -n "$_REMOTE_SSH_INPUT" ] && ! _install_is_valid_ssh_target "$_REMOTE_SSH_INPUT"; then
            warn "Invalid SSH target format. Expected user@host — skipping remote config"
            _REMOTE_SSH_INPUT=""
        fi
        if [ -n "$_REMOTE_SSH_INPUT" ]; then
            mkdir -p "$GEORGE_DIR"
            cat > "$GEORGE_DIR/remote.conf" << REMEOF
# George remote inference config (initial setup)
# Complete with: lodge /remote setup $_REMOTE_SSH_INPUT
REMOTE_SSH_TARGET=${_REMOTE_SSH_INPUT}
REMOTE_SSH_PORT=22
REMOTE_SSH_KEY=${GEORGE_DIR}/ssh/id_ed25519
REMOTE_OLLAMA_PORT=11434
REMOTE_LLAMACPP_PORT=8080
REMOTE_LOCAL_OLLAMA_PORT=11434
REMOTE_LOCAL_LLAMACPP_PORT=8080
REMOTE_FORWARD_HOST=localhost
REMOTE_JUMP_HOST=
REMEOF
            chmod 600 "$GEORGE_DIR/remote.conf"
            ok "Remote target saved: $_REMOTE_SSH_INPUT"
            info "Complete key setup after install: lodge /remote setup $_REMOTE_SSH_INPUT"
        fi
    fi
fi

# ── 2b. Cloud provider setup ─────────────────────────────────
# If Ollama isn't available (or the user prefers cloud), offer to
# configure a cloud provider so George works out of the box.
_INSTALL_PROVIDER=""
_INSTALL_PROVIDER_KEY_NAME=""
_INSTALL_PROVIDER_KEY_VALUE=""

_install_quote_sh() {
    local value="$1"
    printf "%q" "$value"
}

_install_is_safe_single_line() {
    local value="$1"
    [[ "$value" != *[[:cntrl:]]* ]]
}

_install_read_provider_env_key() {
    local key_name="$1"
    case "$key_name" in
        GOOGLE_AI_API_KEY) printf '%s' "${GOOGLE_AI_API_KEY:-}" ;;
        GROQ_API_KEY) printf '%s' "${GROQ_API_KEY:-}" ;;
        OPENAI_API_KEY) printf '%s' "${OPENAI_API_KEY:-}" ;;
        ANTHROPIC_API_KEY) printf '%s' "${ANTHROPIC_API_KEY:-}" ;;
        MISTRAL_API_KEY) printf '%s' "${MISTRAL_API_KEY:-}" ;;
        DEEPSEEK_API_KEY) printf '%s' "${DEEPSEEK_API_KEY:-}" ;;
        TOGETHER_API_KEY) printf '%s' "${TOGETHER_API_KEY:-}" ;;
        XAI_API_KEY) printf '%s' "${XAI_API_KEY:-}" ;;
        COHERE_API_KEY) printf '%s' "${COHERE_API_KEY:-}" ;;
        *) printf '' ;;
    esac
}

_install_is_valid_ssh_target() {
    local target="$1"
    [[ "$target" =~ ^[A-Za-z0-9._-]+@[A-Za-z0-9._:-]+$ ]]
}

_offer_cloud_setup() {
    echo ""
    printf " ${BOLD}Cloud Provider Setup${RESET}\n"
    printf " ${DIM}George can use cloud LLM APIs instead of (or alongside) local models.${RESET}\n"
    printf " ${DIM}Free tiers available from Google and Groq — no credit card needed.${RESET}\n"
    echo ""
    printf "   ${BLUE}google${RESET}      Google AI (Gemini) — free tier, recommended\n"
    printf "   ${BLUE}groq${RESET}        Groq — free tier, very fast\n"
    printf "   ${BLUE}openai${RESET}      OpenAI (GPT) — paid\n"
    printf "   ${BLUE}anthropic${RESET}   Anthropic (Claude) — paid\n"
    printf "   ${BLUE}mistral${RESET}     Mistral AI — free tier available\n"
    printf "   ${BLUE}deepseek${RESET}    DeepSeek — very cheap\n"
    printf "   ${BLUE}together${RESET}    Together AI — free tier available\n"
    printf "   ${BLUE}xai${RESET}         xAI (Grok) — paid\n"
    printf "   ${BLUE}cohere${RESET}      Cohere — free tier available\n"
    echo ""
    printf " Enter a provider name, or press Enter to skip: "
    read -r _chosen_provider

    [ -z "$_chosen_provider" ] && return 0

    # Normalize and validate
    case "$_chosen_provider" in
        google|gemini)      _INSTALL_PROVIDER="google";    _INSTALL_PROVIDER_KEY_NAME="GOOGLE_AI_API_KEY" ;;
        groq)               _INSTALL_PROVIDER="groq";      _INSTALL_PROVIDER_KEY_NAME="GROQ_API_KEY" ;;
        openai|gpt)         _INSTALL_PROVIDER="openai";    _INSTALL_PROVIDER_KEY_NAME="OPENAI_API_KEY" ;;
        anthropic|claude)   _INSTALL_PROVIDER="anthropic"; _INSTALL_PROVIDER_KEY_NAME="ANTHROPIC_API_KEY" ;;
        mistral)            _INSTALL_PROVIDER="mistral";   _INSTALL_PROVIDER_KEY_NAME="MISTRAL_API_KEY" ;;
        deepseek)           _INSTALL_PROVIDER="deepseek";  _INSTALL_PROVIDER_KEY_NAME="DEEPSEEK_API_KEY" ;;
        together)           _INSTALL_PROVIDER="together";  _INSTALL_PROVIDER_KEY_NAME="TOGETHER_API_KEY" ;;
        xai|grok)           _INSTALL_PROVIDER="xai";       _INSTALL_PROVIDER_KEY_NAME="XAI_API_KEY" ;;
        cohere)             _INSTALL_PROVIDER="cohere";     _INSTALL_PROVIDER_KEY_NAME="COHERE_API_KEY" ;;
        *)
            warn "Unknown provider '$_chosen_provider' — skipping cloud setup"
            return 0
            ;;
    esac

    # Check if the API key is already in the environment
    _existing_key=$(_install_read_provider_env_key "$_INSTALL_PROVIDER_KEY_NAME")
    if [ -n "$_existing_key" ]; then
        ok "$_INSTALL_PROVIDER_KEY_NAME already set"
        _INSTALL_PROVIDER_KEY_VALUE="$_existing_key"
    else
        echo ""
        printf " ${DIM}Get your API key from the provider's dashboard.${RESET}\n"
        case "$_INSTALL_PROVIDER" in
            google)    printf " ${DIM}  → https://aistudio.google.com/apikey${RESET}\n" ;;
            groq)      printf " ${DIM}  → https://console.groq.com/keys${RESET}\n" ;;
            openai)    printf " ${DIM}  → https://platform.openai.com/api-keys${RESET}\n" ;;
            anthropic) printf " ${DIM}  → https://console.anthropic.com/settings/keys${RESET}\n" ;;
        esac
        printf " Enter your ${BOLD}$_INSTALL_PROVIDER_KEY_NAME${RESET}: "
        read -r _INSTALL_PROVIDER_KEY_VALUE

        if [ -z "$_INSTALL_PROVIDER_KEY_VALUE" ]; then
            warn "No API key entered — skipping cloud setup"
            _INSTALL_PROVIDER=""
            return 0
        fi

        if ! _install_is_safe_single_line "$_INSTALL_PROVIDER_KEY_VALUE"; then
            warn "API key contains invalid control characters — skipping cloud setup"
            _INSTALL_PROVIDER=""
            return 0
        fi
    fi

    ok "Cloud provider: $_INSTALL_PROVIDER"
}

if [ "$_INSTALL_BACKEND" = "cloud" ] || [ "$_INSTALL_BACKEND" = "remote-cloud" ]; then
    # Cloud was the primary choice (or remote+cloud) — must configure
    _offer_cloud_setup
    if [ -z "$_INSTALL_PROVIDER" ]; then
        warn "No provider configured — George will need one before it can run"
        warn "  Set later: lodge /provider use google"
    fi
elif [ "$_OLLAMA_AVAILABLE" -eq 1 ]; then
    # Local Ollama works — optionally add cloud for fallback
    printf "\n"
    printf " ${DIM}Also configure a cloud provider (for fallback or remote use)? [y/N]${RESET} "
    read -r _want_cloud
    if [[ "$_want_cloud" =~ ^[Yy] ]]; then
        _offer_cloud_setup
    fi
else
    # Local was chosen but install failed — offer cloud as recovery
    warn "Local backend not available — configuring a cloud provider instead"
    _offer_cloud_setup
fi

# Write provider config to shell RC (append after the existing Blue Lodge block)
if [ -n "$_INSTALL_PROVIDER" ]; then
    _provider_block=$(cat << 'PROVEOF'

# ── Blue Lodge Cloud Provider ──────────────────────────────
PROVEOF
    )
    _escaped_provider=$(_install_quote_sh "$_INSTALL_PROVIDER")
    _escaped_key=$(_install_quote_sh "$_INSTALL_PROVIDER_KEY_VALUE")
    _provider_block+=$'\n'"export GEORGE_PROVIDER=$_escaped_provider"
    _provider_block+=$'\n'"export $_INSTALL_PROVIDER_KEY_NAME=$_escaped_key"

    for _rc_file in "$HOME/.zshrc" "$HOME/.bashrc"; do
        if [ -f "$_rc_file" ] && grep -q '# ── Blue Lodge' "$_rc_file" 2>/dev/null; then
            echo "$_provider_block" >> "$_rc_file"
        fi
    done
    # Also export for this session so steps below can use it
    export GEORGE_PROVIDER="$_INSTALL_PROVIDER"
    export "$_INSTALL_PROVIDER_KEY_NAME=$_INSTALL_PROVIDER_KEY_VALUE"

    # Persist API key into keys.conf so George's runtime can find it.
    # The shell RC export works for new shell sessions, but the provider
    # system reads keys from keys.conf via api_get_key().
    _IST_CONFIG_DIR="${GEORGE_CONFIG_DIR:-$LODGE_DIR/.george}"
    _IST_KEYS_FILE="$_IST_CONFIG_DIR/keys.conf"
    mkdir -p "$_IST_CONFIG_DIR"
    chmod 700 "$_IST_CONFIG_DIR"
    # Source api.sh to get api_set_key if not already loaded
    if declare -f api_set_key &>/dev/null; then
        api_set_key "$_INSTALL_PROVIDER_KEY_NAME" "$_INSTALL_PROVIDER_KEY_VALUE"
        api_set_key "GEORGE_PROVIDER" "$_INSTALL_PROVIDER"
    else
        # Inline write: create keys.conf if missing, then upsert the keys
        if [ ! -f "$_IST_KEYS_FILE" ]; then
            touch "$_IST_KEYS_FILE"
            chmod 600 "$_IST_KEYS_FILE"
        fi
        # Remove existing lines, then append
        grep -v "^${_INSTALL_PROVIDER_KEY_NAME}=" "$_IST_KEYS_FILE" 2>/dev/null > "$_IST_KEYS_FILE.tmp" || true
        grep -v "^GEORGE_PROVIDER=" "$_IST_KEYS_FILE.tmp" 2>/dev/null > "$_IST_KEYS_FILE" || true
        rm -f "$_IST_KEYS_FILE.tmp"
        echo "${_INSTALL_PROVIDER_KEY_NAME}=${_INSTALL_PROVIDER_KEY_VALUE}" >> "$_IST_KEYS_FILE"
        echo "GEORGE_PROVIDER=${_INSTALL_PROVIDER}" >> "$_IST_KEYS_FILE"
        chmod 600 "$_IST_KEYS_FILE"
    fi
fi

# ── 3. Ensure Ollama is running ──────────────────────────────
if [ "$_OLLAMA_AVAILABLE" -eq 1 ]; then
    if ! curl -sf http://127.0.0.1:11434/api/tags &>/dev/null; then
        info "Starting Ollama..."
        local_tmpdir="${TMPDIR:-/tmp}"
        # Ensure Ollama can find models when started from proot-distro
        if [ "$IS_PROOT" -eq 1 ] && [ -d "/data/data/com.termux/files/home/.ollama/models" ]; then
            export OLLAMA_MODELS="/data/data/com.termux/files/home/.ollama/models"
        elif [ -d "/usr/share/ollama/.ollama/models" ]; then
            export OLLAMA_MODELS="/usr/share/ollama/.ollama/models"
        fi
        ollama serve > "$local_tmpdir/lodge-ollama.log" 2>&1 &
        sleep 3
        if ! curl -sf http://127.0.0.1:11434/api/tags &>/dev/null; then
            err "Ollama failed to start. Check $local_tmpdir/lodge-ollama.log"
            exit 1
        fi
    fi
    ok "Ollama running"
fi

# ── 3b. Check llama.cpp (llama-server) ───────────────────────
# llama.cpp is the preferred inference backend — faster startup, lower
# memory overhead, and native GGUF support. Ollama manages GGUF
# downloads and serves as the fallback backend.
# Skip on iSH — no native binaries can run.
# Skip on macOS — use remote inference instead.
if [ "$IS_ISH" -eq 1 ] || [ "$IS_MACOS" -eq 1 ]; then
    _llama_server_found=0
else
info "Checking llama-server..."
_llama_server_found=0

# 1) Check LLAMA_CPP_SERVER_BIN if set explicitly
if [ -n "${LLAMA_CPP_SERVER_BIN:-}" ] && [ -x "$LLAMA_CPP_SERVER_BIN" ]; then
    _llama_server_found=1
    ok "llama-server found: $LLAMA_CPP_SERVER_BIN"
# 2) Check default build path (Termux / proot layout)
elif [ "$IS_TERMUX" -eq 1 ] || [ "$IS_PROOT" -eq 1 ]; then
    _termux_home="${HOME}"
    [ "$IS_PROOT" -eq 1 ] && _termux_home="/data/data/com.termux/files/home"
    _default_bin="${_termux_home}/llama.cpp/build/bin/llama-server"
    if [ -x "$_default_bin" ]; then
        _llama_server_found=1
        ok "llama-server found: $_default_bin"
    fi
    unset _termux_home _default_bin
# 3) Check PATH
elif command -v llama-server &>/dev/null; then
    _llama_server_found=1
    ok "llama-server found: $(command -v llama-server)"
fi

if [ "$_llama_server_found" -eq 0 ]; then
    warn "llama-server not found — Ollama will be used as the inference backend."
    info "To use llama.cpp (recommended), build it from source:"
    info "  git clone https://github.com/ggml-org/llama.cpp && cd llama.cpp"
    info "  cmake -B build && cmake --build build --config Release -j\$(nproc)"
    info "Then set LLAMA_CPP_SERVER_BIN in lodge.conf or your environment."
fi
fi  # end IS_ISH/IS_MACOS guard for llama-server

# ── 4. Models ────────────────────────────────────────────────
# Blue Lodge ships no model list and downloads nothing by default. You pick
# models yourself with the Model Workbench (web UI → Models) or /models in the
# terminal: search Hugging Face / ModelScope, check the fit against this
# machine, then approve a sha256-verified download. GGUFs you already have in
# MODELS_DIR show up in the Library automatically.
_models_dir="${MODELS_DIR:-${MODELS_HOST_DIR:-$HOME/models}}"
_lib_count=0
if command -v python3 >/dev/null 2>&1 && command -v jq >/dev/null 2>&1; then
    _lib_count=$(MODELS_DIR="$_models_dir" python3 "$LODGE_DIR/lib/tools/model_hub_cli.py" library --no-meta 2>/dev/null \
                 | jq -r '.totals.count // 0' 2>/dev/null || echo 0)
fi
if [ "${_lib_count:-0}" -gt 0 ] 2>/dev/null; then
    ok "Found ${_lib_count} GGUF file(s) in ${_models_dir} — open Models → Library to serve one"
else
    info "No GGUF models in ${_models_dir} yet."
    info "  Pick one: open the web UI → Models → Discover, or run: lodge then /models ask <what you need>"
fi

_default_model_installed=0
if [ "$_OLLAMA_AVAILABLE" -eq 1 ] && [ -n "${LODGE_MODEL_PRIMARY:-}" ] \
   && ollama list 2>/dev/null | grep -q "$LODGE_MODEL_PRIMARY"; then
    ok "Ollama model '$LODGE_MODEL_PRIMARY' is installed"
    _default_model_installed=1
fi

# ── 5. Verify Ollama API ─────────────────────────────────────
# Quick health check — confirm the Ollama server responds to API
# requests. We do NOT preload the model here; that would hold GPU/RAM
# for the keep_alive window and interfere with lodge's first run.
if [ "$_OLLAMA_AVAILABLE" -eq 0 ]; then
    info "Skipping API check — Ollama not available"
elif [ "${_default_model_installed:-0}" -eq 0 ]; then
    warn "Skipping API check — no default model installed"
else
    info "Verifying Ollama API..."
    if curl -sf --connect-timeout 5 --max-time 10 \
        http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
        ok "Ollama API responding — model will load on first use"
    else
        warn "Ollama API not responding — George may need Ollama restarted"
    fi
fi

# ── 6. Make lodge executable ─────────────────────────────────
chmod +x "$LODGE_DIR/lodge"
chmod +x "$LODGE_DIR/commands/"*.sh 2>/dev/null || true
ok "Scripts are executable"

# ── 6b. Local secrets (random SearXNG secret, localhost binds, secrets.env skeleton) ──
bash "$LODGE_DIR/scripts/infra/init_secrets.sh" || warn "Could not initialise local secrets (scripts/infra/init_secrets.sh)"

# ── 7. Bootstrap knowledge base ──────────────────────────────
info "Indexing knowledge base (FTS5)..."
if command -v sqlite3 &>/dev/null; then
    # Source the recall system and index all docs
    export LODGE_DIR
    export GEORGE_DIR
    mkdir -p "$GEORGE_DIR"
    source "$LODGE_DIR/lib/ui/ui.sh" 2>/dev/null || true
    source "$LODGE_DIR/lib/memory/recall.sh" 2>/dev/null
    if recall_available 2>/dev/null; then
        recall_reindex 2>/dev/null
        local_chunks=$(sqlite3 "$GEORGE_DIR/recall.db" "SELECT COUNT(*) FROM chunks;" 2>/dev/null || echo "0")
        ok "Knowledge base ready ($local_chunks chunks indexed)"
    else
        warn "sqlite3 FTS5 not available — recall will be disabled"
        warn "Install with: apt install sqlite3 (or: pkg install sqlite)"
    fi
else
    warn "sqlite3 not found — knowledge base not indexed"
    warn "George will auto-index on first run if sqlite3 is installed"
fi

# ── 8. Add to PATH ──────────────────────────────────────────
info "Setting up shell integration..."

# Create a bin symlink
mkdir -p "$HOME/.local/bin"
ln -sf "$LODGE_DIR/lodge" "$HOME/.local/bin/lodge"
ok "Symlinked: lodge → ~/.local/bin/lodge"

# ── 9. Shell config ─────────────────────────────────────────
# Already written at top of script (before any fallible step).
if [ "$_rc_written" -eq 1 ]; then
    ok "Shell config written (exports + aliases)"
else
    warn "No .zshrc or .bashrc found. Add manually:"
    echo "  export LODGE_DIR=\"$LODGE_DIR\""
    echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
fi

# ── 10. Remove old qwen-lab setup ────────────────────────────
if [ -f "$HOME/qwen-lab.sh" ]; then
    info "Found old qwen-lab.sh"
    printf " Remove it? [y/N] "
    read -r remove_lab
    if [[ "${remove_lab,,}" == "y"* ]]; then
        rm -f "$HOME/qwen-lab.sh"
        # Remove old model
        ok "Old setup cleaned"
    fi
fi

# ── Done ─────────────────────────────────────────────────────
echo ""
printf " ${GREEN}${BOLD}⌂ Blue Lodge installed!${RESET}\n"
printf " ${DIM}LODGE_DIR=$LODGE_DIR${RESET}\n"
echo ""
printf " ${DIM}Reload your shell, then:${RESET}\n"
echo ""
printf "   ${BLUE}lodge${RESET}                    # Interactive mode\n"
printf "   ${BLUE}lodge /init myapp rust${RESET}   # New Rust project\n"
printf "   ${BLUE}lodge \"add CLI parsing\"${RESET}  # Give it a task\n"
printf "   ${BLUE}lodge /help${RESET}              # All commands\n"
echo ""
printf " ${DIM}Or use short aliases: lg, lgi, lgf, lgt, lgb, lgc${RESET}\n"
echo ""
# Pick the best RC file to suggest for source command
if [ -f "$HOME/.zshrc" ]; then
    _suggest_rc="$HOME/.zshrc"
elif [ -f "$HOME/.bashrc" ]; then
    _suggest_rc="$HOME/.bashrc"
else
    _suggest_rc="~/.bashrc"
fi
printf " ${YELLOW}→ Run now:  source $_suggest_rc${RESET}\n"
echo ""
