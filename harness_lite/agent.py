"""Call the Claude Code CLI headless and read its result."""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from typing import Callable

from . import proc

_BLOCKED = re.compile(r"^\s*BLOCKED:\s*(.+?)\s*$", re.M)
_SUMMARY = re.compile(r"^\s*SUMMARY:\s*(.+?)\s*$", re.M)


@dataclass
class AgentRun:
    ok: bool              # a result event was produced, without error
    text: str             # the agent's final answer
    cost_usd: float
    tokens: int
    timed_out: bool
    stopped: bool
    returncode: int
    subtype: str          # "success", "error_max_turns", ... or "no-result"

    @property
    def blocked(self) -> str:
        m = _BLOCKED.findall(self.text)
        return m[-1] if m else ""

    @property
    def summary(self) -> str:
        m = _SUMMARY.findall(self.text)
        return m[-1] if m else ""


def build_cmd(claude_bin: str, max_turns: int, deny: list[str], model: str = "") -> list[str]:
    cmd = shlex.split(claude_bin) + [
        "-p", "Follow the instructions given on stdin.",
        "--output-format", "stream-json", "--verbose",
        "--dangerously-skip-permissions",
        # MCP servers configured on the machine are not the project's: none are loaded.
        "--strict-mcp-config",
        "--max-turns", str(max_turns),
    ]
    if model:
        cmd += ["--model", model]
    # Variadic option: it must come last, or it would swallow the next flag.
    if deny:
        cmd += ["--disallowedTools", *deny]
    return cmd


def parse_stream(path: str) -> dict | None:
    """The last `result` event of a stream-json transcript, if any."""
    result = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "result":
                result = ev
    return result


def run(
    claude_bin: str,
    prompt: str,
    cwd: str,
    log_path: str,
    *,
    max_turns: int,
    timeout: int,
    deny: list[str],
    model: str = "",
    should_stop: Callable[[], bool] = lambda: False,
) -> AgentRun:
    cmd = build_cmd(claude_bin, max_turns, deny, model)
    pr = proc.run(cmd, cwd, log_path, timeout, stdin_text=prompt, should_stop=should_stop)
    ev = parse_stream(log_path)
    if ev is None:
        return AgentRun(False, "", 0.0, 0, pr.timed_out, pr.stopped, pr.returncode, "no-result")
    usage = ev.get("usage") or {}
    tokens = sum(int(usage.get(k) or 0) for k in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    subtype = str(ev.get("subtype") or "")
    ok = not ev.get("is_error") and subtype == "success" and not pr.timed_out and not pr.stopped
    return AgentRun(
        ok=ok,
        text=str(ev.get("result") or ""),
        cost_usd=float(ev.get("total_cost_usd") or 0.0),
        tokens=tokens,
        timed_out=pr.timed_out,
        stopped=pr.stopped,
        returncode=pr.returncode,
        subtype=subtype,
    )
