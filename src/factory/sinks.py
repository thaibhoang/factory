"""StoreEventSink: persist the event, then notify `on_event` observers."""

from __future__ import annotations

import logging

from factory.hooks import HookRegistry
from factory.models import Event
from factory.store import Store

log = logging.getLogger(__name__)


class StoreEventSink:
    def __init__(self, store: Store, hooks: HookRegistry) -> None:
        self.store = store
        self.hooks = hooks

    def emit(self, e: Event) -> None:
        self.store.events.insert(e)
        log.debug("event %s %s %s", e.kind, e.subject or "", e.data)
        self.hooks.dispatch_event(e)
