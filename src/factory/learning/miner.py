"""Miner: count finding signatures across runs/projects; a recurring one becomes a Proposal.

Findings come from `handoff.accepted` events (gate/qa findings and the synthetic verify ones), each counted
once per (project, subject, finding id) however many rounds it stays open. A signature seen at least
`min_count` times on at least `min_subjects` (project, subject) pairs within `window_days` → one proposal.
`on_event` records and checks just that signature; `mine` backfills from the event log and checks all.

A finding worded much like an earlier one takes its signature. What is left is counted by theme
(`themes.py`). Human answers (`human.answered`) and lessons noted by hand (`note`) count too, by theme and
double: a human had to step in.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from factory import events as ev
from factory.ids import new_id
from factory.learning import proposals as prop
from factory.learning.signatures import SIMILAR, signature, similarity
from factory.learning.themes import THEMES, Theme, theme_of
from factory.models import Event
from factory.ports import Clock
from factory.store.human import READY_CAUSE, SPEC_CAUSE
from factory.store.learning import LearningRepo, Occurrence, ProposalRow, SignatureStats, ts_text

log = logging.getLogger(__name__)

HUMAN_SOURCE = "human"
HUMAN_WEIGHT = 2
# answers that carry a lesson; the others (budget, outage, killed runs) only say "go on"
LESSON_CAUSES = frozenset({"needs_human", "rounds", SPEC_CAUSE, READY_CAUSE})
MSG_MAX = 600


class LearningConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window_days: int = Field(default=14, ge=1)
    min_count: int = Field(default=3, ge=1)
    min_subjects: int = Field(default=2, ge=1)
    proposals_dir: Path | None = None  # default: <state_dir>/proposals


class Miner:
    def __init__(self, repo: LearningRepo, clock: Clock, cfg: LearningConfig, proposals_dir: Path) -> None:
        self.repo = repo
        self.clock = clock
        self.cfg = cfg
        self.proposals_dir = proposals_dir

    # -- recording
    def record(self, e: Event) -> list[str]:
        """Store what an event teaches: the findings of a `handoff.accepted`, the text of a `human.answered`.
        Returns the signatures of new occurrences."""
        if e.kind == ev.HUMAN_ANSWERED and e.subject and e.data.get("cause") in LESSON_CAUSES:
            rid = str(e.data.get("request") or "")
            if got := self.repo.answer(rid):
                return self._add_human(e.project, e.subject, rid, " → ".join(got), "", ts_text(e.ts))
            return []
        if e.kind != ev.HANDOFF_ACCEPTED or not e.subject:
            return []
        new = []
        for f in e.data.get("findings") or []:
            if not isinstance(f, dict) or not f.get("id"):
                continue
            sig = signature(f)
            sid = self._leader(sig.id, sig.key)
            occ = Occurrence(
                project=e.project,
                subject=e.subject,
                finding_id=str(f["id"]),
                signature=sid,
                sig_key=sig.key,
                sev=sig.sev,
                source=str(f.get("source") or "gate"),
                at=str(f.get("at") or ""),
                msg=str(f.get("msg") or ""),
                ts=ts_text(e.ts),
            )
            if self.repo.add_occurrence(occ):
                new.append(sid)
        return new

    def note(self, project: str, subject: str, text: str, at: str = "") -> list[ProposalRow]:
        """Record a lesson a human noted (e.g. a bug found while merging). New proposals."""
        now = self.clock.now()
        new = self._add_human(project, subject, new_id("N", now), text, at, ts_text(now))
        return self._check_new(new)

    def _add_human(self, project: str, subject: str, fid: str, text: str, at: str, ts: str) -> list[str]:
        msg = " ".join(text.split())[:MSG_MAX]
        sig = signature({"sev": "major", "at": at, "msg": msg})
        occ = Occurrence(project, subject, fid, sig.id, sig.key, sig.sev, HUMAN_SOURCE, at, msg, ts)
        return [sig.id] if self.repo.add_occurrence(occ) else []

    def _leader(self, sid: str, key: str, among: list[Occurrence] | None = None) -> str:
        """The signature of the most similar earlier occurrence, else `sid`. Sticky: groups never re-form."""
        best, score = sid, 0.0
        for o in self.repo.occurrences() if among is None else among:
            if o.source != HUMAN_SOURCE and (s := similarity(key, o.sig_key)) >= SIMILAR and s > score:
                best, score = o.signature, s
        return best

    def _resign(self) -> None:
        """Occurrences recorded under older signature rules get today's, unless a proposal names them."""
        done: list[Occurrence] = []
        for o in self.repo.occurrences():
            sig = signature({"sev": o.sev, "at": o.at, "msg": o.msg})
            if sig.key != o.sig_key and not self.repo.has_proposal(o.signature):
                sid = sig.id if o.source == HUMAN_SOURCE else self._leader(sig.id, sig.key, done)
                self.repo.resign(o, sid, sig.key)
                o = replace(o, signature=sid, sig_key=sig.key)
            done.append(o)

    def on_event(self, e: Event) -> None:
        self._check_new(self.record(e))

    def _check_new(self, new: list[str]) -> list[ProposalRow]:
        out = []
        for sig in dict.fromkeys(new):
            out += self._check(self.repo.stats(self._since(), sig))
        return out + (self._check_themes() if new else [])

    def mine(self, events: Iterable[Event] = ()) -> list[ProposalRow]:
        """Record `events` (idempotent), then propose every signature over the threshold. New proposals."""
        self._resign()
        for e in events:
            self.record(e)
        return self._check(self.repo.stats(self._since())) + self._check_themes()

    # -- proposing
    def _since(self) -> datetime:
        return self.clock.now() - timedelta(days=self.cfg.window_days)

    def _check(self, stats: list[SignatureStats]) -> list[ProposalRow]:
        out = []
        for st in stats:
            if st.occurrences < self.cfg.min_count or st.subjects < self.cfg.min_subjects:
                continue
            if self.repo.has_proposal(st.signature):
                continue
            examples = self.repo.examples(st.signature, self._since())
            p = self._propose(st, examples)
            out += self._store(p, examples[0].sig_key, examples)
        return out

    def _store(self, p: ProposalRow, key: str, examples: list[Occurrence]) -> list[ProposalRow]:
        if not self.repo.add_proposal(p):
            return []
        prop.write(self.proposals_dir, p.id, prop.render(p, key, self.cfg.window_days, examples))
        log.info("learning: new proposal %s (%s) for %s", p.id, p.kind, key)
        return [p]

    def _check_themes(self) -> list[ProposalRow]:
        """Occurrences no signature proposal covers, by theme."""
        groups: dict[str, list[Occurrence]] = {}
        covered: dict[str, bool] = {}
        for o in self.repo.occurrences(self._since()):
            if o.signature not in covered:
                covered[o.signature] = self.repo.has_proposal(o.signature)
            if not covered[o.signature] and (t := theme_of(o.msg)):
                groups.setdefault(t.name, []).append(o)
        out = []
        for t in THEMES:
            seen = groups.get(t.name, [])
            weight = sum(HUMAN_WEIGHT if o.source == HUMAN_SOURCE else 1 for o in seen)
            subjects = len({(o.project, o.subject) for o in seen})
            if weight < self.cfg.min_count or subjects < self.cfg.min_subjects:
                continue
            if not self.repo.has_proposal(t.signature):
                out += self._store(self._propose_theme(t, len(seen), subjects), f"theme {t.name}", seen[-5:])
        return out

    def _propose_theme(self, t: Theme, occurrences: int, subjects: int) -> ProposalRow:
        pid = prop.proposal_id(t.signature)
        return ProposalRow(
            id=pid,
            signature=t.signature,
            kind="prompt_note",
            status="new",
            title=f"prompt_note: [{t.role}] {t.name}",
            patch=f"# role prompt (prompts/{t.role}.md)\n- {t.note}\n",
            path=str(self.proposals_dir / f"{pid}.md"),
            occurrences=occurrences,
            subjects=subjects,
            created_at=ts_text(self.clock.now()),
            decided_at=None,
        )

    def _propose(self, st: SignatureStats, examples: list[Occurrence]) -> ProposalRow:
        first = examples[0]
        _sev, lang, _path, kw = first.sig_key.split("|", 3)
        keywords = kw.split()
        kind = prop.choose_kind(keywords, [o.source for o in examples])
        pid = prop.proposal_id(st.signature)
        patch = prop.build_patch(kind, lang, keywords, first.sig_key, pid, first.msg)
        return ProposalRow(
            id=pid,
            signature=st.signature,
            kind=kind,
            status="new",
            title=f"{kind}: {first.msg[:80]}",
            patch=patch,
            path=str(self.proposals_dir / f"{pid}.md"),
            occurrences=st.occurrences,
            subjects=st.subjects,
            created_at=ts_text(self.clock.now()),
            decided_at=None,
        )
