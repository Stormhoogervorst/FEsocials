from __future__ import annotations

from pathlib import Path

from fesocials.errors import ConfigError


def load_prompt(root: Path, name: str) -> str:
    path = root / "prompts" / f"{name}.md"
    if not path.exists():
        raise ConfigError(f"Prompt ontbreekt: {path}")
    return path.read_text(encoding="utf-8").strip()
