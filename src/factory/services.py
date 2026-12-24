"""Service wiring (ARCHITECTURE §5).

Build order: core providers → plugins' `provide` (phase 1) → base deps → providers resolved by config name →
`Services` → plugins' `register` (phase 2, hooks).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from factory.config import FactoryConfig
from factory.hooks import HookRegistry
from factory.memqueue import MemoryQueue
from factory.ports import (
    AgentRunner,
    Clock,
    ContextProvider,
    EventSink,
    Git,
    JobQueue,
    Proc,
    Sandbox,
    Worker,
)
from factory.sinks import StoreEventSink
from factory.store import Store
from factory.system import GitCli, LocalSandbox, SubprocessProc, SystemClock


@dataclass(frozen=True)
class Deps:
    """What provider factories may use."""

    clock: Clock
    proc: Proc
    git: Git
    store: Store
    events: EventSink
    hooks: HookRegistry


@dataclass(frozen=True)
class Services:
    clock: Clock
    proc: Proc
    git: Git
    runner: AgentRunner
    context: ContextProvider
    sandbox: Sandbox
    queue: JobQueue
    events: EventSink
    store: Store
    hooks: HookRegistry
    worker: Worker


DEFAULT_PROVIDERS = {
    "runner": "claude_code",
    "context": "null",
    "sandbox": "local",
    "queue": "memory",
    "worker": "simple",
}


def _claude_code(cfg: FactoryConfig, d: Deps) -> Any:
    from factory.runners.claude_code import ClaudeCodeRunner

    r = cfg.runner
    return ClaudeCodeRunner(
        binary=r.binary,
        permission_mode=r.permission_mode,
        extra_args=r.extra_args,
        restrict_tools=r.restrict_tools,
        exclude_dynamic_prompt=r.exclude_dynamic_prompt,
        isolate=r.isolate,
    )


def _fake(cfg: FactoryConfig, d: Deps) -> Any:
    from factory.runners.fake import FakeRunner

    return FakeRunner.from_file(cfg.runner.script) if cfg.runner.script else FakeRunner()


def _null(cfg: FactoryConfig, d: Deps) -> Any:
    from factory.contexts.null import NullContext

    return NullContext(d.store.context, d.clock, pack_budget_tokens=cfg.context.pack_budget_tokens)


def _ctxkit(cfg: FactoryConfig, d: Deps) -> Any:
    from factory.contexts.ctxkit import CtxkitContext

    return CtxkitContext(_null(cfg, d))


def register_core_providers(reg: HookRegistry) -> None:
    reg.provide("runner", "claude_code", _claude_code)
    reg.provide("runner", "fake", _fake)
    reg.provide("context", "null", _null)
    reg.provide("context", "ctxkit", _ctxkit)
    reg.provide("sandbox", "local", lambda cfg, d: LocalSandbox(d.proc))
    reg.provide("queue", "memory", lambda cfg, d: MemoryQueue(d.clock))
    reg.provide("worker", "simple", _simple_worker)


def _simple_worker(cfg: FactoryConfig, d: Deps) -> Any:
    from factory.worker import SimpleWorker

    return SimpleWorker()


def build_services(
    cfg: FactoryConfig,
    *,
    clock: Clock | None = None,
    proc: Proc | None = None,
    git: Git | None = None,
    store: Store | None = None,
    events: EventSink | None = None,
    hooks: HookRegistry | None = None,
    runner: AgentRunner | None = None,
    context: ContextProvider | None = None,
    sandbox: Sandbox | None = None,
    queue: JobQueue | None = None,
    worker: Worker | None = None,
) -> Services:
    """Wire services from config. Keyword overrides replace a component (tests pass fakes)."""
    hooks = hooks or HookRegistry()
    register_core_providers(hooks)
    plugins = cfg.loaded_plugins
    for p in plugins:
        if p.provide is not None:
            p.provide(hooks, cfg)
    clock = clock or SystemClock()
    proc = proc or SubprocessProc()
    git = git or GitCli(proc, identity=(cfg.git.author_name, cfg.git.author_email))
    if store is None:
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        store = Store.open(cfg.db_path)
    events = events or StoreEventSink(store, hooks)
    deps = Deps(clock=clock, proc=proc, git=git, store=store, events=events, hooks=hooks)

    def pick(kind: str, given: Any) -> Any:
        if given is not None:
            return given
        return hooks.provider(kind, cfg.provider_name(kind, DEFAULT_PROVIDERS[kind]))(cfg, deps)

    services = Services(
        clock=clock,
        proc=proc,
        git=git,
        runner=pick("runner", runner),
        context=pick("context", context),
        sandbox=pick("sandbox", sandbox),
        queue=pick("queue", queue),
        events=events,
        store=store,
        hooks=hooks,
        worker=pick("worker", worker),
    )
    for p in plugins:
        if p.register is not None:
            p.register(hooks, services, cfg)
    return services
