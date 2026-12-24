"""How long the factory waits after an outage (`ports.Outage`) before it tries again by itself."""

from __future__ import annotations

from datetime import datetime, timedelta

from factory.models import OutageInfo

RETRY = timedelta(minutes=5)
LIMIT_RETRY = timedelta(minutes=15)  # a usage limit that does not say when it resets
RESET_MARGIN = timedelta(minutes=1)


def resume_at(info: OutageInfo, now: datetime) -> datetime:
    if info.until is not None:
        return max(info.until + RESET_MARGIN, now + RETRY)
    return now + (LIMIT_RETRY if info.kind == "usage_limit" else RETRY)
