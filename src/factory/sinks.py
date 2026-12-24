"""StoreEventSink: persist the event (and the human request it opens), then notify `on_event` observers."""

from __future__ import annotations

import logging

from factory import events as ev
from factory.hooks import HookRegistry
from factory.models import Event
from factory.store import Store

log = logging.getLogger(__name__)
OPENS_REQUEST = frozenset({ev.ESCALATED, ev.JOB_DEAD, ev.APPROVAL_REQUESTED})


class StoreEventSink:
    def __init__(self, store: Store, hooks: HookRegistry) -> None:
        self.store = store
        self.hooks = hooks

    def emit(self, e: Event) -> None:
        with self.store.db.tx():
            self.store.events.insert(e)
            if e.kind in OPENS_REQUEST:  # never an escalation or a waiting spec without an inbox entry
                self.store.human.open_from_event(e)
        log.debug("event %s %s %s", e.kind, e.subject or "", e.data)
        self.hooks.dispatch_event(e)
