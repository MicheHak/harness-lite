"""Parse harness/TODO.md.

A task is a markdown checkbox line carrying an id in brackets:

    - [ ] [T1] Add the login form
    - [x] [T2] Remove the legacy parser [tests:-4]

The id is the FIRST bracketed token that looks like an id (T1, T4.2, API3...),
so a task that mentions another one ("prepare [T5]") keeps its own id.
`[tests:-N]` on a line declares that the task legitimately removes N tests;
it counts once the task's box is checked.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_BOX = re.compile(r"^\s*[-*]\s+\[( |x|X)\]\s+(.*)$")
_ID = re.compile(r"\[([A-Za-z]+\d+(?:\.\d+)*)\]")
_DROP = re.compile(r"\[tests:-(\d+)\]")


@dataclass
class Task:
    id: str | None
    done: bool
    line: str


def parse(text: str) -> list[Task]:
    tasks = []
    for raw in text.splitlines():
        m = _BOX.match(raw)
        if not m:
            continue
        mid = _ID.search(m.group(2))
        tasks.append(Task(id=mid.group(1) if mid else None, done=m.group(1) != " ", line=raw.strip()))
    return tasks


def declared_drops(text: str) -> int:
    """Tests declared removed by the tasks checked so far."""
    return sum(int(n) for t in parse(text) if t.done for n in _DROP.findall(t.line))


def first_open(tasks: list[Task]) -> Task | None:
    return next((t for t in tasks if not t.done), None)
