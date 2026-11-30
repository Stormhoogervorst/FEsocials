from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from typing import Callable

from fesocials.content.llm import LLM, LLMError, ask_json
from fesocials.content.settings import PHASES, THEMES, Facts
from fesocials.content.store import Analysis, AnalysedItem, ContentStore
from fesocials.text import clean, clip

SEGMENTS = ("landbouw", "industrie", "vastgoed", "parken", "logistiek", "partner", "onbekend")
ROLES = (
    "eigenaar",
    "directeur",
    "energiemanager",
    "facilitair",
    "cfo",
    "asset_manager",
    "adviseur",
    "installateur",
    "onbekend",
)
EMOTIONS = ("zorg", "twijfel", "frustratie", "nieuwsgierigheid")

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?:https?://|www\.)\S+")
_PHONE = re.compile(r"(?<!\d)(?:\+?\d[\d\s().-]{7,}\d)(?!\d)")
_HANDLE = re.compile(r"(?<!\w)(?:u|r)/[\w-]+|(?<!\w)@[\w.]+")


def prescrub(text: str) -> str:
    """Haalt wat op een persoon wijst weg vóórdat tekst naar het model gaat."""
    text = _EMAIL.sub("", text)
    text = _URL.sub("", text)
    text = _PHONE.sub("", text)
    text = _HANDLE.sub("", text)
    return clean(text)


def postscrub(text: str, names: list[str]) -> str:
    """Tweede vangnet op het antwoord van het model: de auteursnaam hoort er niet in."""
    text = prescrub(text)
    for name in names:
        for token in re.split(r"[\s._-]+", name):
            token = token.strip()
            if len(token) >= 3:
                text = re.sub(rf"\b{re.escape(token)}\b", "iemand", text, flags=re.IGNORECASE)
    return clean(text)


def facts_brief(facts: Facts) -> str:
    lines = ["Feitenblad (alleen hiermee kan Friday stellig antwoorden):"]
    lines.extend(f"- {text}" for key, text in facts.fact_lines().items() if not key.startswith("company.tone"))
    if not facts.public_numbers:
        lines.append("- Er zijn nog geen publieke rendements- of terugverdientijdcijfers.")
    return "\n".join(lines)


@dataclass
class ClassifyReport:
    done: int = 0
    skipped: int = 0
    failed: int = 0


def _enum(value: object, allowed: tuple[str, ...], default: str | None) -> str:
    text = str(value or "").strip().lower().replace(" ", "_")
    if text in allowed:
        return text
    if default is None:
        raise ValueError(f"onbekende waarde: {text!r}")
    return default


def parse_analysis(data: dict, names: list[str]) -> Analysis:
    relevant = bool(data.get("relevant", True))
    phase = _enum(data.get("phase"), PHASES, None if relevant else "discover")
    try:
        pain = max(1, min(3, int(data.get("pain") or 1)))
    except (TypeError, ValueError):
        pain = 1
    evidence = data.get("evidence_available")
    if isinstance(evidence, str):
        evidence = evidence.strip().lower() in {"ja", "yes", "true"}
    phrases = tuple(
        postscrub(str(item), names)
        for item in (data.get("prospect_phrases") or [])
        if isinstance(item, str) and item.strip()
    )[:5]
    return Analysis(
        relevant=relevant,
        text_anonymized=clip(postscrub(str(data.get("text_anonymized") or ""), names), 700),
        segment=_enum(data.get("segment"), SEGMENTS, "onbekend"),
        role=_enum(data.get("role"), ROLES, "onbekend"),
        phase=phase,
        theme=_enum(data.get("theme"), THEMES, "markt_context"),
        emotion=_enum(data.get("emotion"), EMOTIONS, "zorg"),
        pain=pain,
        evidence_available=bool(evidence),
        prospect_phrases=phrases,
    )


def classify_pending(
    content: ContentStore,
    llm: LLM,
    system: str,
    facts: Facts,
    *,
    limit: int,
    progress: Callable[[str], None] | None = None,
) -> ClassifyReport:
    report = ClassifyReport()
    brief = facts_brief(facts)
    for row in content.unclassified(limit):
        text = prescrub(clip(f"{row['title']}\n{row['body']}", 3000))
        if len(text) < 40:
            content.save_analysis(int(row["id"]), _skipped())
            report.skipped += 1
            continue
        user = f"{brief}\n\nBron: {row['source']} / {row['channel'] or '-'}\n\nTekst:\n{text}"
        names = [str(row["author"] or "")]
        try:
            analysis = parse_analysis(ask_json(llm, system, user, max_tokens=3000), names)
        except (LLMError, ValueError):
            # Niet opslaan: de volgende run probeert dit item opnieuw. Geen tekst in de melding.
            report.failed += 1
            continue
        if not analysis.relevant:
            analysis = _skipped()
            report.skipped += 1
        else:
            report.done += 1
        content.save_analysis(int(row["id"]), analysis)
        if progress and (report.done + report.skipped + report.failed) % 10 == 0:
            progress(f"{report.done + report.skipped + report.failed} items verwerkt")
    return report


def _skipped() -> Analysis:
    return Analysis(False, "", "onbekend", "onbekend", "discover", "markt_context", "zorg", 1, False, ())


def cluster_pending(content: ContentStore, llm: LLM, system: str, *, chunk: int = 30) -> int:
    """Zet nieuwe items in bestaande clusters of maakt nieuwe. Bestaande id's blijven gelijk."""
    pending = content.unclustered()
    groups: dict[tuple[str, str], list[AnalysedItem]] = defaultdict(list)
    for item in pending:
        groups[(item.analysis.phase, item.analysis.theme)].append(item)
    assigned = 0
    for (phase, theme), items in groups.items():
        existing = [c for c in content.clusters(phase) if c.theme == theme]
        for start in range(0, len(items), chunk):
            assigned += _cluster_chunk(content, llm, system, phase, theme, existing, items[start : start + chunk])
            existing = [c for c in content.clusters(phase) if c.theme == theme]
    return assigned


def _cluster_chunk(content, llm, system, phase, theme, existing, items) -> int:
    by_id = {item.signal_id: item for item in items}
    existing_ids = {cluster.id for cluster in existing}
    choice: dict[int, tuple[str | None, str]] = {}
    if existing or len(items) > 1:
        listing = "\n".join(
            f"- {cluster.id}: {cluster.label} ({'; '.join(cluster.phrases[:3])})" for cluster in existing
        ) or "(nog geen)"
        new = "\n".join(f"- {item.signal_id}: {item.analysis.text_anonymized}" for item in items)
        user = f"Fase: {phase}\nThema: {theme}\n\nBestaande clusters:\n{listing}\n\nNieuwe items:\n{new}"
        try:
            data = ask_json(llm, system, user, max_tokens=4000)
        except LLMError:
            data = {}
        for entry in data.get("assignments") or []:
            if not isinstance(entry, dict):
                continue
            try:
                item_id = int(entry.get("item_id"))
            except (TypeError, ValueError):
                continue
            if item_id not in by_id or item_id in choice:
                continue
            cluster_id = entry.get("cluster_id")
            if cluster_id in existing_ids:
                choice[item_id] = (str(cluster_id), "")
            else:
                label = clean(str(entry.get("new_label") or ""))
                choice[item_id] = (None, label)
    created: dict[str, str] = {}
    for item_id, item in by_id.items():
        cluster_id, label = choice.get(item_id, (None, ""))
        if cluster_id is None:
            label = label or (item.analysis.prospect_phrases[0] if item.analysis.prospect_phrases else clip(item.analysis.text_anonymized, 60))
            key = label.casefold() if item_id in choice else f"#{item_id}"
            if key not in created:
                created[key] = content.create_cluster(phase, theme, clip(label, 80))
            cluster_id = created[key]
        content.assign(item_id, cluster_id)
    return len(by_id)


def raw_signal(conn: sqlite3.Connection, signal_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM signals WHERE id = ?", (signal_id,)).fetchone()
