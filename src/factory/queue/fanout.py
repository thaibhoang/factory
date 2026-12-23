"""Fan-out planner: split a feature's tasks into batches that can run in parallel.

Two tasks may share a batch only if their declared file globs cannot overlap. A task without declarations
runs alone. `after` edges put a task in a later batch than each of its dependencies. Batch k+1 is admitted
by the queue only once every task of batches ≤ k is merged into the feature branch (`admissible`).
"""

from __future__ import annotations

import fnmatch
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

_GLOB_CHARS = "*?["


class FanoutError(ValueError):
    pass


@dataclass(frozen=True)
class TaskDecl:
    id: str
    files: tuple[str, ...] = ()  # globs, repo-relative ("src/api/**", "go.mod")
    after: tuple[str, ...] = ()  # task ids that must be merged first


def decl_from_payload(task: str, payload: Mapping[str, Any]) -> TaskDecl:
    """`payload.files` (or ctxkit's `code`) and `payload.after`; strings or lists of strings."""

    def strs(v: Any) -> tuple[str, ...]:
        if isinstance(v, str):
            return (v,)
        return tuple(str(x) for x in v) if isinstance(v, list | tuple) else ()

    return TaskDecl(task, strs(payload.get("files") or payload.get("code")), strs(payload.get("after")))


def _norm(p: str) -> str:
    p = p.strip().removeprefix("./")
    return p.rstrip("/")


def _literal_prefix(p: str) -> str:
    cut = min((i for i, ch in enumerate(p) if ch in _GLOB_CHARS), default=len(p))
    return p[:cut]


def globs_overlap(a: str, b: str) -> bool:
    """Conservative: True unless the two globs provably touch disjoint paths."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return True  # an empty glob means "the whole repo"
    la, lb = _literal_prefix(a), _literal_prefix(b)
    if la == a and lb == b:  # two literal paths: same file, or one is a directory of the other
        return a == b or a.startswith(b + "/") or b.startswith(a + "/")
    if la == a:
        return fnmatch.fnmatchcase(a, b) or a.startswith(lb) or lb.startswith(a + "/")
    if lb == b:
        return fnmatch.fnmatchcase(b, a) or b.startswith(la) or la.startswith(b + "/")
    return la.startswith(lb) or lb.startswith(la)


def tasks_overlap(x: TaskDecl, y: TaskDecl) -> bool:
    if not x.files or not y.files:
        return True
    return any(globs_overlap(a, b) for a in x.files for b in y.files)


def plan_batches(tasks: Iterable[TaskDecl]) -> list[list[str]]:
    """Batches in run order. Greedy by task id; dependencies on unknown tasks are ignored (logged)."""
    by_id = {t.id: t for t in sorted(tasks, key=lambda t: t.id)}
    placed: dict[str, int] = {}
    batches: list[list[str]] = []
    pending = list(by_id)
    while pending:
        batch: list[TaskDecl] = []
        for tid in pending:
            t = by_id[tid]
            deps = [d for d in t.after if d in by_id]
            if any(d not in placed for d in deps):
                continue  # a dependency is not in an earlier batch yet
            alone = not t.files
            if batch and (alone or not batch[0].files or any(tasks_overlap(t, o) for o in batch)):
                continue
            batch.append(t)
            if alone:
                break
        if not batch:
            raise FanoutError(f"dependency cycle among tasks: {', '.join(pending)}")
        for t in batch:
            placed[t.id] = len(batches)
            unknown = [d for d in t.after if d not in by_id]
            if unknown:
                log.warning("task %s depends on unknown tasks %s (ignored)", t.id, unknown)
        batches.append([t.id for t in batch])
        pending = [p for p in pending if p not in placed]
    return batches


def admissible(task: str, tasks: Iterable[TaskDecl], merged: set[str]) -> bool:
    """May `task` run now? Yes iff every task in an earlier batch is merged."""
    earlier: list[str] = []
    for batch in plan_batches(tasks):
        if task in batch:
            return all(t in merged for t in earlier)
        earlier += batch
    return True  # not part of the plan: nothing to wait for
