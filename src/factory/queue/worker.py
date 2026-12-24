"""`DurableWorker` (worker provider `durable`): N threads leasing from the durable queue, heartbeats while a
job runs, per-feature/per-task worktrees, merge of finished tasks (the queue holds the pm join until every
task is merged), graceful SIGTERM/SIGINT (no new leases; running jobs finish). While the queue is paused the
workers wait and go on after a resume. Several `factory worker` processes may share one DB."""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Any

from factory import events as ev
from factory.models import FEATURE_RE, TASK_RE, Job, ProjectRef, StageResult, feature_of
from factory.ports import Outage
from factory.queue.mergeq import MergeOutcome, MergeQueue, plugin_verifier
from factory.queue.sqlite import QueueConfig, SqliteQueue
from factory.queue.worktrees import WorktreeManager, commit_message
from factory.worker import owner_name

log = logging.getLogger(__name__)

TASK_MERGED = "task.merged"  # data: task, feature, sha — the join / next fan-out batch may run
MERGE_FAILED = (
    "merge.failed"  # data: task, feature, reason, detail, route="human" (+ `escalated`, cause merge)
)
JOB_LEASE_LOST = "job.lease_lost"  # the heartbeat lost the lease: results are not completed or merged
WORKTREE_COMMIT_FAILED = "worktree.commit_failed"  # a feature stage's output could not be committed


class DurableWorker:
    def __init__(self, cfg: QueueConfig, worktrees_root: Path) -> None:
        self.cfg = cfg
        self.root = worktrees_root
        self.stop = threading.Event()
        self._count_lock = threading.Lock()
        self._leased = 0
        self._paused = False  # last pause state logged, shared by the threads

    # -- Worker port
    def work(self, orch: Any, *, once: bool = False, max_jobs: int | None = None) -> int:
        q = orch.s.queue
        if not isinstance(q, SqliteQueue):
            raise TypeError("worker kind 'durable' needs the durable queue (queue: {kind: sqlite})")
        self.stop.clear()
        self._leased = 0
        self._paused = False
        reap = getattr(orch.s.sandbox, "reap_orphans", None)  # docker sandbox: containers of dead workers
        if callable(reap):
            try:
                reap()
            except Exception:
                log.exception("sandbox reap failed")
        n_threads = 1 if once else self.cfg.workers
        with self._signals():
            threads = [
                threading.Thread(target=self._loop, args=(orch, q, i, once, max_jobs), name=f"worker-{i}")
                for i in range(n_threads)
            ]
            for t in threads:
                t.start()
            for t in threads:
                while t.is_alive():
                    t.join(0.2)  # short joins keep the main thread responsive to signals
        return self._leased

    @contextmanager
    def _signals(self) -> Iterator[None]:
        if threading.current_thread() is not threading.main_thread():
            yield
            return

        def handler(signum: int, frame: FrameType | None) -> None:
            log.info("signal %s: no new leases; finishing running jobs", signum)
            self.stop.set()

        old = {s: signal.signal(s, handler) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            yield
        finally:
            for s, h in old.items():
                signal.signal(s, h)

    def _take_slot(self, max_jobs: int | None) -> bool:
        with self._count_lock:
            if max_jobs is not None and self._leased >= max_jobs:
                return False
            self._leased += 1
            return True

    def _give_back_slot(self) -> None:
        with self._count_lock:
            self._leased -= 1

    def _log_pause(self, paused: bool) -> None:
        """Logs the start and the end of a pause once each, not at every poll."""
        with self._count_lock:
            if paused == self._paused:
                return
            self._paused = paused
        log.info("queue paused: no new jobs until it is resumed" if paused else "queue resumed")

    def _loop(self, orch: Any, q: SqliteQueue, i: int, once: bool, max_jobs: int | None) -> None:
        owner = f"{owner_name()}:{i}"
        while not self.stop.is_set():
            self._log_pause(q.paused())  # lease() gives nothing while paused: the thread polls
            if not self._take_slot(max_jobs):
                return
            job = q.lease(owner, ["stage"], self.cfg.lease_s)
            if job is None:
                self._give_back_slot()
                if once:
                    return
                self.stop.wait(self.cfg.poll_s)
                continue
            try:
                self.run_job(orch, q, job, owner)
            except Exception:  # never let one job kill the thread
                log.exception("job %s: worker error", job.id)
            if once:
                return

    # -- one job
    def run_job(self, orch: Any, q: SqliteQueue, job: Job, owner: str) -> StageResult | None:
        emit = orch.emit
        base = {"project": job.project, "subject": job.subject, "role": job.role, "job_id": job.id}
        emit(ev.JOB_LEASED, **base, attempt=job.attempts, owner=owner)
        done, lost = threading.Event(), threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(q, job.id, owner, done, lost), daemon=True)
        beat.start()

        def fence() -> bool:  # this run still holds the lease it took (same owner, same attempt)
            return not lost.is_set() and q.repo.holds(job.id, owner, job.attempts)

        try:
            try:
                project = orch.cfg.project(job.project)
                mgr = self._worktrees(orch)
                job = self._place(mgr, project, job)
                res = self._run_stage(orch, mgr, project, job, owner, fence)
                if mgr is not None and not lost.is_set():
                    self._after(orch, mgr, project, job, res, fence)  # raises only Outage
            except Outage as e:
                until = q.postpone(job.id, e.info, owner=owner)
                log.warning("paused until %s: %s", until.isoformat(timespec="minutes"), e)
                data = {"outage": e.info.kind, "reason": e.info.reason, "until": until.isoformat()}
                emit(ev.FACTORY_PAUSED, **base, **data)
                return None
            except Exception as e:
                log.exception("stage job %s crashed", job.id)
                err = f"{type(e).__name__}: {e}"
                q.fail(job.id, err, retry=True, owner=owner)
                emit(ev.JOB_FAILED, **base, error=err[:500])
                return None
        finally:
            done.set()
            beat.join()
        if lost.is_set() or not q.complete(job.id, owner=owner):
            emit(JOB_LEASE_LOST, **base, status=res.status)
            return res
        emit(ev.JOB_DONE, **base, status=res.status, next_role=res.next_role)
        return res

    def _run_stage(
        self,
        orch: Any,
        mgr: WorktreeManager | None,
        project: ProjectRef,
        job: Job,
        owner: str,
        fence: Callable[[], bool],
    ) -> StageResult:
        q: SqliteQueue = orch.s.queue
        if mgr is None or not FEATURE_RE.match(job.subject):
            with q.staged(job, owner):  # the jobs this stage enqueues land together, keyed by this job
                res: StageResult = orch.run_stage(job)
            if mgr is not None and TASK_RE.match(
                job.subject
            ):  # the task head moves with each generation's work
                self._commit(orch, mgr, project, job, fence)
            return res
        with mgr.lock(project, job.subject):  # feature stages, task forks and merges never overlap
            mgr.abort_interrupted(mgr.path(project, job.subject))  # never run on (or commit) a half merge
            with q.staged(job, owner):  # fan-out: every dev job of the batch appears in one transaction
                res = orch.run_stage(job)
            self._commit(orch, mgr, project, job, fence)  # the spec/plan becomes part of what tasks fork from
            return res

    @staticmethod
    def _commit(
        orch: Any, mgr: WorktreeManager, project: ProjectRef, job: Job, fence: Callable[[], bool]
    ) -> None:
        """Factory commit of the stage's output in its worktree, only while this run holds its lease (a
        cancelled or expired job commits nothing). A failure is reported; the work stays uncommitted, so the
        task counts as unmerged (dirty) and forks/merges fail closed."""
        if not fence():
            log.warning("job %s lost its lease: its output in %s is not committed", job.id, job.subject)
            return
        try:
            mgr.git.commit_all(
                mgr.path(project, job.subject), commit_message(job.subject, f"{job.role} output")
            )
        except Exception as e:
            log.exception("commit of %s worktree failed", job.subject)
            err = f"{type(e).__name__}: {e}"[:500]
            orch.emit(
                WORKTREE_COMMIT_FAILED,
                project=job.project,
                subject=job.subject,
                role=job.role,
                job_id=job.id,
                error=err,
            )

    def _heartbeat(
        self, q: SqliteQueue, job_id: str, owner: str, done: threading.Event, lost: threading.Event
    ) -> None:
        while not done.wait(self.cfg.heartbeat_s):
            try:
                if not q.heartbeat(job_id, owner, self.cfg.lease_s):
                    log.warning("job %s: lease lost by %s", job_id, owner)
                    lost.set()
                    return
            except Exception:
                log.exception("job %s: heartbeat failed", job_id)

    def _worktrees(self, orch: Any) -> WorktreeManager | None:
        if not self.cfg.worktrees:
            return None
        return WorktreeManager(orch.s.git, orch.s.proc, self.root)

    @staticmethod
    def _place(mgr: WorktreeManager | None, project: ProjectRef, job: Job) -> Job:
        """Feature/task subjects run in their own worktree (a payload worktree is replaced). `base` (the
        verify diff base) is a task's own fork point; a base carried from another subject is dropped."""
        if mgr is None or not (FEATURE_RE.match(job.subject) or TASK_RE.match(job.subject)):
            return job
        feature = feature_of(job.subject)
        assert feature is not None
        payload = dict(job.payload)
        with mgr.lock(project, feature):  # serialises creation of the shared feature worktree / task forks
            wt = mgr.ensure(project, job.subject)
            same_place = payload.get("worktree") == str(wt) and "base" in payload
            if TASK_RE.match(job.subject) and not same_place:
                payload["base"] = mgr.fork_point(project, job.subject)
            elif not same_place:
                payload.pop("base", None)
        payload["worktree"] = str(wt)
        return job.model_copy(update={"payload": payload})

    def _after(
        self,
        orch: Any,
        mgr: WorktreeManager,
        project: ProjectRef,
        job: Job,
        res: StageResult,
        fence: Callable[[], bool],
    ) -> None:
        """qa `done` on a task (routed to pm) → merge it into the feature. The pm join is held by the queue
        until every task is merged, so a failure here only needs a human, not a cancel."""
        if not (
            job.role == "qa"
            and TASK_RE.match(job.subject)
            and res.status == "routed"
            and res.next_role == "pm"
        ):
            return
        feature = feature_of(job.subject)
        assert feature is not None
        data = {"project": job.project, "subject": job.subject, "role": job.role, "job_id": job.id}
        q: SqliteQueue = orch.s.queue
        recorded = q.repo.merge_record(
            job.project, job.subject
        )  # stands only while the task head is unchanged
        try:
            mq = MergeQueue(
                orch.s.git,
                orch.s.proc,
                orch.s.sandbox,
                mgr,
                verifier=plugin_verifier(orch.cfg, orch.s.sandbox, orch.s.proc),
                fallback_verify=self.cfg.merge_verify,
            )
            out = mq.merge_task(project, job.subject, recorded, fence=fence)
            if out.reason == "fenced":  # the lease is gone: whoever holds the job now merges
                log.warning("merge of %s skipped: %s", job.subject, out.detail)
                return
            if out.ok and not out.already:
                assert out.sha is not None
                now = orch.s.clock.now()
                q.repo.record_merge(job.project, feature, job.subject, out.sha, now, task_head=out.task_head)
                orch.emit(TASK_MERGED, **data, task=job.subject, feature=feature, sha=out.sha)
        except Outage:  # the merge was not checked: qa runs again and merges then
            raise
        except Exception as e:
            log.exception("merge of %s failed", job.subject)
            out = MergeOutcome(False, reason="error", detail=f"{type(e).__name__}: {e}"[:1000])
        else:
            if out.ok:
                try:  # the merge is recorded: a failed cleanup is only logged
                    mgr.remove(project, job.subject)
                except Exception:
                    log.exception("removing the worktree of merged task %s failed", job.subject)
                return
        merge = {"task": job.subject, "feature": feature}
        orch.emit(MERGE_FAILED, **data, **merge, reason=out.reason, detail=out.detail, route="human")
        why = f"merge of {job.subject} into {feature} failed ({out.reason}): {out.detail[:300]}"
        orch.emit(ev.ESCALATED, **data, cause="merge", reason=why)
