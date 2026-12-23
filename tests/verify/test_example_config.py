"""factory.example.yaml: the verify section and the runtime sections next to it load with the loader."""

from __future__ import annotations

from pathlib import Path

import yaml

from factory.config import config_from_dict
from factory.verify.gate import VerifyConfig

EXAMPLE = Path(__file__).resolve().parents[2] / "factory.example.yaml"


def _block(text: str, key: str) -> str:
    """The commented `# <key>:` block, uncommented."""
    lines = text.splitlines()
    start = lines.index(f"# {key}:")
    out = [key + ":"]
    for ln in lines[start + 1 :]:
        if not ln.startswith("#   "):
            break
        out.append(ln[2:])
    return "\n".join(out) + "\n"


def test_example_sections_load(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    for key in ("verify", "sandbox", "queue"):
        data |= yaml.safe_load(_block(text, key))
    data["plugins"] = ["factory.verify", "factory.sandbox", "factory.queue"]
    data["state_dir"] = str(tmp_path / "state")
    cfg = config_from_dict(data, base_dir=tmp_path)
    v = cfg.section("verify")
    assert isinstance(v, VerifyConfig) and v.install_hooks and v.protect_roles == ["dev"]
    assert cfg.section("sandbox") is not None and cfg.section("queue") is not None
