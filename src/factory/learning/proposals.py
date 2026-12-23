"""Proposals: turn a recurring finding signature into a cheap deterministic check or a rule line.

Kinds: `lint_rule` (linter config or a check-script stub for the stack), `conv_rule` (a line for the
project's conventions doc / ctxkit `CONV`), `prompt_note` (a line for the role prompt). Written to
`<dir>/<id>.md` plus a DB row with status new|accepted|rejected. Never applied automatically.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from factory.learning.signatures import keywords
from factory.store.learning import Occurrence, ProposalRow

Kind = Literal["conv_rule", "lint_rule", "prompt_note"]


def _norm(words: dict[str, str]) -> dict[str, str]:
    """Key words in the same normalized form as signature keywords ("unchecked" → its stem)."""
    return {keywords(w)[0]: v for w, v in words.items()}


# finding keyword → linter rule per language
GO_LINTERS = _norm({"unchecked": "errcheck", "unused": "unused", "format": "gofmt", "shadowed": "govet"})
PY_RULES = _norm({"unused": "F401, F841", "imports": "F401, I001", "format": "E, W", "except": "E722, B"})
LINT_WORDS = frozenset(
    {*GO_LINTERS, *PY_RULES, *_norm(dict.fromkeys(["lint", "vet", "naming", "gofmt"], ""))}
)
PROCESS_WORDS = frozenset(
    _norm(
        dict.fromkeys(["tests", "handoff", "spec", "scope", "acceptance", "verify", "coverage", "docs"], "")
    )
)


def proposal_id(signature: str) -> str:
    return f"P-{signature[:10]}"


def choose_kind(keywords: Sequence[str], sources: Sequence[str]) -> Kind:
    kw = set(keywords)
    if kw & LINT_WORDS or any(s in ("verify", "anticheat") for s in sources):
        return "lint_rule"  # a program can catch it: make it a deterministic check
    if kw & PROCESS_WORDS:
        return "prompt_note"  # the agent skipped a step of its role
    return "conv_rule"


def _lint_patch(lang: str, keywords: Sequence[str], sig_key: str, pid: str) -> str:
    if lang == "go":
        linters = sorted({GO_LINTERS[k] for k in keywords if k in GO_LINTERS})
        if linters:
            items = "\n".join(f"    - {name}" for name in linters)
            return f"# .golangci.yml\nlinters:\n  enable:\n{items}\n"
    if lang == "python":
        rules = sorted({PY_RULES[k] for k in keywords if k in PY_RULES})
        if rules:
            return f"# pyproject.toml\n[tool.ruff.lint]\nextend-select = [{', '.join(rules)}]\n"
    return (
        f"# scripts/checks/{pid}.sh — wire into the verify profile, then fill in the pattern\n"
        "#!/usr/bin/env bash\n"
        f"# recurring finding: {sig_key}\n"
        "set -euo pipefail\n"
        "# TODO: grep/ast check for the pattern; print offending file:line and exit 1\n"
        "exit 0\n"
    )


def build_patch(kind: Kind, lang: str, keywords: Sequence[str], sig_key: str, pid: str, example: str) -> str:
    if kind == "lint_rule":
        return _lint_patch(lang, keywords, sig_key, pid)
    where = f" in {lang} code" if lang else ""
    if kind == "prompt_note":
        return f"# role prompt (prompts/<role>.md)\n- Before handing off{where}, check for: {example}\n"
    return f"# conventions doc (ctxkit CONV)\n- Avoid{where}: {example}\n"


def render(p: ProposalRow, sig_key: str, window_days: int, examples: Sequence[Occurrence]) -> str:
    lines = [
        f"# {p.id} — {p.kind}",
        "",
        f"- signature: `{sig_key}`",
        f"- seen {p.occurrences}x on {p.subjects} subjects in the last {window_days} days",
        f"- status: {p.status} (`factory learning accept {p.id}` marks it and prints the patch;"
        " nothing is applied automatically)",
        "",
        "## Examples",
        *(f"- {o.project}/{o.subject} {o.finding_id} [{o.sev}] {o.at or '-'}: {o.msg}" for o in examples),
        "",
        "## Suggested patch",
        "```",
        p.patch.rstrip("\n"),
        "```",
        "",
    ]
    return "\n".join(lines)


def write(dir_: Path, pid: str, text: str) -> Path:
    dir_.mkdir(parents=True, exist_ok=True)
    path = dir_ / f"{pid}.md"
    path.write_text(text, encoding="utf-8")
    return path
