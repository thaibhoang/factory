"""Configuration (ARCHITECTURE §7): `factory.yaml` over built-in `defaults.yaml`.

Core validates its own keys; each plugin validates its own section with `Plugin.config_model`.
Unknown top-level keys are an error.
"""

from __future__ import annotations

import os
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator

from factory.models import ProjectRef
from factory.plugins import Plugin, load_plugins

CONFIG_ENV = "FACTORY_CONFIG"


class ConfigError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunnerConfig(_Strict):
    kind: str = "claude_code"
    binary: str = "claude"
    extra_args: list[str] = Field(default_factory=list)
    # `claude --permission-mode`; dontAsk denies anything not in --allowedTools (headless-safe).
    permission_mode: str = "dontAsk"
    script: Path | None = None  # `fake` runner: YAML list of scripted turns
    # Token savers: define only the allowed built-in tools (`--tools`), and move per-worktree sections out of
    # the system prompt (`--exclude-dynamic-system-prompt-sections`) so the prompt cache is shared.
    restrict_tools: bool = True
    exclude_dynamic_prompt: bool = True
    # Agents do not get the operator's MCP servers, claude.ai connectors, plugins or skills (user settings);
    # the repo's own `.claude/` settings and, for contexts with MCP tools, its `.mcp.json` still apply.
    isolate: bool = True


class ContextConfig(_Strict):
    kind: str = "null"
    pack_budget_tokens: int = 6000

    @field_validator("kind", mode="before")
    @classmethod
    def _yaml_null(cls, v: object) -> object:
        return "null" if v is None else v  # unquoted `kind: null` in YAML loads as None


class GitConfig(_Strict):
    """Identity of the commits the factory makes itself (task/feature commits, merges): passed as
    `git -c user.name=… -c user.email=…` on those commands only; a fresh server user needs no git config."""

    author_name: str = "factory"
    author_email: str = "factory@localhost"


class WorkerConfig(_Strict):
    kind: str = "simple"  # worker provider; the queue block registers a durable one


class ProjectConfig(_Strict):
    repo_path: Path
    base_branch: str = "main"
    stack: str = ""
    approve_spec: bool = True  # a human approves every feature's spec before pm plans it (`factory approve`)


class RoleConfig(_Strict):
    model: str
    effort: str | None = None
    max_turns: int = 30
    timeout_s: float = 1800
    max_cost_usd: float | None = None
    allowed_tools: list[str] = Field(default_factory=list)


class FactoryConfig(_Strict):
    state_dir: Path
    plugins: list[str] = Field(default_factory=list)
    runner: RunnerConfig = Field(default_factory=RunnerConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    projects: dict[str, ProjectConfig] = Field(default_factory=dict)
    roles: dict[str, RoleConfig] = Field(default_factory=dict)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    git: GitConfig = Field(default_factory=GitConfig)
    # Loop cap: a role runs at most this many stages on one subject without progress (an approved/done/
    # spec_ready/plan_ready handoff on the subject or one of its tasks, or a human resume after escalation);
    # the next one escalates to a human instead of running. One rule for every cycle.
    max_visits_without_progress: int = 4

    _sections: dict[str, Any] = PrivateAttr(default_factory=dict)
    _raw_sections: dict[str, dict[str, Any]] = PrivateAttr(default_factory=dict)
    _loaded: list[Plugin] = PrivateAttr(default_factory=list)

    @property
    def loaded_plugins(self) -> list[Plugin]:
        return list(self._loaded)

    def section(self, name: str) -> Any:
        """The validated section of plugin `name` (its config_model instance, or the raw dict)."""
        return self._sections.get(name)

    def provider_name(self, kind: str, default: str) -> str:
        """Provider choice for `runner`, `context`, `worker` (core sections) or `sandbox`, `queue` (the `kind`
        key of the plugin section of that name)."""
        if kind == "runner":
            return self.runner.kind
        if kind == "context":
            return self.context.kind
        if kind == "worker":
            return self.worker.kind
        return str(self._raw_sections.get(kind, {}).get("kind", default))

    def project(self, name: str) -> ProjectRef:
        try:
            p = self.projects[name]
        except KeyError:
            raise ConfigError(
                f"unknown project {name!r} (known: {', '.join(self.projects) or 'none'})"
            ) from None
        return ProjectRef(name=name, repo_path=p.repo_path, base_branch=p.base_branch, stack=p.stack)

    def role(self, name: str) -> RoleConfig:
        try:
            return self.roles[name]
        except KeyError:
            raise ConfigError(f"unknown role {name!r}") from None

    @property
    def db_path(self) -> Path:
        return self.state_dir / "factory.db"


CORE_KEYS = frozenset(FactoryConfig.model_fields)


def _defaults() -> dict[str, Any]:
    text = resources.files("factory").joinpath("defaults.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    return data


def merge(defaults: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    out = dict(defaults)
    for k, v in user.items():
        if k == "roles" and isinstance(v, dict):
            roles = {r: dict(c) for r, c in (defaults.get("roles") or {}).items()}
            for r, c in v.items():
                roles[r] = {**roles.get(r, {}), **(c or {})}
            out[k] = roles
        elif k in ("runner", "context", "worker") and isinstance(v, dict):
            out[k] = {**(defaults.get(k) or {}), **v}
        else:
            out[k] = v
    return out


def config_from_dict(user: dict[str, Any], base_dir: Path | None = None) -> FactoryConfig:
    data = merge(_defaults(), user)
    core = {k: v for k, v in data.items() if k in CORE_KEYS}
    rest = {k: v for k, v in data.items() if k not in CORE_KEYS}
    try:
        cfg = FactoryConfig.model_validate(core)
    except ValidationError as e:
        raise ConfigError(str(e)) from e
    base = base_dir or Path.cwd()
    cfg.state_dir = (base / cfg.state_dir).resolve() if not cfg.state_dir.is_absolute() else cfg.state_dir
    if cfg.runner.script is not None and not cfg.runner.script.is_absolute():
        cfg.runner.script = (base / cfg.runner.script).resolve()
    for proj in cfg.projects.values():
        if not proj.repo_path.is_absolute():
            proj.repo_path = (base / proj.repo_path).resolve()

    plugins = load_plugins(cfg.plugins)
    by_name = {p.name: p for p in plugins}
    unknown = sorted(set(rest) - set(by_name))
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(unknown)} (not core keys, not a loaded plugin)")
    for name, p in by_name.items():
        raw = rest.get(name) or {}
        if not isinstance(raw, dict):
            raise ConfigError(f"config section {name!r} must be a mapping")
        cfg._raw_sections[name] = raw
        if p.config_model is not None:
            try:
                cfg._sections[name] = p.config_model.model_validate(raw)
            except ValidationError as e:
                raise ConfigError(f"config section {name!r}: {e}") from e
        else:
            cfg._sections[name] = raw
    cfg._loaded = plugins
    return cfg


def resolve_path(path: str | Path | None) -> Path:
    if path:
        return Path(path)
    env = os.environ.get(CONFIG_ENV)
    return Path(env) if env else Path("factory.yaml")


_cli_path: str | None = None  # the global `factory --config` option, set by the CLI callback


def set_cli_config_path(path: str | None) -> None:
    global _cli_path
    _cli_path = path


def load_for_cli(path: str | Path | None = None) -> FactoryConfig:
    """Config for a CLI command (core or plugin): `path`, else the global `--config`, else $FACTORY_CONFIG,
    else ./factory.yaml. Errors are printed to stderr and exit with code 2."""
    import typer

    from factory.plugins import PluginError

    try:
        return load_config(path if path is not None else _cli_path)
    except (ConfigError, PluginError) as e:
        typer.echo(f"config error: {e}", err=True)
        raise typer.Exit(2) from e


def load_config(path: str | Path | None = None) -> FactoryConfig:
    p = resolve_path(path)
    if not p.is_file():
        raise ConfigError(f"config file not found: {p} (run `factory init`)")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{p}: top level must be a mapping")
    return config_from_dict(data, base_dir=p.resolve().parent)
