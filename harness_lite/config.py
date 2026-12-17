"""Load harness/config.toml. Unknown keys are refused: a typo must not silently
turn a guard off."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields


class ConfigError(ValueError):
    pass


KINDS = ("code", "deliverable")

# Tools the working agent never gets. It runs with --dangerously-skip-permissions,
# so this denylist is the only per-tool barrier; history and branch are guarded
# again after the turn (HEAD and branch must not move), whatever the agent tried.
WORKER_DENY = [
    "Bash(git commit:*)", "Bash(git push:*)", "Bash(git checkout:*)", "Bash(git switch:*)",
    "Bash(git reset:*)", "Bash(git rebase:*)", "Bash(git merge:*)", "Bash(git stash:*)",
    "Bash(git remote:*)", "Bash(git branch:*)", "Bash(git tag:*)", "Bash(sudo:*)",
]
WEB_DENY = ["WebFetch", "WebSearch"]
# The reviewer and the judge read; they never write. Their tree is checked after.
REVIEWER_DENY = WORKER_DENY + [
    "Edit", "Write", "MultiEdit", "NotebookEdit",
    "Bash(git add:*)", "Bash(git restore:*)", "Bash(git clean:*)", "Bash(rm:*)", "Bash(mv:*)",
]
# The blind judge only looks at two folders of anonymised files: no shell (it
# could look up which side is which in git), no writing, no web, no sub-agents.
BLIND_DENY = ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent"]


@dataclass
class Config:
    kind: str = "code"
    check_cmd: str = ""
    render_cmd: str = ""
    test_count_cmd: str = ""
    test_count_pattern: str = "."
    acceptance_cmd: str = ""
    deliverables: list = field(default_factory=list)
    reference_paths: list = field(default_factory=list)
    compare_paths: list = field(default_factory=list)
    judge_min_score: int = 8
    blind_compare: bool = True
    blind_allow_equal: bool = True
    research: bool = False
    proposals: int = 1
    max_turns: int = 40
    max_cost_usd: float = 25.0
    max_minutes: int = 600
    turn_timeout: int = 1800
    check_timeout: int = 1800
    check_retries: int = 1
    agent_max_turns: int = 200
    stall_max: int = 3
    max_agent_failures: int = 3
    retry_wait: int = 60
    review: bool = True
    review_max_rounds: int = 3
    review_max_turns: int = 60
    review_diff_max: int = 60000
    model: str = ""
    review_model: str = ""
    protected_paths: list = field(default_factory=list)
    extra_disallowed_tools: list = field(default_factory=list)
    allow_web: bool = False
    allow_main_branch: bool = False
    claude_bin: str = "claude"

    @property
    def is_code(self) -> bool:
        return self.kind == "code"

    def worker_deny(self, web: bool = False) -> list[str]:
        return WORKER_DENY + ([] if web or self.allow_web else WEB_DENY) + list(self.extra_disallowed_tools)

    def reviewer_deny(self) -> list[str]:
        return REVIEWER_DENY + ([] if self.allow_web else WEB_DENY) + list(self.extra_disallowed_tools)


def load(path) -> Config:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path} not found (run `harness-lite init` first)")
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}")
    known = {f.name for f in fields(Config)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ConfigError(f"{path}: unknown key(s): {', '.join(unknown)}")
    cfg = Config()
    for key, value in data.items():
        default = getattr(cfg, key)
        if isinstance(default, bool):
            ok = isinstance(value, bool)
        elif isinstance(default, float):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif isinstance(default, int):
            ok = isinstance(value, int) and not isinstance(value, bool)
        else:
            ok = isinstance(value, type(default))
        if not ok:
            raise ConfigError(f"{path}: `{key}` should be {type(default).__name__}")
        setattr(cfg, key, value)
    # The binary may be overridden from the environment (tests, VPS wrappers).
    cfg.claude_bin = os.environ.get("HARNESS_CLAUDE_BIN", cfg.claude_bin)
    if cfg.kind not in KINDS:
        raise ConfigError(f"{path}: `kind` must be one of {', '.join(KINDS)}")
    if cfg.is_code and not cfg.check_cmd.strip():
        raise ConfigError(f"{path}: `check_cmd` is required for kind = \"code\" — "
                          "the loop verifies every turn with it")
    if not cfg.is_code and not cfg.deliverables:
        raise ConfigError(f"{path}: `deliverables` is required for kind = \"deliverable\"")
    if not 0 <= cfg.judge_min_score <= 10:
        raise ConfigError(f"{path}: `judge_min_score` must be between 0 and 10")
    if not 1 <= cfg.proposals <= 5:
        raise ConfigError(f"{path}: `proposals` must be between 1 and 5")
    if cfg.proposals > 1 and cfg.is_code:
        raise ConfigError(f"{path}: `proposals` > 1 is for kind = \"deliverable\"")
    return cfg
