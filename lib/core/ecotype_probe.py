#!/usr/bin/env python3
"""Blue Lodge Sovereign Ecotype & Capability Probe (100% Python stdlib).

Probes the host OS, CLI binaries, Python environment (.venv or /opt/lodge-venv),
and optional hardware/containers to:
1. Auto-seed `.george/ecotype_manifest.json` during install/onboarding (without
   clobbering explicit user toggles unless `--force` is passed) so Termux/mobile
   and minimal containers never expose unavailable Tier 2/3 tools to the LLM.
2. Compute a compact `capabilities` list for Swarm heartbeat telemetry so thin
   nodes automatically discover which peer can handle `crypto`, `vision`, `drive`,
   `docker`, `tyler`, `sdr`, or `training` via `swarm_delegate_task`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

LODGE_DIR = Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))
GEORGE_DIR = Path(os.environ.get("GEORGE_DIR", os.environ.get("GEORGE_CONFIG_DIR", LODGE_DIR / ".george")))


def _detect_platform(*, simulate_termux: bool = False) -> str:
    if simulate_termux or os.environ.get("TERMUX_VERSION") or shutil.which("termux-info") or Path("/data/data/com.termux").exists():
        return "android_termux"
    if Path("/var/run/secrets/kubernetes.io").exists():
        return "k3s"
    try:
        ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
        if "microsoft" in ver or "wsl" in ver:
            return "wsl2"
    except OSError:
        pass
    return sys.platform


def _venv_python() -> str | None:
    for cand in (
        LODGE_DIR / ".venv" / "bin" / "python",
        Path("/opt/lodge-venv/bin/python"),
        Path.home() / "blue-lodge" / ".venv" / "bin" / "python",
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _probe_python_modules(mod_names: list[str], *, simulate_termux: bool = False) -> dict[str, bool]:
    """Check module availability in the active .venv/container venv (or current interpreter)."""
    if simulate_termux:
        return {m: (m in ("yaml", "google.auth")) for m in mod_names}
    vpy = _venv_python()
    if vpy and os.path.abspath(vpy) != os.path.abspath(sys.executable):
        code = (
            "import importlib.util, json, sys; "
            "out = {};\n"
            "for m in sys.argv[1:]:\n"
            "  try: out[m] = (importlib.util.find_spec(m) is not None)\n"
            "  except Exception: out[m] = False\n"
            "print(json.dumps(out))"
        )
        try:
            r = subprocess.run([vpy, "-c", code, *mod_names], capture_output=True, text=True, check=False, timeout=5)
            if r.returncode == 0 and r.stdout.strip():
                doc = json.loads(r.stdout.strip())
                if isinstance(doc, dict):
                    return {m: bool(doc.get(m, False)) for m in mod_names}
        except Exception:
            pass
    out: dict[str, bool] = {}
    for m in mod_names:
        try:
            out[m] = importlib.util.find_spec(m) is not None
        except Exception:
            out[m] = False
    return out


def probe_host(*, simulate_termux: bool = False) -> dict[str, Any]:
    """Probe local host binaries, Python extras, and hardware without mutating anything."""
    plat = _detect_platform(simulate_termux=simulate_termux)
    is_termux = plat == "android_termux"

    bins = {
        "curl": bool(shutil.which("curl")),
        "jq": bool(shutil.which("jq")),
        "git": bool(shutil.which("git")),
        "sqlite3": bool(shutil.which("sqlite3")),
        "mosquitto_pub": bool(shutil.which("mosquitto_pub")),
        "mosquitto_sub": bool(shutil.which("mosquitto_sub")),
        "openssl": bool(shutil.which("openssl")),
        "ssh-keygen": bool(shutil.which("ssh-keygen")),
        "docker": False if is_termux else bool(shutil.which("docker")),
        "nvidia-smi": False if is_termux else bool(shutil.which("nvidia-smi")),
        "pdftotext": bool(shutil.which("pdftotext")),
        "nmap": False if is_termux else bool(shutil.which("nmap")),
        "tshark": False if is_termux else bool(shutil.which("tshark")),
    }
    py_mods = _probe_python_modules(
        ["google.auth", "yaml", "pycardano", "py_clob_client", "pychromecast", "onnxruntime", "pypdf", "PIL", "gguf", "numpy", "playwright"],
        simulate_termux=simulate_termux,
    )

    has_adc = (
        bool(os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"))
        or (Path.home() / ".config" / "gcloud" / "application_default_credentials.json").is_file()
    )
    has_sdr_db = (GEORGE_DIR / "sdr" / "calls.db").is_file() or bool(shutil.which("sdrtrunk"))
    has_tyler = (not is_termux) and (bins["docker"] or bins["nmap"] or bins["tshark"])
    has_cast = (not is_termux) and py_mods.get("pychromecast", False)
    has_dex = (not is_termux) and py_mods.get("pycardano", False)
    has_fund = (not is_termux) and (py_mods.get("py_clob_client", False) or py_mods.get("pycardano", False))
    has_docker_sandbox = (not is_termux) and bins["docker"]
    has_training = (not is_termux) and (py_mods.get("gguf", False) or bins["nvidia-smi"])

    recommended_builtins = {
        "sovereign-dex": {"enabled": has_dex},
        "sovereign-fund": {"enabled": has_fund},
        "sdr-radio-lab": {"enabled": (not is_termux) and has_sdr_db},
        "the-tyler": {"enabled": has_tyler},
        "smart-home-cast": {"enabled": has_cast},
        "docker-sandboxes": {"enabled": has_docker_sandbox},
        "training-lab": {"enabled": has_training},
    }

    return {
        "platform": plat,
        "venv_python": _venv_python() or "",
        "binaries": bins,
        "python_modules": py_mods,
        "has_google_adc": has_adc,
        "swarm_ready": bool(bins["mosquitto_pub"] and bins["mosquitto_sub"]),
        "recommended_builtins": recommended_builtins,
    }


def _manifest_path() -> Path:
    env_m = os.environ.get("ECOTYPE_MANIFEST", "").strip()
    if env_m:
        return Path(env_m)
    return GEORGE_DIR / "ecotype_manifest.json"


def auto_seed_manifest(*, force: bool = False, simulate_termux: bool = False) -> dict[str, Any]:
    """Seed or update .george/ecotype_manifest.json while preserving existing explicit operator toggles."""
    probe = probe_host(simulate_termux=simulate_termux)
    mp = _manifest_path()
    mp.parent.mkdir(parents=True, exist_ok=True)

    cur: dict[str, Any] = {}
    if mp.is_file():
        try:
            loaded = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                cur = loaded
        except Exception:
            cur = {}

    builtins = cur.get("builtins") if isinstance(cur.get("builtins"), dict) else {}
    rec = probe["recommended_builtins"]
    for mod_id, meta in rec.items():
        if force or mod_id not in builtins or not isinstance(builtins.get(mod_id), dict):
            builtins[mod_id] = dict(meta)

    cur["schema_version"] = int(cur.get("schema_version") or 1)
    cur["platform"] = probe["platform"]
    cur["builtins"] = builtins
    cur["auto_probed"] = True

    tmp = mp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, mp)
    return {"ok": True, "manifest_path": str(mp), "platform": probe["platform"], "builtins": builtins}


def compute_swarm_capabilities(*, simulate_termux: bool = False) -> list[str]:
    """Return compact sorted list of active node capabilities for swarm heartbeat telemetry."""
    probe = probe_host(simulate_termux=simulate_termux)
    mp = _manifest_path()
    builtins: dict[str, Any] = {}
    if mp.is_file():
        try:
            doc = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
            if isinstance(doc, dict) and isinstance(doc.get("builtins"), dict):
                builtins = doc["builtins"]
        except Exception:
            pass

    def _enabled(mod_id: str, fallback: bool) -> bool:
        ent = builtins.get(mod_id)
        if isinstance(ent, dict) and "enabled" in ent:
            return bool(ent["enabled"])
        return fallback

    caps: list[str] = ["swarm", "dialogue"]
    bins = probe["binaries"]
    mods = probe["python_modules"]
    rec = probe["recommended_builtins"]

    if bins["curl"]:
        caps.append("web_search")
    if mods.get("google.auth") and probe["has_google_adc"]:
        caps.append("drive")
    if bins["nvidia-smi"]:
        caps.append("gpu")
        caps.append("vision")
    elif mods.get("PIL"):
        caps.append("vision")
    if bins["pdftotext"] or mods.get("pypdf"):
        caps.append("docs")
    if _enabled("sovereign-dex", rec["sovereign-dex"]["enabled"]) or _enabled("sovereign-fund", rec["sovereign-fund"]["enabled"]):
        caps.append("crypto")
    if _enabled("docker-sandboxes", rec["docker-sandboxes"]["enabled"]):
        caps.append("docker")
    if _enabled("the-tyler", rec["the-tyler"]["enabled"]):
        caps.append("tyler")
    if _enabled("sdr-radio-lab", rec["sdr-radio-lab"]["enabled"]):
        caps.append("sdr")
    if _enabled("smart-home-cast", rec["smart-home-cast"]["enabled"]):
        caps.append("cast")
    if _enabled("training-lab", rec["training-lab"]["enabled"]):
        caps.append("training")

    return sorted(set(caps))


NODE_BOUND_DOMAINS: tuple[str, ...] = (
    "sdr",
    "lan_security",
    "capital_execution",
    "local_discord",
    "smart_home_cast",
)


def _list_enabled_guild_modules() -> list[str]:
    """Return sorted IDs of enabled Guild modules (names ONLY; zero secrets or private configs)."""
    gdir = Path(os.environ.get("GEORGE_DIR", os.environ.get("GEORGE_CONFIG_DIR", LODGE_DIR / ".george")))
    mod_root = gdir / "modules"
    if not mod_root.is_dir():
        return []
    reg_file = gdir / "modules.json"
    disabled: set[str] = set()
    if reg_file.is_file():
        try:
            doc = json.loads(reg_file.read_text(encoding="utf-8", errors="replace"))
            mods = doc.get("modules") if isinstance(doc, dict) else None
            if isinstance(mods, dict):
                for mid, meta in mods.items():
                    if isinstance(meta, dict) and meta.get("enabled") is False:
                        disabled.add(str(mid).strip().lower())
        except Exception:
            pass
    out: list[str] = []
    try:
        for child in sorted(mod_root.iterdir()):
            if not child.is_dir():
                continue
            name = child.name.strip()
            if not name or name.startswith(".") or name == "__pycache__":
                continue
            if name.lower() in disabled:
                continue
            if all(c.isalnum() or c in ("-", "_", ".") for c in name) and len(name) <= 48:
                out.append(name)
    except OSError:
        pass
    return sorted(set(out))


def compute_structured_capabilities(*, simulate_termux: bool = False) -> dict[str, Any]:
    """Return structured cross-agent capability manifest (tools, enabled modules, offloadable vs node-bound)."""
    probe = probe_host(simulate_termux=simulate_termux)
    base_caps = compute_swarm_capabilities(simulate_termux=simulate_termux)
    tools: set[str] = set(base_caps)
    bins = probe["binaries"]
    mods = probe["python_modules"]

    if "web_search" in tools:
        tools.add("research_sandbox")
    if bins.get("git"):
        tools.add("git")
    if probe.get("venv_python") and mods.get("numpy"):
        tools.add("backtest_venv")
    if mods.get("playwright") or shutil.which("playwright"):
        tools.add("playwright")
    if shutil.which("whisper") or shutil.which("whisper-cli") or Path("/usr/local/bin/whisper").is_file():
        tools.add("whisper")
    if shutil.which("agy") or (Path.home() / ".gemini" / "bin" / "agy").is_file():
        tools.add("agy_cli")

    capable_classes: list[str] = []
    if "web_search" in tools:
        capable_classes.append("web_research")
    if "git" in tools:
        capable_classes.append("code_review")
    capable_classes.append("summarization")
    if "docs" in tools:
        capable_classes.append("doc_analysis")
    if "backtest_venv" in tools:
        capable_classes.append("backtest_sim")
    if "vision" in tools:
        capable_classes.append("vision_analysis")

    return {
        "tools": sorted(tools),
        "modules": [] if simulate_termux else _list_enabled_guild_modules(),
        "capable_offload_classes": sorted(set(capable_classes)),
        "node_bound": list(NODE_BOUND_DOMAINS),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Blue Lodge Ecotype & Capability Probe")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_pr = sub.add_parser("probe")
    p_pr.add_argument("--simulate-termux", action="store_true")

    p_sd = sub.add_parser("auto-seed")
    p_sd.add_argument("--force", action="store_true")
    p_sd.add_argument("--simulate-termux", action="store_true")

    p_cp = sub.add_parser("capabilities")
    p_cp.add_argument("--simulate-termux", action="store_true")

    args = p.parse_args(argv)
    if args.cmd == "probe":
        print(json.dumps(probe_host(simulate_termux=args.simulate_termux), indent=2))
        return 0
    if args.cmd == "auto-seed":
        print(json.dumps(auto_seed_manifest(force=args.force, simulate_termux=args.simulate_termux), indent=2))
        return 0
    if args.cmd == "capabilities":
        print(json.dumps({"ok": True, "capabilities": compute_swarm_capabilities(simulate_termux=args.simulate_termux)}))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
