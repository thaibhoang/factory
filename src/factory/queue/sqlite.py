"""`SqliteQueue`: the durable JobQueue (provider `sqlite`), shared by every worker process on one DB."""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory import events as ev
from factory.ids import new_id
from factory.models import FEATURE_RE, TASK_RE, Event, Job, OutageInfo, feature_of
from factory.outage import resume_at
from factory.ports import Clock, EventSink
from factory.queue.fanout import FanoutError, TaskDecl, decl_from_payload, waiting_for
from factory.store.queue import QueueRepo

log = logging.getLogger(__name__)

PAUSED = "paused"
HOLD = "hold"  # an outage: {until, kind, reason}; ends by itself
SCAN = 200  # candidates per page while looking for an admissible job
JOIN_MARK = ":tasks-done:"  # in the key of the orchestrator's pm join on a feature
TaskMeta = Callable[[str, str], Mapping[str, Any]]  # (project, task) -> task card ({} unknown)
# (project, feature, tasks to check for uncommitted work) -> {task: branch head, None if dirty}; one git
# call for the heads plus one per checked task worktree. Never called inside a DB transaction.
TaskHeads = Callable[[str, str, set[str]], dict[str, "str | None"]]
ENQUEUE_DISCARDED = "job.enqueue_discarded"  # a staged job was not written (stage raised or lease lost)
JOB_DEAD = ev.JOB_DEAD


def is_merged(recorded_head: str | None, current_head: str | None, live: bool) -> bool:
    """A task counts as merged (for the join and fan-out holds) iff a verify-pass merge record exists for the
    task branch's CURRENT head and no job of the task is queued or running (a new generation in flight).
    `current_head` is None when unknown or when the task worktree has uncommitted work."""
    return not live and recorded_head is not None and recorded_head == current_head


@dataclass(frozen=True)
class HeadSnapshot:
    """Task heads read before a DB transaction, per (project, feature), and the settle sequence number seen
    before the read (`seq`). Tasks live at the read get no head (unmerged). Inside the transaction a task with
    a job settled, cancelled or reaped after `seq` counts as live. So a stale head can only make a task look
    unmerged, never merged; it is re-read at the next lease."""

    seq: int
    heads: dict[tuple[str, str], dict[str, str | None]]


class QueueConfig(BaseModel):
    """Config section `queue:`."""

    model_config = ConfigDict(extra="forbid")

    kind: str = "memory"  # provider choice: `sqlite` selects SqliteQueue (core default: memory)
    workers: int = Field(1, ge=1)  # worker threads per `factory worker` process
    lease_s: float = Field(300, gt=0)  # renewed by heartbeats; a crashed worker's job is re-leased after it
    heartbeat_s: float = Field(60, gt=0)  # must be < lease_s
    poll_s: float = Field(2, gt=0)
    max_concurrent: int | None = Field(4, ge=1)  # leased jobs across all workers
    max_per_project: int | None = Field(None, ge=1)  # default per project
    project_limits: dict[str, int] = Field(default_factory=dict)  # per project override
    kind_limits: dict[str, int] = Field(default_factory=dict)  # per job kind
    backoff_base_s: float = Field(5, ge=0)
    backoff_max_s: float = Field(900, ge=0)
    jitter: float = Field(0.25, ge=0, le=1)  # backoff *= 1 + jitter * U[0, 1), then capped
    worktrees: bool = True  # per-feature / per-task worktrees + merge queue (+ join/fan-out holds)
    worktrees_dir: Path | None = None  # default: <state_dir>/wt
    fanout: bool = True  # gate parallel dev tasks by declared files (needs worktrees: merges unlock batches)
    merge_verify: list[str] = Field(default_factory=lambda: ["make", "verify"])  # fallback without verify

    @model_validator(mode="after")
    def _beat_inside_lease(self) -> QueueConfig:
        if self.heartbeat_s >= self.lease_s:
            raise ValueError(f"heartbeat_s ({self.heartbeat_s}) must be < lease_s ({self.lease_s})")
        return self


class SqliteQueue:
    def __init__(
        self,
        repo: QueueRepo,
        clock: Clock,
        cfg: QueueConfig | None = None,
        rng: random.Random | None = None,
        events: EventSink | None = None,
    ) -> None:
        self.repo = repo
        self.clock = clock
        self.cfg = cfg or QueueConfig()
        self.rng = rng or random.Random()
        self.events = events
        self.task_meta: TaskMeta | None = None  # set by the plugin's register (ContextProvider.task_meta)
        self.task_heads: TaskHeads | None = None  # set by the plugin's register (Git port / Proc)
        self._warned: dict[str, float] = {}
        self._staging = threading.local()  # per worker thread: jobs enqueued by the running stage

    # -- JobQueue port
    def enqueue(self, job: Job) -> Job:
        job = self._with_decls(job)
        if not job.id:
            job = job.model_copy(update={"id": new_id("J", self.clock.now())})
        parent: Job | None = getattr(self._staging, "parent", None)
        if parent is None:
            return self._insert(job)
        # inside `staged`: buffered, written at the end in one transaction
        if JOIN_MARK not in (
            job.idempotency_key or ""
        ):  # the join keeps its key: two qa stages may trigger it
            # one child per subject and parent job: a re-run of the parent (crash before complete) adds
            # nothing, even if it routes elsewhere — the first decision wins
            job = job.model_copy(update={"idempotency_key": f"{job.subject}:from:{parent.id}"})
        key = job.idempotency_key
        known = self.repo.get_by_key(key) if key else None
        if known is not None:  # written by an earlier run of the parent: report the real job
            return known
        buffer: list[Job] = self._staging.buffer
        for b in buffer:
            if key and b.idempotency_key == key:
                return b
        buffer.append(job)
        return job

    @contextmanager
    def staged(self, parent: Job, owner: str | None = None) -> Iterator[None]:
        # fenced on (owner, parent.attempts): the lease token of the run that enqueues
        """Run a stage with its enqueues staged: on success they are written in ONE transaction (a fan-out
        batch appears at once, holds included), keyed by (subject, parent job), so a re-run of the same parent
        job after a crash enqueues nothing new. Nothing is written when the stage raises or when `owner` no
        longer holds the parent's lease; `job.enqueue_discarded` then names the ids already reported."""
        self._staging.parent, self._staging.buffer = parent, []
        ok = False
        try:
            yield
            ok = True
        finally:
            buffered: list[Job] = self._staging.buffer
            self._staging.parent, self._staging.buffer = None, []
            if ok:
                with self.repo.db.tx():
                    held = owner is None or self.repo.holds(parent.id, owner, parent.attempts)
                    if held:
                        for job in buffered:
                            self._insert(job)
                ok = held
            if not ok:
                for job in buffered:
                    self._emit(ENQUEUE_DISCARDED, job, parent=parent.id)

    def _insert(self, job: Job) -> Job:
        for _ in range(3):
            if not job.id:
                job = job.model_copy(update={"id": new_id("J", self.clock.now())})
            stored = self.repo.insert(job, self.clock.now())
            if stored is not None:
                return stored
            log.warning("enqueue: job id %s is taken under another key; using a new id", job.id)
            job = job.model_copy(update={"id": ""})
        raise RuntimeError("enqueue: could not allocate a job id")

    def _with_decls(self, job: Job) -> Job:
        """Fan-out declarations of a dev task job, read once at enqueue (fan-out time): the task card's
        `code`/`files` and `after` win, the job payload's `files`/`after` are the fallback."""
        if (
            self.task_meta is None
            or job.kind != "stage"
            or job.role != "dev"
            or not TASK_RE.match(job.subject)
        ):
            return job
        try:
            card = self.task_meta(job.project, job.subject) or {}
        except Exception:
            log.exception("task_meta(%s) failed; using the payload's declarations", job.subject)
            return job
        payload = dict(job.payload)
        files = card.get("code") or card.get("files")
        if files:
            payload.pop("code", None)
            payload["files"] = files
        if card.get("after"):
            payload["after"] = card["after"]
        return job if payload == job.payload else job.model_copy(update={"payload": payload})

    def lease(self, owner: str, kinds: list[str], lease_s: float) -> Job | None:
        """Atomic (one BEGIN IMMEDIATE): reap, limits, holds (fan-out, join), then one UPDATE … RETURNING."""
        if self.paused() or self.hold() is not None:
            return None
        snap = self._snapshot(self.repo.hold_features(kinds))  # git runs here, never inside the transaction
        now = self.clock.now()
        got: Job | None = None
        c = self.cfg
        with self.repo.db.tx():
            reaped = self.repo.reap(now)
            counts = self.repo.leased_counts()
            if c.max_concurrent is None or counts.total < c.max_concurrent:
                full_p = [
                    p
                    for p, n in counts.project.items()
                    if (lim := c.project_limits.get(p, c.max_per_project)) is not None and n >= lim
                ]
                full_k = [k for k, n in counts.kind.items() if k in c.kind_limits and n >= c.kind_limits[k]]
                got = self._first_admissible(owner, kinds, now, lease_s, full_p, full_k, snap)
        self._dead_events(reaped)
        return got

    def _first_admissible(
        self,
        owner: str,
        kinds: list[str],
        now: datetime,
        lease_s: float,
        full_p: list[str],
        full_k: list[str],
        snap: HeadSnapshot | None,
    ) -> Job | None:
        offset = 0
        while True:
            page = self.repo.candidates(
                kinds, now, limit=SCAN, offset=offset, skip_projects=full_p, skip_kinds=full_k
            )
            for job in page:
                if self.hold_reason(job, snap) is None:
                    return self.repo.take(job.id, owner, now + timedelta(seconds=lease_s), now)
            if len(page) < SCAN:
                return None
            offset += SCAN

    def complete(self, job_id: str, *, owner: str | None = None) -> bool:
        ok = self.repo.settle(job_id, owner, "done", self.clock.now())
        if not ok:
            log.warning("complete(%s): not leased%s", job_id, f" by {owner}" if owner else "")
        return ok

    def fail(self, job_id: str, error: str, *, retry: bool, owner: str | None = None) -> None:
        now = self.clock.now()
        dead: Job | None = None
        with self.repo.db.tx():
            job = self.repo.get(job_id)
            if job is None or job.state != "leased" or (owner is not None and job.lease_owner != owner):
                log.warning("fail(%s): not leased%s", job_id, f" by {owner}" if owner else "")
                return
            if retry and job.attempts < job.max_attempts:
                at = now + timedelta(seconds=self.backoff_s(job.attempts))
                self.repo.settle(job_id, owner, "queued", now, error=error[:2000], not_before=at)
            else:
                self.repo.settle(job_id, owner, "dead" if retry else "failed", now, error=error[:2000])
                dead = job.model_copy(update={"state": "dead", "last_error": error[:500]}) if retry else None
        self._dead_events([dead] if dead else [])

    def postpone(self, job_id: str, info: OutageInfo, *, owner: str | None = None) -> datetime:
        now = self.clock.now()
        with self.repo.db.tx():
            if info.counts:
                self.fail(job_id, info.reason, retry=True, owner=owner)
            elif not self.repo.settle(job_id, owner, "queued", now, error=info.reason, refund=True):
                log.warning("postpone(%s): not leased%s", job_id, f" by {owner}" if owner else "")
            until, old = resume_at(info, now), self.hold()
            if old is not None and old["until"] >= until:
                return old["until"]  # another job already reported a longer outage
            hold = {"until": until.isoformat(), "kind": info.kind, "reason": info.reason}
            self.repo.set_flag(HOLD, json.dumps(hold))
        return until

    def hold(self) -> dict[str, Any] | None:
        """The outage that stops all leases now: {until (datetime), kind, reason}."""
        raw = self.repo.get_flag(HOLD)
        if not raw:
            return None
        h: dict[str, Any] = json.loads(raw)
        h["until"] = datetime.fromisoformat(h["until"])
        return h if self.clock.now() < h["until"] else None

    # -- durable extras
    def heartbeat(self, job_id: str, owner: str, lease_s: float) -> bool:
        """Extend the lease; False when `owner` no longer holds it."""
        now = self.clock.now()
        return self.repo.heartbeat(job_id, owner, now + timedelta(seconds=lease_s), now)

    def cancel(self, job_id: str) -> bool:
        return self.repo.cancel(job_id, self.clock.now())

    def reap(self) -> list[str]:
        jobs = self.repo.reap(self.clock.now())
        self._dead_events(jobs)
        return [j.id for j in jobs]

    def backoff_s(self, attempts: int) -> float:
        base = self.cfg.backoff_base_s * 2 ** max(attempts - 1, 0)
        return min(base * (1 + self.cfg.jitter * self.rng.random()), self.cfg.backoff_max_s)

    def pause(self) -> None:
        self.repo.set_flag(PAUSED, "1")

    def resume(self) -> None:
        """Allow leases, also when an outage is still on (e.g. fixed by hand)."""
        with self.repo.db.tx():
            self.repo.set_flag(PAUSED, "0")
            self.repo.set_flag(HOLD, "")

    def paused(self) -> bool:
        return self.repo.get_flag(PAUSED) == "1"

    def get(self, job_id: str) -> Job | None:
        return self.repo.get(job_id)

    def jobs(self, *, state: str | None = None) -> list[Job]:
        return self.repo.jobs(state=state)

    def live(self, project: str | None = None) -> list[Job]:
        """All queued and leased jobs, without the limit of `jobs()`."""
        return self.repo.live(project)

    def status(self) -> dict[str, object]:
        c = self.repo.leased_counts()
        queued = self.repo.jobs(state="queued")
        snap = self._snapshot({(j.project, j.subject) for j in queued})
        held = [
            {"id": j.id, "subject": j.subject, "role": j.role, "reason": r}
            for j in queued
            if (r := self.hold_reason(j, snap)) is not None
        ]
        return {
            "paused": self.paused(),
            "outage": {**h, "until": h["until"].isoformat()} if (h := self.hold()) else None,
            "states": self.repo.state_counts(),
            "leased_by_project": dict(c.project),
            "leased_by_kind": dict(c.kind),
            "held": held[:50],
        }

    # -- holds: jobs waiting for task merges (only with worktrees: the merge queue records merges)
    def hold_reason(self, job: Job, snap: HeadSnapshot | None = None) -> str | None:
        """Why a queued job may not be leased yet, or None. Join: a pm stage on a feature waits until every
        task of the feature that has a job is merged. Fan-out: a dev task waits for earlier batches.
        `snap`: task heads read before the caller's transaction (read here when not given)."""
        if job.kind != "stage":
            return None
        running = self.repo.leased_on(job.project, job.subject)
        if running is not None:  # one agent per subject (one worktree); also stops a re-run fan-out's twins
            return f"waits for {running} running on {job.subject}"
        if not self.cfg.worktrees:
            return None
        if snap is None and self.task_heads is not None and self.repo.db.conn.in_transaction:
            snap = HeadSnapshot(
                self.repo.max_seq(), {}
            )  # no git under a transaction: heads unknown → unmerged
        elif snap is None:
            snap = self._snapshot({(job.project, job.subject)})
        if job.role == "pm" and FEATURE_RE.match(job.subject):
            tasks = {j.subject for j in self._task_jobs(job.project, job.subject, role=None)}
            missing = sorted(tasks - self._merged_now(job.project, job.subject, snap))
            return f"join waits for merge of {', '.join(missing)}" if missing else None
        if job.role != "dev" or not TASK_RE.match(job.subject) or not self.cfg.fanout:
            return None
        feature = feature_of(job.subject)
        assert feature is not None
        fanning = self.repo.leased_on(job.project, feature)
        if fanning is not None:  # the feature stage (e.g. the fan-out) is still running
            return f"waits for {fanning} running on {feature}"
        decls = self._task_decls(job.project, feature)
        try:
            missing = waiting_for(job.subject, decls.values(), self._merged_now(job.project, feature, snap))
        except FanoutError as e:  # a cycle would hold every task forever: run in id order instead
            log.warning("fan-out of %s: %s", feature, e)
            return None
        return f"fan-out waits for merge of {', '.join(missing)}" if missing else None

    def _snapshot(self, subjects: set[tuple[str, str]]) -> HeadSnapshot | None:
        """Read the task heads of the features of `subjects` (one `task_heads` call per feature), outside any
        transaction. Worktrees are checked for uncommitted work only where a task would otherwise count as
        merged (recorded, nothing live)."""
        if self.task_heads is None or not self.cfg.worktrees:
            return None
        seq = self.repo.max_seq()  # before anything is read: a settle after this has a higher number
        heads: dict[tuple[str, str], dict[str, str | None]] = {}
        for project, feature in {(p, feature_of(sj)) for p, sj in subjects}:
            m = FEATURE_RE.match(feature or "")
            if feature is None or m is None:
                continue
            recorded = self.repo.merge_heads(project, feature)
            if not recorded:
                continue
            live = self.repo.live_subjects(project, f"T-{m.group(1)}-%")
            try:
                got = self.task_heads(project, feature, set(recorded) - live)
            except Exception as e:
                self._warn_once(
                    feature, f"reading task heads of {feature} failed ({e}); its tasks count as unmerged"
                )
                continue
            heads[(project, feature)] = {
                t: (None if t in live else h) for t, h in got.items()
            }  # live: unchecked
        return HeadSnapshot(seq, heads)

    def _warn_once(self, key: str, msg: str, every_s: float = 300.0) -> None:
        """A warning without traceback, at most once per `every_s` per key (lease polls repeat failures)."""
        now = time.monotonic()
        if now - self._warned.get(key, -every_s) >= every_s:
            self._warned[key] = now
            log.warning(msg)

    def _merged_now(self, project: str, feature: str, snap: HeadSnapshot | None) -> set[str]:
        """Tasks of the feature for which `is_merged` holds. DB reads only: heads come from `snap`."""
        m = FEATURE_RE.match(feature)
        assert m is not None
        like = f"T-{m.group(1)}-%"
        trust = self.task_heads is None  # no git (queue-only use): trust the record
        live = self.repo.live_subjects(project, like, after_seq=None if trust or snap is None else snap.seq)
        heads = snap.heads.get((project, feature), {}) if snap is not None else {}
        out = set()
        for task, recorded in self.repo.merge_heads(project, feature).items():
            if trust:
                recorded = recorded or "recorded"
            head = recorded if trust else heads.get(task)
            if is_merged(recorded, head, task in live):
                out.add(task)
        return out

    def _task_jobs(self, project: str, feature: str, *, role: str | None) -> list[Job]:
        m = FEATURE_RE.match(feature)
        assert m is not None
        return self.repo.subject_jobs(project, f"T-{m.group(1)}-%", kind="stage", role=role)

    def _task_decls(self, project: str, feature: str) -> dict[str, TaskDecl]:
        """Tasks of a feature that got a dev job, with their declarations (latest payload wins)."""
        jobs = self._task_jobs(project, feature, role="dev")
        return {j.subject: decl_from_payload(j.subject, j.payload) for j in jobs}

    def _dead_events(self, jobs: list[Job]) -> None:
        for j in jobs:
            if j.state == "dead":
                self._emit(JOB_DEAD, j, error=j.last_error, attempts=j.attempts)

    def _emit(self, kind: str, job: Job, **data: Any) -> None:
        if self.events is None:
            return
        now = self.clock.now()
        self.events.emit(
            Event(
                id=new_id("E", now),
                ts=now,
                kind=kind,
                project=job.project,
                subject=job.subject,
                role=job.role,
                job_id=job.id,
                data=data,
            )
        )
