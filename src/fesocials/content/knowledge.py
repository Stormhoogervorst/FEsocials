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


_HEADING = re.compile(r"^# (\d+)\.\s+(.+?)\s*$", re.M)


def sections(text: str) -> dict[str, str]:
    """Splitst de bundel in hoofdstukken: kopjes "# N. titel" waarvan N doorloopt (1, 2, 3, ...).

    Subkopjes binnen een hoofdstuk die opnieuw bij 1 beginnen (zoals in de Klanttaalgids) passen niet in
    die reeks en splitsen dus niet. Zo hangt het niet af van hoe de inhoudsopgave is opgemaakt."""
    starts: list[tuple[int, str]] = []
    expected = 1
    for match in _HEADING.finditer(text):
        if int(match.group(1)) == expected:
            starts.append((match.start(), match.group(2).strip()))
            expected += 1
    out: dict[str, str] = {}
    for index, (start, title) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(text)
        out[title] = text[start:end].strip()
    return out


def load_knowledge(root: Path, config: dict, warn=print) -> str:
    path = root / str(config.get("path") or "data/kennisbundel.md")
    wanted = [str(s) for s in config.get("sections") or []]
    if not path.exists() or not wanted:
        return ""
    found = sections(path.read_text(encoding="utf-8").replace("\r\n", "\n"))
    present = [title for title in wanted if title in found]
    missing = [title for title in wanted if title not in found]
    if missing:
        warn(f"Let op: deze secties staan niet in de kennisbundel en gaan niet mee: {'; '.join(missing)}")
    if not present:
        raise ValueError("Geen enkele gevraagde sectie gevonden in de kennisbundel. Is het de goede versie?")
    return HEADER + "\n\n".join(found[title] for title in present)
