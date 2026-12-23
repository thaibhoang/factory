"""Per-subject pins in the factory state dir (outside the agent's worktree). One pin per subject for its
whole life: the origin manifest (taken before the first run) never moves, so every check covers the whole
branch delta and nothing an agent did can become a baseline. `protected` holds the authoritative (pristine)
copies of protected files: taken from the origin, from the payload-protected files a non-protected role
(QA) writes in a passing run, or set by a human with `factory verify accept-protected`."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from factory.verify.changeset import ObjectStore


@dataclass(frozen=True)
class Pin:
    manifest: str  # manifest id in the object store
    base_sha: str  # merge-base at the first pin (informational, `{base}` of the repo contract)
    worktree: str
    created: str  # ISO time of the pin
    protected: dict[str, str] = field(
        default_factory=dict
    )  # path -> sha256 of the pristine copy (in the store)


class VerifyState:
    """`<state_dir>/verify/`: objects/ (content-addressed copies), pins/, deps/, cache/, runs/."""

    def __init__(self, state_dir: Path) -> None:
        self.root = state_dir / "verify"
        self.store = ObjectStore(self.root / "objects")
        self.deps = self.root / "deps"
        self.cache = self.root / "cache"

    def _pin_path(self, project: str, subject: str) -> Path:
        def safe(s: str) -> str:
            return re.sub(r"[^A-Za-z0-9_.-]+", "_", s)

        return self.root / "pins" / safe(project) / f"{safe(subject)}.json"

    def pin(self, project: str, subject: str) -> Pin | None:
        p = self._pin_path(project, subject)
        return Pin(**json.loads(p.read_text(encoding="utf-8"))) if p.is_file() else None

    def set_pin(self, project: str, subject: str, pin: Pin) -> None:
        p = self._pin_path(project, subject)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(pin)), encoding="utf-8")
        tmp.replace(p)
