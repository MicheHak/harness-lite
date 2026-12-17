"""The few git operations the loop needs."""
from __future__ import annotations

import os
import subprocess


class GitError(RuntimeError):
    pass


def git(repo, *args: str, check: bool = True, env: dict | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def head(repo) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def branch(repo) -> str:
    """Current branch name, or '' when HEAD is detached."""
    r = subprocess.run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                       cwd=repo, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def is_dirty(repo) -> bool:
    return bool(git(repo, "status", "--porcelain").strip())


def changed_paths(repo) -> list[str]:
    """Every modified, added or untracked file, one path each."""
    out = git(repo, "status", "--porcelain", "-uall", "--no-renames")
    return [line[3:].strip('"') for line in out.splitlines() if line.strip()]


def tracked_status(repo) -> str:
    """Status of tracked files only: what a read-only reviewer must not change."""
    return git(repo, "status", "--porcelain", "--untracked-files=no")


def diff(repo, base: str, target: str = "HEAD", exclude: tuple[str, ...] = ()) -> str:
    args = ["diff", f"{base}..{target}", "--", "."]
    args += [f":(exclude){p}" for p in exclude]
    return git(repo, *args)


def log_oneline(repo, base: str, target: str = "HEAD") -> list[str]:
    out = git(repo, "log", "--oneline", f"{base}..{target}", check=False)
    return [line for line in out.splitlines() if line.strip()]


def commit_all(repo, message: str) -> str:
    """Stage everything (ignored files excepted) and commit. Returns the new sha."""
    env = dict(os.environ)
    if not git(repo, "config", "user.email", check=False).strip():
        env.setdefault("GIT_AUTHOR_NAME", "harness-lite")
        env.setdefault("GIT_AUTHOR_EMAIL", "harness-lite@localhost")
        env.setdefault("GIT_COMMITTER_NAME", "harness-lite")
        env.setdefault("GIT_COMMITTER_EMAIL", "harness-lite@localhost")
    git(repo, "add", "-A", env=env)
    git(repo, "commit", "--no-verify", "-q", "-m", message, env=env)
    return head(repo)
