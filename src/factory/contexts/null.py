"""NullContext: native packs, handoffs, findings and routing without ctxkit (docs/build/core.md)."""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from factory.handoff import est_tokens, note_text, qualify, validate_native
from factory.models import (
    FEATURE_RE,
    GATE_ROLES,
    HUMAN,
    SYSTEM,
    Finding,
    Handoff,
    Pack,
    ProjectRef,
    feature_of,
)
from factory.ports import Clock, HandoffError
from factory.routing import APPROVING, FINISH, NEEDS_HUMAN, allowed_statuses, target
from factory.store.context import ContextRepo

log = logging.getLogger(__name__)

ESCALATE_ROUNDS = 2
SEV_ORDER = ("blocker", "major", "minor", "nit")
ESCALATE_SEVS = frozenset({"blocker", "major"})
# (from_role, status) -> effective task status (ctxkit EFFECTIVE)
EFFECTIVE = {
    ("dev", "ready_for_review"): "review",
    ("dev", "blocked"): "blocked",
    ("gate_code", "approved"): "qa",
    ("gate_code", "changes_requested"): "doing",
    ("qa", "done"): "done",
    ("qa", "qa_failed"): "doing",
    (SYSTEM, "verify_failed"): "doing",
}
DETERMINISTIC_SOURCES = frozenset({"verify", "anticheat"})


def card_text(task: str, card: Mapping[str, Any], docs: list[str]) -> str:
    """The task's scope as pack text. No task file holds it: it is a card in a handoff, or (features that
    went through `tech`) a section of the plan, one of `docs`."""
    lines = [f"## Your task: {task}" + (f" — {card['title']}" if card.get("title") else "")]
    for key, label in (
        ("acs", "Acceptance criteria (full text in the feature spec)"),
        ("code", "Files it touches"),
        ("after", "Runs after"),
        ("labels", "Labels"),
    ):
        if card.get(key):
            lines.append(f"- {label}: {', '.join(card[key])}")
    if docs:
        lines.append(
            f"- {'Spec and plan' if card else 'Scope, files and ACs: read the task in'}: {', '.join(docs)}"
        )
    lines.append("- Other tasks of the feature are not in scope.")
    return "\n".join(lines) + "\n"


class NullContext:
    def __init__(self, repo: ContextRepo, clock: Clock, *, pack_budget_tokens: int = 6000) -> None:
        self.repo = repo
        self.clock = clock
        self.budget = pack_budget_tokens

    # -- pack
    def pack(
        self, project: ProjectRef, worktree: Path, role: str, subject: str, payload: Mapping[str, Any]
    ) -> Pack:
        parts: list[str] = []
        docs = self._task_docs(project.name, subject)
        if (card := self.task_meta(project, worktree, subject)) or docs:
            parts.append(card_text(subject, card, docs))
        last = self.latest_handoff(project, worktree, subject)
        feat = feature_of(subject)
        if last is None and feat and feat != subject:
            last = self.latest_handoff(project, worktree, feat)
        if last is not None:
            parts.append(f"## Latest handoff ({last.id})\n```yaml\n{note_text(last)}```\n")
        open_f = [  # verify/anticheat findings travel in `notes`, as with every provider
            f
            for f in self.findings(project, worktree, subject)
            if f.state != "closed" and f.source not in DETERMINISTIC_SOURCES
        ]
        if open_f:
            lines = [
                f"- {f.id} [{f.sev}] {f.ref or ''} {f.msg} (state {f.state}, rounds {f.rounds})"
                for f in open_f
            ]
            parts.append("## Open findings\n" + "\n".join(lines) + "\n")
        mandatory = "\n".join(parts)
        used = est_tokens(mandatory)
        overflow = used > self.budget
        for rel in payload.get("files") or []:
            if overflow or used >= self.budget:
                break
            text = self._read(worktree, str(rel))
            if text is None:
                continue
            room = (self.budget - used) * 4
            if len(text) > room:
                text = text[:room] + "\n…[truncated]\n"
            block = f"## File {rel}\n```\n{text}\n```\n"
            parts.append(block)
            used += est_tokens(block)
        body = "\n".join(parts)
        return Pack(
            text=body,
            tokens=est_tokens(body),
            hash=hashlib.sha256(body.encode()).hexdigest()[:16],
            overflow=overflow,
            push=True,
            notes=self.verify_notes(project.name, subject),
        )

    @staticmethod
    def _read(worktree: Path, rel: str) -> str | None:
        root = worktree.resolve()
        p = (root / rel).resolve()
        if not p.is_relative_to(root) or not p.is_file():
            log.warning("pack: skipping %s (outside worktree or missing)", rel)
            return None
        return p.read_text(encoding="utf-8", errors="replace")

    # -- handoffs
    def statuses(self, role: str, subject: str) -> list[str]:
        return allowed_statuses(role, finish=bool(FEATURE_RE.match(subject)))

    def builds_whole_features(self) -> bool:
        return True

    def finishes(self, project: ProjectRef, worktree: Path, h: Handoff) -> bool:
        """A `pm` `done` that ends its feature. A repeated finding still wins: that one is an escalation."""
        return (
            (h.from_role, h.status) == FINISH
            and bool(FEATURE_RE.match(h.subject))
            and not h.open
            and not escalation_due(self.findings(project, worktree, h.subject))
        )

    def latest_handoff(self, project: ProjectRef, worktree: Path, subject: str) -> Handoff | None:
        hs = self.repo.handoffs(project.name, subject)
        return hs[-1] if hs else None

    def _reviewed_from(self, project: str, subject: str, role: str) -> str | None:
        for h in reversed(self.repo.handoffs(project, subject)):
            if h.to_role == role:
                return h.from_role
        return None

    def validate(self, project: ProjectRef, worktree: Path, h: Handoff) -> list[str]:
        errs = validate_native(h, reviewed_from=self._reviewed_from(project.name, h.subject, h.from_role))
        for fid in h.resolves:
            got = self.repo.finding(project.name, qualify(fid, h.subject))
            # a check finding may be closed already: the run's own green checks close it before this handoff
            if got is None or (got[0].state == "closed" and got[0].source not in DETERMINISTIC_SOURCES):
                errs.append(f"resolves: no open finding {fid}")
        for fid in h.closed:
            if self.repo.finding(project.name, qualify(fid, h.subject)) is None:
                errs.append(f"closed: unknown finding {fid}")
        if (h.from_role, h.status) == FINISH:
            errs += self._finish_errors(project.name, h)
        return errs

    def _finish_errors(self, project: str, h: Handoff) -> list[str]:
        """`pm` may say `done` only when the feature is complete, counting the tasks `h` itself names."""
        if not FEATURE_RE.match(h.subject):
            return ["done: only on a feature (FEAT-…)"]
        errs = ["done: open must be empty; questions need needs_human"] if h.open else []
        ids = self._task_ids(project, h.subject, h)
        if ids:
            statuses = {tid: self._task_status(project, tid) for tid in ids}
            left = [f"{tid} ({s})" for tid, s in statuses.items() if s != "done"]
            if left:
                errs.append(f"done: tasks not done: {', '.join(left)}")
        elif self._feature_status(project, h.subject) != "done":
            errs.append(f"done: qa has not accepted {h.subject}")
        return errs

    def submit_handoff(self, project: ProjectRef, worktree: Path, h: Handoff) -> Handoff:
        """Stores `h` and replays its findings. Returns it with id, created and the *stored* finding ids,
        sources and openers (qualified `closed`/`resolves` too), so events match the store."""
        errs = self.validate(project, worktree, h)
        if errs:
            raise HandoffError(errs)
        with self.repo.db.tx():  # number + insert in one write tx: parallel submits cannot collide
            n = self.repo.count_handoffs(project.name, h.subject) + 1
            h = h.model_copy(update={"id": f"H-{h.subject}-{n:02d}", "created": self.clock.now()})
            findings = self._apply(project.name, h)
            h = h.model_copy(
                update={
                    "findings": findings,
                    "closed": [qualify(x, h.subject) for x in h.closed],
                    "resolves": [qualify(x, h.subject) for x in h.resolves],
                }
            )
            self.repo.add_handoff(project.name, h)
        return h

    def _apply(self, project: str, h: Handoff) -> list[Finding]:
        now, subj = self.clock.now(), h.subject
        if h.from_role == SYSTEM:
            out = []
            for f in h.findings:
                prev = self.repo.finding(project, f.id)
                rounds = prev[0].rounds + 1 if prev and prev[0].state != "closed" else 0
                opener = f"{SYSTEM}:{h.to_role}"  # whose run failed the check
                f = f.model_copy(update={"state": "open", "rounds": rounds, "opened_by": opener})
                self.repo.put_finding(project, f, claim=None, now=now)
                out.append(f)
            return out
        if h.from_role in GATE_ROLES:
            return self._apply_gate(project, h, now)
        for x in h.resolves:
            got = self.repo.finding(project, qualify(x, subj))
            if got and got[0].state != "closed":
                self.repo.put_finding(
                    project, got[0].model_copy(update={"state": "claimed"}), claim=subj, now=now
                )
        return []

    def _apply_gate(self, project: str, h: Handoff, now: datetime) -> list[Finding]:
        """ctxkit replay semantics, plus: re-listing a not-closed id is another round of the same finding
        (never a reset); a new finding never overwrites an existing id; an approval closes only the open
        findings its own role opened."""
        subj, role = h.subject, h.from_role
        source = "qa" if role == "qa" else "gate"
        known = {f.id: (f, claim) for f, claim in self.repo.findings(project, subj)}
        closed = {qualify(x, subj) for x in h.closed}
        nums = [int(m.group(1)) for fid in known if (m := re.fullmatch(rf"{re.escape(subj)}\.F(\d+)", fid))]
        next_n = max(nums, default=0) + 1
        relisted: set[str] = set()
        out: list[Finding] = []
        for f in h.findings:
            fid = qualify(f.id, subj) if f.id else None
            prev = known.get(fid) if fid else None
            if fid and prev and prev[0].state != "closed" and fid not in closed:
                old = prev[0]
                sev = min(old.sev, f.sev, key=SEV_ORDER.index)
                upd = {"state": "open", "rounds": old.rounds + 1, "sev": sev}
                kept = old.model_copy(update=upd)
                self.repo.put_finding(project, kept, claim=None, now=now)
                relisted.add(fid)
                out.append(kept)
                continue
            if fid is None or prev is not None:  # no id, or the id belongs to a closed finding
                fid, next_n = f"{subj}.F{next_n}", next_n + 1
            new = f.model_copy(
                update={
                    "id": fid,
                    "subject": subj,
                    "state": "open",
                    "rounds": 0,
                    "source": source,
                    "opened_by": role,
                }
            )
            self.repo.put_finding(project, new, claim=None, now=now)
            out.append(new)
        approving = h.status in APPROVING
        for fid, (f, claim) in known.items():
            if fid in relisted or f.state == "closed":
                continue
            if fid in closed:
                self.repo.put_finding(project, f.model_copy(update={"state": "closed"}), claim=claim, now=now)
            elif f.state == "claimed" and claim == subj:
                upd2: dict[str, Any] = (
                    {"state": "closed"} if approving else {"state": "open", "rounds": f.rounds + 1}
                )
                self.repo.put_finding(project, f.model_copy(update=upd2), claim=claim, now=now)
            elif approving and f.opened_by == role:
                self.repo.put_finding(project, f.model_copy(update={"state": "closed"}), claim=claim, now=now)
        return out

    def verify_notes(self, project: str, subject: str) -> str:
        """Open verify/anticheat findings of `subject` as prompt text ('' when none)."""
        open_f = [
            f
            for f, _ in self.repo.findings(project, subject)
            if f.source in DETERMINISTIC_SOURCES and f.state != "closed"
        ]
        if not open_f:
            return ""
        lines = [f"- {f.id} [{f.sev}] {f.ref} {f.msg} (rounds {f.rounds})" for f in open_f]
        return "## Factory checks failed — fix these first\n" + "\n".join(lines) + "\n"

    def checks_passed(self, project: ProjectRef, worktree: Path, subject: str, role: str) -> None:
        """`role`'s run on `subject` passed every check: close verify/anticheat findings sent back to it."""
        now, opener = self.clock.now(), f"{SYSTEM}:{role}"
        for f, claim in self.repo.findings(project.name, subject):
            if f.source in DETERMINISTIC_SOURCES and f.state != "closed" and f.opened_by == opener:
                closed = f.model_copy(update={"state": "closed"})
                self.repo.put_finding(project.name, closed, claim=claim, now=now)

    def reset_rounds(self, project: ProjectRef, worktree: Path, subject: str) -> None:
        now = self.clock.now()
        for f, claim in self.repo.findings(project.name, subject):
            if f.state != "closed" and f.rounds:
                self.repo.put_finding(project.name, f.model_copy(update={"rounds": 0}), claim=claim, now=now)

    def route(self, project: ProjectRef, worktree: Path, h: Handoff) -> str:
        if h.status == NEEDS_HUMAN:
            return HUMAN
        if escalation_due(self.findings(project, worktree, h.subject)):
            return HUMAN
        if h.open:
            return HUMAN if h.from_role == "pm" else "pm"
        to = target(
            h.from_role,
            h.status,
            reviewed_from=self._reviewed_from(project.name, h.subject, h.from_role),
            same_role=h.to_role,
        )
        return to or HUMAN

    def findings(self, project: ProjectRef, worktree: Path, subject: str) -> list[Finding]:
        return [f for f, _ in self.repo.findings(project.name, subject)]

    def task_meta(self, project: ProjectRef, worktree: Path, task: str) -> dict[str, Any]:
        """The card from the newest pm/tech handoff on the feature that declares `task` in `tasks:`."""
        feature = feature_of(task)
        if feature is None or feature == task:
            return {}
        for h in reversed(self.repo.handoffs(project.name, feature)):
            for card in h.tasks:
                if card.id == task:
                    return card.meta()
        return {}

    def _task_docs(self, project: str, task: str) -> list[str]:
        """Documents the feature's authors cite (spec, plan), first cited first; [] for a feature."""
        feature = feature_of(task)
        if feature is None or feature == task:
            return []
        refs = (
            r.split("#")[0]
            for h in self.repo.handoffs(project, feature)
            if h.from_role in ("ba", "tech", "pm")
            for r in h.refs
        )
        return [r for r in dict.fromkeys(refs) if r.endswith(".md") and feature in r]

    def tasks(self, project: ProjectRef, worktree: Path, feature: str) -> dict[str, str]:
        ids = self._task_ids(project.name, feature)
        return {tid: self._task_status(project.name, tid) for tid in ids}

    def _task_ids(self, project: str, feature: str, extra: Handoff | None = None) -> list[str]:
        """Task ids named in the feature's handoffs (and in `extra`, one not stored yet), first seen first."""
        m = FEATURE_RE.match(feature)
        if not m:
            return []
        task_re = re.compile(rf"^T-{m.group(1)}-\d{{2,}}$")
        hs = self.repo.handoffs(project, feature) + ([extra] if extra else [])
        refs = (r for h in hs for r in [*h.refs, *(t.id for t in h.tasks)])
        return list(dict.fromkeys(r for r in refs if task_re.match(r)))

    def _task_status(self, project: str, task: str) -> str:
        return _effective(self.repo.handoffs(project, task)) or "todo"

    def _feature_status(self, project: str, feature: str) -> str | None:
        """Like a task's, but a failed check on a pm/ba/tech run says nothing about the built feature."""
        hs = self.repo.handoffs(project, feature)
        return _effective([h for h in hs if h.from_role != SYSTEM or h.to_role in ("dev", "qa")])


def _effective(handoffs: list[Handoff]) -> str | None:
    for h in reversed(handoffs):
        status = EFFECTIVE.get((h.from_role, h.status))
        if status:
            return status
    return None


def escalation_due(findings: list[Finding]) -> bool:
    return any(
        f.sev in ESCALATE_SEVS and f.rounds >= ESCALATE_ROUNDS and f.state != "closed" for f in findings
    )
