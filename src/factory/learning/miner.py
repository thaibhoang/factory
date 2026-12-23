"""Miner: count finding signatures across runs/projects; a recurring one becomes a Proposal.

Findings come from `handoff.accepted` events (gate/qa findings and the synthetic verify ones), each counted
once per (project, subject, finding id) however many rounds it stays open. A signature seen at least
`min_count` times on at least `min_subjects` (project, subject) pairs within `window_days` → one proposal.
`on_event` records and checks just that signature; `mine` backfills from the event log and checks all.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from factory import events as ev
from factory.learning import proposals as prop
from factory.learning.signatures import signature
from factory.models import Event
from factory.ports import Clock
from factory.store.learning import LearningRepo, Occurrence, ProposalRow, SignatureStats, ts_text

log = logging.getLogger(__name__)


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
        """Store the findings of a `handoff.accepted` event. Returns the signatures of new occurrences."""
        if e.kind != ev.HANDOFF_ACCEPTED or not e.subject:
            return []
        new = []
        for f in e.data.get("findings") or []:
            if not isinstance(f, dict) or not f.get("id"):
                continue
            sig = signature(f)
            occ = Occurrence(
                project=e.project,
                subject=e.subject,
                finding_id=str(f["id"]),
                signature=sig.id,
                sig_key=sig.key,
                sev=sig.sev,
                source=str(f.get("source") or "gate"),
                at=str(f.get("at") or ""),
                msg=str(f.get("msg") or ""),
                ts=ts_text(e.ts),
            )
            if self.repo.add_occurrence(occ):
                new.append(sig.id)
        return new

    def on_event(self, e: Event) -> None:
        for sig in dict.fromkeys(self.record(e)):
            self._check(self.repo.stats(self._since(), sig))

    def mine(self, events: Iterable[Event] = ()) -> list[ProposalRow]:
        """Record `events` (idempotent), then propose every signature over the threshold. New proposals."""
        for e in events:
            self.record(e)
        return self._check(self.repo.stats(self._since()))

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
            if self.repo.add_proposal(p):
                text = prop.render(p, examples[0].sig_key, self.cfg.window_days, examples)
                prop.write(self.proposals_dir, p.id, text)
                log.info("learning: new proposal %s (%s) for %s", p.id, p.kind, st.signature)
                out.append(p)
        return out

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
