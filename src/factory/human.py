"""What a human does with the factory: submit a feature, read the inbox, answer or dismiss a request.

The CLI (and later the web API) only parse input and print; every rule lives here. An answer closes the
request and enqueues the next stage in one transaction, so a double click resumes the work once.
"""

from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from typing import Any

from factory import events as ev
from factory.config import ConfigError, FactoryConfig
from factory.ids import new_id
from factory.models import HUMAN, ROLES, Event, HumanRequest, Job, ProjectRef, feature_of
from factory.orchestrator import JOIN_KEY
from factory.review import read_text
from factory.routing import APPROVING
from factory.services import Services
from factory.store.human import READY_CAUSE, SPEC_CAUSE
from factory.system import GitError

log = logging.getLogger(__name__)

# resuming these without new information only loops
NEEDS_TEXT = frozenset({"needs_human", "rounds", SPEC_CAUSE, READY_CAUSE})
_FEAT_FILE = re.compile(r"^FEAT-(\d{3,})")


class HumanError(ValueError):
    """The action is not possible; the message is for the human. Raised as such for bad input."""


class NotFound(HumanError):
    """No such request, project or feature."""


class AlreadyClosed(HumanError):
    """Somebody decided the request first; `request` says how."""

    def __init__(self, request: HumanRequest) -> None:
        super().__init__(f"{request.id} is already closed")
        self.request = request


class KeyConflict(HumanError):
    """The submit key already stands for another project or text."""


class RepoUnreadable(HumanError):
    """Git cannot read the project's repository (the message names its path)."""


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


def _state(requests: list[HumanRequest], jobs: list[Job]) -> tuple[str, list[dict[str, Any]]]:
    """State of a feature and the stages behind it: the first that fits. `requests` (all, oldest first) and
    `jobs` (queued and leased) are those of the feature and its tasks. Run rows do not count: the one of a
    killed worker stays `running` for ever."""
    if waiting := [r for r in requests if r.state == "open"]:
        return "waiting", [
            {"subject": r.subject, "role": r.role, "request": r.id, "cause": r.cause} for r in waiting
        ]
    for state, job_state in (("running", "leased"), ("queued", "queued")):
        if found := [j for j in jobs if j.state == job_state]:
            return state, [
                {"subject": j.subject, "role": j.role, "request": None, "cause": None} for j in found
            ]
    newest = requests[-1] if requests else None
    if newest and newest.cause == READY_CAUSE and newest.state == "dismissed":
        return "finished", []
    return "stopped", []


class HumanService:
    def __init__(self, cfg: FactoryConfig, services: Services) -> None:
        self.cfg = cfg
        self.s = services
        self.repo = services.store.human

    # -- submit
    def projects(self) -> list[str]:
        return list(self.cfg.projects)

    def submit(self, project: str, request: str, *, by: str = "human", priority: int = 0) -> tuple[str, Job]:
        """Allocate the next FEAT id, keep the request text and enqueue the `ba` stage."""
        request = self._request_text(request)
        # git/files: read before the write transaction
        in_repo = self._top_in_repo(self._project(project).repo_path)
        with self.s.store.db.tx():
            return self._create(project, request, in_repo, by=by, priority=priority)

    def submit_once(self, project: str, request: str, *, key: str, by: str = "human") -> str:
        """`submit` that a client may repeat: the same key gives the same feature id and creates nothing."""
        request = self._request_text(request)
        repo = self._project(project).repo_path
        if fid := self._submitted(key, project, request):  # before git: a repeat works when git fails
            return fid
        in_repo = self._top_in_repo(repo)
        with self.s.store.db.tx():
            if fid := self._submitted(key, project, request):
                return fid
            fid, _ = self._create(project, request, in_repo, by=by)
            self.repo.add_submit_key(key, project, fid, now=self.s.clock.now())
        return fid

    def _request_text(self, request: str) -> str:
        if not (request := request.strip()):
            raise HumanError("the request is empty")
        return request

    def _submitted(self, key: str, project: str, request: str) -> str | None:
        found = self.repo.submit_key(key)
        if not found:
            return None
        if found[0] != project or self.repo.feature_request(*found) != request:
            raise KeyConflict("this submit key was already used for another project or text")
        return found[1]

    def _create(
        self, project: str, request: str, in_repo: int, *, by: str, priority: int = 0
    ) -> tuple[str, Job]:
        """Inside a transaction."""
        n = max(self.repo.top_feature_number(project), in_repo) + 1
        fid = f"FEAT-{n:03d}"
        self.repo.add_feature(project, fid, request, by=by, now=self.s.clock.now())
        key, payload = f"submit:{project}:{fid}", {"instructions": request}
        job = self._enqueue(project, fid, "ba", payload, key, priority)
        self._emit(ev.FEATURE_SUBMITTED, project, fid, job_id=job.id, by=by)
        return fid, job

    def _top_in_repo(self, repo: Path) -> int:
        """Highest FEAT number in the repo: `ctx/FEAT-*` branches and ctxkit docs in the checkout."""
        try:
            r = self.s.proc.run(
                ["git", "for-each-ref", "--format=%(refname)", "refs/heads/ctx/"], cwd=repo, timeout_s=60
            )
        except OSError as e:  # the repo directory is gone
            raise RepoUnreadable(f"cannot read the branches of {repo}: {e}") from e
        if r.exit_code != 0:
            raise RepoUnreadable(f"cannot read the branches of {repo}: {r.stderr.strip()[:300]}")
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
            if not found:
                raise NotFound(f"no request {ref!r}")
            raise HumanError(f"{ref!r} matches several requests")
        return found[0]

    def details(self, ref: str, *, with_files: bool = False) -> dict[str, Any]:
        """Everything needed to decide without opening a log. `with_files` adds `review`: the text of the
        files of a spec to approve (None for other requests)."""
        r = self.get(ref)
        project = self._project(r.project)
        wt = self._worktree(r)
        h = self.s.context.latest_handoff(project, wt, r.subject)
        findings = [f for f in self.s.context.findings(project, wt, r.subject) if f.state != "closed"]
        feature = feature_of(r.subject) or r.subject
        extra: dict[str, Any] = {"review": None} if with_files else {}
        if r.cause == SPEC_CAUSE:
            files, error = self._changed(r, wt)
            # the CLI shows absolute paths, and git's message in their place
            extra["to_review"] = [f"(git: {error})"] if error else [str(wt / f) for f in files or []]
            if with_files:
                extra["review"] = self._review(wt, files, error)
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
            "cost_usd": self._feature_cost(r.project, feature),
            "worktree": str(wt),
            **extra,
        }

    def _changed(self, r: HumanRequest, wt: Path) -> tuple[list[str] | None, GitError | None]:
        """Files the feature changed so far (the spec), relative to `wt`. None without a feature worktree."""
        project = self._project(r.project)
        if wt == project.repo_path:
            return None, None  # the feature worktree is gone (or was never made): nothing to compare
        try:
            return self.s.git.changed_files(wt, project.base_branch), None
        except GitError as e:
            return None, e

    def _review(self, wt: Path, files: list[str] | None, error: GitError | None) -> dict[str, Any]:
        if error:
            log.warning("cannot list the files to review in %s: %s", wt, error)
            return {"files": [], "error": "the files cannot be shown: git failed (see the log)"}
        if files is None:
            return {"files": [], "error": "the files cannot be shown: the feature worktree is gone"}
        out = []
        for path in files:
            text, reason = read_text(wt, path)
            out.append({"path": path, "text": text, "reason": reason})
        return {"files": out, "error": None}

    # -- features and factory state (each answer is read in one snapshot: a stage that moves on between two
    # queries would otherwise show up as `stopped`)
    def features(self, project: str) -> list[dict[str, Any]]:
        """Every feature seen in the project, highest number first, with its cost, state and stages."""
        self._project(project)
        with self.s.store.db.snapshot():
            requests = self._by_feature(self.repo.requests(state=None, project=project))
            jobs = self._by_feature(self._live(project))
            return [
                self._feature_entry(project, fid, requests.get(fid, []), jobs.get(fid, []))
                for fid in self.repo.seen_features(project)
            ]

    def feature(self, project: str, fid: str) -> dict[str, Any]:
        """One entry of `features` plus `runs` (the timeline) and `requests` (open and closed)."""
        self._project(project)
        with self.s.store.db.snapshot():
            if fid not in self.repo.seen_features(project):
                raise NotFound(f"no feature {fid!r} in project {project!r}")
            requests = self._by_feature(self.repo.requests(state=None, project=project)).get(fid, [])
            jobs = self._by_feature(self._live(project)).get(fid, [])
            return {
                **self._feature_entry(project, fid, requests, jobs),
                "runs": self._runs(project, fid),
                "requests": [r.model_dump(mode="json") for r in requests],
            }

    def state(self) -> dict[str, Any]:
        """Paused or not, the outage, the jobs and today's money (all null without the cost block)."""
        with self.s.store.db.snapshot():
            paused = getattr(self.s.queue, "paused", None)  # not in the port, like `hold`
            jobs = self._live()
            running = [j for j in jobs if j.state == "leased"]
            outage = self.outage()
            today = self.s.hooks.day_spend()
            return {
                "paused": bool(paused and paused()),
                "outage": {**outage, "until": outage["until"].isoformat()} if outage else None,
                "jobs": {"queued": len(jobs) - len(running), "running": len(running)},
                "running": [
                    {"project": j.project, "subject": j.subject, "role": j.role, "job": j.id} for j in running
                ],
                "today": today.model_dump() if today else {"day": None, "spent_usd": None, "limit_usd": None},
            }

    def pause(self) -> None:
        """No new job starts; running ones finish."""
        self._queue_control("pause")

    def resume(self) -> None:
        """Jobs start again; also ends the wait for a current outage."""
        self._queue_control("resume")

    def _queue_control(self, name: str) -> None:
        action = getattr(self.s.queue, name, None)  # not in the port, like `hold`
        if action is None:
            raise HumanError(f"this queue cannot {name}: set `queue.kind: sqlite`")
        action()

    def _live(self, project: str | None = None) -> list[Job]:
        """Queued and running stored jobs."""
        live = getattr(self.s.queue, "live", None)  # not in the port, like `hold`
        return live(project) if live else []

    @staticmethod
    def _by_feature[T: (HumanRequest, Job)](items: list[T]) -> dict[str, list[T]]:
        """Items of a feature and its tasks under the feature id, order kept."""
        out: dict[str, list[T]] = {}
        for item in items:
            if fid := feature_of(item.subject):
                out.setdefault(fid, []).append(item)
        return out

    def _feature_entry(
        self, project: str, fid: str, requests: list[HumanRequest], jobs: list[Job]
    ) -> dict[str, Any]:
        state, stages = _state(requests, jobs)
        return {
            "feature": fid,
            "request": self.repo.feature_request(project, fid),
            "cost_usd": self._feature_cost(project, fid),
            "state": state,
            "stages": stages,
        }

    def _feature_cost(self, project: str, feature: str) -> float:
        return round(self.s.store.runs.feature_cost(project, feature), 4)

    def _runs(self, project: str, fid: str) -> list[dict[str, Any]]:
        # the last accepted handoff of a run wins: a system handoff may come before its own
        accepted = self.s.store.events.subject_tree(project, fid, [ev.HANDOFF_ACCEPTED])
        status = {e.run_id: e.data.get("status") for e in accepted if e.run_id}
        out = []
        for run in self.s.store.runs.feature_runs(project, fid):
            finished = run["finished_at"]
            out.append(
                {
                    "subject": run["subject"],
                    "role": run["role"],
                    "model": run["model_used"] or run["model"],
                    "start": run["started_at"],
                    "end": finished,
                    "status": run["status"],
                    "handoff_status": status.get(run["id"]),
                    "cost_usd": run["cost_usd"] if finished else None,
                }
            )
        return out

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
        r, text = self._open(ref), text.strip()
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
                raise AlreadyClosed(self.get(r.id))
            if add_budget is not None:
                level, key, day = self._budget_level(r)
                self.repo.grant(level, key, day, add_budget, request_id=r.id, now=now)
            self.s.context.reset_rounds(self._project(r.project), self._worktree(r), r.subject)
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
        r = self._open(ref)
        if r.cause != SPEC_CAUSE:
            raise HumanError(f"{r.id} is not a spec to approve ({r.cause}): use answer or dismiss")
        payload = self._payload(r, same_role=r.role == "pm")
        with self.s.store.db.tx():
            if not self.repo.close(r.id, "approved", answer=note.strip(), by=by, now=self.s.clock.now()):
                raise AlreadyClosed(self.get(r.id))
            job = self._enqueue(r.project, r.subject, "pm", payload, f"human:{r.id}")
            self.repo.set_next_job(r.id, job.id)
            self._emit(ev.HUMAN_APPROVED, r.project, r.subject, role="pm", job_id=job.id, request=r.id, by=by)
        return job

    def dismiss(self, ref: str, note: str = "", *, by: str = "human") -> None:
        """Close the request without running anything (solved by hand, or abandoned)."""
        r = self._open(ref)
        with self.s.store.db.tx():
            if not self.repo.close(r.id, "dismissed", answer=note.strip(), by=by, now=self.s.clock.now()):
                raise AlreadyClosed(self.get(r.id))
            self._emit(ev.HUMAN_DISMISSED, r.project, r.subject, request=r.id, cause=r.cause, by=by)

    # -- helpers
    def _project(self, name: str) -> ProjectRef:
        try:
            return self.cfg.project(name)
        except ConfigError as e:
            raise NotFound(str(e)) from e

    def _open(self, ref: str) -> HumanRequest:
        """The request to decide. Checked before anything else, so the loser of a race learns it lost."""
        r = self.get(ref)
        if r.state != "open":
            raise AlreadyClosed(r)
        return r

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
        return wt if wt and wt.is_dir() else self._project(r.project).repo_path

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
