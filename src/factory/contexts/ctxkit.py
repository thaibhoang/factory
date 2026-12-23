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
from factory.models import HUMAN, SYSTEM, Finding, Handoff, Pack, ProjectRef
from factory.ports import HandoffError

HOOK_MARK = "hook session-start"
# dontAsk denies tools outside --allowedTools; agents need ctx_get/ctx_find/ctx_handoff (MCP server ctxkit)
CTXKIT_TOOLS = ("mcp__ctxkit",)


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
        pk = self._proj(worktree).pack(role, subject)
        env = {"CTX_ROLE": role, "CTX_SUBJECT": subject}
        if payload.get("base"):
            env["CTX_BASE"] = str(payload["base"])
        return Pack(
            text=pk.text,
            tokens=int(pk.tokens),
            hash=str(pk.hash),
            overflow=bool(pk.overflow),
            push=not ctxkit_hooks_installed(worktree),
            env=env,
            notes=self.native.verify_notes(project.name, subject),
            allowed_tools=CTXKIT_TOOLS,
        )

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
        return list(self._proj(worktree).validate_handoff(h.to_note()))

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

    def task_acs(self, project: ProjectRef, worktree: Path, task: str) -> list[str] | None:
        acs = self._proj(worktree).task_meta(task).get("acs")
        return [str(a) for a in acs] if isinstance(acs, list) else None

    def tasks(self, project: ProjectRef, worktree: Path, feature: str) -> dict[str, str]:
        proj = self._proj(worktree)
        return {
            tid: proj.handoffs.effective_status(tid, st) or st or "todo"
            for tid, _path, st in proj.tasks_of_feature(feature)
        }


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
