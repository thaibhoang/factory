"""Plugin contract and loader (ARCHITECTURE §5)."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    import typer

    from factory.config import FactoryConfig
    from factory.hooks import HookRegistry
    from factory.services import Services


@dataclass(frozen=True)
class Plugin:
    name: str
    # Phase 2: hooks. Called with the final Services (providers already resolved).
    register: Callable[[HookRegistry, Services, FactoryConfig], None] | None = None
    config_model: type[BaseModel] | None = None  # validates config section `<name>:`
    cli: typer.Typer | None = None  # mounted as `factory <name> …`
    # Phase 1: providers (`registry.provide(kind, name, fn)`), before Services exist.
    provide: Callable[[HookRegistry, FactoryConfig], None] | None = None


class PluginError(RuntimeError):
    pass


def load_plugin(module_name: str) -> Plugin:
    try:
        mod = importlib.import_module(module_name)
    except ImportError as e:
        raise PluginError(f"cannot import plugin module {module_name!r}: {e}") from e
    plugin = getattr(mod, "PLUGIN", None)
    if not isinstance(plugin, Plugin):
        raise PluginError(f"plugin module {module_name!r} has no PLUGIN: Plugin")
    return plugin


def load_plugins(module_names: list[str]) -> list[Plugin]:
    plugins = [load_plugin(m) for m in module_names]
    names = [p.name for p in plugins]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise PluginError(f"duplicate plugin names: {', '.join(sorted(dup))}")
    return plugins
