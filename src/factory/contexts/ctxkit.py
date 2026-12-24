"""CtxkitContext: delegates packs, handoffs, findings and routing to ctxkit 0.3 (imported lazily).

System `verify_failed` handoffs and their verify/anticheat findings are not ctxkit roles, so they are kept
natively (NullContext over the factory store) and merged into findings/routing.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from factory.contexts.null import NullContext, escalation_due
from factory.handoff import handoff_from_dict, qualify
from factory.models import FEATURE_RE, HUMAN, SYSTEM, Finding, Handoff, Pack, ProjectRef, TaskCard, feature_of
from factory.ports import HandoffError
from factory.routing import allowed_statuses

HOOK_MARK = "hook session-start"
# dontAsk denies tools outside --allowedTools; agents need ctx_get/ctx_find/ctx_handoff (MCP server ctxkit)
CTXKIT_TOOLS = ("mcp__ctxkit",)
CARD_ROLES = ("pm", "tech")  # roles whose handoffs may declare task cards


def ctxkit_hooks_installed(worktree: Path) -> bool:
    """True when ctxkit's SessionStart hook pushes the pack itself."""
    p = worktree / ".claude" / "settings.json"
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return False
    return "ctxkit" in text and HOOK_MARK in text


class CtxkitContext:
    def __init__(self, native: NullContext) -> None:
        import ctxkit  # lazy: optional dependency

        self._ctxkit = ctxkit
        self.native = native
        self._open: dict[Path, Any] = {}

    def _proj(self, worktree: Path) -> Any:
        key = worktree.resolve()
        if key not in self._open:
            self._open[key] = self._ctxkit.Project.open(key)
        return self._open[key]

    def pack(
        self, project: ProjectRef, worktree: Path, role: str, subject: str, payload: Mapping[str, Any]
    ) -> Pack:
        proj = self._proj(worktree)
        # ba gets the request as the search query (ctxkit: subject_kind any). A feature the BA has not
        # written yet is unknown to ctxkit: pack without a subject; the SessionStart hook cannot build that
        # pack either, so it is pushed in the prompt.
        q = str(payload.get("instructions") or "")[:2000] or None if role == "ba" else None
        fresh_feature = False
        try:
            pk = proj.pack(role, subject, q=q)
        except Exception as e:
            if role != "ba" or type(e).__name__ != "PackError" or "unknown" not in str(e):
                raise
            pk = proj.pack(role, None, q=q)
            fresh_feature = True
        env = {"CTX_ROLE": role, "CTX_SUBJECT": subject}
        if payload.get("base"):
            env["CTX_BASE"] = str(payload["base"])
        return Pack(
            text=pk.text,
            tokens=int(pk.tokens),
            hash=str(pk.hash),
            overflow=bool(pk.overflow),
            push=fresh_feature or not ctxkit_hooks_installed(worktree),
            env=env,
            notes=self.native.verify_notes(project.name, subject),
            allowed_tools=CTXKIT_TOOLS,
        )

    def statuses(self, role: str, subject: str) -> list[str]:
        return allowed_statuses(role)  # ctxkit's contract decides; it has no pm `done`

    def builds_whole_features(self) -> bool:
        return False  # ctxkit has dev/gate_code packs for tasks only

    def finishes(self, project: ProjectRef, worktree: Path, h: Handoff) -> bool:
        return False  # ctxkit has no pm `done`

    def latest_handoff(self, project: ProjectRef, worktree: Path, subject: str) -> Handoff | None:
        notes = self._proj(worktree).handoffs.notes(subject)
        if not notes:
            return None
        h, _errs = handoff_from_dict(notes[-1])
        if h is None:
            return None
        ids = [qualify(f.id, subject) if f.id else "" for f in h.findings]
        return _finalize(h.model_copy(update={"id": notes[-1].get("id")}), ids)

    def validate(self, project: ProjectRef, worktree: Path, h: Handoff) -> list[str]:
        if h.from_role == SYSTEM:
            return self.native.validate(project, worktree, h)
        proj = self._proj(worktree)
        errs = list(proj.validate_handoff(h.to_note()))
        if h.to_role == "dev" and FEATURE_RE.match(h.subject):
            tasks = h.tasks or proj.tasks_of_feature(h.subject) or self._declared_cards(proj, h.subject)
            if not tasks:
                errs.append(f"{h.subject} has no tasks and dev works on tasks only: at least one is needed")
        return errs

    def submit_handoff(self, project: ProjectRef, worktree: Path, h: Handoff) -> Handoff:
        if h.from_role == SYSTEM:
            return self.native.submit_handoff(project, worktree, h)
        res = self._proj(worktree).handoff(h.to_note())
        if not res.ok:
            raise HandoffError(list(res.errors))
        h = h.model_copy(update={"id": res.id, "created": self.native.clock.now()})
        return _finalize(h, list(res.finding_ids))  # ctxkit numbers findings itself

    def checks_passed(self, project: ProjectRef, worktree: Path, subject: str, role: str) -> None:
        self.native.checks_passed(project, worktree, subject, role)

    def reset_rounds(self, project: ProjectRef, worktree: Path, subject: str) -> None:
        proj = self._proj(worktree)
        if not hasattr(proj, "reset_rounds"):
            raise RuntimeError("this ctxkit has no Project.reset_rounds: update ctxkit")
        proj.reset_rounds(subject)
        self.native.reset_rounds(project, worktree, subject)

    def route(self, project: ProjectRef, worktree: Path, h: Handoff) -> str:
        if h.from_role == SYSTEM:
            return self.native.route(project, worktree, h)
        if escalation_due(self.native.findings(project, worktree, h.subject)):
            return HUMAN
        return str(self._proj(worktree).route(h.to_note()))

    def findings(self, project: ProjectRef, worktree: Path, subject: str) -> list[Finding]:
        out = [
            Finding(
                id=f.id,
                subject=subject,
                sev=f.sev,
                ref=f.ref or "",
                at=f.at,
                msg=f.msg,
                state=f.state,
                rounds=f.rounds,
            )
            for f in self._proj(worktree).findings(subject)
        ]
        return out + self.native.findings(project, worktree, subject)

    def task_meta(self, project: ProjectRef, worktree: Path, task: str) -> dict[str, Any]:
        """ctxkit's card meta; `after`/`labels` (no ctxkit meta keys) come from the pm/tech handoff card."""
        proj = self._proj(worktree)
        meta = proj.task_meta(task)
        out = dict(meta) if isinstance(meta, dict) else {}
        feature = feature_of(task)
        if feature and feature != task:
            card = self._declared_cards(proj, feature).get(task)
            if card is not None:
                out = {**card.meta(), **out}
        return out

    def tasks(self, project: ProjectRef, worktree: Path, feature: str) -> dict[str, str]:
        proj = self._proj(worktree)
        self._materialize_cards(proj, feature)
        # ctxkit 0.4: TaskInfo(id, path, status=effective, fm_status=frontmatter)
        return {t.id: t.status or t.fm_status or "todo" for t in proj.tasks_of_feature(feature)}

    def _declared_cards(self, proj: Any, feature: str) -> dict[str, TaskCard]:
        """Task cards declared in the feature's pm/tech handoffs (`tasks:`), newest card per id."""
        cards: dict[str, TaskCard] = {}
        for note in proj.handoffs.notes(feature):
            if note.get("from") not in CARD_ROLES:
                continue
            h, _errs = handoff_from_dict(note)
            for card in h.tasks if h is not None else []:
                cards[card.id] = card
        return cards

    def _materialize_cards(self, proj: Any, feature: str) -> None:
        """A pm/tech agent may declare its tasks in the handoff instead of writing ctxkit task files; ctxkit
        packs and fan-out need the files. Missing ones are created (in id order) in the feature worktree,
        which is committed before any task forks from it."""
        cards = self._declared_cards(proj, feature)
        known = {t.id for t in proj.tasks_of_feature(feature)}
        for tid in sorted(set(cards) - known):
            card = cards[tid]
            acs = [a if "." in a else f"{feature}.{a}" for a in card.acs]
            meta: dict[str, Any] = {"title": card.title or tid, "acs": acs, "code": list(card.code)}
            goal = f"## Goal\n{card.title or tid}\n"
            res = proj.write("pm", "create", f"task:{feature}", text=goal, meta=meta)
            created = str(getattr(res, "ref", "") or "")
            if getattr(res, "status", "") != "ok" or created.split("@")[0] != tid:
                raise HandoffError([f"could not create ctxkit task card {tid}: {res}"])


def _finalize(h: Handoff, ids: list[str]) -> Handoff:
    """Handoff with qualified finding ids (as ctxkit stored them), sources and qualified closed/resolves."""
    source = "qa" if h.from_role == "qa" else "gate"
    findings = [
        f.model_copy(
            update={"id": fid or f.id, "subject": h.subject, "source": source, "opened_by": h.from_role}
        )
        for f, fid in zip(h.findings, ids + [""] * len(h.findings), strict=False)
    ]
    return h.model_copy(
        update={
            "findings": findings,
            "closed": [qualify(x, h.subject) for x in h.closed],
            "resolves": [qualify(x, h.subject) for x in h.resolves],
        }
    )
