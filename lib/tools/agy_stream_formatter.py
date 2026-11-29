#!/usr/bin/env python3
"""Live NDJSON stream translator for Antigravity CLI (`agy --output-format stream-json`).

Reads newline-delimited JSON events emitted by `agy --print --output-format stream-json`
on stdin, optionally archives raw events to `--events-log`, updates a live JSON status
file (`--status-file`) for telemetry/UI inspection, and emits real-time ANSI-formatted
progress compatible with George's Swarm Task Bay and `transcript_console.js`.

Non-JSON lines (such as stderr diagnostics, auth notices, or permission notices merged
via `2>&1`) are passed through immediately so operators never lose visibility.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# ANSI palette matching lib/core/ui.sh & web/static/js/transcript_console.js
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_DIM = "\033[2m"
C_GREEN = "\033[38;5;114m"
C_CYAN = "\033[38;5;117m"
C_BLUE = "\033[38;5;75m"
C_WHITE = "\033[38;5;255m"
C_YELLOW = "\033[38;5;226m"
C_RED = "\033[38;5;203m"
C_GRAY = "\033[38;5;245m"

SECRET_KEY_RE = re.compile(
    r"(passphrase|password|secret|token|mnemonic|private[_-]?key|api[_-]?key|skey|auth)",
    re.I,
)


def _sanitize_value(obj: Any, *, max_str: int = 1200) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if SECRET_KEY_RE.search(str(k)):
                out[k] = "[REDACTED]"
            else:
                out[k] = _sanitize_value(v, max_str=max_str)
        return out
    if isinstance(obj, list):
        return [_sanitize_value(x, max_str=max_str) for x in obj[:30]]
    if isinstance(obj, str) and len(obj) > max_str:
        return obj[:max_str] + f"... (+{len(obj) - max_str} chars)"
    return obj


def _fmt_usage(usage: dict[str, Any] | None) -> str:
    if not isinstance(usage, dict) or not usage:
        return ""
    parts: list[str] = []
    for key, label in (
        ("input_tokens", "in"),
        ("output_tokens", "out"),
        ("thinking_tokens", "think"),
        ("cache_read_tokens", "cache"),
        ("total_tokens", "total"),
    ):
        val = usage.get(key)
        if isinstance(val, (int, float)) and val > 0:
            parts.append(f"{label}={int(val):,}")
    return ", ".join(parts)


def _write_status(status_path: Path | None, state: dict[str, Any]) -> None:
    if not status_path:
        return
    try:
        status_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = status_path.with_suffix(status_path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, status_path)
    except OSError:
        pass


class AgyStreamFormatter:
    def __init__(
        self,
        *,
        requested_model: str = "",
        task_id: str = "",
        events_log: Path | None = None,
        status_file: Path | None = None,
        max_obs_chars: int = 6000,
    ) -> None:
        self.requested_model = requested_model
        self.task_id = task_id
        self.events_log = events_log
        self.status_file = status_file
        self.max_obs_chars = max(500, int(max_obs_chars))

        self.conversation_id = ""
        self.active_model = requested_model or "default"
        self.turn_counter = 0
        self.tool_calls_seen = 0
        self.started_steps: set[int] = set()
        self.completed_steps: set[int] = set()
        self.in_text_stream = False
        self.active_text_step: int | None = None
        self.emitted_text_for_step: set[int] = set()
        self.terminal_status = ""
        self.terminal_error = ""
        self.started_ts = int(time.time())

        self._ev_fp = None
        if self.events_log:
            try:
                self.events_log.parent.mkdir(parents=True, exist_ok=True)
                self._ev_fp = self.events_log.open("a", encoding="utf-8", buffering=1)
            except OSError:
                self._ev_fp = None

    def close(self) -> None:
        if self._ev_fp is not None:
            try:
                self._ev_fp.close()
            except OSError:
                pass
            self._ev_fp = None

    def _flush_text_newline(self) -> None:
        if self.in_text_stream:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.in_text_stream = False
            self.active_text_step = None

    def _emit_line(self, line: str) -> None:
        self._flush_text_newline()
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    def _update_status(self, phase: str, last_tool: str = "", usage: dict[str, Any] | None = None) -> None:
        _write_status(
            self.status_file,
            {
                "task_id": self.task_id,
                "worker_backend": "agy",
                "model": self.active_model,
                "conversation_id": self.conversation_id,
                "phase": phase,
                "turn": self.turn_counter,
                "tool_calls": self.tool_calls_seen,
                "last_tool": last_tool,
                "terminal_status": self.terminal_status,
                "terminal_error": self.terminal_error,
                "usage": usage or {},
                "started_ts": self.started_ts,
                "updated_ts": int(time.time()),
            },
        )

    def handle_line(self, raw_line: str) -> None:
        stripped = raw_line.strip()
        if not stripped:
            return
        if self._ev_fp is not None:
            try:
                self._ev_fp.write(stripped + "\n")
            except OSError:
                pass

        if not stripped.startswith("{"):
            self._emit_line(f"  {C_YELLOW}⚠  {C_WHITE}[agy] {stripped}{C_RESET}")
            return

        try:
            evt = json.loads(stripped)
        except json.JSONDecodeError:
            self._emit_line(f"  {C_DIM}[agy] {stripped}{C_RESET}")
            return

        if not isinstance(evt, dict):
            return

        etype = str(evt.get("event") or "").strip().lower()
        if etype == "init":
            self._handle_init(evt)
        elif etype == "step_update":
            self._handle_step_update(evt)
        elif etype == "result":
            self._handle_result(evt)
        elif "status" in evt and "response" in evt:
            # Fallback if single-shot JSON envelope arrived
            self._handle_result({"result": evt})
        else:
            self._emit_line(f"  {C_DIM}[agy:{etype or 'event'}] {stripped[:300]}{C_RESET}")

    def _handle_init(self, evt: dict[str, Any]) -> None:
        info = evt.get("init") if isinstance(evt.get("init"), dict) else {}
        self.conversation_id = str(evt.get("conversation_id") or info.get("conversation_id") or "")
        if info.get("model"):
            self.active_model = str(info["model"])
        cwd = str(info.get("cwd") or "")
        pmode = str(info.get("permission_mode") or "auto")
        tools = info.get("tools") if isinstance(info.get("tools"), list) else []
        self._emit_line(
            f"  {C_GREEN}✓  {C_WHITE}Active Engine: Antigravity CLI [{self.active_model}] "
            f"(mode={pmode}, tools={len(tools)}){C_RESET}"
        )
        if cwd or self.conversation_id:
            self._emit_line(
                f"  {C_DIM}  Workspace: {cwd or '-'} | Conversation ID: {self.conversation_id or '-'}{C_RESET}"
            )
        self._update_status("running")

    def _handle_step_update(self, evt: dict[str, Any]) -> None:
        su = evt.get("step_update") if isinstance(evt.get("step_update"), dict) else evt
        if not self.conversation_id and su.get("conversation_id"):
            self.conversation_id = str(su["conversation_id"])
        step_idx = int(su.get("step_index") if isinstance(su.get("step_index"), int) else -1)
        state = str(su.get("state") or "").upper()
        stype = str(su.get("step_type") or "").lower()
        dur_s = su.get("duration_seconds")
        usage = su.get("usage") if isinstance(su.get("usage"), dict) else None

        if stype == "user_input":
            return

        if stype == "tool":
            tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            tname = str(su.get("tool_name") or tinfo.get("name") or "tool")
            if step_idx not in self.started_steps:
                self.started_steps.add(step_idx)
                self.tool_calls_seen += 1
                self._emit_line(f"  {C_CYAN}▸  {C_WHITE}Native Tool Call: {tname}{C_RESET}")
                params = tinfo.get("parameters")
                if isinstance(params, dict) and params:
                    safe_p = json.dumps(_sanitize_value(params), ensure_ascii=False)
                    self._emit_line(f"    {C_BOLD}{C_BLUE}[DEBUG: Tool Args]{C_RESET} {safe_p}")
                self._update_status("tool_running", last_tool=tname, usage=usage)

            if state == "DONE" and step_idx not in self.completed_steps:
                self.completed_steps.add(step_idx)
                dur_ms = int(round(float(dur_s) * 1000)) if isinstance(dur_s, (int, float)) else 0
                err = tinfo.get("error")
                out_raw = tinfo.get("output")
                if isinstance(out_raw, (dict, list)):
                    out_text = json.dumps(out_raw, indent=2, ensure_ascii=False)
                else:
                    out_text = "" if out_raw is None else str(out_raw)

                if err:
                    err_msg = err.get("message") if isinstance(err, dict) else str(err)
                    err_type = err.get("type") if isinstance(err, dict) else "error"
                    self._emit_line(
                        f"  {C_YELLOW}⚠  {C_WHITE}Observation from {tname} finished in {dur_ms}ms "
                        f"({len(out_text)} chars, status: alert/error){C_RESET}"
                    )
                    self._emit_line(f"    {C_RED}[AGY Tool Error: {err_type}] {err_msg}{C_RESET}")
                else:
                    self._emit_line(
                        f"  {C_GREEN}✓  {C_WHITE}Observation received from {tname} in {dur_ms}ms "
                        f"({len(out_text)} chars){C_RESET}"
                    )
                if out_text.strip():
                    clipped = out_text
                    if len(clipped) > self.max_obs_chars:
                        clipped = (
                            clipped[: self.max_obs_chars]
                            + f"\n... [truncated {len(out_text) - self.max_obs_chars} chars]"
                        )
                    self._emit_line(f"    {C_BOLD}{C_GRAY}[DEBUG: Observation ({len(out_text)} chars)]{C_RESET}")
                    self._emit_line(clipped.rstrip("\r\n"))
                self._update_status("running", last_tool=tname, usage=usage)
            return

        if su.get("subagent_info"):
            if step_idx not in self.started_steps or state == "DONE":
                self.started_steps.add(step_idx)
                sinfo = su.get("subagent_info") or {}
                subs = sinfo.get("subagents") if isinstance(sinfo, dict) else None
                if isinstance(subs, list) and subs:
                    for sub in subs:
                        role = sub.get("role") or sub.get("type_name") or "subagent"
                        cid = sub.get("conversation_id") or "-"
                        self._emit_line(
                            f"  {C_BLUE}●  {C_WHITE}[agy-subagent] {role} (conversation={cid}, state={state or 'ACTIVE'}){C_RESET}"
                        )
            return

        if stype == "agent_response":
            delta = su.get("text_delta")
            if self.active_text_step != step_idx and (delta or state == "DONE"):
                self._flush_text_newline()
                self.turn_counter += 1
                self.active_text_step = step_idx
                self._emit_line(
                    f"\n {C_BOLD}{C_CYAN}── Turn {self.turn_counter} | Antigravity ({self.active_model}) "
                    f"──────────────────────────────{C_RESET}"
                )
            if isinstance(delta, str) and delta:
                sys.stdout.write(delta)
                sys.stdout.flush()
                self.in_text_stream = True
                self.emitted_text_for_step.add(step_idx)
            if state == "DONE":
                self._flush_text_newline()
                u_str = _fmt_usage(usage)
                dur_str = f"{float(dur_s):.2f}s" if isinstance(dur_s, (int, float)) else ""
                meta = " | ".join(x for x in (dur_str, u_str) if x)
                if meta:
                    self._emit_line(f"  {C_DIM}  [agy step {step_idx}] {meta}{C_RESET}")
                self._update_status("running", usage=usage)
            return

        if stype == "checkpoint" and state == "DONE":
            u_str = _fmt_usage(usage)
            if u_str:
                self._emit_line(f"  {C_DIM}  [agy checkpoint] {u_str}{C_RESET}")

    def _handle_result(self, evt: dict[str, Any]) -> None:
        res = evt.get("result") if isinstance(evt.get("result"), dict) else evt
        if not self.conversation_id and res.get("conversation_id"):
            self.conversation_id = str(res["conversation_id"])
        status = str(res.get("status") or "UNKNOWN").upper()
        self.terminal_status = status
        err = str(res.get("error") or "").strip()
        self.terminal_error = err
        dur = res.get("duration_seconds")
        turns = res.get("num_turns")
        usage = res.get("usage") if isinstance(res.get("usage"), dict) else None
        resp_txt = str(res.get("response") or "")

        # If final response wasn't already streamed via text_delta, print it now
        if resp_txt.strip() and not self.emitted_text_for_step:
            self._emit_line(resp_txt.rstrip("\r\n"))

        dur_s = f"{float(dur):.2f}s" if isinstance(dur, (int, float)) else "?"
        u_str = _fmt_usage(usage)
        meta_parts = [f"model={self.active_model}", f"duration={dur_s}"]
        if isinstance(turns, int):
            meta_parts.append(f"turns={turns}")
        meta_parts.append(f"tools={self.tool_calls_seen}")
        if u_str:
            meta_parts.append(u_str)

        if status == "SUCCESS":
            self._emit_line(
                f"  {C_GREEN}✓  {C_WHITE}Antigravity Remediation Worker Completed [SUCCESS] "
                f"({', '.join(meta_parts)}){C_RESET}"
            )
        else:
            self._emit_line(
                f"  {C_RED}✗  {C_WHITE}Antigravity Remediation Worker Ended [{status}] "
                f"({', '.join(meta_parts)}){C_RESET}"
            )
            if err:
                self._emit_line(f"    {C_RED}[AGY Error] {err}{C_RESET}")
        if self.conversation_id:
            self._emit_line(f"  {C_DIM}  Resume/Inspect: agy --conversation {self.conversation_id}{C_RESET}")
        self._update_status("done" if status == "SUCCESS" else "error", usage=usage)


def main() -> int:
    ap = argparse.ArgumentParser(description="Format `agy --output-format stream-json` live for George Task Bay.")
    ap.add_argument("--model", default="", help="Requested AGY model slug")
    ap.add_argument("--task-id", default="", help="Remediation task ID")
    ap.add_argument("--events-log", default="", help="Optional raw NDJSON archive file path")
    ap.add_argument("--status-file", default="", help="Optional live JSON status file path")
    ap.add_argument("--max-obs-chars", type=int, default=6000, help="Max chars per tool observation inline")
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    fmt = AgyStreamFormatter(
        requested_model=args.model,
        task_id=args.task_id,
        events_log=Path(args.events_log) if args.events_log else None,
        status_file=Path(args.status_file) if args.status_file else None,
        max_obs_chars=args.max_obs_chars,
    )
    try:
        for line in sys.stdin:
            fmt.handle_line(line)
    finally:
        fmt.close()

    if fmt.terminal_status and fmt.terminal_status != "SUCCESS":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
