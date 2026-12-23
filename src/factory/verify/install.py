"""`factory verify install-hooks`: merge the factory's Claude Code hooks into
`<worktree>/.claude/settings.local.json` (idempotent) and write their config `.claude/factory-hooks.json`.
Local settings, not `settings.json`: a repo often tracks `settings.json` (e.g. ctxkit's project hooks), and
the hook commands hold this machine's absolute paths, so they must never be committed (both files go to
`info/exclude`, which only works for untracked files).
The anti-cheat accepts these two files only when they are exactly what this module renders."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from factory.verify.profile import Profile


def _hooks_dir() -> Path:
    """Installed wheel: factory/hooks/claude (package data); source checkout: <repo>/hooks/claude."""
    packaged = Path(__file__).resolve().parents[1] / "hooks" / "claude"
    return packaged if packaged.is_dir() else Path(__file__).resolve().parents[3] / "hooks" / "claude"


HOOKS_DIR = _hooks_dir()
PYTHON = "python3"
SETTINGS = ".claude/settings.local.json"
HOOK_CONFIG = ".claude/factory-hooks.json"
ALWAYS_PROTECTED = (".claude/**", ".factory/**")
ENTRIES = (  # (event, matcher, script)
    ("PreToolUse", "Edit|Write|MultiEdit", "guard_write.py"),
    ("PreToolUse", "Bash", "guard_bash.py"),
    ("PostToolUse", "Edit|Write|MultiEdit", "format_file.py"),
)
SCRIPTS = {s for _, _, s in ENTRIES}


def _ours(hook: Any) -> bool:
    cmd = str(hook.get("command", "")) if isinstance(hook, dict) else ""
    return "hooks/claude/" in cmd and any(cmd.rstrip("'\" ").endswith(s) for s in SCRIPTS)


def render_hook_config(
    profile: Profile, protected: list[str], deny_paths: list[str] | None = None
) -> dict[str, Any]:
    return {
        "protected": sorted({*protected, *ALWAYS_PROTECTED}),
        "format": profile.format,
        "format_globs": list(profile.format_globs),
        "deny_paths": sorted(deny_paths or []),  # absolute dirs the agent may not touch (factory state)
    }


def render_settings(
    settings: dict[str, Any], hooks_dir: Path = HOOKS_DIR, python: str = PYTHON
) -> dict[str, Any]:
    """`settings` with the factory's hook entries replaced (everything else kept)."""
    settings = json.loads(json.dumps(settings))  # deep copy
    hooks = settings.setdefault("hooks", {})
    for event in dict.fromkeys(e for e, _, _ in ENTRIES):
        groups = []
        for g in hooks.get(event, []):
            kept = [h for h in g.get("hooks", []) if not _ours(h)]
            if kept or not g.get("hooks"):
                groups.append({**g, "hooks": kept})
        hooks[event] = groups
    for event, matcher, script in ENTRIES:
        cmd = f"{python} {shlex.quote(str(hooks_dir / script))}"
        hook = {"type": "command", "command": cmd, "timeout": 15}
        hooks[event].append({"matcher": matcher, "hooks": [hook]})
    return settings


def dumps(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2) + "\n"


def install_hooks(
    worktree: Path,
    profile: Profile,
    protected: list[str],
    hooks_dir: Path = HOOKS_DIR,
    python: str = PYTHON,
    deny_paths: list[str] | None = None,
) -> Path:
    """Returns the settings path. Re-running replaces the factory's entries and keeps everything else."""
    missing = [s for s in sorted(SCRIPTS) if not (hooks_dir / s).is_file()]
    if missing:
        raise FileNotFoundError(f"hook scripts not found in {hooks_dir}: {', '.join(missing)}")
    (worktree / ".claude").mkdir(parents=True, exist_ok=True)
    (worktree / HOOK_CONFIG).write_text(
        dumps(render_hook_config(profile, protected, deny_paths)), encoding="utf-8"
    )
    path = worktree / SETTINGS
    settings: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    path.write_text(dumps(render_settings(settings, hooks_dir, python)), encoding="utf-8")
    return path
