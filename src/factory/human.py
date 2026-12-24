"""What a human does with the factory: submit a feature, read the inbox, answer or dismiss a request.

The CLI (and later the web API) only parse input and print; every rule lives here. An answer closes the
request and enqueues the next stage in one transaction, so a double click resumes the work once.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from factory import events as ev
from factory.config import FactoryConfig
from factory.ids import new_id
from factory.models import HUMAN, ROLES, Event, HumanRequest, Job, feature_of
from factory.orchestrator import JOIN_KEY
from factory.routing import APPROVING
from factory.services import Services
from factory.store.human import READY_CAUSE, SPEC_CAUSE
from factory.system import GitError

# resuming these without new information only loops
NEEDS_TEXT = frozenset({"needs_human", "rounds", SPEC_CAUSE, READY_CAUSE})
_FEAT_FILE = re.compile(r"^FEAT-(\d{3,})")


class HumanError(ValueError):
    """The action is not possible; the message is for the human."""


def resume_role(r: HumanRequest) -> str | None:
    """Who continues after an answer: the stage that stopped, except after `rounds`, where the stopped stage
    did its job and the work goes on to whoever its handoff names."""
    if r.cause == SPEC_CAUSE:
        return "ba"  # an answer (not an approval) asks for a changed spec
    if r.cause != "rounds" or r.data.get("status") in APPROVING:
        return r.role  # an approval may fan out: re-running the gate is the safe way to do that
    if r.data.get("questions") and r.role != "pm":
        return "pm"
    to = r.data.get("to")
    return to if to in ROLES and to != HUMAN else r.role


class HumanService:
    def __init__(self, cfg: FactoryConfig, services: Services) -> None:
        self.cfg = cfg
        self.s = services
        self.repo = services.store.human

    # -- submit
    def submit(self, project: str, request: str, *, by: str = "human", priority: int = 0) -> tuple[str, Job]:
        """Allocate the next FEAT id, keep the request text and enqueue the `ba` stage."""
        request = request.strip()
        if not request:
            raise HumanError("the request is empty")
        ref = self.cfg.project(project)
        in_repo = self._top_in_repo(ref.repo_path)  # git/files: read before the write transaction
        with self.s.store.db.tx():
            n = max(self.repo.top_feature_number(project), in_repo) + 1
            fid = f"FEAT-{n:03d}"
            now = self.s.clock.now()
            self.repo.add_feature(project, fid, request, by=by, now=now)
            key, payload = f"submit:{project}:{fid}", {"instructions": request}
            job = self._enqueue(project, fid, "ba", payload, key, priority)
            self._emit(ev.FEATURE_SUBMITTED, project, fid, job_id=job.id, by=by)
        return fid, job

    def _top_in_repo(self, repo: Path) -> int:
        """Highest FEAT number in the repo: `ctx/FEAT-*` branches and ctxkit docs in the checkout."""
        r = self.s.proc.run(
            ["git", "for-each-ref", "--format=%(refname)", "refs/heads/ctx/"], cwd=repo, timeout_s=60
        )
        if r.exit_code != 0:
            raise HumanError(f"cannot read the branches of {repo}: {r.stderr.strip()[:300]}")
        names = [line.rsplit("/", 1)[-1] for line in r.stdout.splitlines()]
        names += [p.name for p in (repo / ".ctx" / "product").glob("FEAT-*.md")]
        return max((int(m.group(1)) for n in names if (m := _FEAT_FILE.match(n))), default=0)

    # -- inbox
    def inbox(self, project: str | None = None) -> list[HumanRequest]:
        return self.repo.requests(project=project)

    def outage(self) -> dict[str, Any] | None:
        """The outage the factory waits out now ({until, kind, reason}); it goes on by itself."""
        hold = getattr(self.s.queue, "hold", None)  # not in the port: only a durable queue outlives a worker
        return hold() if hold else None

    def get(self, ref: str) -> HumanRequest:
        found = self.repo.find(ref)
        if len(found) != 1:
            raise HumanError(f"no request {ref!r}" if not found else f"{ref!r} matches several requests")
        return found[0]

    def details(self, ref: str) -> dict[str, Any]:
        """Everything needed to decide without opening a log."""
        r = self.get(ref)
        project = self.cfg.project(r.project)
        wt = self._worktree(r)
        h = self.s.context.latest_handoff(project, wt, r.subject)
        findings = [f for f in self.s.context.findings(project, wt, r.subject) if f.state != "closed"]
        feature = feature_of(r.subject) or r.subject
        return {
            "request": r.model_dump(mode="json"),
            "resumes": resume_role(r),
            "feature_request": self.repo.feature_request(r.project, feature),
            "handoff": h.to_note() if h else None,
            "findings": [
                f.model_dump(mode="json", include={"id", "sev", "ref", "at", "msg", "rounds"})
                for f in findings
            ],
            "answers": [
                {"subject": a.subject, "questions": a.questions, "answer": a.answer}
                for a in self.repo.answers(r.project, r.subject)
            ],
            "cost_usd": round(self.s.store.runs.feature_cost(r.project, feature), 4),
            "worktree": str(wt),
            **({"to_review": self._to_review(r, wt)} if r.cause == SPEC_CAUSE else {}),
        }

    def _to_review(self, r: HumanRequest, wt: Path) -> list[str]:
        """Files the feature changed so far: the spec, by absolute path."""
        project = self.cfg.project(r.project)
        if wt == project.repo_path:
            return []  # the feature worktree is gone (or was never made): nothing to compare
        try:
            return [str(wt / f) for f in self.s.git.changed_files(wt, project.base_branch)]
        except GitError as e:
            return [f"(git: {e})"]

    # -- answer / dismiss
    def answer(
        self,
        ref: str,
        text: str = "",
        *,
        by: str = "human",
        role: str | None = None,
        add_budget: float | None = None,
    ) -> Job:
        """Close the request and resume the work. The text reaches every later stage of the subject (and, on a
        feature, of its tasks) through the prompt."""
        r, text = self.get(ref), text.strip()
        if r.cause in NEEDS_TEXT and not text:
            raise HumanError(f"{r.cause}: write an answer; without new information the agents stop again")
        to = role or resume_role(r)
        if to not in ROLES:
            raise HumanError(f"unknown role {to!r} (one of {', '.join(sorted(ROLES))})")
        if add_budget is not None and not (math.isfinite(add_budget) and add_budget > 0):
            raise HumanError("the extra budget must be a positive amount")
        payload = self._payload(r, same_role=to == r.role)
        now = self.s.clock.now()
        with self.s.store.db.tx():
            if not self.repo.close(r.id, "answered", answer=text, by=by, now=now):
                raise HumanError(f"{r.id} is already closed")
            if add_budget is not None:
                level, key, day = self._budget_level(r)
                self.repo.grant(level, key, day, add_budget, request_id=r.id, now=now)
            self.s.context.reset_rounds(self.cfg.project(r.project), self._worktree(r), r.subject)
            job = self._enqueue(r.project, r.subject, to, payload, f"human:{r.id}")
            self.repo.set_next_job(r.id, job.id)
            self._emit(
                ev.HUMAN_ANSWERED,
                r.project,
                r.subject,
                role=to,
                job_id=job.id,
                request=r.id,
                cause=r.cause,
                by=by,
                add_budget=add_budget,
            )
        return job

    def approve(self, ref: str, note: str = "", *, by: str = "human") -> Job:
        """Approve a spec: `pm` goes on. A note reaches every later stage, like an answer."""
        r = self.get(ref)
        if r.cause != SPEC_CAUSE:
            raise HumanError(f"{r.id} is not a spec to approve ({r.cause}): use answer or dismiss")
        payload = self._payload(r, same_role=r.role == "pm")
        with self.s.store.db.tx():
            if not self.repo.close(r.id, "approved", answer=note.strip(), by=by, now=self.s.clock.now()):
                raise HumanError(f"{r.id} is already closed")
            job = self._enqueue(r.project, r.subject, "pm", payload, f"human:{r.id}")
            self.repo.set_next_job(r.id, job.id)
            self._emit(ev.HUMAN_APPROVED, r.project, r.subject, role="pm", job_id=job.id, request=r.id, by=by)
        return job

    def dismiss(self, ref: str, note: str = "", *, by: str = "human") -> None:
        """Close the request without running anything (solved by hand, or abandoned)."""
        r = self.get(ref)
        with self.s.store.db.tx():
            if not self.repo.close(r.id, "dismissed", answer=note.strip(), by=by, now=self.s.clock.now()):
                raise HumanError(f"{r.id} is already closed")
            self._emit(ev.HUMAN_DISMISSED, r.project, r.subject, request=r.id, cause=r.cause, by=by)

    # -- helpers
    def _job(self, r: HumanRequest) -> Job | None:
        get = getattr(self.s.queue, "get", None)  # not in the port: a stage run by hand has no stored job
        try:
            job = get(r.job_id) if get and r.job_id else None
        except KeyError:
            return None
        return job if isinstance(job, Job) else None

    def _payload(self, r: HumanRequest, *, same_role: bool) -> dict[str, Any]:
        """The stopped job's payload (worktree, base, protected, labels, …) without its one-stage parts."""
        job = self._job(r)
        payload = dict(job.payload) if job else {}
        payload.pop("check_notes", None)
        if not same_role:
            payload.pop("instructions", None)
        started = self.s.store.events.list(kind=ev.FEATURE_DONE, project=r.project, subject=r.subject)
        if not same_role or any(e.job_id == r.job_id for e in started):  # `feature.done` once per join
            payload.pop(JOIN_KEY, None)
        return payload

    def _worktree(self, r: HumanRequest) -> Path:
        job = self._job(r)
        wt = Path(str(job.payload["worktree"])) if job and job.payload.get("worktree") else None
        return wt if wt and wt.is_dir() else self.cfg.project(r.project).repo_path

    def _budget_level(self, r: HumanRequest) -> tuple[str, str, str]:
        """The level that denied the run, else the feature's."""
        if r.run_id:
            for e in self.s.store.events.list(kind=ev.BUDGET_EXCEEDED, run_id=r.run_id):
                return str(e.data["level"]), str(e.data["key"]), str(e.data.get("day") or "")
        return "feature", f"{r.project}/{feature_of(r.subject) or r.subject}", ""

    def _enqueue(
        self, project: str, subject: str, role: str, payload: dict[str, Any], key: str, priority: int = 0
    ) -> Job:
        job = self.s.queue.enqueue(
            Job(
                id=new_id("J", self.s.clock.now()),
                project=project,
                subject=subject,
                role=role,
                payload=payload,
                priority=priority,
                idempotency_key=key,
            )
        )
        self._emit(ev.JOB_ENQUEUED, project, subject, role=role, job_id=job.id, key=key)
        return job

    def _emit(
        self,
        kind: str,
        project: str,
        subject: str,
        *,
        role: str | None = None,
        job_id: str | None = None,
        **data: Any,
    ) -> None:
        now = self.s.clock.now()
        self.s.events.emit(
            Event(
                id=new_id("E", now),
                ts=now,
                kind=kind,
                project=project,
                subject=subject,
                role=role,
                job_id=job_id,
                data=data,
            )
        )
