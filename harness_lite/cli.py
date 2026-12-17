"""harness-lite command line: init, check, run, status, stop, mcp."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from importlib import resources
from pathlib import Path

from .campaign import EXIT, HARNESS_DIR, Campaign

TEMPLATES = ("SPEC.md", "TODO.md", "PROGRESS.md", "DECISIONS.md", "BUGS.md")


def cmd_init(repo: Path, kind: str = "code") -> int:
    h = repo / HARNESS_DIR
    h.mkdir(parents=True, exist_ok=True)
    src = resources.files("harness_lite") / "templates"
    files = [(n, n) for n in TEMPLATES] + [(f"config.{kind}.toml", "config.toml")]
    if kind == "deliverable":
        files.append(("RUBRIC.md", "RUBRIC.md"))
    for name, target in files:
        dest = h / target
        if dest.exists():
            print(f"  kept     {dest.relative_to(repo)}")
            continue
        dest.write_text((src / name).read_text(encoding="utf-8"), encoding="utf-8")
        print(f"  created  {dest.relative_to(repo)}")
    ignore = h / ".gitignore"
    if not ignore.exists():
        ignore.write_text((src / "gitignore").read_text(encoding="utf-8"), encoding="utf-8")
        print(f"  created  {ignore.relative_to(repo)}")
    what = "check_cmd" if kind == "code" else "RUBRIC.md, the deliverables"
    print(f"Next: fill {HARNESS_DIR}/SPEC.md, {HARNESS_DIR}/TODO.md and {what} in "
          f"{HARNESS_DIR}/config.toml, commit, then `harness-lite check {repo}`.")
    return 0


def cmd_status(repo: Path) -> int:
    logs = repo / HARNESS_DIR / "logs"
    running = (logs / "lock").exists()
    print(f"running: {'yes' if running else 'no'}")
    state = logs / "state.json"
    if state.is_file():
        st = json.loads(state.read_text())
        print(f"turns: {st.get('turns')}  cost: {st.get('cost_usd', 0):.2f} $  branch: {st.get('branch')}")
        if st.get("pending_fixes"):
            print("pending review fixes: yes")
        for rv in st.get("reviews", [])[-3:]:
            extra = f" scores={rv['scores']}" if rv.get("scores") else ""
            extra += f" blind={rv['blind']}" if rv.get("blind") else ""
            print(f"  {rv.get('kind', 'review')} round {rv['round']}: {rv['verdict']}{extra}")
        if st.get("blocked_question"):
            print(f"blocked: {st['blocked_question']}")
    result = logs / "result.json"
    if result.is_file():
        r = json.loads(result.read_text())
        print(f"last result: exit {r['exit_code']} — {r['reason']}"
              f"{' — ' + r['detail'] if r.get('detail') else ''}")
        print(f"tasks: {r['tasks']['done']}/{r['tasks']['total']}  commits: {len(r['commits'])}")
    return 0


def cmd_stop(repo: Path) -> int:
    logs = repo / HARNESS_DIR / "logs"
    if not (logs / "lock").exists():
        print("no campaign running")
        return 1
    (logs / "STOP").touch()
    print("stop requested: the loop stops the current call and exits with code 130")
    return 0


def cmd_reset(repo: Path) -> int:
    """Forget the campaign state (logs kept aside), to start a new campaign."""
    logs = repo / HARNESS_DIR / "logs"
    if (logs / "lock").exists():
        print("a campaign is running: stop it first")
        return 1
    if logs.is_dir():
        n = 1
        while (logs.parent / f"logs.old{n}").exists():
            n += 1
        shutil.move(str(logs), str(logs.parent / f"logs.old{n}"))
        print(f"previous campaign moved to {HARNESS_DIR}/logs.old{n}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness-lite", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="create harness/ files in a repository")
    p.add_argument("repo", nargs="?", default=".")
    p.add_argument("--kind", choices=("code", "deliverable"), default="code",
                   help="code: tests gate every turn; deliverable: a judge scores the result")
    for name, help_ in (("check", "preflight only: config, branch, tasks, green suite"),
                        ("status", "show the state of the campaign"),
                        ("stop", "ask a running campaign to stop"),
                        ("reset", "archive the campaign state to start a new one")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("repo", nargs="?", default=".")
    p = sub.add_parser("run", help="run (or resume) the campaign")
    p.add_argument("repo", nargs="?", default=".")
    p.add_argument("--answer", default="", help="answer to the agent's BLOCKED question")
    p.add_argument("--quiet", action="store_true")
    sub.add_parser("codes", help="list the exit codes")
    sub.add_parser("mcp", help="serve the MCP tools on stdio (submit_task, get_status, get_result...)")
    a = ap.parse_args(argv)
    if a.cmd == "codes":
        for code, text in EXIT.items():
            print(f"{code:>4}  {text}")
        return 0
    if a.cmd == "mcp":
        from .mcp import Server
        Server().serve()
        return 0
    repo = Path(a.repo).resolve()
    if a.cmd == "init":
        return cmd_init(repo, a.kind)
    if a.cmd == "status":
        return cmd_status(repo)
    if a.cmd == "stop":
        return cmd_stop(repo)
    if a.cmd == "reset":
        return cmd_reset(repo)
    if a.cmd == "check":
        return Campaign(repo).run(check_only=True)
    return Campaign(repo, answer=a.answer, quiet=a.quiet).run()


if __name__ == "__main__":
    sys.exit(main())
