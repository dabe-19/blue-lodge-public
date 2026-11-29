#!/usr/bin/env python3
"""Blue Lodge Hardened Distributed Inference Lease Arbiter & Client (v2.2).

Improvements over v2.1:
- Uses 0600 XDG_CONFIG_HOME mosquitto config via swarm_daemon.mosquitto_secure_env
  (ZERO MQTT passwords in argv / ps aux).
- Enforces topic + cluster_id HMAC binding and 64-bit sliding replay guard.
- Role-based authZ on `ctrl` frames: ONLY local owner node or cluster coordinator
  may trigger standby/resume/drain/unstick (blocks thin_client DoS).
- Publishes cooperative signed PREEMPT notices to preempted peers immediately.
- Reconnect-resilient `serve` loop with exponential backoff + periodic 5s TTL reaper.
- Symmetric `mqtt-acquire`/`mqtt-release` AND `http-acquire`/`http-release` clients.
"""

from __future__ import annotations

import argparse
import json
import os
import select
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

LODGE_DIR = Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(LODGE_DIR / "lib" / "agents"))
sys.path.insert(0, str(LODGE_DIR / "lib" / "ipc"))

import lease_manager  # noqa: E402
import swarm_daemon  # noqa: E402
import swarm_protocol  # noqa: E402


def _mqtt_publish(topic: str, payload_obj: dict[str, Any], *, cluster_id: str, retain: bool = False, broker: str = "") -> bool:
    ok, _ = swarm_daemon.mqtt_publish_signed(topic, payload_obj, cluster_id=cluster_id, broker=broker, retain=retain)
    return ok


def handle_signed_frame(
    topic: str,
    raw_line: str,
    cluster_id: str,
    endpoint_id: str,
    *,
    owner_node: str = "",
) -> dict[str, Any] | None:
    try:
        frame = json.loads(raw_line)
    except Exception:
        return {"error": "invalid_json"}

    # Enforce strict topic + cluster binding when present (reject cross-topic/cluster replay!)
    exp_topic = topic if "_topic" in frame else ""
    exp_cluster = cluster_id if "_cluster_id" in frame else ""
    ok, reason = swarm_protocol.verify_frame(
        frame,
        expected_topic=exp_topic,
        expected_cluster_id=exp_cluster,
    )
    if not ok:
        return {"rejected": True, "reason": reason}

    action = topic.rsplit("/", 1)[-1]
    sender = str(frame.get("sender") or frame.get("node_id") or "remote-peer")
    st = swarm_protocol.load_swarm_state()
    local_owner = owner_node or swarm_protocol._local_node_id()
    coordinator_id = str(st.get("coordinator_id") or "")

    if action == "req":
        res = lease_manager.acquire_lease(
            endpoint_id,
            node_id=sender,
            task_id=str(frame.get("task_id") or "remote-task"),
            priority=int(frame.get("priority") or 50),
            ttl_sec=int(frame.get("ttl_sec") or 120),
            wait_timeout_sec=int(frame.get("wait_timeout_sec") or 60),
            allow_spillover=bool(frame.get("allow_spillover", False)),
            compute_class=str(frame.get("compute_class") or "full_compute"),
            transport="mqtt",
            ring_id=str(frame.get("ring_id") or ""),
            sender_rank=int(frame.get("sender_rank") or 0),
            swarm_addr=str(frame.get("addr") or frame.get("swarm_addr") or ""),
            qos_tag=str(frame.get("qos_tag") or ""),
        )
        return {
            "reply_topic": f"lodge/swarm/{cluster_id}/leases/{endpoint_id}/grant/{sender}",
            "reply": res,
            "preempted_leases": res.get("preempted_leases", []),
        }
    if action == "renew":
        res = lease_manager.renew_lease(
            endpoint_id,
            lease_id=str(frame.get("lease_id") or ""),
            node_id=sender,
            task_id=str(frame.get("task_id") or ""),
            ttl_sec=int(frame.get("ttl_sec") or 120),
        )
        return {"reply_topic": f"lodge/swarm/{cluster_id}/leases/{endpoint_id}/grant/{sender}", "reply": res}
    if action == "release":
        res = lease_manager.release_lease(
            endpoint_id,
            lease_id=str(frame.get("lease_id") or ""),
            node_id=sender,
            task_id=str(frame.get("task_id") or ""),
        )
        return {"promoted": res.get("promoted", []), "reply": res}
    if action == "ctrl":
        # Role-based authZ: ONLY endpoint owner or cluster coordinator may control slot state
        allowed = {local_owner}
        if coordinator_id:
            allowed.add(coordinator_id)
        if sender not in allowed:
            return {"rejected": True, "reason": "unauthorized_ctrl", "sender": sender}
        ctrl_act = str(frame.get("action") or "")
        if ctrl_act in ("standby", "resume", "drain", "unstick"):
            res = lease_manager.control_endpoint(endpoint_id, ctrl_act, reason=str(frame.get("reason") or ""))
            return {"reply": res}
    return None


def serve_arbiter(cluster_id: str, endpoint_id: str, broker: str = "") -> int:
    base = f"lodge/swarm/{cluster_id}/leases/{endpoint_id}"
    running = True
    cur_proc: list[subprocess.Popen | None] = [None]

    def _stop(*_args):
        nonlocal running
        running = False
        if cur_proc[0] is not None:
            cur_proc[0].terminate()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    backoff = 1
    while running:
        sub_cmd = [
            "mosquitto_sub", "-v", "--keepalive", "30",
            "-t", f"{base}/req",
            "-t", f"{base}/renew",
            "-t", f"{base}/release",
            "-t", f"{base}/ctrl",
        ]
        with swarm_daemon.mosquitto_secure_env("mosquitto_sub", broker=broker) as env:
            proc = subprocess.Popen(sub_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            cur_proc[0] = proc
            connected_at = time.monotonic()
            last_reap = time.monotonic()
            try:
                _mqtt_publish(f"{base}/state", {"state": lease_manager.get_status(endpoint_id)}, cluster_id=cluster_id, retain=True, broker=broker)
            except Exception:
                pass

            assert proc.stdout is not None
            while running and proc.poll() is None:
                rlist, _, _ = select.select([proc.stdout], [], [], 2.0)
                if rlist:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    line = line.strip()
                    if not line or " " not in line:
                        continue
                    topic, payload_str = line.split(" ", 1)
                    out = handle_signed_frame(topic, payload_str, cluster_id, endpoint_id)
                    if not out or out.get("rejected") or out.get("error"):
                        continue
                    if out.get("reply_topic"):
                        _mqtt_publish(out["reply_topic"], out["reply"], cluster_id=cluster_id, broker=broker)
                    for victim in out.get("preempted_leases", []):
                        _mqtt_publish(
                            f"{base}/grant/{victim['node_id']}",
                            {"granted": False, "decision": "PREEMPTED", "endpoint_id": endpoint_id, "lease_id": victim.get("lease_id")},
                            cluster_id=cluster_id,
                            broker=broker,
                        )
                    for p_lease in out.get("promoted", []):
                        _mqtt_publish(
                            f"{base}/grant/{p_lease['node_id']}",
                            {"granted": True, "decision": "GRANTED", "endpoint_id": endpoint_id, "lease": p_lease},
                            cluster_id=cluster_id,
                            broker=broker,
                        )
                    _mqtt_publish(f"{base}/state", {"state": lease_manager.get_status(endpoint_id)}, cluster_id=cluster_id, retain=True, broker=broker)
                # Periodic 5s TTL/OFFERED reaper tick even when broker is quiet
                if (time.monotonic() - last_reap) >= 5.0:
                    last_reap = time.monotonic()
                    st_now = lease_manager.get_status(endpoint_id)
                    _mqtt_publish(f"{base}/state", {"state": st_now}, cluster_id=cluster_id, retain=True, broker=broker)

            proc.wait()
            cur_proc[0] = None
            if (time.monotonic() - connected_at) > 15:
                backoff = 1
        if running:
            time.sleep(backoff)
            backoff = min(30, backoff * 2)
    return 0


def mqtt_lease_acquire(
    cluster_id: str,
    endpoint_id: str,
    *,
    node_id: str,
    task_id: str,
    priority: int = 50,
    ttl_sec: int = 120,
    wait_timeout_sec: int = 30,
    allow_spillover: bool = False,
    broker: str = "",
) -> dict[str, Any]:
    base = f"lodge/swarm/{cluster_id}/leases/{endpoint_id}"
    grant_topic = f"{base}/grant/{node_id}"
    req_topic = f"{base}/req"
    with swarm_daemon.mosquitto_secure_env("mosquitto_sub", broker=broker) as env:
        sub = subprocess.Popen(["mosquitto_sub", "-v", "-t", grant_topic], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.15)
        ok_pub = _mqtt_publish(
            req_topic,
            {
                "sender": node_id,
                "task_id": task_id,
                "priority": priority,
                "ttl_sec": ttl_sec,
                "wait_timeout_sec": wait_timeout_sec,
                "allow_spillover": allow_spillover,
                "compute_class": os.environ.get("LODGE_COMPUTE_CLASS", "full_compute"),
            },
            cluster_id=cluster_id,
            broker=broker,
        )
        if not ok_pub:
            sub.terminate()
            return {"granted": False, "error": "mqtt_publish_failed"}

        deadline = time.monotonic() + max(1, wait_timeout_sec)
        last_reply: dict[str, Any] = {"granted": False, "decision": "TIMEOUT"}
        assert sub.stdout is not None
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            rlist, _, _ = select.select([sub.stdout], [], [], rem)
            if not rlist:
                continue
            line = sub.stdout.readline().strip()
            if not line or " " not in line:
                continue
            t_got, p_str = line.split(" ", 1)
            try:
                frame = json.loads(p_str)
            except Exception:
                continue
            v_ok, _ = swarm_protocol.verify_frame(frame, expected_topic=t_got, expected_cluster_id=cluster_id)
            if not v_ok:
                continue
            last_reply = frame
            if frame.get("granted") or frame.get("decision") in ("BUSY_SPILLOVER", "STANDBY", "DRAINING"):
                break
        sub.terminate()
        try:
            sub.wait(timeout=2)
        except subprocess.TimeoutExpired:
            sub.kill()
        return last_reply


def mqtt_lease_release(cluster_id: str, endpoint_id: str, *, node_id: str, task_id: str = "", lease_id: str = "", broker: str = "") -> dict[str, Any]:
    topic = f"lodge/swarm/{cluster_id}/leases/{endpoint_id}/release"
    ok = _mqtt_publish(topic, {"sender": node_id, "task_id": task_id, "lease_id": lease_id}, cluster_id=cluster_id, broker=broker)
    return {"released_published": ok, "endpoint_id": endpoint_id}


# ── Direct HTTP Priority FIFO Lease Client (no MQTT required!) ──────────────

def _build_ssl_context(ca_file: str = "", cert_file: str = "", key_file: str = "", verify: bool = True) -> ssl.SSLContext | None:
    if not (ca_file or cert_file or not verify):
        return None
    ctx = ssl.create_default_context(cafile=ca_file if ca_file else None)
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    if cert_file:
        ctx.load_cert_chain(certfile=cert_file, keyfile=key_file or None)
    return ctx


def http_lease_call(
    lodge_web_url: str,
    action: str,
    body: dict[str, Any],
    *,
    token: str = "",
    ca_file: str = "",
    cert_file: str = "",
    key_file: str = "",
    verify_tls: bool = True,
    timeout: int = 10,
) -> dict[str, Any]:
    url = lodge_web_url.rstrip("/") + f"/api/ipc/leases/{action}"
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Lodge-Node-Id": str(body.get("node_id") or swarm_protocol._local_node_id()),
        "X-Lodge-Compute-Class": str(body.get("compute_class") or os.environ.get("LODGE_COMPUTE_CLASS", "full_compute")),
        "X-Lodge-Task-Id": str(body.get("task_id") or "http-task"),
        "X-Lodge-Priority": str(body.get("priority") or 50),
    }
    if body.get("swarm_addr"):
        headers["X-Lodge-Swarm-Addr"] = str(body["swarm_addr"])
    if body.get("qos_tag"):
        headers["X-Lodge-Swarm-QoS"] = str(body["qos_tag"])
    if token:
        headers["X-Lodge-Token"] = token
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    ctx = _build_ssl_context(ca_file, cert_file, key_file, verify=verify_tls) if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"granted": False, "error": f"HTTP {e.code}: {raw[:200]}"}
    except Exception as exc:
        return {"granted": False, "error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Blue Lodge Hardened Distributed Lease Arbiter & Client (v2.2)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--cluster-id", required=True)
    p_srv.add_argument("--endpoint", required=True)
    p_srv.add_argument("--broker", default="")

    p_ma = sub.add_parser("mqtt-acquire")
    p_ma.add_argument("--cluster-id", required=True)
    p_ma.add_argument("--endpoint", required=True)
    p_ma.add_argument("--node", default="")
    p_ma.add_argument("--task", required=True)
    p_ma.add_argument("--priority", type=int, default=50)
    p_ma.add_argument("--ttl", type=int, default=120)
    p_ma.add_argument("--wait-timeout", type=int, default=30)
    p_ma.add_argument("--allow-spillover", action="store_true")
    p_ma.add_argument("--broker", default="")

    p_mr = sub.add_parser("mqtt-release")
    p_mr.add_argument("--cluster-id", required=True)
    p_mr.add_argument("--endpoint", required=True)
    p_mr.add_argument("--node", default="")
    p_mr.add_argument("--task", default="")
    p_mr.add_argument("--lease-id", default="")
    p_mr.add_argument("--broker", default="")

    p_http = sub.add_parser("http-acquire")
    p_http.add_argument("--web-url", required=True)
    p_http.add_argument("--endpoint", required=True)
    p_http.add_argument("--node", default="")
    p_http.add_argument("--task", required=True)
    p_http.add_argument("--priority", type=int, default=50)
    p_http.add_argument("--ttl", type=int, default=120)
    p_http.add_argument("--wait-timeout", type=int, default=60)
    p_http.add_argument("--allow-spillover", action="store_true")
    p_http.add_argument("--token-ref", default="")
    p_http.add_argument("--ca-file", default="")
    p_http.add_argument("--cert-file", default="")
    p_http.add_argument("--key-file", default="")

    p_hrel = sub.add_parser("http-release")
    p_hrel.add_argument("--web-url", required=True)
    p_hrel.add_argument("--endpoint", required=True)
    p_hrel.add_argument("--lease-id", default="")
    p_hrel.add_argument("--node", default="")
    p_hrel.add_argument("--task", default="")
    p_hrel.add_argument("--token-ref", default="")
    p_hrel.add_argument("--ca-file", default="")
    p_hrel.add_argument("--cert-file", default="")
    p_hrel.add_argument("--key-file", default="")

    p_hframe = sub.add_parser("handle-frame")
    p_hframe.add_argument("--topic", required=True)
    p_hframe.add_argument("--cluster-id", required=True)
    p_hframe.add_argument("--endpoint", required=True)
    p_hframe.add_argument("--owner-node", default="")
    p_hframe.add_argument("--json", required=True)

    args = p.parse_args(argv)
    if args.cmd == "serve":
        return serve_arbiter(args.cluster_id, args.endpoint, args.broker)
    if args.cmd == "mqtt-acquire":
        res = mqtt_lease_acquire(
            args.cluster_id, args.endpoint,
            node_id=args.node or swarm_protocol._local_node_id(),
            task_id=args.task, priority=args.priority, ttl_sec=args.ttl,
            wait_timeout_sec=args.wait_timeout, allow_spillover=args.allow_spillover,
            broker=args.broker,
        )
        print(json.dumps(res))
        return 0 if res.get("granted") else 2
    if args.cmd == "mqtt-release":
        res = mqtt_lease_release(
            args.cluster_id, args.endpoint,
            node_id=args.node or swarm_protocol._local_node_id(),
            task_id=args.task, lease_id=args.lease_id, broker=args.broker,
        )
        print(json.dumps(res))
        return 0
    if args.cmd == "http-acquire":
        tok = swarm_protocol.read_secret(args.token_ref) if args.token_ref else ""
        deadline = time.time() + max(1, args.wait_timeout)
        while True:
            res = http_lease_call(
                args.web_url,
                "acquire",
                {
                    "endpoint_id": args.endpoint,
                    "node_id": args.node or swarm_protocol._local_node_id(),
                    "task_id": args.task,
                    "priority": args.priority,
                    "ttl_sec": args.ttl,
                    "wait_timeout_sec": args.wait_timeout,
                    "allow_spillover": args.allow_spillover,
                    "compute_class": os.environ.get("LODGE_COMPUTE_CLASS", "full_compute"),
                    "transport": "http",
                },
                token=tok,
                ca_file=args.ca_file,
                cert_file=args.cert_file,
                key_file=args.key_file,
            )
            if res.get("granted"):
                print(json.dumps(res))
                return 0
            if res.get("decision") in ("BUSY_SPILLOVER", "STANDBY", "DRAINING") or res.get("error"):
                print(json.dumps(res))
                return 2
            if time.time() >= deadline:
                print(json.dumps(res))
                return 2
            time.sleep(min(2, max(0.2, float(res.get("retry_after_sec", 1)))))
    if args.cmd == "http-release":
        tok = swarm_protocol.read_secret(args.token_ref) if args.token_ref else ""
        res = http_lease_call(
            args.web_url,
            "release",
            {
                "endpoint_id": args.endpoint,
                "lease_id": args.lease_id,
                "node_id": args.node or swarm_protocol._local_node_id(),
                "task_id": args.task,
            },
            token=tok,
            ca_file=args.ca_file,
            cert_file=args.cert_file,
            key_file=args.key_file,
        )
        print(json.dumps(res))
        return 0
    if args.cmd == "handle-frame":
        out = handle_signed_frame(args.topic, args.json, args.cluster_id, args.endpoint, owner_node=args.owner_node)
        print(json.dumps(out or {}))
        return 0 if (out and not out.get("rejected") and not out.get("error")) else 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
