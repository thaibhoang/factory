"""Handoff parsing, native validation, the synthetic verify_failed handoff and prompt instructions."""

from __future__ import annotations

import hashlib
import re
from typing import Any

import yaml
from pydantic import ValidationError

from factory.models import (
    AUTHOR_ROLES,
    FEATURE_RE,
    GATE_ROLES,
    ROLES,
    SYSTEM,
    TASK_RE,
    Finding,
    GateOutcome,
    Handoff,
)
from factory.routing import VERIFY_FAILED, allowed_statuses, target

FENCE_RE = re.compile(r"```(?:ctx-)?handoff[ \t]*\n(.*?)```", re.S)
MAX_DID = 5
BASE_TOKENS = 300
PER_FINDING_TOKENS = 40
PER_TASK_TOKENS = 80
TASK_ROLES = ("pm", "tech")


def est_tokens(text: str) -> int:
    return (len(text) + 3) // 4


def parse_handoff(text: str) -> tuple[Handoff | None, list[str]]:
    """The last ```handoff / ```ctx-handoff block of `text` as a Handoff, or (None, errors)."""
    blocks = FENCE_RE.findall(text or "")
    if not blocks:
        return None, ["no ```handoff block found at the end of your reply"]
    return handoff_from_yaml(blocks[-1])


def handoff_from_yaml(body: str) -> tuple[Handoff | None, list[str]]:
    try:
        data = yaml.safe_load(body)
    except yaml.YAMLError as e:
        return None, [f"handoff is not valid YAML: {str(e).splitlines()[0]}"]
    if not isinstance(data, dict):
        return None, ["handoff must be a YAML mapping"]
    return handoff_from_dict(data)


def handoff_from_dict(data: dict[str, Any]) -> tuple[Handoff | None, list[str]]:
    data = dict(data)
    data.pop("id", None)  # ids are assigned by the store, never by the agent
    data.pop("created", None)
    try:
        return Handoff.model_validate(data), []
    except ValidationError as e:
        return None, [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()]


def note_text(h: Handoff) -> str:
    return yaml.safe_dump(h.to_note(), sort_keys=False, allow_unicode=True)


def validate_native(h: Handoff, *, reviewed_from: str | None = None) -> list[str]:
    """Schema-level rules shared by NullContext (ctxkit applies its own, stricter ones)."""
    errs: list[str] = []
    role = h.from_role
    if role not in ROLES and role != SYSTEM:
        return [f"unknown from role {role!r}"]
    want = target(role, h.status, reviewed_from=reviewed_from, same_role=h.to_role)
    if want is None:
        allowed = ", ".join(allowed_statuses(role, finish=bool(FEATURE_RE.match(h.subject))))
        errs.append(f"status {h.status!r} not allowed for {role} (allowed: {allowed})")
    elif h.to_role != want:
        errs.append(f"to must be {want} for {role}/{h.status}")
    if len(h.did) > MAX_DID:
        errs.append(f"did: at most {MAX_DID} items")
    if h.findings and role not in GATE_ROLES and role != SYSTEM:
        errs.append("findings only from gate_* or qa")
    if h.closed and role not in GATE_ROLES:
        errs.append("closed only from gate_* or qa")
    if h.resolves and role not in AUTHOR_ROLES:
        errs.append("resolves only from author roles")
    if h.tasks:
        errs += _task_errors(h)
    limit = BASE_TOKENS + PER_FINDING_TOKENS * len(h.findings) + PER_TASK_TOKENS * len(h.tasks)
    tokens = est_tokens(note_text(h))
    if role != SYSTEM and tokens > limit:
        errs.append(f"too long: {tokens} > {limit} tokens; cite refs instead of pasting")
    return errs


def _task_errors(h: Handoff) -> list[str]:
    """`tasks:` cards: pm/tech on a feature, ids of that feature, unique, `after` among known ids."""
    if h.from_role not in TASK_ROLES:
        return ["tasks only from pm or tech"]
    m = FEATURE_RE.match(h.subject)
    if not m:
        return ["tasks only on a feature subject (FEAT-…)"]
    errs: list[str] = []
    ids = [t.id for t in h.tasks]
    for t in h.tasks:
        tm = TASK_RE.match(t.id)
        if not tm or tm.group(1) != m.group(1):
            errs.append(f"tasks: id {t.id!r} is not a task of {h.subject} (T-{m.group(1)}-NN)")
        if t.id in t.after:
            errs.append(f"tasks: {t.id} waits for itself")
    if len(set(ids)) != len(ids):
        errs.append("tasks: duplicate ids")
    known = set(ids) | set(h.refs)
    errs += [f"tasks: {t.id} after unknown task {a}" for t in h.tasks for a in t.after if a not in known]
    return errs


def stable_finding_id(subject: str, f: Finding) -> str:
    """Stable id for an id-less verify/anticheat finding, so repeats count as rounds of one finding."""
    digest = hashlib.sha1(f"{f.source}|{f.ref}|{f.msg[:120]}".encode()).hexdigest()[:8]
    return f"{subject}.V-{digest}"


def qualify(fid: str, subject: str) -> str:
    return fid if "." in fid else f"{subject}.{fid}"


def synthetic_handoff(subject: str, role: str, outcomes: list[GateOutcome]) -> Handoff:
    """`system → role` verify_failed handoff with the deterministic findings (never sent to an LLM gate)."""
    findings: list[Finding] = []
    for o in outcomes:
        if o.passed:
            continue
        fs = o.findings or [Finding(sev="blocker", msg=o.summary or "verification failed", source="verify")]
        for f in fs:
            src = f.source if f.source in ("verify", "anticheat") else "verify"
            f = f.model_copy(update={"source": src, "subject": subject, "msg": f.msg[:300]})
            fid = qualify(f.id, subject) if f.id else stable_finding_id(subject, f)
            findings.append(f.model_copy(update={"id": fid}))
    summaries = [o.summary[:200] for o in outcomes if not o.passed and o.summary][:MAX_DID]
    return Handoff.model_validate(
        {
            "subject": subject,
            "from": SYSTEM,
            "to": role,
            "status": VERIFY_FAILED,
            "did": summaries,
            "findings": findings,
            "next": "fix the findings, re-run the checks, then hand off again",
        }
    )


def instructions(role: str, subject: str, statuses: list[str]) -> str:
    return (
        f"## This run\nrole: {role} · subject: {subject}\n"
        f"Finish with exactly one fenced ```handoff YAML block (subject: {subject}, from: {role}, "
        f"to: <per your role prompt>). Allowed status: {', '.join(statuses)}.\n"
    )


def fixup_instruction(errors: list[str], previous_text: str) -> str:
    tail = previous_text[-1500:]
    errs = "\n".join(f"- {e}" for e in errors[:10])
    return (
        "## Fix your handoff\nYour previous run ended without a valid handoff. Do not redo the work; "
        f"check the worktree if needed, then reply with only a valid ```handoff block.\nErrors:\n{errs}\n"
        f"Previous final message (tail):\n{tail}\n"
    )
