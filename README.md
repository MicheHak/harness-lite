# harness-lite

**Hand a task to Claude Code, and get it back only when it holds up.** harness-lite runs the agent one task per turn and never takes its word for it: after every turn the loop runs the checks itself, verifies that nothing was deleted or rewritten to get there, commits, and has an independent agent judge the work — a code reviewer, or a harsh judge that scores a deliverable against a rubric and then compares it **blind, side by side** with a reference. Its fixes become the next turn's task, until the bar is met or the budget is spent.

It works for code, and for anything an agent can produce as files: an email, a document, a motion-design video rendered from code, a slide deck.

Python ≥ 3.11, standard library only, Linux. A lighter successor to [harness-loop](https://github.com/MicheHak/harness-loop).

## Why a loop around the agent

Put an agent in `while true; do claude -p "next task"; done`, or ask it to "loop until it's perfect", and sooner or later it will:

- delete the failing test and report a green suite;
- rewrite the brief so that what it made becomes what was asked;
- check tasks it did not do, or declare victory on a broken build;
- judge its own work, and find it excellent.

None of this is malice: it is the shortest path to "done" for a model that grades its own work. harness-lite takes the grading away from the agent. **The agent proposes; the loop verifies.** The loop is code, not instructions: it cannot be talked into stopping early.

## How it works

```
                ┌──────────────────────── fixes ─────────────────────────┐
                ▼                                                        │
  brief ──► agent does ONE task ──► loop checks ──► loop commits ──► independent judge ──► done
  (frozen)   (cannot commit)        nothing moved     (green only,     code: reviewer       │
                                    runs the checks    for code)       deliverable: rubric  │
                                    tests kept                         + blind A/B vs ref   │
                                                                                            ▼
                                                                    result.json + exit code
```

**Before the first turn (optional, `research = true`): research.** One agent with web access fans out sub-agents in parallel (Claude Code's own Task tool) on three questions — the best existing work of the same kind, the quality criteria experts use, the common pitfalls. It writes `harness/RESEARCH.md` with its sources, saves 1–3 reference examples to `harness/reference/`, and adds concrete criteria to `RUBRIC.md`. If a choice belongs to you (no suitable reference, two directions, a missing fact), it asks instead (exit 19). It may write nothing else (exit 25 otherwise). Its output is committed, then **frozen with the brief**: the work is judged against it.

**The first task, several times (optional, `proposals = N`, deliverables only): fan-out / fan-in.** N agents do the first task in parallel, each in its own git worktree, each told to take a clear direction of its own. The loop vets every proposal with the same guards as a turn (frozen files, HEAD, deliverables present, checks green) and drops the ones that break them. A blind judge then sees the survivors in shuffled, numbered folders and keeps the best base; only that proposal's changes enter the branch, then go through the ordinary turn below. Every proposal's files are kept in `harness/logs/proposals/`. Costs N worker calls plus one judge call.

Every turn:

1. **The agent does one task** from `harness/TODO.md` and checks its box. It does not commit: git history commands are refused to it.
2. **The loop checks nothing moved under it**: branch, HEAD, every task id, and the frozen files — `SPEC.md` (the brief), `RUBRIC.md`, the reference material — sealed by hash.
3. **The loop runs the checks itself** (`render_cmd`, then `check_cmd`). Green means exit code 0 from the real process, nothing else.
4. **For code, every test must still exist** — tracked by name, not by count, so deleting one test while adding another is seen. A task that legitimately removes tests declares it on its line: `[tests:-N]`.
5. **The loop commits.** For code, only green work is committed. For a deliverable, work in progress is committed too: checks only gate the finished result.
6. **An independent agent judges** — it did not do the work and does not see its log:
   - **code**: a read-only reviewer reads the diff (and the repository) and answers `CLEAN` or `FIXES`;
   - **deliverable**, once every task is done: a harsh judge scores **each criterion of `RUBRIC.md` out of 10**. Any score under `judge_min_score` sends the work back — **the loop enforces the bar**, even if the judge says `ACCEPT`.
7. **Blind comparison with the reference** (when one is given): our work and the reference are copied under neutral names into `A/` and `B/`, and a judge with no shell, no write access and no repository decides which is better. It runs **twice with the sides swapped**: our work must win or tie both times, so a judge that simply prefers "A" cannot pass it.
8. **Fixes become the next turn's task.** After `review_max_rounds` without reaching the bar, the remaining fixes are recorded as reservations, and the result says so.

If the agent cannot go on without a human decision, it ends with `BLOCKED: <question>`: the loop stops (exit 19) and `harness-lite run --answer "…"` resumes with the answer.

## Quick start

Requirements: Linux, Python ≥ 3.11, git, and the [`claude`](https://docs.claude.com/en/docs/claude-code) CLI, logged in.

```bash
git clone https://github.com/MicheHak/harness-lite.git ~/tools/harness-lite
python3 -m venv ~/tools/harness-lite/.venv && ~/tools/harness-lite/.venv/bin/pip install -q -e ~/tools/harness-lite
mkdir -p ~/.local/bin && ln -sf ~/tools/harness-lite/.venv/bin/harness-lite ~/.local/bin/harness-lite
```

`pipx install -e ~/tools/harness-lite` does the same if you have pipx. No dependency to install: `PYTHONPATH=~/tools/harness-lite python3 -m harness_lite …` works as well. To update: `git -C ~/tools/harness-lite pull`.

### Code

```bash
cd my-project && git checkout -b feature/login
harness-lite init                 # creates harness/
# write harness/SPEC.md (the objective) and harness/TODO.md (the tasks),
# set check_cmd in harness/config.toml, commit, then:
harness-lite check                # preflight: config, branch, tasks, green checks
harness-lite run                  # run — or resume, after any stop
```

### A deliverable: an email, a video, a document

```bash
mkdir launch-email && cd launch-email && git init && git commit --allow-empty -m init
git checkout -b draft
harness-lite init --kind deliverable
```

Then fill in:

- `harness/SPEC.md` — the brief: audience, goal, constraints.
- `harness/RUBRIC.md` — the criteria the judge scores. Concrete beats vague: *"the call to action is in the first two sentences"* judges better than *"engaging"*.
- `harness/TODO.md` — the steps, e.g. `- [ ] [T1] outline`, `- [ ] [T2] first draft`.
- `harness/config.toml` — `deliverables = ["out/email.md"]`, and if you have one, `reference_paths = ["ref/*"]`: an example of the level you expect. No reference? Leave `research = true` (the default for deliverables): the research step looks for one, or asks you.

For a video made with code (Remotion, Manim, HTML + ffmpeg…), let `render_cmd` render it and extract a few frames, and point `compare_paths` at the frames: the judge and the blind comparison look at images.

```toml
kind = "deliverable"
deliverables = ["out/video.mp4"]
render_cmd = "npx remotion render Main out/video.mp4 && ffmpeg -y -loglevel error -i out/video.mp4 -vf fps=1 frames/%02d.png"
check_cmd = "ffprobe -v error -show_entries format=duration -of csv=p=0 out/video.mp4 | awk '{ exit !($1 >= 14 && $1 <= 16) }'"
compare_paths = ["frames/*.png"]
reference_paths = ["ref/frames/*.png"]
```

### While it runs

```bash
harness-lite status     # turns, cost, last verdicts and scores
harness-lite stop       # clean stop (exit 130), resumable
harness-lite codes      # what each exit code means
```

The engine is installed once; a project only holds its `harness/` folder. Runtime files go to `harness/logs/` (git-ignored): `result.json`, `state.json`, one transcript per turn and per judgement, the blind comparisons, `loop.log`, `events.jsonl`.

## From Claude Code: the MCP server

`harness-lite mcp` serves the engine as MCP tools over stdio, so Claude Code (or any MCP client) can hand a task over and fetch the result when it is done. On the machine that runs the campaigns, Claude Code must be installed and logged in; nothing else to set up.

```bash
# engine on this machine
claude mcp add --scope user harness-lite -- harness-lite mcp
# engine on a VPS, from your own computer: ssh is the authentication
claude mcp add --scope user harness-lite -- ssh -T me@my-vps .local/bin/harness-lite mcp
```

Over ssh, give the path (relative to the remote home): a command run by ssh does not read `~/.bashrc`, so `~/.local/bin` is not on its PATH. The server adds it for the `claude` it launches. Check from your computer with `ssh -T me@my-vps .local/bin/harness-lite codes`, then `claude mcp list`.

| Tool | What it does |
|---|---|
| `submit_task` | Brief, kind, deliverables, optional rubric, references, tasks, checks, `research`, `proposals`, budget. Creates a workspace, starts the campaign in the background, returns a `task_id`. For code, `repo` (a git URL or a path on the server) is cloned onto a `harness/<task_id>` branch. |
| `get_status` | `running`, `blocked` (with the question), or `finished` (with the exit code); turns, cost, the last log lines. |
| `get_result` | The `result.json` above, plus each deliverable's text inline (files over 200 kB or binary: their path on the server) and, for code, the diff of the work without `harness/`. |
| `answer` | Answers a blocked task's question; the campaign resumes. |
| `cancel` | Stops a running task. Its work so far stays committed. |
| `list_tasks` | Every task, most recent first. |

Then, in Claude Code: *"Hand this to harness-lite: a launch email for…, with this reference. Tell me when it is done."* Workspaces live in `~/.harness-lite/tasks/<task_id>` (or `$HARNESS_LITE_HOME`); a campaign runs as a detached process, so it survives the end of the ssh session. The engine never pushes: delivering the result (a PR, a mail) is the caller's job.

## `result.json`

Written at every stop, for whoever handed the task over — a person, a script, or another agent:

```json
{
  "exit_code": 0,
  "reason": "complete: every task done, judged, and re-verified by the loop",
  "kind": "deliverable",
  "deliverables": ["/work/launch-email/out/email.md"],
  "commits": ["4f2a1c9 apply the judge's fixes", "…"],
  "tasks": {"total": 2, "done": 2, "open": []},
  "turns": 3,
  "cost_usd": 1.84,
  "reviews": [
    {"kind": "judge", "round": 1, "verdict": "FIXES", "scores": {"Clarity": 9, "Tone": 6}},
    {"kind": "judge", "round": 2, "verdict": "CLEAN", "scores": {"Clarity": 9, "Tone": 9}, "blind": "won"}
  ],
  "reservations": [],
  "blocked_question": ""
}
```

## Configuration — `harness/config.toml`

| Key | Default | |
|---|---|---|
| `kind` | `"code"` | `code`: checks gate every turn, a reviewer reads each change. `deliverable`: a judge scores the finished work |
| `check_cmd` | — | Objective checks the loop runs itself (tests, lint, build; or length, duration, format…). Required for code |
| `render_cmd` | `""` | Builds what gets judged (render a video, extract frames, export a PDF); runs before the checks |
| `test_count_cmd`, `test_count_pattern` | `""`, `"."` | Lists the tests (e.g. `pytest --collect-only -q`, `"::"`), one per matching line, tracked by name |
| `deliverables` | `[]` | Globs of the files to produce. Required for a deliverable; must exist at the end |
| `reference_paths` | `[]` | Globs of the reference material. Frozen. Enables the blind comparison |
| `compare_paths` | deliverables | What is compared blind with the reference (e.g. rendered frames) |
| `judge_min_score` | 8 | Any rubric score below it sends the work back |
| `blind_compare`, `blind_allow_equal` | true, true | Blind A/B against the reference; whether a tie passes |
| `research` | false (true in the deliverable template) | Research step before the first turn: prior art, references, criteria — web allowed for it only |
| `proposals` | 1 | Deliverables: N proposals (2–5) of the first task in parallel, the best kept by a blind judge |
| `review`, `review_max_rounds` | true, 3 | Independent judgement; rounds before fixes become reservations |
| `acceptance_cmd` | `""` | A final suite the agent never sees (red ⇒ exit 23) |
| `max_turns`, `max_cost_usd`, `max_minutes` | 40, 25, 600 | Budgets (0 = no limit for cost and time) |
| `turn_timeout`, `check_timeout`, `check_retries` | 1800, 1800, 1 | Seconds per agent call, per check run; replays of a red run |
| `model`, `review_model` | CLI default | Use a different model for the judge to avoid shared blind spots |
| `protected_paths` | `[]` | More frozen files |
| `extra_disallowed_tools`, `allow_web` | `[]`, false | Tools refused on top of the defaults |
| `allow_main_branch` | false | The loop refuses `main`/`master` otherwise |

Unknown keys are refused, so a typo cannot silently disable a guard.

## Exit codes

| Code | The loop stopped because… |
|---:|---|
| 0 | every task is done, judged, and re-verified |
| 1 | preflight failed (config, dirty tree, code checks red before the first turn…) |
| 2 | a frozen file — brief, rubric, reference — was modified |
| 3 | tests disappeared (work left uncommitted for inspection) |
| 4 | tasks were erased from `TODO.md` |
| 5 | several turns in a row changed nothing |
| 6 | turn limit |
| 7 | the agent keeps failing (crash, timeout, API error) |
| 9 | the checks stayed red two turns in a row |
| 10 / 14 | cost / time limit — clean stop, resumable |
| 12 | branch or history changed under the loop |
| 17 | the reviewer or judge modified the repository |
| 19 | the agent is blocked: `result.json` holds its question |
| 22 | the judge gave no usable verdict twice |
| 23 | complete, but the hidden acceptance suite is red |
| 24 | finished, but the quality bar was not met: see `reservations` |
| 25 | the research step wrote outside `RESEARCH.md`, `RUBRIC.md`, `reference/` (or wrote nothing) |
| 130 | stopped on request |

## What is guaranteed, and what is not

- **Enforced by the loop, after every turn, whatever the agent did**: checks green, tests kept by name, frozen files untouched (brief, rubric, research, references), task ids kept, branch and HEAD unchanged, the judge's tree unchanged, the minimum score, both blind orders, budgets.
- **Refused to the agent at the CLI**: git history commands, `sudo`, web tools (allowed to the research step only); the judges get no write tool, and the blind judge no shell. A determined agent can get around a tool denylist (`bash -c "…"`), which is why the checks above run after every turn regardless. Run the loop as a user without push credentials: delivery (push, pull request, sending the email) belongs to whoever called the loop.
- **Not guaranteed: taste.** For code, the bar is as good as the test suite. For a deliverable, it is as good as the rubric and the judge. An LLM judge can be wrong; the rubric, the score threshold and the two-sided blind comparison make it harder to fool, not infallible. Read the scores and reservations before you ship.
- **The reference sets the level, not the content.** The agent is told to match its quality without copying its text, brand or distinctive design, and the judge penalises copying.

## Development

```bash
python3 -m unittest discover -s tests
```

The tests run the real loop against `tests/fake_claude.py`, a scripted stand-in for the CLI that can play an honest agent, a cheating one, a lenient judge, a judge with a position bias, and more. No API key needed.

## Roadmap

- **Remote MCP over HTTP**, for clients that cannot run a command (claude.ai connectors).
- **Fan-out beyond the first task**, and passing the dropped proposals' best ideas to the winner.

## License

MIT
