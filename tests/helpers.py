"""Small builders shared by core tests."""

from __future__ import annotations

from typing import Any

import yaml

from factory.models import Job


def ho(subject: str, frm: str, to: str, status: str, **extra: Any) -> str:
    """An agent's final message ending with a handoff block."""
    note = {
        "subject": subject,
        "from": frm,
        "to": to,
        "status": status,
        "did": [f"{frm} work on {subject}"],
        **extra,
    }
    return f"Work done.\n\n```handoff\n{yaml.safe_dump(note, sort_keys=False)}```\n"


def stage_job(subject: str, role: str, **payload: Any) -> Job:
    return Job(
        id=f"J-{role}-{subject}", project="demo", subject=subject, role=role, payload=payload, attempts=1
    )
