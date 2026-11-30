"""De kennisbundel van Friday Energy als vaste context bij schrijven en controleren.

De bundel (canon en werkwijze) is intern en staat niet in git: hij staat op de server in data/.
Alleen de secties uit content_plan.yaml (knowledge.sections) gaan mee. Ontbreekt het bestand,
dan werkt alles zoals eerst, zonder bundel.
"""

from __future__ import annotations

import re
from pathlib import Path

HEADER = (
    "# Kennisbundel Friday Energy (canon en werkwijze)\n\n"
    "Dit is de vastgestelde canon van Friday Energy. Volg hem bij elke post. Bij tegenspraak wint wat hoger "
    "in de bronhiërarchie staat; de instructie onder deze bundel geeft alleen de taak.\n\n"
)


def toc_titles(text: str) -> list[str]:
    """De titels uit de inhoudsopgave ("## Inhoud", genummerde regels)."""
    match = re.search(r"^## Inhoud\s*\n(.*?)(?:\n#|\Z)", text, re.S | re.M)
    if not match:
        return []
    return [m.group(1).strip() for m in re.finditer(r"^\s*\d+\.\s+(.+)$", match.group(1), re.M)]


def sections(text: str) -> dict[str, str]:
    """Splitst de bundel op de hoofdstukken uit de inhoudsopgave. Kopjes binnen een hoofdstuk die ook
    met een nummer beginnen (zoals in de Klanttaalgids), splitsen niet."""
    titles = toc_titles(text)
    if not titles:
        return {}
    starts: list[tuple[int, str]] = []
    for title in titles:
        match = re.search(rf"^# \d+\.\s+{re.escape(title)}\s*$", text, re.M)
        if match:
            starts.append((match.start(), title))
    starts.sort()
    out: dict[str, str] = {}
    for index, (start, title) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(text)
        out[title] = text[start:end].strip()
    return out


def load_knowledge(root: Path, config: dict) -> str:
    path = root / str(config.get("path") or "data/kennisbundel.md")
    wanted = [str(s) for s in config.get("sections") or []]
    if not path.exists() or not wanted:
        return ""
    found = sections(path.read_text(encoding="utf-8"))
    missing = [title for title in wanted if title not in found]
    if missing:
        raise ValueError("Deze secties staan niet in de kennisbundel: " + "; ".join(missing))
    return HEADER + "\n\n".join(found[title] for title in wanted)
