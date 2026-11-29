#!/usr/bin/env python3
"""Blue Lodge Automated Dedicated Swarm CA & Key-Never-Leaves-Node CSR PKI (v2.3).

Manages:
- ECDSA P-256 Swarm Root CA (.george/certs/swarm/ca/, 0700 dir, 0600 keys)
- ECDSA P-256 Mosquitto TLS 1.3 mTLS Broker cert with auto-detected LAN/Tailscale SANs
- Key-never-leaves-node CSR generation & signing injecting immutable SAN URI:
    urn:blue-lodge:addr:<RRRRRRRR>:<NNNNNNNN>
- Single-use, TTL-bounded, SHA-256-hashed enrollment tokens (burned atomically via flock)
- Certificate revocation + CRL regeneration + per-CN Mosquitto ACL synchronization
- Remote CSR enrollment client with CA SHA-256 pin verification

Python stdlib + openssl CLI only (zero external Python dependencies).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

NODE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
RING_ID_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
ENROLL_FAIL_LIMIT = 10
ENROLL_FAIL_WINDOW_SEC = 300


def _lodge_dir() -> Path:
    return Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))


def _george_dir() -> Path:
    return Path(os.environ.get("GEORGE_DIR", _lodge_dir() / ".george"))


def _swarm_certs_dir() -> Path:
    d = _george_dir() / "certs" / "swarm"
    d.mkdir(parents=True, exist_ok=True)
    # 0711: traverse-only (non-listable) so Mosquitto uid 1883 can open explicit
    # public/broker paths while private ca.key (0600) and rings/ (0700) stay locked!
    os.chmod(d, 0o711)
    return d


def _ca_dir() -> Path:
    d = _swarm_certs_dir() / "ca"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o711)
    return d


def _broker_dir() -> Path:
    d = _swarm_certs_dir() / "broker"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o711)
    return d


def _mosq_dir() -> Path:
    d = _swarm_certs_dir() / "mosquitto"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o755)
    return d


def _ring_cert_dir(ring_id: str) -> Path:
    rid = ring_id.upper()
    if not RING_ID_RE.match(rid):
        raise ValueError(f"Invalid ring_id hex: {ring_id!r}")
    d = _swarm_certs_dir() / "rings" / rid
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _with_lock(name: str, fn):
    lp = _swarm_certs_dir() / f".{name}.lock"
    with open(lp, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".pki-", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2) + "\n", mode=mode)


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _run_openssl(args: list[str], *, stdin_bytes: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(
        ["openssl"] + args,
        input=stdin_bytes,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if check and res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"openssl {' '.join(args[:2])} failed: {err}")
    return res


def _openssl_ca_conf_path() -> Path:
    return _ca_dir() / "openssl_ca.cnf"


def _write_openssl_ca_conf() -> Path:
    ca_d = _ca_dir()
    conf = f"""[ ca ]
default_ca = CA_default

[ CA_default ]
dir               = {ca_d}
database          = $dir/index.txt
new_certs_dir     = $dir/newcerts
certificate       = $dir/ca.crt
serial            = $dir/serial.txt
crlnumber         = $dir/crlnumber
private_key       = $dir/ca.key
default_md        = sha256
default_days      = 365
default_crl_days  = 30
policy            = policy_loose
unique_subject    = no
copy_extensions   = none

[ policy_loose ]
commonName        = supplied
organizationName  = optional
organizationalUnitName = optional

[ req ]
distinguished_name = req_dn
prompt             = no

[ req_dn ]
CN = BlueLodge-Swarm-Root-CA
O  = BlueLodge-Sovereign-Swarm

[ v3_ca ]
subjectKeyIdentifier   = hash
authorityKeyIdentifier = keyid:always,issuer
basicConstraints       = critical, CA:true, pathlen:0
keyUsage               = critical, keyCertSign, cRLSign
"""
    p = _openssl_ca_conf_path()
    _atomic_write_text(p, conf, mode=0o600)
    return p


def cert_sha256_pin(cert_pem_or_path: str | Path) -> str:
    """Return canonical lowercase hex SHA-256 fingerprint of a PEM certificate's DER bytes."""
    if isinstance(cert_pem_or_path, Path) or (isinstance(cert_pem_or_path, str) and "\n" not in cert_pem_or_path and os.path.isfile(cert_pem_or_path)):
        res = _run_openssl(["x509", "-in", str(cert_pem_or_path), "-outform", "DER"])
    else:
        res = _run_openssl(["x509", "-outform", "DER"], stdin_bytes=str(cert_pem_or_path).encode("utf-8"))
    return hashlib.sha256(res.stdout).hexdigest()


def pubkey_sha256_fp(pem_text: str, *, is_csr: bool = False) -> str:
    """Return lowercase hex SHA-256 fingerprint of the DER SubjectPublicKeyInfo from a CSR or cert."""
    cmd = ["req", "-pubkey", "-noout"] if is_csr else ["x509", "-pubkey", "-noout"]
    r_pub = _run_openssl(cmd, stdin_bytes=pem_text.encode("utf-8"))
    r_der = _run_openssl(["pkey", "-pubin", "-outform", "DER"], stdin_bytes=r_pub.stdout)
    return hashlib.sha256(r_der.stdout).hexdigest()


def derive_ring_id(master_fp: str, ring_slug: str) -> str:
    h = hashlib.sha256(f"bl-ring:{master_fp.lower()}:{ring_slug.strip().lower()}".encode("utf-8")).hexdigest()
    return h[:8].upper()


def derive_node_id(pubkey_fp: str) -> str:
    h = hashlib.sha256(f"bl-node:{pubkey_fp.lower()}".encode("utf-8")).hexdigest()
    return h[:8].upper()


# ── CA Bootstrap & Broker Cert ──────────────────────────────────────────────

def init_ca(common_name: str = "BlueLodge-Swarm-Root-CA", force: bool = False) -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        ca_d = _ca_dir()
        (ca_d / "newcerts").mkdir(parents=True, exist_ok=True)
        os.chmod(ca_d / "newcerts", 0o700)
        ca_key = ca_d / "ca.key"
        ca_crt = ca_d / "ca.crt"
        crl_pem = ca_d / "crl.pem"

        if ca_key.is_file() and ca_crt.is_file() and not force:
            _write_openssl_ca_conf()
            if not crl_pem.is_file():
                _regen_crl_unlocked()
            return {
                "status": "existing",
                "ca_crt": str(ca_crt),
                "crl_pem": str(crl_pem),
                "ca_sha256_pin": cert_sha256_pin(ca_crt),
                "ca_pubkey_fp": pubkey_sha256_fp(ca_crt.read_text(encoding="utf-8")),
            }

        # Reset CA database cleanly
        _atomic_write_text(ca_d / "index.txt", "", mode=0o600)
        _atomic_write_text(ca_d / "index.txt.attr", "unique_subject = no\n", mode=0o600)
        _atomic_write_text(ca_d / "serial.txt", "1000\n", mode=0o600)
        _atomic_write_text(ca_d / "crlnumber", "1000\n", mode=0o600)
        conf_p = _write_openssl_ca_conf()

        # ECDSA P-256 Root CA key (0600)
        _run_openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(ca_key)])
        os.chmod(ca_key, 0o600)

        # 10-year self-signed Root CA cert
        _run_openssl([
            "req", "-x509", "-new", "-key", str(ca_key),
            "-sha256", "-days", "3650",
            "-subj", f"/CN={common_name}/O=BlueLodge-Sovereign-Swarm",
            "-config", str(conf_p), "-extensions", "v3_ca",
            "-out", str(ca_crt),
        ])
        os.chmod(ca_crt, 0o644)

        _regen_crl_unlocked()
        _atomic_write_json(ca_d / "issued.json", {"certs": {}}, mode=0o600)

        return {
            "status": "created",
            "ca_crt": str(ca_crt),
            "crl_pem": str(crl_pem),
            "ca_sha256_pin": cert_sha256_pin(ca_crt),
            "ca_pubkey_fp": pubkey_sha256_fp(ca_crt.read_text(encoding="utf-8")),
        }

    return _with_lock("ca", _op)


def _regen_crl_unlocked() -> Path:
    ca_d = _ca_dir()
    conf_p = _write_openssl_ca_conf()
    crl_pem = ca_d / "crl.pem"
    _run_openssl(["ca", "-config", str(conf_p), "-gencrl", "-out", str(crl_pem)])
    os.chmod(crl_pem, 0o644)
    return crl_pem


def _detect_local_sans() -> list[str]:
    sans: list[str] = ["DNS:localhost", "IP:127.0.0.1"]
    hn = socket.gethostname().split(".")[0]
    if hn and re.match(r"^[a-zA-Z0-9._-]+$", hn):
        sans.append(f"DNS:{hn}")
        sans.append(f"DNS:{hn}.local")
    # Inspect non-loopback IPv4s via `ip -4 -o addr show`
    try:
        res = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, check=False, timeout=5)
        for line in res.stdout.splitlines():
            m = re.search(r"inet\s+([0-9.]+)/", line)
            if not m:
                continue
            ip_s = m.group(1)
            try:
                ip_obj = ipaddress.ip_address(ip_s)
                if not ip_obj.is_loopback and not ip_s.startswith("172.17.") and not ip_s.startswith("172.18.") and not ip_s.startswith("172.19."):
                    entry = f"IP:{ip_s}"
                    if entry not in sans:
                        sans.append(entry)
            except ValueError:
                pass
    except Exception:
        pass
    return sans


def issue_broker_cert(extra_sans: list[str] | None = None, common_name: str = "blue-lodge-broker") -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        ca_d = _ca_dir()
        if not (ca_d / "ca.key").is_file() or not (ca_d / "ca.crt").is_file():
            raise ValueError("Swarm CA not initialized — run init-ca first")
        b_d = _broker_dir()
        b_key = b_d / "broker.key"
        b_crt = b_d / "broker.crt"
        b_csr = b_d / "broker.csr"

        sans = _detect_local_sans()
        for s in (extra_sans or []):
            s = s.strip()
            if not s:
                continue
            if not (s.startswith("IP:") or s.startswith("DNS:")):
                try:
                    ipaddress.ip_address(s)
                    s = f"IP:{s}"
                except ValueError:
                    s = f"DNS:{s}"
            if s not in sans:
                sans.append(s)

        _run_openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(b_key)])
        os.chmod(b_key, 0o600)

        _run_openssl([
            "req", "-new", "-key", str(b_key),
            "-subj", f"/CN={common_name}/O=BlueLodge-Sovereign-Swarm",
            "-out", str(b_csr),
        ])

        ext_txt = f"""basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
subjectAltName = {", ".join(sans)}
"""
        ext_p = b_d / "broker_ext.cnf"
        _atomic_write_text(ext_p, ext_txt, mode=0o600)
        conf_p = _write_openssl_ca_conf()
        _run_openssl([
            "ca", "-batch", "-config", str(conf_p),
            "-in", str(b_csr), "-out", str(b_crt),
            "-days", "365", "-extfile", str(ext_p),
        ])
        os.chmod(b_crt, 0o644)
        for p in (b_csr, ext_p):
            try:
                p.unlink()
            except OSError:
                pass
        return {
            "status": "ok",
            "broker_crt": str(b_crt),
            "broker_key": str(b_key),
            "sans": sans,
            "sha256_pin": cert_sha256_pin(b_crt),
        }

    return _with_lock("ca", _op)


# ── Key-Never-Leaves-Node CSR Generation & Signing ──────────────────────────

def generate_client_csr(node_id: str, ring_id: str) -> dict[str, Any]:
    """Generate ECDSA P-256 private key locally (0600, NEVER leaves node) and return CSR PEM."""
    if not NODE_ID_RE.match(node_id):
        raise ValueError(f"Invalid node_id: {node_id!r}")
    rd = _ring_cert_dir(ring_id)
    key_p = rd / "client.key"
    csr_p = rd / "client.csr"

    if not key_p.is_file():
        _run_openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key_p)])
        os.chmod(key_p, 0o600)

    _run_openssl([
        "req", "-new", "-key", str(key_p),
        "-subj", f"/CN={node_id}/O=BlueLodge-Sovereign-Swarm",
        "-out", str(csr_p),
    ])
    csr_pem = csr_p.read_text(encoding="utf-8")
    pub_fp = pubkey_sha256_fp(csr_pem, is_csr=True)
    nid_hex = derive_node_id(pub_fp)
    addr = f"{ring_id.upper()}:{nid_hex}"
    return {
        "status": "ok",
        "node_id": node_id,
        "ring_id": ring_id.upper(),
        "node_id_hex": nid_hex,
        "addr": addr,
        "pubkey_fp": pub_fp,
        "key_file": str(key_p),
        "csr_pem": csr_pem,
    }


def _extract_csr_cn(csr_pem: str) -> str:
    res = _run_openssl(["req", "-subject", "-noout"], stdin_bytes=csr_pem.encode("utf-8"))
    subj = res.stdout.decode("utf-8", errors="replace")
    m = re.search(r"CN\s*=\s*([a-zA-Z0-9._-]+)", subj)
    return m.group(1) if m else ""


def _extract_cert_serial(cert_pem: str) -> str:
    res = _run_openssl(["x509", "-serial", "-noout"], stdin_bytes=cert_pem.encode("utf-8"))
    out = res.stdout.decode("utf-8", errors="replace").strip()
    return out.split("=", 1)[-1].strip().upper()


def sign_client_csr(
    *,
    csr_pem: str,
    ring_id: str,
    node_id: str = "",
    ring_slug: str = "",
    days: int = 365,
) -> dict[str, Any]:
    rid = ring_id.upper()
    if not RING_ID_RE.match(rid):
        raise ValueError(f"Invalid ring_id: {ring_id!r}")
    if "BEGIN CERTIFICATE REQUEST" not in csr_pem:
        raise ValueError("Invalid CSR PEM")

    # Verify CSR self-signature cryptographically before signing
    _run_openssl(["req", "-verify", "-noout"], stdin_bytes=csr_pem.encode("utf-8"))
    csr_cn = _extract_csr_cn(csr_pem)
    cn = (node_id or csr_cn).strip()
    if not cn or not NODE_ID_RE.match(cn):
        raise ValueError(f"Invalid CN/node_id in CSR: {cn!r}")
    if csr_cn and node_id and csr_cn.lower() != node_id.lower():
        raise ValueError(f"CSR CN ({csr_cn}) does not match requested node_id ({node_id})")

    pub_fp = pubkey_sha256_fp(csr_pem, is_csr=True)
    nid_hex = derive_node_id(pub_fp)
    addr = f"{rid}:{nid_hex}"
    san_uri = f"URI:urn:blue-lodge:addr:{rid}:{nid_hex}"

    def _op() -> dict[str, Any]:
        ca_d = _ca_dir()
        if not (ca_d / "ca.key").is_file() or not (ca_d / "ca.crt").is_file():
            raise ValueError("Swarm CA not initialized — run init-ca first")

        with tempfile.TemporaryDirectory(prefix="lodge-sign-") as td:
            td_p = Path(td)
            csr_f = td_p / "req.csr"
            crt_f = td_p / "out.crt"
            ext_f = td_p / "client_ext.cnf"
            csr_f.write_text(csr_pem, encoding="utf-8")
            ext_f.write_text(
                f"""basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = clientAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
subjectAltName = {san_uri}
""",
                encoding="utf-8",
            )
            conf_p = _write_openssl_ca_conf()
            _run_openssl([
                "ca", "-batch", "-config", str(conf_p),
                "-in", str(csr_f), "-out", str(crt_f),
                "-days", str(max(1, min(int(days), 3650))),
                "-extfile", str(ext_f),
            ])
            cert_pem = crt_f.read_text(encoding="utf-8")

        serial = _extract_cert_serial(cert_pem)
        issued_p = ca_d / "issued.json"
        doc = _read_json(issued_p, {"certs": {}})
        doc.setdefault("certs", {})[serial] = {
            "serial": serial,
            "node_id": cn,
            "ring_id": rid,
            "ring_slug": ring_slug,
            "node_id_hex": nid_hex,
            "addr": addr,
            "pubkey_fp": pub_fp,
            "issued_at": int(time.time()),
            "revoked": False,
        }
        _atomic_write_json(issued_p, doc, mode=0o600)
        _sync_mosquitto_acl_unlocked(doc)
        _reload_mosquitto_best_effort()

        return {
            "status": "ok",
            "node_id": cn,
            "ring_id": rid,
            "node_id_hex": nid_hex,
            "addr": addr,
            "serial": serial,
            "san_uri": san_uri,
            "ca_pem": (ca_d / "ca.crt").read_text(encoding="utf-8"),
            "client_cert_pem": cert_pem,
            "ca_sha256_pin": cert_sha256_pin(ca_d / "ca.crt"),
        }

    return _with_lock("ca", _op)


def issue_local_client(node_id: str, ring_id: str, ring_slug: str = "") -> dict[str, Any]:
    """Generate local key + CSR and sign it with local Swarm CA (for CA host itself)."""
    gen = generate_client_csr(node_id, ring_id)
    signed = sign_client_csr(csr_pem=gen["csr_pem"], ring_id=ring_id, node_id=node_id, ring_slug=ring_slug)
    rd = _ring_cert_dir(ring_id)
    ca_crt_p = rd / "ca.crt"
    cli_crt_p = rd / "client.crt"
    _atomic_write_text(ca_crt_p, signed["ca_pem"], mode=0o644)
    _atomic_write_text(cli_crt_p, signed["client_cert_pem"], mode=0o644)
    # Also save node convenience copy in nodes/<node_id>.{crt,key}
    nd = _swarm_certs_dir() / "nodes"
    nd.mkdir(parents=True, exist_ok=True)
    os.chmod(nd, 0o700)
    _atomic_write_text(nd / f"{node_id}.crt", signed["client_cert_pem"], mode=0o644)
    shutil.copy2(gen["key_file"], nd / f"{node_id}.key")
    os.chmod(nd / f"{node_id}.key", 0o600)
    return {
        "status": "ok",
        "node_id": node_id,
        "ring_id": signed["ring_id"],
        "node_id_hex": signed["node_id_hex"],
        "addr": signed["addr"],
        "serial": signed["serial"],
        "ca_file": str(ca_crt_p),
        "cert_file": str(cli_crt_p),
        "key_file": gen["key_file"],
        "ca_sha256_pin": signed["ca_sha256_pin"],
    }


def revoke_client(*, node_id: str = "", serial: str = "") -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        ca_d = _ca_dir()
        issued_p = ca_d / "issued.json"
        doc = _read_json(issued_p, {"certs": {}})
        certs = doc.setdefault("certs", {})
        targets = []
        for ser, rec in certs.items():
            if rec.get("revoked"):
                continue
            if (serial and ser.upper() == serial.upper()) or (node_id and str(rec.get("node_id") or "").lower() == node_id.lower()):
                targets.append(ser)
        if not targets:
            return {"status": "not_found", "revoked": []}

        conf_p = _write_openssl_ca_conf()
        revoked_out = []
        for ser in targets:
            pem_file = ca_d / "newcerts" / f"{ser.upper()}.pem"
            if pem_file.is_file():
                _run_openssl(["ca", "-config", str(conf_p), "-revoke", str(pem_file)])
            certs[ser]["revoked"] = True
            certs[ser]["revoked_at"] = int(time.time())
            revoked_out.append(ser)

        _atomic_write_json(issued_p, doc, mode=0o600)
        crl_p = _regen_crl_unlocked()
        _sync_mosquitto_acl_unlocked(doc)
        _reload_mosquitto_best_effort()
        return {"status": "ok", "revoked": revoked_out, "crl_pem": str(crl_p)}

    return _with_lock("ca", _op)


# ── Single-Use Enrollment Tokens (Burned Atomically on CSR Submission) ──────

def _tokens_path() -> Path:
    d = _george_dir() / "swarm"
    d.mkdir(parents=True, exist_ok=True)
    return d / "enroll_tokens.json"


def mint_enroll_token(
    *,
    ring_id: str,
    ring_slug: str = "",
    for_node: str = "",
    ttl_sec: int = 600,
) -> dict[str, Any]:
    rid = ring_id.upper()
    if not RING_ID_RE.match(rid):
        raise ValueError(f"Invalid ring_id: {ring_id!r}")
    if for_node and not NODE_ID_RE.match(for_node):
        raise ValueError(f"Invalid for_node: {for_node!r}")
    raw_tok = secrets.token_urlsafe(32)
    tok_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
    now_ts = int(time.time())
    exp = now_ts + max(30, min(int(ttl_sec), 86400))

    def _op():
        tp = _tokens_path()
        doc = _read_json(tp, {"tokens": {}, "failures": []})
        # Prune expired tokens
        doc["tokens"] = {
            h: rec for h, rec in doc.get("tokens", {}).items()
            if int(rec.get("expires_at", 0)) > now_ts and not rec.get("used")
        }
        doc["tokens"][tok_hash] = {
            "ring_id": rid,
            "ring_slug": ring_slug,
            "for_node": for_node,
            "issued_at": now_ts,
            "expires_at": exp,
            "used": False,
        }
        _atomic_write_json(tp, doc, mode=0o600)

    _with_lock("enroll_tokens", _op)
    ca_crt = _ca_dir() / "ca.crt"
    return {
        "status": "ok",
        "one_time_token": raw_tok,
        "ring_id": rid,
        "ring_slug": ring_slug,
        "for_node": for_node,
        "expires_at": exp,
        "ca_sha256_pin": cert_sha256_pin(ca_crt) if ca_crt.is_file() else "",
    }


def consume_enroll_and_sign(
    *,
    one_time_token: str,
    csr_pem: str,
    node_id: str,
    compute_class: str = "full_compute",
) -> dict[str, Any]:
    """Validate & atomically burn a single-use enrollment token, then sign the CSR."""
    if not one_time_token or len(one_time_token) < 16:
        raise ValueError("Invalid one_time_token")
    if not NODE_ID_RE.match(node_id):
        raise ValueError(f"Invalid node_id: {node_id!r}")
    tok_hash = hashlib.sha256(one_time_token.strip().encode("utf-8")).hexdigest()
    now_ts = int(time.time())

    def _consume() -> dict[str, Any]:
        tp = _tokens_path()
        doc = _read_json(tp, {"tokens": {}, "failures": []})
        fails = [int(t) for t in doc.get("failures", []) if (now_ts - int(t)) < ENROLL_FAIL_WINDOW_SEC]
        if len(fails) >= ENROLL_FAIL_LIMIT:
            raise ValueError("Enrollment rate limit exceeded — wait before retrying")
        matched_key = None
        for k in doc.get("tokens", {}).keys():
            if hmac.compare_digest(k, tok_hash):
                matched_key = k
                break
        rec = doc.get("tokens", {}).get(matched_key) if matched_key else None
        if not rec or rec.get("used") or int(rec.get("expires_at", 0)) <= now_ts:
            fails.append(now_ts)
            doc["failures"] = fails
            _atomic_write_json(tp, doc, mode=0o600)
            raise ValueError("Enrollment token invalid, expired, or already used")
        if rec.get("for_node") and rec["for_node"].lower() != node_id.lower():
            fails.append(now_ts)
            doc["failures"] = fails
            _atomic_write_json(tp, doc, mode=0o600)
            raise ValueError(f"Enrollment token is bound to node '{rec['for_node']}', not '{node_id}'")
        # Atomically burn token before signing!
        rec["used"] = True
        rec["used_by"] = node_id
        rec["used_at"] = now_ts
        doc["failures"] = fails
        _atomic_write_json(tp, doc, mode=0o600)
        return rec

    tok_rec = _with_lock("enroll_tokens", _consume)
    signed = sign_client_csr(
        csr_pem=csr_pem,
        ring_id=tok_rec["ring_id"],
        node_id=node_id,
        ring_slug=tok_rec.get("ring_slug", ""),
    )
    signed["compute_class"] = compute_class
    return signed


def enroll_remote(
    *,
    enroll_url: str,
    one_time_token: str,
    ring_id: str,
    node_id: str,
    ca_sha256_pin: str = "",
    compute_class: str = "full_compute",
    verify_tls: bool = True,
) -> dict[str, Any]:
    """Client-side CSR enrollment: generates local key (0600, never leaves node),
    submits CSR to coordinator's /api/swarm/enroll, verifies CA SHA-256 pin,
    and writes ca.crt + client.crt into .george/certs/swarm/rings/<ring_id>/."""
    gen = generate_client_csr(node_id, ring_id)
    body = json.dumps({
        "one_time_token": one_time_token,
        "csr_pem": gen["csr_pem"],
        "node_id": node_id,
        "compute_class": compute_class,
    }).encode("utf-8")
    req = urllib.request.Request(
        enroll_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ctx = None
    if enroll_url.startswith("https://") and not verify_tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Enrollment HTTP {e.code}: {raw[:300]}")

    ca_pem = str(data.get("ca_pem") or "")
    cli_pem = str(data.get("client_cert_pem") or "")
    if "BEGIN CERTIFICATE" not in ca_pem or "BEGIN CERTIFICATE" not in cli_pem:
        raise RuntimeError("Enrollment response missing CA or client certificate PEM")

    got_pin = cert_sha256_pin(ca_pem)
    if ca_sha256_pin and not hmac.compare_digest(got_pin.lower(), ca_sha256_pin.strip().lower()):
        raise RuntimeError(f"Swarm CA SHA-256 pin mismatch! expected={ca_sha256_pin} got={got_pin}")

    rd = _ring_cert_dir(ring_id)
    ca_p = rd / "ca.crt"
    crt_p = rd / "client.crt"
    _atomic_write_text(ca_p, ca_pem, mode=0o644)
    _atomic_write_text(crt_p, cli_pem, mode=0o644)

    return {
        "status": "ok",
        "node_id": node_id,
        "ring_id": ring_id.upper(),
        "addr": data.get("addr") or gen["addr"],
        "ca_file": str(ca_p),
        "cert_file": str(crt_p),
        "key_file": gen["key_file"],
        "ca_sha256_pin": got_pin,
    }


# ── Mosquitto :8883 TLS 1.3 mTLS Config & Per-CN ACL Generator ──────────────

def _sync_mosquitto_acl_unlocked(issued_doc: dict[str, Any]) -> Path:
    md = _mosq_dir()
    acl_p = md / "acl.conf"
    by_user: dict[str, set[str]] = {}
    slugs_by_user: dict[str, set[str]] = {}
    for rec in (issued_doc.get("certs") or {}).values():
        if rec.get("revoked"):
            continue
        cn = str(rec.get("node_id") or "").strip()
        rid = str(rec.get("ring_id") or "").strip().upper()
        slug = str(rec.get("ring_slug") or "").strip()
        if not cn or not rid:
            continue
        by_user.setdefault(cn, set()).add(rid)
        if slug:
            slugs_by_user.setdefault(cn, set()).add(slug)

    lines = [
        "# Auto-generated by Blue Lodge Swarm CA (lib/agents/swarm_ca.py)",
        "# Enforces per-CN topic isolation across logical rings (bl/<ring_id>/#).",
        "",
    ]
    for cn in sorted(by_user.keys()):
        lines.append(f"user {cn}")
        for rid in sorted(by_user[cn]):
            lines.append(f"topic readwrite bl/{rid}/#")
        for sl in sorted(slugs_by_user.get(cn, set())):
            lines.append(f"topic readwrite lodge/swarm/{sl}/#")
        # Allow any enrolled peer to participate in cross-ring symmetric topics it joins
        lines.append("topic readwrite bl/+/ping/#")
        lines.append("topic readwrite bl/+/pong/#")
        lines.append("topic readwrite bl/+/recruit/#")
        lines.append("topic readwrite bl/+/agent/#")
        lines.append("topic readwrite bl/+/task/#")
        lines.append("topic readwrite bl/+/leases/#")
        lines.append("topic readwrite bl/+/announce")
        lines.append("topic readwrite bl/+/heartbeat")
        lines.append("topic readwrite bl/+/standby")
        lines.append("topic readwrite bl/+/leave")
        lines.append("")

    _atomic_write_text(acl_p, "\n".join(lines), mode=0o644)
    return acl_p


def write_mosquitto_config(*, container_mount_prefix: str = "/mosquitto/swarm", enable_loopback_1883: bool = True) -> dict[str, Any]:
    """Generate hardened Mosquitto TLS 1.3 mTLS config on 0.0.0.0:8883."""
    def _op() -> dict[str, Any]:
        ca_d = _ca_dir()
        issued_doc = _read_json(ca_d / "issued.json", {"certs": {}})
        acl_p = _sync_mosquitto_acl_unlocked(issued_doc)

        # Ensure container-readable perms on public certs/CRL/ACL (ca.key stays strictly 0600!)
        os.chmod(_swarm_certs_dir(), 0o711)
        os.chmod(_broker_dir(), 0o711)
        os.chmod(_ca_dir(), 0o711)
        os.chmod(_mosq_dir(), 0o711)
        b_key = _broker_dir() / "broker.key"
        if b_key.is_file():
            # Mosquitto drops privileges to uid 1883 after reading config; keep ca.key strictly 0600!
            os.chmod(b_key, 0o644)

        pref = container_mount_prefix.rstrip("/")
        lines = [
            "# Blue Lodge Sovereign Swarm Mosquitto Config (v2.3 Dual-Ring mTLS)",
            "per_listener_settings true",
            "persistence false",
            "log_dest stdout",
            "",
            "# ── External LAN / Tailscale mTLS Listener (TLS 1.3, Client Cert Required) ──",
            "listener 8883 0.0.0.0",
            "protocol mqtt",
            "tls_version tlsv1.3",
            f"cafile {pref}/ca/ca.crt",
            f"certfile {pref}/broker/broker.crt",
            f"keyfile {pref}/broker/broker.key",
            f"crlfile {pref}/ca/crl.pem",
            "require_certificate true",
            "use_identity_as_username true",
            "allow_anonymous false",
            f"acl_file {pref}/mosquitto/acl.conf",
            "",
        ]
        if enable_loopback_1883:
            lines += [
                "# ── Localhost-only listener (exposed strictly on 127.0.0.1:1883 by docker-compose) ──",
                "listener 1883 0.0.0.0",
                "protocol mqtt",
                "allow_anonymous true",
                "",
            ]
        conf_p = _mosq_dir() / "mosquitto.conf"
        _atomic_write_text(conf_p, "\n".join(lines), mode=0o644)
        return {
            "status": "ok",
            "mosquitto_conf": str(conf_p),
            "acl_conf": str(acl_p),
            "mount_prefix": pref,
        }

    return _with_lock("ca", _op)


def _reload_mosquitto_best_effort() -> None:
    if shutil.which("docker"):
        subprocess.run(["docker", "kill", "-s", "HUP", "george-mosquitto"], capture_output=True, check=False, timeout=5)


def detect_advertise_hints() -> dict[str, Any]:
    """Auto-detect reachable LAN & Tailscale IPs + configured ports (zero hardcoded personal IPs)."""
    mtls_port = int(os.environ.get("SWARM_MTLS_PORT", "8883") or "8883")
    web_port = int(os.environ.get("PORT", os.environ.get("LODGE_WEB_PORT", "3000")) or "3000")
    lan_ips: list[str] = []
    tailscale_ips: list[str] = []
    for san in _detect_local_sans():
        if not san.startswith("IP:"):
            continue
        ip = san[3:]
        if ip.startswith("127.") or ip.startswith("10.255."):
            continue
        if ip.startswith("100."):
            if ip not in tailscale_ips:
                tailscale_ips.append(ip)
        else:
            if ip not in lan_ips:
                lan_ips.append(ip)
    primary = lan_ips[0] if lan_ips else (tailscale_ips[0] if tailscale_ips else "127.0.0.1")
    candidates = []
    for ip in lan_ips:
        candidates.append({
            "kind": "lan",
            "label": f"LAN ({ip})",
            "ip": ip,
            "broker_url": f"tls://{ip}:{mtls_port}",
            "enroll_url": f"http://{ip}:{web_port}/api/swarm/enroll",
        })
    for ip in tailscale_ips:
        candidates.append({
            "kind": "tailscale",
            "label": f"Tailscale ({ip})",
            "ip": ip,
            "broker_url": f"tls://{ip}:{mtls_port}",
            "enroll_url": f"http://{ip}:{web_port}/api/swarm/enroll",
        })
    return {
        "mtls_port": mtls_port,
        "web_port": web_port,
        "lan_ips": lan_ips,
        "tailscale_ips": tailscale_ips,
        "primary_ip": primary,
        "suggested_broker_url": f"tls://{primary}:{mtls_port}",
        "suggested_enroll_url": f"http://{primary}:{web_port}/api/swarm/enroll",
        "candidates": candidates,
    }


def ca_status() -> dict[str, Any]:
    ca_d = _ca_dir()
    ca_crt = ca_d / "ca.crt"
    b_crt = _broker_dir() / "broker.crt"
    m_conf = _mosq_dir() / "mosquitto.conf"
    issued = _read_json(ca_d / "issued.json", {"certs": {}})
    certs = list((issued.get("certs") or {}).values())
    active = [c for c in certs if not c.get("revoked")]
    revoked = [c for c in certs if c.get("revoked")]
    return {
        "initialized": ca_crt.is_file() and (ca_d / "ca.key").is_file(),
        "ca_crt": str(ca_crt) if ca_crt.is_file() else "",
        "ca_sha256_pin": cert_sha256_pin(ca_crt) if ca_crt.is_file() else "",
        "ca_pubkey_fp": pubkey_sha256_fp(ca_crt.read_text(encoding="utf-8")) if ca_crt.is_file() else "",
        "broker_ready": b_crt.is_file(),
        "mosquitto_conf": str(m_conf) if m_conf.is_file() else "",
        "active_cert_count": len(active),
        "revoked_cert_count": len(revoked),
        "certs": certs,
        "advertise_hints": detect_advertise_hints(),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Blue Lodge Automated Swarm CA & CSR Enrollment (v2.3)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")

    p_init = sub.add_parser("init-ca")
    p_init.add_argument("--cn", default="BlueLodge-Swarm-Root-CA")
    p_init.add_argument("--force", action="store_true")

    p_brk = sub.add_parser("issue-broker")
    p_brk.add_argument("--cn", default="blue-lodge-broker")
    p_brk.add_argument("--san", action="append", default=[])

    p_gcsr = sub.add_parser("gen-csr")
    p_gcsr.add_argument("--node-id", required=True)
    p_gcsr.add_argument("--ring-id", required=True)

    p_scsr = sub.add_parser("sign-csr")
    p_scsr.add_argument("--ring-id", required=True)
    p_scsr.add_argument("--node-id", default="")
    p_scsr.add_argument("--ring-slug", default="")
    p_scsr.add_argument("--csr-file", default="")
    p_scsr.add_argument("--stdin", action="store_true")
    p_scsr.add_argument("--days", type=int, default=365)

    p_loc = sub.add_parser("issue-local-client")
    p_loc.add_argument("--node-id", required=True)
    p_loc.add_argument("--ring-id", required=True)
    p_loc.add_argument("--ring-slug", default="")

    p_rev = sub.add_parser("revoke")
    p_rev.add_argument("--node-id", default="")
    p_rev.add_argument("--serial", default="")

    p_mtok = sub.add_parser("mint-enroll-token")
    p_mtok.add_argument("--ring-id", required=True)
    p_mtok.add_argument("--ring-slug", default="")
    p_mtok.add_argument("--for-node", default="")
    p_mtok.add_argument("--ttl", type=int, default=600)

    p_ecsr = sub.add_parser("enroll-csr")
    p_ecsr.add_argument("--stdin", action="store_true", required=True)

    p_erem = sub.add_parser("enroll-remote")
    p_erem.add_argument("--stdin", action="store_true", required=True)

    p_mc = sub.add_parser("write-mosquitto-config")
    p_mc.add_argument("--mount-prefix", default="/mosquitto/swarm")
    p_mc.add_argument("--no-loopback-1883", action="store_true")

    sub.add_parser("sync-acl")

    args = p.parse_args(argv)
    try:
        if args.cmd == "status":
            out = ca_status()
        elif args.cmd == "init-ca":
            out = init_ca(common_name=args.cn, force=args.force)
        elif args.cmd == "issue-broker":
            out = issue_broker_cert(extra_sans=args.san, common_name=args.cn)
        elif args.cmd == "gen-csr":
            out = generate_client_csr(args.node_id, args.ring_id)
        elif args.cmd == "sign-csr":
            csr_pem = sys.stdin.read(1 << 16) if args.stdin else Path(args.csr_file).read_text(encoding="utf-8")
            out = sign_client_csr(csr_pem=csr_pem, ring_id=args.ring_id, node_id=args.node_id, ring_slug=args.ring_slug, days=args.days)
        elif args.cmd == "issue-local-client":
            out = issue_local_client(args.node_id, args.ring_id, args.ring_slug)
        elif args.cmd == "revoke":
            out = revoke_client(node_id=args.node_id, serial=args.serial)
        elif args.cmd == "mint-enroll-token":
            out = mint_enroll_token(ring_id=args.ring_id, ring_slug=args.ring_slug, for_node=args.for_node, ttl_sec=args.ttl)
        elif args.cmd == "enroll-csr":
            req = json.loads(sys.stdin.read(1 << 16) or "{}")
            out = consume_enroll_and_sign(
                one_time_token=str(req.get("one_time_token") or ""),
                csr_pem=str(req.get("csr_pem") or ""),
                node_id=str(req.get("node_id") or ""),
                compute_class=str(req.get("compute_class") or "full_compute"),
            )
        elif args.cmd == "enroll-remote":
            req = json.loads(sys.stdin.read(1 << 16) or "{}")
            out = enroll_remote(
                enroll_url=str(req.get("enroll_url") or ""),
                one_time_token=str(req.get("one_time_token") or ""),
                ring_id=str(req.get("ring_id") or ""),
                node_id=str(req.get("node_id") or ""),
                ca_sha256_pin=str(req.get("ca_sha256_pin") or ""),
                compute_class=str(req.get("compute_class") or "full_compute"),
                verify_tls=bool(req.get("verify_tls", True)),
            )
        elif args.cmd == "write-mosquitto-config":
            out = write_mosquitto_config(container_mount_prefix=args.mount_prefix, enable_loopback_1883=not args.no_loopback_1883)
        elif args.cmd == "sync-acl":
            def _s():
                doc = _read_json(_ca_dir() / "issued.json", {"certs": {}})
                p_acl = _sync_mosquitto_acl_unlocked(doc)
                _reload_mosquitto_best_effort()
                return {"status": "ok", "acl_conf": str(p_acl)}
            out = _with_lock("ca", _s)
        else:
            return 1
        print(json.dumps(out))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
