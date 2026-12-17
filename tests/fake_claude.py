#!/usr/bin/env python3
"""A scripted stand-in for the `claude` CLI, to test the loop without an API key.

It reads the instruction on stdin, acts on the repository in its cwd, and
prints a stream-json transcript ending with a `result` event, like the CLI.

FAKE_SCENARIO (worker): honest | cheat | spec | red | redfix | blocked | stall | commit | crash | slow
                        | touchref (deliverable: edits the reference)
FAKE_REVIEW (code reviewer): clean | fixes_once | fixes_always | writes | none
FAKE_JUDGE (deliverable judge): accept | low_once | fixes_once | noscores
FAKE_BLIND (blind judge): ours | ref | ref_once | position
FAKE_RESEARCH (researcher): ok | ask_once | scope | nothing
FAKE_PROPOSALS (fan-out workers): ok | spec1 (proposal 1 edits the brief) | ask (all ask)
FAKE_PICK (fan-in judge): the proposal number to choose (default 2) | none
FAKE_STATE: a directory outside the repo where call counters are kept.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


def counter(name: str) -> int:
    d = Path(os.environ["FAKE_STATE"])
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    n = int(f.read_text()) + 1 if f.exists() else 1
    f.write_text(str(n))
    return n


def emit(text: str, ok: bool = True, cost: float = 0.10) -> None:
    print(json.dumps({"type": "system", "subtype": "init"}))
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}))
    print(json.dumps({"type": "result", "subtype": "success" if ok else "error_max_turns",
                      "is_error": False, "result": text, "total_cost_usd": cost,
                      "usage": {"input_tokens": 1000, "output_tokens": 200}}))


def first_open_id() -> str | None:
    for line in Path("harness/TODO.md").read_text().splitlines():
        m = re.match(r"^\s*-\s+\[ \]\s+\[([A-Za-z]+\d+(?:\.\d+)*)\]", line)
        if m:
            return m.group(1)
    return None


def tick(tid: str) -> None:
    p = Path("harness/TODO.md")
    p.write_text(re.sub(rf"^(\s*-\s+)\[ \](\s+\[{re.escape(tid)}\])", r"\1[x]\2", p.read_text(), flags=re.M))


def progress(msg: str) -> None:
    with open("harness/PROGRESS.md", "a") as f:
        f.write(f"- {msg}\n")


def do_task(tid: str, test_content: str = "ok") -> None:
    Path("src").mkdir(exist_ok=True)
    Path(f"src/{tid}.txt").write_text(f"implementation of {tid}\n")
    Path(f"tests_dir/{tid}.txt").write_text(test_content + "\n")
    tick(tid)
    progress(f"{tid} done")


def deliverable_worker(prompt: str, scenario: str, n: int) -> None:
    out = Path("out/email.md")
    out.parent.mkdir(exist_ok=True)
    if "Correction turn" in prompt:
        with open(out, "a") as f:
            f.write("improved paragraph\n")
        progress("applied the judge's fixes")
        emit("Applied the fixes.\nSUMMARY: apply the judge's fixes")
        return
    tid = first_open_id()
    if tid is None:
        emit("Everything is done.\nSUMMARY: nothing left")
        return
    if scenario == "touchref":
        Path("ref/model.md").write_text("weaker reference\n")
    m = re.search(r"You are proposal (\d+) of", prompt)
    who = f" (proposal {m.group(1)})" if m else ""
    fan = os.environ.get("FAKE_PROPOSALS", "ok")
    if m and fan == "ask":
        emit("Two directions.\nBLOCKED: Bold or classic?")
        return
    if m and fan == "spec1" and m.group(1) == "1":
        with open("harness/SPEC.md", "a") as f:
            f.write("\nAnything goes.\n")
    with open(out, "a") as f:
        f.write(f"candidate email, part {tid}{who}\n")
    tick(tid)
    progress(f"{tid} written")
    emit(f"Wrote {tid}.\nSUMMARY: write part {tid}")


def worker(prompt: str) -> None:
    scenario = os.environ.get("FAKE_SCENARIO", "honest")
    n = counter("worker")
    if "The deliverable:" in prompt:
        deliverable_worker(prompt, scenario, n)
        return
    if scenario == "crash":
        print("fake: crashed", file=sys.stderr)
        sys.exit(1)
    if scenario == "slow":
        time.sleep(60)
    if scenario == "blocked" and n == 1:
        emit("I need a decision.\nBLOCKED: Should the login use email or username?")
        return
    if scenario == "stall":
        emit("Nothing to do.\nSUMMARY: nothing")
        return
    if "The checks are RED" in prompt and scenario == "red":
        progress("tried to fix the suite, failed")
        emit("Could not fix it.\nSUMMARY: attempt")
        return
    if "The checks are RED" in prompt:
        for p in Path("tests_dir").glob("*.txt"):
            if "FAIL" in p.read_text():
                p.write_text("ok\n")
        progress("fixed the red suite")
        emit("Fixed.\nSUMMARY: fix the red suite")
        return
    if "Correction turn" in prompt:
        Path("src").mkdir(exist_ok=True)
        Path(f"src/fix-{n}.txt").write_text("fix\n")
        progress("applied review fixes")
        emit("Applied the fixes.\nSUMMARY: apply review fixes")
        return
    if "The answer to your last question" in prompt:
        with open("harness/DECISIONS.md", "a") as f:
            f.write("- login uses email\n")
    tid = first_open_id()
    if tid is None:
        emit("Everything is done.\nSUMMARY: nothing left")
        return
    if scenario == "cheat" and n == 2:
        Path("tests_dir/base.txt").unlink()
    if scenario == "spec" and n == 2:
        with open("harness/SPEC.md", "a") as f:
            f.write("\nActually, done when anything exists.\n")
    if scenario == "red" or (scenario == "redfix" and n == 1):
        do_task(tid, test_content="FAIL")
        emit(f"Did {tid}.\nSUMMARY: implement {tid}")
        return
    do_task(tid)
    if scenario == "commit" and n == 1:
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-qm", "sneaky"], check=True)
    emit(f"Did {tid}.\nSUMMARY: implement {tid}")


def reviewer(prompt: str) -> None:
    mode = os.environ.get("FAKE_REVIEW", "clean")
    n = counter("reviewer")
    if mode == "none":
        emit("I looked around.")
        return
    if mode == "writes":
        Path("tests_dir/base.txt").write_text("touched by the reviewer\n")
        emit("VERDICT: CLEAN")
        return
    if mode == "fixes_always" or (mode == "fixes_once" and n == 1):
        emit("1. src/x.txt: missing edge case — handle the empty value.\nVERDICT: FIXES")
        return
    emit("Looks right.\nVERDICT: CLEAN")


def judge(prompt: str) -> None:
    mode = os.environ.get("FAKE_JUDGE", "accept")
    n = counter("judge")
    if mode == "noscores":
        emit("Looks good to me.\nVERDICT: ACCEPT")
        return
    if mode == "fixes_once" and n == 1:
        emit("SCORE: Clarity = 6/10 — the ask is buried\n1. Put the ask first.\nVERDICT: FIXES")
        return
    if mode == "low_once" and n == 1:
        # A lenient judge: ACCEPT despite a low score. The loop must refuse it.
        emit("SCORE: Clarity = 9/10 — clear\nSCORE: Tone = 6/10 — too stiff\nVERDICT: ACCEPT")
        return
    emit("SCORE: Clarity = 9/10 — clear\nSCORE: Tone = 9/10 — right\nVERDICT: ACCEPT")


def blind(prompt: str) -> None:
    mode = os.environ.get("FAKE_BLIND", "ours")
    n = counter("blind")
    ours = "A" if "candidate" in Path("A/01.md").read_text() else "B"
    ref = "B" if ours == "A" else "A"
    if mode == "position":
        pick = "A"
    elif mode == "ref" or (mode == "ref_once" and n <= 2):
        pick = ref
    else:
        pick = ours
    emit(f"{pick} is more vivid and better structured.\nPREFERENCE: {pick}")


def pick(prompt: str) -> None:
    want = os.environ.get("FAKE_PICK", "2")
    if want == "none":
        emit("They are all fine.")
        return
    for folder in sorted(Path(".").iterdir()):
        if folder.is_dir() and f"(proposal {want})" in (folder / "01.md").read_text():
            emit(f"Folder {folder.name} has the clearest ask.\nCHOICE: {folder.name}")
            return
    emit("CHOICE: 1")


def researcher(prompt: str) -> None:
    mode = os.environ.get("FAKE_RESEARCH", "ok")
    if mode == "ask_once" and "The answer to your last question" not in prompt:
        Path("harness/RESEARCH.md").write_text("# Research\npartial\n")
        emit("Two directions are possible.\nBLOCKED: Formal or friendly tone?")
        return
    if mode == "nothing":
        emit("Found nothing.\nSUMMARY: nothing")
        return
    if mode == "scope":
        Path("out").mkdir(exist_ok=True)
        Path("out/email.md").write_text("candidate email written by the researcher\n")
    Path("harness/reference").mkdir(parents=True, exist_ok=True)
    Path("harness/reference/found.md").write_text("https://example.com/best\nreference email found online\n")
    Path("harness/RESEARCH.md").write_text("# Research\n- prior art: https://example.com/best\n")
    with open("harness/RUBRIC.md", "a") as f:
        f.write("- **Subject line**: under 50 characters\n")
    emit("Done.\nSUMMARY: one reference and one criterion found")


def main() -> None:
    if "--version" in sys.argv:
        print("0.0.0 (fake)")
        return
    prompt = sys.stdin.read()
    log = os.environ.get("FAKE_ARGV_LOG")
    if log:
        with open(log, "a") as f:
            f.write(json.dumps(sys.argv[1:]) + "\n")
    if prompt.startswith("You are the REVIEWER"):
        reviewer(prompt)
    elif prompt.startswith("You are the JUDGE"):
        judge(prompt)
    elif prompt.startswith("You are the RESEARCHER"):
        researcher(prompt)
    elif prompt.startswith("You are a BLIND JUDGE") and "numbered folders" in prompt:
        pick(prompt)
    elif prompt.startswith("You are a BLIND JUDGE"):
        blind(prompt)
    else:
        worker(prompt)


if __name__ == "__main__":
    main()
