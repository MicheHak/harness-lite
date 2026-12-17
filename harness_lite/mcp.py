"""MCP server (stdio): hand a task to harness-lite, then fetch the result.

    claude mcp add harness-lite -- harness-lite mcp                 # same machine
    claude mcp add harness-lite -- ssh -T my-vps harness-lite mcp   # on a VPS, over ssh

Each task gets a workspace under $HARNESS_LITE_HOME/tasks/<id> (default
~/.harness-lite): a git repository holding the brief in harness/, where a
campaign runs as a detached process. It outlives this server and the ssh
session; get_status and get_result read its files. The engine never pushes:
delivery is the caller's.
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import gitops
from .campaign import HARNESS_DIR
from .cli import cmd_init

PROTOCOL = "2025-06-18"
INLINE_MAX = 200_000  # bytes of a text deliverable or diff returned inline

DEFAULT_TASKS = {
    "deliverable": ["Produce a first complete version of the deliverable that meets the brief",
                    "Reread it against the rubric and the reference, then improve what scores lowest"],
    "code": ["Implement the brief, with tests that prove it"],
}
DEFAULT_RUBRIC = ["**Brief**: everything the brief asks for is there, nothing it excludes",
                  "**Craft**: the level an expert in this field would sign off"]

TOOLS = [
    {"name": "submit_task",
     "description": ("Hand a task to harness-lite. It researches prior art (optional), works one task per "
                     "turn, verifies every turn, has the result judged against a rubric (and blind against "
                     "references), and loops until the bar is met or the budget is spent. Returns a task_id "
                     "at once: poll get_status, then get_result."),
     "inputSchema": {"type": "object", "required": ["brief"], "properties": {
         "brief": {"type": "string", "description": "What to produce and when it is done. Frozen once started."},
         "kind": {"type": "string", "enum": ["deliverable", "code"], "default": "deliverable"},
         "deliverables": {"type": "array", "items": {"type": "string"},
                          "description": "Deliverable files (globs) to produce, e.g. [\"out/email.md\"]. "
                                         "Default [\"out/*\"]."},
         "repo": {"type": "string", "description": "Git URL or server path to start from (required for code)."},
         "check_cmd": {"type": "string", "description": "Objective check, green = exit 0 (required for code)."},
         "render_cmd": {"type": "string", "description": "Builds what the judge looks at (render, export)."},
         "tasks": {"type": "array", "items": {"type": "string"}, "description": "Steps, in order."},
         "rubric": {"type": "array", "items": {"type": "string"},
                    "description": "Criteria the judge scores out of 10, e.g. \"**Tone**: warm, not stiff\"."},
         "references": {"type": "array", "description": "Examples of the level to reach (text).",
                        "items": {"type": "object", "required": ["name", "content"],
                                  "properties": {"name": {"type": "string"}, "content": {"type": "string"}}}},
         "research": {"type": "boolean", "description": "Search the web for prior art and criteria first "
                                                        "(default: true for deliverables)."},
         "proposals": {"type": "integer", "minimum": 1, "maximum": 5,
                       "description": "Deliverables: N first versions in parallel, the best kept."},
         "max_cost_usd": {"type": "number", "default": 10},
         "model": {"type": "string"}}}},
    {"name": "get_status",
     "description": "State of a task: running, blocked (with its question), or finished; turns, cost, recent log.",
     "inputSchema": {"type": "object", "required": ["task_id"],
                     "properties": {"task_id": {"type": "string"}}}},
    {"name": "get_result",
     "description": ("Result of a finished task: exit code, judge scores, deliverables (text inline, others "
                     "as paths on the server), and for code the diff of the work."),
     "inputSchema": {"type": "object", "required": ["task_id"],
                     "properties": {"task_id": {"type": "string"}}}},
    {"name": "answer",
     "description": "Answer the question of a blocked task; the task resumes.",
     "inputSchema": {"type": "object", "required": ["task_id", "answer"],
                     "properties": {"task_id": {"type": "string"}, "answer": {"type": "string"}}}},
    {"name": "cancel",
     "description": "Stop a running task. Its work so far stays committed in its workspace.",
     "inputSchema": {"type": "object", "required": ["task_id"],
                     "properties": {"task_id": {"type": "string"}}}},
    {"name": "list_tasks",
     "description": "Every task on this server, most recent first, with its status.",
     "inputSchema": {"type": "object", "properties": {}}},
]


class ToolError(Exception):
    pass


class Server:
    def __init__(self, home: Path | None = None):
        # Over `ssh host cmd` the shell is not interactive: ~/.bashrc does not put
        # ~/.local/bin (where Claude Code installs itself) on PATH.
        local_bin = str(Path.home() / ".local" / "bin")
        if local_bin not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = local_bin + os.pathsep + os.environ.get("PATH", "")
        self.home = Path(home or os.environ.get("HARNESS_LITE_HOME") or Path.home() / ".harness-lite")
        self.tasks = self.home / "tasks"
        self.children: dict[str, subprocess.Popen] = {}

    # ── tasks on disk ───────────────────────────────────────────────────────
    def _ws(self, task_id: str) -> Path:
        ws = self.tasks / task_id
        if not task_id or "/" in task_id or task_id.startswith(".") or not (ws / HARNESS_DIR).is_dir():
            raise ToolError(f"unknown task_id: {task_id!r}")
        return ws

    def _launch(self, ws: Path, answer: str = "") -> None:
        cmd = [sys.executable, "-m", "harness_lite", "run", str(ws), "--quiet"]
        if answer:
            cmd += ["--answer", answer]
        env = dict(os.environ)
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        with open(ws / HARNESS_DIR / "logs" / "process.log", "a") as out:
            p = subprocess.Popen(cmd, cwd=ws, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 env=env, start_new_session=True)
        (ws / HARNESS_DIR / "logs" / "pid").write_text(str(p.pid))
        self.children[ws.name] = p

    def _running(self, ws: Path) -> bool:
        child = self.children.get(ws.name)
        if child is not None:
            return child.poll() is None  # poll() also reaps it: no zombie
        try:
            os.kill(int((ws / HARNESS_DIR / "logs" / "pid").read_text()), 0)
            return True
        except (OSError, ValueError):
            return False

    def _read(self, ws: Path, name: str) -> dict:
        p = ws / HARNESS_DIR / "logs" / name
        return json.loads(p.read_text()) if p.is_file() else {}

    def _status(self, ws: Path) -> dict:
        st, res = self._read(ws, "state.json"), self._read(ws, "result.json")
        if self._running(ws):
            status = "running"
        elif not res:
            status = "failed to start"  # see harness/logs/process.log
        elif res["exit_code"] == 19:
            status = "blocked"
        else:
            status = "finished"
        out = {"task_id": ws.name, "status": status, "turns": st.get("turns", 0),
               "cost_usd": round(st.get("cost_usd", 0.0), 4)}
        if status == "blocked":
            out["question"] = res.get("blocked_question") or res.get("detail")
        if status == "finished":
            out.update(exit_code=res["exit_code"], reason=res["reason"], detail=res.get("detail", ""))
        return out

    # ── tools ───────────────────────────────────────────────────────────────
    def submit_task(self, brief: str, kind: str = "deliverable", deliverables: list | None = None,
                    repo: str = "", check_cmd: str = "", render_cmd: str = "", tasks: list | None = None,
                    rubric: list | None = None, references: list | None = None, research: bool | None = None,
                    proposals: int = 1, max_cost_usd: float = 10, model: str = "") -> dict:
        claude = shlex.split(os.environ.get("HARNESS_CLAUDE_BIN", "claude"))[0]
        if not shutil.which(claude):
            raise ToolError(f"`{claude}` not found on this server: install Claude Code and log in first")
        if kind not in DEFAULT_TASKS:
            raise ToolError("kind must be deliverable or code")
        if not brief.strip():
            raise ToolError("brief is empty")
        if kind == "code" and not (repo and check_cmd):
            raise ToolError("kind code needs repo and check_cmd")
        task_id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        ws = self.tasks / task_id
        self.tasks.mkdir(parents=True, exist_ok=True)
        if repo:
            r = subprocess.run(["git", "clone", "-q", repo, str(ws)], capture_output=True, text=True)
            if r.returncode != 0:
                raise ToolError(f"git clone failed: {r.stderr.strip()}")
            if (ws / HARNESS_DIR).exists():
                raise ToolError(f"{repo} already has a {HARNESS_DIR}/ folder")
            gitops.git(ws, "checkout", "-q", "-b", f"harness/{task_id}")
        else:
            ws.mkdir()
            gitops.git(ws, "init", "-q", "-b", "main")
        with open(os.devnull, "w") as quiet:
            stdout, sys.stdout = sys.stdout, quiet  # cmd_init prints; stdout is the MCP channel
            try:
                cmd_init(ws, kind)
            finally:
                sys.stdout = stdout
        h = ws / HARNESS_DIR
        (h / "SPEC.md").write_text(f"# Brief\n\n{brief.strip()}\n")
        steps = tasks or DEFAULT_TASKS[kind]
        (h / "TODO.md").write_text("# Tasks\n\n" + "".join(f"- [ ] [T{i}] {t}\n" for i, t in enumerate(steps, 1)))
        if kind == "deliverable":
            (h / "RUBRIC.md").write_text("# Rubric\n\n" + "".join(f"- {c}\n" for c in rubric or DEFAULT_RUBRIC))
        for ref in references or []:
            name = Path(ref["name"]).name
            if not name or name.startswith("."):
                raise ToolError(f"bad reference name: {ref['name']!r}")
            (h / "reference").mkdir(exist_ok=True)
            (h / "reference" / name).write_text(ref["content"])
        cfg = {"kind": kind, "max_cost_usd": float(max_cost_usd), "check_cmd": check_cmd,
               "render_cmd": render_cmd, "model": model}
        if kind == "deliverable":
            cfg.update(deliverables=deliverables or ["out/*"], proposals=int(proposals),
                       research=bool(not references if research is None else research))
        (h / "config.toml").write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in cfg.items()))
        gitops.commit_all(ws, f"harness: task {task_id}")
        if not repo:
            gitops.git(ws, "checkout", "-q", "-b", "work")  # the loop refuses to work on main
        (h / "logs").mkdir(exist_ok=True)
        self._launch(ws)
        return {"task_id": task_id, "status": "running", "workspace": str(ws),
                "next": "poll get_status every few minutes; a campaign takes minutes to hours"}

    def get_status(self, task_id: str) -> dict:
        ws = self._ws(task_id)
        out = self._status(ws)
        log = ws / HARNESS_DIR / "logs" / "loop.log"
        out["recent_log"] = log.read_text(errors="replace").splitlines()[-12:] if log.is_file() else []
        return out

    def get_result(self, task_id: str) -> dict:
        ws = self._ws(task_id)
        status = self._status(ws)
        if status["status"] == "running":
            raise ToolError("the task is still running: wait, or cancel it")
        res = self._read(ws, "result.json")
        if not res:
            log = ws / HARNESS_DIR / "logs" / "process.log"
            raise ToolError("no result: " + (log.read_text(errors="replace")[-2000:] if log.is_file() else "?"))
        files = []
        for path in res.get("deliverables", []):
            p = Path(path)
            item = {"path": path, "bytes": p.stat().st_size}
            if item["bytes"] <= INLINE_MAX:
                try:
                    item["content"] = p.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    pass  # binary: the caller copies it from the server
            files.append(item)
        res["deliverables"] = files
        if res.get("kind") == "code" and res.get("base_sha"):
            diff = gitops.git(ws, "diff", res["base_sha"], "HEAD", "--", ".", f":(exclude){HARNESS_DIR}")
            res["diff"] = diff[:INLINE_MAX] + ("\n[diff truncated]" if len(diff) > INLINE_MAX else "")
        res["status"] = status["status"]
        res["workspace"] = str(ws)
        return res

    def answer(self, task_id: str, answer: str) -> dict:
        ws = self._ws(task_id)
        if self._status(ws)["status"] != "blocked":
            raise ToolError("the task is not waiting for an answer")
        if not answer.strip():
            raise ToolError("the answer is empty")
        self._launch(ws, answer.strip())
        return {"task_id": task_id, "status": "running"}

    def cancel(self, task_id: str) -> dict:
        ws = self._ws(task_id)
        if not self._running(ws):
            raise ToolError("the task is not running")
        (ws / HARNESS_DIR / "logs" / "STOP").touch()
        return {"task_id": task_id, "status": "stopping",
                "next": "the current agent call is stopped; get_status shows it finished (exit 130)"}

    def list_tasks(self) -> dict:
        rows = []
        if self.tasks.is_dir():
            for ws in sorted(self.tasks.iterdir(), reverse=True):
                if (ws / HARNESS_DIR).is_dir():
                    spec = (ws / HARNESS_DIR / "SPEC.md").read_text(errors="replace").splitlines()
                    first = next((l for l in spec[1:] if l.strip()), "")
                    rows.append({**self._status(ws), "brief": first[:120]})
        return {"tasks": rows}

    # ── JSON-RPC over stdio ─────────────────────────────────────────────────
    def handle(self, msg: dict) -> dict | None:
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            return None  # a notification (initialized, cancelled...): no reply
        if method == "initialize":
            result = {"protocolVersion": msg.get("params", {}).get("protocolVersion") or PROTOCOL,
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "harness-lite", "version": "0.1.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            params = msg.get("params", {})
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in {t["name"] for t in TOOLS}:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
            try:
                out, err = getattr(self, name)(**args), False
            except (ToolError, TypeError, KeyError, ValueError, gitops.GitError, OSError) as e:
                out, err = {"error": str(e)}, True
            result = {"content": [{"type": "text", "text": json.dumps(out, indent=2, ensure_ascii=False)}],
                      "isError": err}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def serve(self, stdin=sys.stdin, stdout=sys.stdout) -> None:
        for line in stdin:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
            else:
                reply = self.handle(msg)
            if reply is not None:
                stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                stdout.flush()
