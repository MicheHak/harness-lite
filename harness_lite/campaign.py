"""The loop: one task per turn, verified by the loop itself, then judged.

The agent proposes; the loop verifies. Every turn:
  1. the agent works on one task, and does not commit;
  2. the loop checks the branch, history, frozen files and task ids did not move;
  3. the loop runs the checks itself (and, for code, makes sure no test vanished);
  4. the loop commits;
  5. an independent agent judges the work — a code reviewer on the diff, or a
     harsh judge scoring the deliverable against a rubric, then a blind
     side-by-side comparison with the reference. Its fixes become the next
     turn's task, until the bar is met or the budget is spent.
The campaign ends with an exit code (see EXIT) and harness/logs/result.json.
"""
from __future__ import annotations

import datetime as _dt
import glob
import hashlib
import json
import os
import random
import re
import shutil
import signal
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import agent, gitops, prompts, todo, verify
from .config import BLIND_DENY, Config, ConfigError
from .config import load as load_config

EXIT = {
    0: "complete: every task done, judged, and re-verified by the loop",
    1: "preflight failed",
    2: "a protected file (brief, rubric or reference) was modified",
    3: "tests disappeared",
    4: "tasks were erased from TODO.md",
    5: "several turns in a row changed nothing",
    6: "turn limit reached",
    7: "the agent keeps failing (crash, timeout or API error)",
    9: "the checks stayed red two turns in a row",
    10: "cost limit reached",
    12: "branch or history changed under the loop",
    14: "time limit reached",
    17: "the reviewer or judge modified the repository",
    19: "the agent is blocked and needs an answer",
    22: "the review is unavailable",
    23: "complete, but the acceptance suite is red",
    24: "finished, but the quality bar was not met: reservations in result.json",
    25: "the research step touched files outside its scope",
    130: "stopped on request",
}

HARNESS_DIR = "harness"
REFERENCE_DIR = "harness/reference"
# What the research step may write; everything else is the work's.
RESEARCH_SCOPE = ("harness/RESEARCH.md", "harness/RUBRIC.md", "harness/DECISIONS.md", REFERENCE_DIR + "/")
LOG_FILES = ("harness/PROGRESS.md", "harness/DECISIONS.md")
_VERDICT = re.compile(r"^\s*VERDICT:\s*(CLEAN|ACCEPT|FIXES)\s*$", re.M)
_SCORE = re.compile(r"^\s*SCORE:\s*(.+?)\s*=\s*(\d+(?:\.\d+)?)\s*/\s*10", re.M)
_PREF = re.compile(r"^\s*PREFERENCE:\s*(A|B|EQUAL)\b", re.M)
_CHOICE = re.compile(r"^\s*CHOICE:\s*(\d+)\b", re.M)


class Stop(Exception):
    def __init__(self, code: int, detail: str = ""):
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass
class State:
    branch: str = ""
    base_sha: str = ""
    head: str = ""
    seals: dict = field(default_factory=dict)
    task_ids: list = field(default_factory=list)
    tests: list | None = None
    declared_drops: int = 0
    turns: int = 0
    cost_usd: float = 0.0
    tokens: int = 0
    red_streak: int = 0
    red_tail: str = ""
    stall_streak: int = 0
    fail_streak: int = 0
    review_base: str = ""
    reviewed_done: list = field(default_factory=list)
    committed_done: list = field(default_factory=list)
    review_owed: bool = False
    review_round: int = 0
    pending_fixes: str = ""
    blocked_question: str = ""
    research_done: bool = False
    fanout_done: bool = False
    proposals: list = field(default_factory=list)
    reviews: list = field(default_factory=list)
    deferred: list = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "State":
        data = json.loads(path.read_text())
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in names})


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "missing"


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Campaign:
    def __init__(self, repo, answer: str = "", quiet: bool = False):
        self.repo = Path(repo).resolve()
        self.h = self.repo / HARNESS_DIR
        self.logs = self.h / "logs"
        self.answer = answer.strip()
        self.quiet = quiet
        self.cfg: Config | None = None
        self.st = State()
        self.session_start = time.monotonic()
        self._stop_signal = False
        self._started = False  # state is saved only once a campaign really started

    # ── plumbing ────────────────────────────────────────────────────────────
    def say(self, msg: str) -> None:
        line = f"[{_now()}] {msg}"
        if not self.quiet:
            print(line, flush=True)
        if self.logs.is_dir():
            with open(self.logs / "loop.log", "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def event(self, name: str, **data) -> None:
        with open(self.logs / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": _now(), "event": name, **data}) + "\n")

    def save(self) -> None:
        tmp = self.logs / "state.json.tmp"
        tmp.write_text(json.dumps(asdict(self.st), indent=2))
        tmp.replace(self.logs / "state.json")

    def should_stop(self) -> bool:
        return self._stop_signal or (self.logs / "STOP").exists()

    def _check_stop(self) -> None:
        if self.should_stop():
            raise Stop(130, "stop requested")

    def _on_signal(self, signum, _frame) -> None:
        self._stop_signal = True

    def _lock(self) -> bool:
        lock = self.logs / "lock"
        if lock.exists():
            try:
                pid = int(lock.read_text().strip())
                os.kill(pid, 0)
                return False
            except (ValueError, ProcessLookupError):
                pass
            except PermissionError:
                return False
        lock.write_text(str(os.getpid()))
        return True

    def _expand(self, patterns: list[str], root: Path | None = None) -> list[str]:
        """Repository-relative files matching the glob patterns, in order."""
        root = root or self.repo
        out: list[str] = []
        for pat in patterns:
            for p in sorted(glob.glob(str(root / pat), recursive=True)):
                if os.path.isfile(p):
                    rel = os.path.relpath(p, root)
                    if rel not in out:
                        out.append(rel)
        return out

    def _refs(self) -> list[str]:
        return self._expand(list(self.cfg.reference_paths) + [REFERENCE_DIR + "/**/*"])

    def _spend(self, run: agent.AgentRun) -> None:
        self.st.cost_usd += run.cost_usd
        self.st.tokens += run.tokens

    # ── entry point ─────────────────────────────────────────────────────────
    def run(self, check_only: bool = False) -> int:
        if not (self.h / "config.toml").is_file():
            print(f"harness-lite: no {HARNESS_DIR}/config.toml in {self.repo} (run `harness-lite init`)")
            return 1
        self.logs.mkdir(parents=True, exist_ok=True)
        if not self._lock():
            print(f"harness-lite: a campaign is already running in {self.repo}")
            return 1
        old = {s: signal.signal(s, self._on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
        code, detail = 1, ""
        try:
            (self.logs / "STOP").unlink(missing_ok=True)
            self._preflight()
            if check_only:
                raise Stop(0, "preflight passed")
            self._started = True
            if self.cfg.research and not self.st.research_done:
                self._research()
            self._settle()
            self._loop()
        except Stop as s:
            code, detail = s.code, s.detail
        except (ConfigError, gitops.GitError) as e:
            code, detail = 1, str(e)
        finally:
            for s, h in old.items():
                signal.signal(s, h)
            if self._started:
                self.save()
            (self.logs / "lock").unlink(missing_ok=True)
        if not check_only:
            self._write_result(code, detail)
        mark = "✔" if code == 0 else "✖"
        reason = "preflight passed" if check_only and code == 0 else EXIT.get(code, "?")
        detail = "" if check_only and code == 0 else detail
        self.say(f"{mark} exit {code}: {reason}{' — ' + detail if detail else ''}")
        return code

    # ── preflight ───────────────────────────────────────────────────────────
    def _preflight(self) -> None:
        if not (self.repo / ".git").exists():
            raise Stop(1, f"{self.repo} is not a git repository")
        self.cfg = cfg = load_config(self.h / "config.toml")
        required = ["SPEC.md", "TODO.md"] + ([] if cfg.is_code else ["RUBRIC.md"])
        for name in required:
            if not (self.h / name).is_file():
                raise Stop(1, f"{HARNESS_DIR}/{name} is missing")
        if cfg.reference_paths and not self._expand(cfg.reference_paths):
            raise Stop(1, f"reference_paths match no file: {cfg.reference_paths}")
        try:
            gitops.head(self.repo)
        except gitops.GitError:
            raise Stop(1, "the repository has no commit yet")
        br = gitops.branch(self.repo)
        if not br:
            raise Stop(1, "HEAD is detached: check out a work branch")
        if br in ("main", "master") and not cfg.allow_main_branch:
            raise Stop(1, f"refusing to work on `{br}`: create a branch (or set allow_main_branch)")
        tasks = self._tasks()
        if not tasks:
            raise Stop(1, f"{HARNESS_DIR}/TODO.md has no task (`- [ ] [T1] ...`)")
        ids = [t.id for t in tasks]
        if None in ids:
            bad = next(t.line for t in tasks if t.id is None)
            raise Stop(1, f"task without an id in TODO.md: {bad}")
        if len(set(ids)) != len(ids):
            raise Stop(1, "duplicate task ids in TODO.md")
        state_file = self.logs / "state.json"
        if state_file.is_file():
            self.st = State.load(state_file)
            # A human may have stepped in since the last stop: streaks start over.
            self.st.red_streak = self.st.stall_streak = self.st.fail_streak = 0
            self.say(f"resuming campaign on `{self.st.branch}` — turn {self.st.turns}, "
                     f"{self.st.cost_usd:.2f} $ spent")
            self._integrity()
            if self.st.blocked_question and not self.answer:
                self.say(f"ℹ the agent had asked: {self.st.blocked_question} (no --answer given)")
            return
        if gitops.is_dirty(self.repo):
            raise Stop(1, "the work tree is not clean: commit or stash first")
        st = self.st
        st.branch = br
        st.base_sha = st.head = st.review_base = gitops.head(self.repo)
        st.seals = {p: _sha256(self.repo / p) for p in self._protected()}
        st.task_ids = ids
        st.reviewed_done = [t.id for t in tasks if t.done]
        st.committed_done = list(st.reviewed_done)
        st.declared_drops = todo.declared_drops(self._todo_text())
        self.say(f"preflight: {cfg.kind}, {len(tasks)} task(s), {sum(t.done for t in tasks)} done, "
                 f"branch `{br}`, {len(st.seals)} frozen file(s)")
        if not cfg.is_code:
            return  # a deliverable does not exist yet: its checks may well be red
        run = self._run_checks("preflight")
        if not run.green:
            raise Stop(1, "the checks are red before the first turn: the loop could not "
                          "tell the agent's regressions from existing ones")
        names = self._list_tests()
        if cfg.test_count_cmd and names is None:
            raise Stop(1, f"test_count_cmd failed: {cfg.test_count_cmd}")
        st.tests = names
        self.say(f"✔ checks green{f', {len(names)} test(s)' if names is not None else ' (tests not tracked: no test_count_cmd)'}")

    def _protected(self) -> list[str]:
        paths = [f"{HARNESS_DIR}/SPEC.md"]
        if (self.h / "RUBRIC.md").is_file():
            paths.append(f"{HARNESS_DIR}/RUBRIC.md")
        if (self.h / "RESEARCH.md").is_file():
            paths.append(f"{HARNESS_DIR}/RESEARCH.md")
        paths += list(self.cfg.protected_paths) + self._refs()
        return list(dict.fromkeys(paths))

    def _todo_text(self) -> str:
        return (self.h / "TODO.md").read_text(encoding="utf-8", errors="replace")

    def _tasks(self) -> list[todo.Task]:
        return todo.parse(self._todo_text())

    # ── guards ──────────────────────────────────────────────────────────────
    def _integrity(self) -> None:
        st = self.st
        br = gitops.branch(self.repo)
        if br != st.branch:
            raise Stop(12, f"branch is `{br or 'detached'}`, expected `{st.branch}`")
        if gitops.head(self.repo) != st.head:
            raise Stop(12, "HEAD moved: something committed, reset or rebased behind the loop")
        for path, seal in st.seals.items():
            if _sha256(self.repo / path) != seal:
                raise Stop(2, f"{path} was modified")
        ids = [t.id for t in self._tasks() if t.id]
        missing = [i for i in st.task_ids if i not in ids]
        if missing:
            raise Stop(4, f"task(s) erased from TODO.md: {', '.join(missing)}")
        st.task_ids = list(dict.fromkeys(st.task_ids + ids))

    def _check_budgets(self) -> None:
        cfg, st = self.cfg, self.st
        if cfg.max_cost_usd and st.cost_usd >= cfg.max_cost_usd:
            raise Stop(10, f"{st.cost_usd:.2f} $ spent, limit {cfg.max_cost_usd} $")
        minutes = (time.monotonic() - self.session_start) / 60
        if cfg.max_minutes and minutes >= cfg.max_minutes:
            raise Stop(14, f"{minutes:.0f} min, limit {cfg.max_minutes} min")

    def _run_checks(self, label: str, cwd: Path | None = None) -> verify.TestRun:
        """render_cmd, then check_cmd; green only if both exit 0. None set: green."""
        cfg = self.cfg
        for name, cmd, retries in (("render", cfg.render_cmd, 0), ("checks", cfg.check_cmd, cfg.check_retries)):
            if not cmd.strip():
                continue
            r = verify.run_suite(cmd, str(cwd or self.repo), str(self.logs / f"{name}-{label}.log"),
                                 cfg.check_timeout, retries, self.should_stop)
            if r.stopped:
                raise Stop(130, f"stop requested during {name}")
            if r.flaky:
                self.say("⚠ checks red then green on replay: flaky")
            if not r.green:
                return verify.TestRun(False, False, f"[{name}: {cmd}]\n{r.tail}")
        return verify.TestRun(True, False, "")

    def _list_tests(self) -> list[str] | None:
        if not self.cfg.test_count_cmd:
            return None
        return verify.list_tests(self.cfg.test_count_cmd, self.cfg.test_count_pattern, str(self.repo),
                                 str(self.logs / "test-list.log"), self.cfg.check_timeout)

    def _check_tests_kept(self) -> None:
        """Every test known before the turn must still exist, unless the task
        line declares the drop with `[tests:-N]`."""
        st = self.st
        if st.tests is None:
            return
        declared = todo.declared_drops(self._todo_text())
        allowed = max(0, declared - st.declared_drops)
        now = self._list_tests()
        gone = sorted(set(st.tests) - set(now or []))
        if now is None or len(gone) > allowed:
            now = self._list_tests()  # one more listing before the verdict
            gone = sorted(set(st.tests) - set(now or []))
        if now is None:
            raise Stop(3, f"test_count_cmd failed: {self.cfg.test_count_cmd}")
        if len(gone) > allowed:
            shown = ", ".join(gone[:5]) + (" …" if len(gone) > 5 else "")
            raise Stop(3, f"{len(gone)} test(s) disappeared ({shown}), {allowed} drop(s) declared — "
                          "work left uncommitted for a human to inspect")
        st.tests, st.declared_drops = now, declared

    # ── research ────────────────────────────────────────────────────────────
    def _outside_research_scope(self) -> list[str]:
        return [p for p in gitops.changed_paths(self.repo)
                if not any(p == a or (a.endswith("/") and p.startswith(a)) for a in RESEARCH_SCOPE)]

    def _research(self) -> None:
        """One agent, web allowed, fans out its own sub-agents (Task tool) to
        find prior art, references and quality criteria, or asks a question.
        Its output is committed, then frozen with the brief."""
        cfg, st = self.cfg, self.st
        spec = f"{HARNESS_DIR}/SPEC.md"
        st.seals = {spec: st.seals.get(spec) or _sha256(self.repo / spec)}  # RUBRIC may still change
        given = self._refs()
        prompt = prompts.RESEARCH.format(
            given=", ".join(f"`{p}`" for p in given) if given else "none",
            ref_dir=REFERENCE_DIR, kind=cfg.kind)
        if self.answer:
            prompt += prompts.ANSWER.format(answer=self.answer)
        stray = self._outside_research_scope()
        if stray:  # checked before paying for the run: the research commit would sweep these in
            raise Stop(25, f"uncommitted files outside the research scope: {', '.join(stray[:5])}; commit or remove them")
        self.say("… research: prior art, references and quality criteria (web allowed)")
        run = agent.run(cfg.claude_bin, prompt, str(self.repo), str(self.logs / "research.jsonl"),
                        max_turns=cfg.agent_max_turns, timeout=cfg.turn_timeout,
                        deny=cfg.worker_deny(web=True), model=cfg.model, should_stop=self.should_stop)
        self._spend(run)
        self.answer = ""
        self.say(f"   research: {run.subtype} · {run.cost_usd:.2f} $")
        if run.stopped:
            raise Stop(130, "stop requested during research")
        self._integrity()
        outside = self._outside_research_scope()
        if outside:
            raise Stop(25, f"research wrote {', '.join(outside[:5])}; it may only write {', '.join(RESEARCH_SCOPE)}")
        if run.blocked:
            st.blocked_question = run.blocked
            raise Stop(19, run.blocked)
        st.blocked_question = ""
        if not (self.h / "RESEARCH.md").is_file():
            if not run.ok:
                raise Stop(7, f"research failed ({run.subtype}); see harness/logs/research.jsonl")
            raise Stop(25, "research ended without writing harness/RESEARCH.md")
        found = [p for p in self._refs() if p not in given]
        if gitops.is_dirty(self.repo):
            st.head = gitops.commit_all(self.repo, f"research: {run.summary or 'prior art, references, criteria'}"[:90]
                                        + f"\n\nharness-lite research, {len(found)} reference file(s) added")
        st.seals = {p: _sha256(self.repo / p) for p in self._protected()}
        st.research_done = True
        self.event("research", sha=st.head, references=found, cost_usd=run.cost_usd)
        self.say(f"✔ research committed and frozen: {len(found)} reference file(s) added, "
                 f"{len(st.seals)} frozen file(s)")
        self.save()

    # ── the loop ────────────────────────────────────────────────────────────
    def _settle(self) -> None:
        """On resume: judge what was committed but never judged, and verify
        what an interrupted turn left in the tree."""
        if self.st.review_owed:
            self.say("ℹ a committed version was never judged: judging it first")
            self._review()
        if gitops.is_dirty(self.repo):
            self.say("ℹ the tree holds uncommitted work from an interrupted turn: verifying it")
            self._after_turn(None)

    def _worker_prompt(self, task_id: str, task_line: str, mode: str) -> str:
        cfg = self.cfg
        if cfg.is_code:
            rules = prompts.RULES_CODE.format(check_cmd=cfg.check_cmd)
        else:
            refs = self._refs()
            reference = prompts.REFERENCE.format(
                paths=", ".join(f"`{p}`" for p in refs),
                blind=prompts.BLIND_NOTE if self._blind_enabled() else "") if refs else ""
            steps = [f"run `{c}`" for c in (cfg.render_cmd, cfg.check_cmd) if c.strip()]
            rules = prompts.RULES_DELIVERABLE.format(
                deliverables=", ".join(f"`{d}`" for d in cfg.deliverables),
                min_score=cfg.judge_min_score, reference=reference,
                checks=" then ".join(steps) if steps else "make sure the deliverable files exist",
                ref_short=" and the reference" if refs else "")
        return prompts.WORKER.format(rules=rules, task_id=task_id, mode=mode, task=f"Task: {task_line}")

    def _loop(self) -> None:
        cfg, st = self.cfg, self.st
        while True:
            self._check_stop()
            self._check_budgets()
            tasks = self._tasks()
            current = todo.first_open(tasks)
            if current is None and not st.pending_fixes and not st.red_tail:
                self._final()
                continue
            if st.turns >= cfg.max_turns:
                raise Stop(6, f"{st.turns} turns")
            st.turns += 1
            if st.red_tail and (cfg.is_code or current is None):
                mode, label = prompts.MODE_RED.format(tail=st.red_tail[-3000:]), "red checks"
            elif st.pending_fixes:
                mode, label = prompts.MODE_FIX.format(fixes=st.pending_fixes), "correction"
            else:
                mode, label = "", "task"
            if self.answer:
                mode += prompts.ANSWER.format(answer=self.answer)
            task_line = current.line if current else "(every box is checked: this turn is the correction above)"
            task_id = current.id if current else (st.task_ids[-1] if st.task_ids else "T1")
            prompt = self._worker_prompt(task_id, task_line, mode)
            done_n = sum(t.done for t in tasks)
            self.say(f"── turn {st.turns}/{cfg.max_turns} · {label} · "
                     f"{task_id if current else '-'} · {done_n}/{len(tasks)} done")
            t0 = time.monotonic()
            run = None
            if cfg.proposals > 1 and not st.fanout_done and label == "task":
                run = self._fan_out(prompt)  # None: no proposal passed, one ordinary turn instead
            if run is None:
                run = agent.run(cfg.claude_bin, prompt, str(self.repo),
                                str(self.logs / f"turn-{st.turns:03d}.jsonl"),
                                max_turns=cfg.agent_max_turns, timeout=cfg.turn_timeout, deny=cfg.worker_deny(),
                                model=cfg.model, should_stop=self.should_stop)
                self._spend(run)
            self.answer = ""
            st.blocked_question = ""
            self.event("turn", turn=st.turns, task=task_id, mode=label, ok=run.ok, subtype=run.subtype,
                       cost_usd=run.cost_usd, seconds=round(time.monotonic() - t0))
            self.say(f"   agent: {run.subtype}{' (timeout)' if run.timed_out else ''} · "
                     f"{run.cost_usd:.2f} $ · {time.monotonic() - t0:.0f} s")
            self.save()
            if run.stopped:
                raise Stop(130, "stop requested during the turn")
            if run.blocked:
                st.blocked_question = run.blocked
                self.save()
                raise Stop(19, run.blocked)
            self._after_turn(run)

    # ── fan-out / fan-in ────────────────────────────────────────────────────
    def _fan_out(self, prompt: str) -> agent.AgentRun | None:
        """N workers do the first task in parallel, each in its own worktree;
        the loop vets each, a blind judge picks one, and only the winner's
        changes land in the work tree, to go through the ordinary turn."""
        cfg, st = self.cfg, self.st
        n = cfg.proposals
        gitops.git(self.repo, "worktree", "prune")
        tmp = Path(tempfile.mkdtemp(prefix="harness-lite-"))
        trees = [tmp / str(i) for i in range(1, n + 1)]
        try:
            for t in trees:
                gitops.git(self.repo, "worktree", "add", "--detach", str(t), st.head)
            self.say(f"… fan-out: {n} proposals in parallel")

            def work(i: int, t: Path) -> agent.AgentRun:
                return agent.run(cfg.claude_bin, prompt + prompts.PROPOSAL.format(i=i, n=n), str(t),
                                 str(self.logs / f"turn-{st.turns:03d}-p{i}.jsonl"),
                                 max_turns=cfg.agent_max_turns, timeout=cfg.turn_timeout,
                                 deny=cfg.worker_deny(), model=cfg.model, should_stop=self.should_stop)

            with ThreadPoolExecutor(n) as pool:
                runs = list(pool.map(work, range(1, n + 1), trees))
            for r in runs:
                self._spend(r)
            if any(r.stopped for r in runs):
                raise Stop(130, "stop requested during the fan-out")
            st.proposals, valid = [], []
            for i, (t, r) in enumerate(zip(trees, runs), 1):
                problem = self._proposal_problem(i, t, r)
                self.say(f"   proposal {i}: {r.subtype} · {r.cost_usd:.2f} $ — {problem or 'valid'}")
                st.proposals.append({"proposal": i, "valid": not problem, "problem": problem,
                                     "cost_usd": r.cost_usd, "summary": r.summary})
                if not problem:
                    valid.append(i)
                    for rel in self._expand(cfg.deliverables, t):  # kept for the caller
                        dest = self.logs / "proposals" / str(st.turns) / str(i) / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(t / rel, dest)
            if not valid:
                asked = [r for r in runs if r.blocked]
                if asked:
                    return asked[0]  # nothing landed: the loop stops with the question
                st.fanout_done = True
                self.say("⚠ no proposal passed: one ordinary turn instead")
                return None
            win = valid[0] if len(valid) == 1 else self._pick(valid, trees)
            st.proposals[win - 1]["winner"] = True
            self.say(f"✔ fan-in: proposal {win} kept")
            t = trees[win - 1]
            gitops.git(t, "add", "-A")
            patch = gitops.git(t, "diff", "--cached", "--binary", st.head)
            r = subprocess.run(["git", "apply", "--binary", "-"], cwd=self.repo, input=patch,
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise Stop(7, f"the winning proposal did not apply: {r.stderr.strip()}")
            st.fanout_done = True
            self.event("fan_in", turn=st.turns, winner=win, proposals=st.proposals)
            self.save()
            return runs[win - 1]
        finally:
            for t in trees:
                gitops.git(self.repo, "worktree", "remove", "--force", str(t), check=False)
            shutil.rmtree(tmp, ignore_errors=True)

    def _proposal_problem(self, i: int, t: Path, run: agent.AgentRun) -> str:
        """Why a proposal cannot be kept, or ''. The same guards as a turn."""
        st = self.st
        if run.blocked:
            return f"asked: {run.blocked}"
        if gitops.head(t) != st.head:
            return "moved HEAD"
        touched = [p for p, seal in st.seals.items() if _sha256(t / p) != seal]
        if touched:
            return f"modified frozen {', '.join(touched)}"
        if not gitops.is_dirty(t):
            return "changed nothing" if run.ok else f"agent failed ({run.subtype})"
        if not self._expand(self.cfg.deliverables, t):
            return "no deliverable"
        if not self._run_checks(f"turn-{st.turns:03d}-p{i}", cwd=t).green:
            return "checks red"
        return ""

    def _pick(self, valid: list[int], trees: list[Path]) -> int:
        """Blind fan-in: the valid proposals, shuffled into numbered folders."""
        cfg, st = self.cfg, self.st
        order = random.sample(valid, len(valid))
        d = self.logs / "fanin" / str(st.turns)
        shutil.rmtree(d, ignore_errors=True)
        listing = []
        for k, i in enumerate(order, 1):
            (d / str(k)).mkdir(parents=True)
            names = []
            for j, rel in enumerate(self._expand(cfg.deliverables, trees[i - 1]), 1):
                name = f"{j:02d}{Path(rel).suffix}"
                shutil.copyfile(trees[i - 1] / rel, d / str(k) / name)
                names.append(f"`{k}/{name}`")
            listing.append(f"{k}: {', '.join(names)}")
        prompt = prompts.PICK.format(
            n=len(order), spec=(self.h / "SPEC.md").read_text(errors="replace"),
            rubric=(self.h / "RUBRIC.md").read_text(errors="replace") if (self.h / "RUBRIC.md").is_file()
            else "(no rubric: judge overall quality for the brief)",
            listing="\n".join(listing))
        for _attempt in (1, 2):
            self._check_stop()
            run = agent.run(cfg.claude_bin, prompt, str(d), str(d / "judge.jsonl"),
                            max_turns=cfg.review_max_turns, timeout=cfg.turn_timeout,
                            deny=BLIND_DENY, model=cfg.review_model, should_stop=self.should_stop)
            self._spend(run)
            if run.stopped:
                raise Stop(130, "stop requested during the fan-in")
            found = [int(c) for c in _CHOICE.findall(run.text) if 1 <= int(c) <= len(order)]
            if found:
                return order[found[-1] - 1]
        raise Stop(22, f"the fan-in judge gave no valid CHOICE; see {d / 'judge.jsonl'}")

    def _after_turn(self, run: agent.AgentRun | None) -> None:
        cfg, st = self.cfg, self.st
        failed = run is not None and not run.ok
        self._integrity()
        if not gitops.is_dirty(self.repo):
            if failed:
                self._agent_failed(run)
                return
            st.stall_streak += 1
            self.say(f"⚠ the turn changed nothing ({st.stall_streak}/{cfg.stall_max})")
            if st.stall_streak >= cfg.stall_max:
                raise Stop(5, f"{st.stall_streak} turns without any change")
            return
        st.stall_streak = 0
        checks = self._run_checks(f"turn-{st.turns:03d}")
        tasks = self._tasks()
        all_done = todo.first_open(tasks) is None
        if not checks.green:
            st.red_tail = checks.tail
            if failed:
                self._agent_failed(run)
            if cfg.is_code:
                # Code: a red turn is never committed; the next turn must repair it.
                st.red_streak += 1
                self.say(f"✖ checks red after the turn ({st.red_streak}/2) — not committed")
                self.save()
                if st.red_streak >= 2:
                    raise Stop(9, "work left uncommitted in the tree; see harness/logs/checks-*.log")
                return
            # Deliverable: work in progress is kept, red is only fatal once
            # every task is done and two turns could not make it pass.
            if all_done:
                st.red_streak += 1
                if st.red_streak >= 2:
                    self._commit(run, tasks, wip=True)
                    raise Stop(9, "see harness/logs/checks-*.log")
            self.say("✖ checks red — work in progress committed")
            self._commit(run, tasks, wip=True)
            return
        if cfg.is_code:
            self._check_tests_kept()
        st.red_streak, st.red_tail, st.fail_streak = 0, "", 0
        self.say(f"✔ checks green (run by the loop){'' if cfg.check_cmd or cfg.render_cmd else ' — none configured'}")
        self._commit(run, tasks)
        # Code is reviewed change by change; a deliverable is judged once complete.
        if cfg.review and (cfg.is_code or all_done):
            st.review_owed = True
            self.save()
            self._review()
        elif not cfg.review:
            st.reviewed_done = [t.id for t in tasks if t.done]
            st.pending_fixes = ""

    def _commit(self, run, tasks, wip: bool = False) -> None:
        st = self.st
        # Only the boxes checked by THIS turn, not everything awaiting review.
        newly = [t.id for t in tasks if t.done and t.id not in st.committed_done]
        st.committed_done = [t.id for t in tasks if t.done]
        summary = (run.summary if run else "") or "work recovered from an interrupted turn"
        ids = f" [{', '.join(newly)}]" if newly else ""
        prefix = "wip: " if wip else ""
        title = f"{prefix}{summary}"
        if len(title) > 90:
            title = title[:87].rstrip() + "..."
        body = f"{summary}\n\n" if len(f"{prefix}{summary}") > 90 else ""
        st.head = gitops.commit_all(self.repo, f"{title}{ids}\n\n{body}harness-lite turn {st.turns}")
        self.say(f"✔ commit {st.head[:8]}: {title}{ids}")
        self.event("commit", sha=st.head, tasks=newly, wip=wip)
        self.save()

    def _agent_failed(self, run: agent.AgentRun) -> None:
        cfg, st = self.cfg, self.st
        st.fail_streak += 1
        why = "timeout" if run.timed_out else f"{run.subtype}, exit code {run.returncode}"
        self.say(f"⚠ agent failure ({why}) {st.fail_streak}/{cfg.max_agent_failures}")
        if st.fail_streak >= cfg.max_agent_failures:
            raise Stop(7, f"last failure: {why}; see harness/logs/turn-{st.turns:03d}.jsonl")
        if cfg.retry_wait:
            self.say(f"   waiting {cfg.retry_wait} s before the next turn")
            for _ in range(cfg.retry_wait):
                self._check_stop()
                time.sleep(1)

    # ── review: code reviewer, or judge + blind comparison ──────────────────
    def _review_subject(self) -> list[str]:
        tasks = self._tasks()
        subject = [t.line for t in tasks if t.done and t.id not in self.st.reviewed_done]
        if not subject:
            current = todo.first_open(tasks)
            subject = [f"(no box checked; work towards: {current.line if current else 'the fixes below'})"]
        return subject

    def _review_prompt(self, subject: list[str]) -> str:
        cfg, st = self.cfg, self.st
        previous = (prompts.REVIEW_PREVIOUS.format(round=st.review_round + 1, fixes=st.pending_fixes)
                    if st.pending_fixes else "")
        if cfg.is_code:
            diff = gitops.diff(self.repo, st.review_base, "HEAD", exclude=LOG_FILES)
            shown = diff[: cfg.review_diff_max]
            truncated = (prompts.REVIEW_TRUNCATED.format(total=len(diff), shown=len(shown))
                         if len(diff) > len(shown) else "")
            return prompts.REVIEWER.format(
                check_cmd=cfg.check_cmd, tasks="\n".join(subject),
                commits="\n".join(gitops.log_oneline(self.repo, st.review_base)[:20]),
                diff=shown, truncated=truncated, previous=previous)
        files = self._expand(cfg.deliverables) + [p for p in self._expand(cfg.compare_paths)
                                                  if p not in self._expand(cfg.deliverables)]
        refs = self._refs()
        return prompts.JUDGE.format(
            spec=(self.h / "SPEC.md").read_text(errors="replace"),
            rubric=(self.h / "RUBRIC.md").read_text(errors="replace"),
            deliverables="\n".join(f"- `{f}`" for f in files) or "(no deliverable file found!)",
            reference=prompts.JUDGE_REFERENCE.format(paths=", ".join(f"`{p}`" for p in refs)) if refs else "",
            previous=previous, min_score=cfg.judge_min_score)

    def _ask_reviewer(self, prompt: str, tag: str) -> tuple[str, str, list, agent.AgentRun]:
        """Run the reviewer/judge, at most twice, until it gives a usable verdict."""
        cfg, st = self.cfg, self.st
        before = (gitops.head(self.repo), gitops.tracked_status(self.repo))
        for attempt in (1, 2):
            self._check_stop()
            log = self.logs / f"{tag}-{st.turns:03d}-{len(st.reviews) + 1}.jsonl"
            run = agent.run(cfg.claude_bin, prompt, str(self.repo), str(log),
                            max_turns=cfg.review_max_turns, timeout=cfg.turn_timeout,
                            deny=cfg.reviewer_deny(), model=cfg.review_model, should_stop=self.should_stop)
            self._spend(run)
            if run.stopped:
                raise Stop(130, "stop requested during the review")
            if (gitops.head(self.repo), gitops.tracked_status(self.repo)) != before:
                raise Stop(17, "tracked files or HEAD changed during the review; inspect before resuming")
            found = _VERDICT.findall(run.text)
            verdict = {"ACCEPT": "CLEAN"}.get(found[-1], found[-1]) if found else ""
            scores = [(c.strip(), float(n)) for c, n in _SCORE.findall(run.text)]
            report = _VERDICT.sub("", run.text).strip()
            usable = verdict == "FIXES" or (verdict == "CLEAN" and run.ok)
            if usable and not cfg.is_code and not scores:
                usable = False  # a judge must score every criterion
            if usable:
                return verdict, report, scores, run
            self.say(f"⚠ {tag} without a usable verdict ({run.subtype}){' — retrying' if attempt == 1 else ''}")
        raise Stop(22, f"two {tag}s without a usable verdict; see {log.name}")

    def _review(self) -> None:
        cfg, st = self.cfg, self.st
        subject = self._review_subject()
        tag = "review" if cfg.is_code else "judge"
        self.say(f"… {'independent review (read-only)' if cfg.is_code else 'harsh judge against the rubric'}")
        verdict, report, scores, _ = self._ask_reviewer(self._review_prompt(subject), tag)
        entry = {"sha": st.head, "kind": tag, "verdict": verdict, "round": st.review_round + 1,
                 "tasks": [s[:120] for s in subject]}
        if scores:
            entry["scores"] = {c: n for c, n in scores}
            low = [(c, n) for c, n in scores if n < cfg.judge_min_score]
            self.say("   scores: " + ", ".join(f"{c} {n:g}" for c, n in scores))
            if verdict == "CLEAN" and low:
                # The loop holds the bar, not the judge's mood.
                verdict = "FIXES"
                report += ("\n\nThe loop refused the ACCEPT: below the bar of "
                           f"{cfg.judge_min_score}/10 on " + ", ".join(f"{c} ({n:g})" for c, n in low) + ".")
        if verdict == "CLEAN" and self._blind_enabled():
            won, why = self._blind_compare()
            entry["blind"] = "won" if won else "lost"
            if not won:
                verdict, report = "FIXES", why
        entry["verdict"] = verdict
        st.review_owed = False
        st.reviews.append(entry)
        self.event("review", **entry)
        if verdict == "CLEAN":
            self.say(f"✔ {tag}: {'CLEAN' if cfg.is_code else 'ACCEPT'}")
            self._accept_review()
            return
        st.review_round += 1
        if st.review_round >= cfg.review_max_rounds:
            self.say(f"⚠ {tag}: still not at the bar after {st.review_round} rounds — "
                     "recorded in BUGS.md as reservations")
            with open(self.h / "BUGS.md", "a", encoding="utf-8") as f:
                f.write(f"\n## Unresolved after {st.review_round} rounds ({_now()}, "
                        f"{', '.join(subject)[:200]})\n\n{report}\n")
            st.head = gitops.commit_all(self.repo, "harness: record unresolved review fixes in BUGS.md")
            st.deferred.append({"sha": st.head, "tasks": subject, "fixes": report[-2000:]})
            self._accept_review()
            return
        st.pending_fixes = report[-6000:] or "(fixes were asked for without being listed)"
        self.say(f"✖ {tag}: FIXES (round {st.review_round}/{cfg.review_max_rounds}) — next turn corrects")
        self.save()

    def _accept_review(self) -> None:
        st = self.st
        st.review_base = st.head
        st.reviewed_done = [t.id for t in self._tasks() if t.done]
        st.review_round = 0
        st.pending_fixes = ""
        self.save()

    def _blind_enabled(self) -> bool:
        cfg = self.cfg
        return bool(cfg.blind_compare and self._refs() and (cfg.compare_paths or not cfg.is_code))

    def _blind_compare(self) -> tuple[bool, str]:
        """Our work against the reference, anonymised as A/B, judged twice with
        the sides swapped. Ours must win (or tie, if allowed) both times."""
        cfg, st = self.cfg, self.st
        ours = self._expand(cfg.compare_paths or cfg.deliverables)
        refs = self._refs()
        if not ours:
            return False, "Blind comparison impossible: no deliverable file was found."
        first = random.random() < 0.5
        reasons, wins = [], 0
        for k, ours_is_a in enumerate((first, not first), 1):
            d = self.logs / "blind" / f"{len(st.reviews) + 1}-{k}"
            shutil.rmtree(d, ignore_errors=True)
            sides = {"A": ours if ours_is_a else refs, "B": refs if ours_is_a else ours}
            listing = {}
            for side, files in sides.items():
                (d / side).mkdir(parents=True)
                names = []
                for i, rel in enumerate(files, 1):
                    name = f"{i:02d}{Path(rel).suffix}"
                    shutil.copyfile(self.repo / rel, d / side / name)
                    names.append(f"`{side}/{name}`")
                listing[side] = ", ".join(names)
            prompt = prompts.BLIND.format(
                spec=(self.h / "SPEC.md").read_text(errors="replace"),
                rubric=(self.h / "RUBRIC.md").read_text(errors="replace") if (self.h / "RUBRIC.md").is_file()
                else "(no rubric: judge overall quality for the brief)",
                files_a=listing["A"], files_b=listing["B"])
            pref = ""
            for attempt in (1, 2):
                self._check_stop()
                run = agent.run(cfg.claude_bin, prompt, str(d), str(d / "judge.jsonl"),
                                max_turns=cfg.review_max_turns, timeout=cfg.turn_timeout,
                                deny=BLIND_DENY, model=cfg.review_model, should_stop=self.should_stop)
                self._spend(run)
                if run.stopped:
                    raise Stop(130, "stop requested during the blind comparison")
                found = _PREF.findall(run.text)
                if found:
                    pref = found[-1]
                    break
            if not pref:
                raise Stop(22, f"the blind judge gave no PREFERENCE; see {d / 'judge.jsonl'}")
            ours_side = "A" if ours_is_a else "B"
            won = pref == ours_side or (pref == "EQUAL" and cfg.blind_allow_equal)
            self.say(f"   blind comparison {k}/2: your work is {ours_side}, preferred {pref} — "
                     f"{'won' if won else 'lost'}")
            if won:
                wins += 1
            else:
                text = _PREF.sub("", run.text).strip()
                reasons.append(f"In blind comparison {k}, your work was {ours_side} and the reference "
                               f"{'B' if ours_is_a else 'A'}; the judge preferred {pref}. Its reasons:\n{text}")
        if wins == 2:
            return True, ""
        return False, ("The work does not yet match the reference in a blind side-by-side comparison. "
                       "Raise its level on the points below — without copying the reference.\n\n"
                       + "\n\n".join(reasons))

    def _final(self) -> None:
        cfg, st = self.cfg, self.st
        if st.review_owed:
            self._review()
            return
        self.say("… every task is checked: final verification by the loop")
        self._integrity()
        missing = [d for d in cfg.deliverables if not self._expand([d])]
        checks = self._run_checks("final")
        if missing or not checks.green:
            st.red_tail = (f"Missing deliverable(s): {', '.join(missing)}\n" if missing else "") + checks.tail
            st.red_streak += 1
            self.say("✖ final verification failed: one more turn to fix it")
            if st.red_streak >= 2:
                raise Stop(9, "final verification failed twice")
            return
        if cfg.acceptance_cmd:
            r = verify.run_suite(cfg.acceptance_cmd, str(self.repo), str(self.logs / "acceptance.log"),
                                 cfg.check_timeout, 0, self.should_stop)
            if r.stopped:
                raise Stop(130, "stop requested during acceptance")
            if not r.green:
                raise Stop(23, "work kept and committed; see harness/logs/acceptance.log — a human decides")
            self.say("✔ acceptance suite green")
        if st.deferred and not cfg.is_code:
            raise Stop(24, f"{len(st.deferred)} unresolved review(s); see BUGS.md")
        raise Stop(0, f"{len(self._tasks())} task(s) in {st.turns} turn(s)")

    # ── result ──────────────────────────────────────────────────────────────
    def _write_result(self, code: int, detail: str) -> None:
        st = self.st
        try:
            tasks = self._tasks()
        except OSError:
            tasks = []
        head = ""
        try:
            head = gitops.head(self.repo)
        except gitops.GitError:
            pass
        commits = gitops.log_oneline(self.repo, st.base_sha) if st.base_sha else []
        deliverables = [str(self.repo / p) for p in self._expand(self.cfg.deliverables)] if self.cfg else []
        result = {
            "exit_code": code,
            "reason": EXIT.get(code, "unknown"),
            "detail": detail,
            "kind": self.cfg.kind if self.cfg else "",
            "repo": str(self.repo),
            "branch": st.branch,
            "base_sha": st.base_sha,
            "head_sha": head,
            "deliverables": deliverables,
            "commits": commits,
            "tasks": {"total": len(tasks), "done": sum(t.done for t in tasks),
                      "open": [t.line for t in tasks if not t.done]},
            "turns": st.turns,
            "cost_usd": round(st.cost_usd, 4),
            "tokens": st.tokens,
            "reviews": st.reviews[-30:],
            "reservations": st.deferred,
            "proposals": st.proposals,
            "pending_fixes": st.pending_fixes,
            "blocked_question": st.blocked_question,
            "uncommitted_changes": self._dirty_or_none(),
            "finished_at": _now(),
        }
        tmp = self.logs / "result.json.tmp"
        tmp.write_text(json.dumps(result, indent=2, ensure_ascii=False))
        tmp.replace(self.logs / "result.json")

    def _dirty_or_none(self):
        try:
            return gitops.is_dirty(self.repo)
        except gitops.GitError:
            return None
