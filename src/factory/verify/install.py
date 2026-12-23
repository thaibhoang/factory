"""`factory verify install-hooks`: merge the factory's Claude Code hooks into
`<worktree>/.claude/settings.json` (idempotent) and write their config `.claude/factory-hooks.json`."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from factory.verify.profile import Profile

# Source checkout layout: <repo>/src/factory/verify/install.py → <repo>/hooks/claude/
HOOKS_DIR = Path(__file__).resolve().parents[3] / "hooks" / "claude"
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


def install_hooks(
    worktree: Path,
    profile: Profile,
    protected: list[str],
    hooks_dir: Path = HOOKS_DIR,
    python: str = "python3",
) -> Path:
    """Returns the settings path. Re-running replaces the factory's entries and keeps everything else."""
    missing = [s for s in sorted(SCRIPTS) if not (hooks_dir / s).is_file()]
    if missing:
        raise FileNotFoundError(f"hook scripts not found in {hooks_dir}: {', '.join(missing)}")
    claude = worktree / ".claude"
    claude.mkdir(parents=True, exist_ok=True)
    conf = {
        "protected": sorted({*protected, *ALWAYS_PROTECTED}),
        "format": profile.format,
        "format_globs": list(profile.format_globs),
    }
    (claude / "factory-hooks.json").write_text(json.dumps(conf, indent=2) + "\n", encoding="utf-8")

    path = claude / "settings.json"
    settings: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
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
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return path
