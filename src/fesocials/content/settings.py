from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import yaml

from fesocials.errors import ConfigError

PHASES = ("discover", "trust", "buy")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
PERSONAS = ("directie", "sales_partner", "techniek", "bedrijfspagina")
FORMATS = ("text", "carousel", "chart", "poll")
THEMES = (
    "markt_context",
    "rendement_risico",
    "controle",
    "techniek_veiligheid",
    "proces",
    "bewijs",
    "product",
)


@dataclass(frozen=True)
class Case:
    id: str
    name: str
    sector: str = ""
    system: str = ""
    situation: str = ""
    results: tuple[str, ...] = ()
    quote: str = ""
    learnings: str = ""

    @property
    def filled(self) -> int:
        """Aantal ingevulde velden. Een rijkere case gaat voor in de Buy-pool."""
        return sum(
            bool(value)
            for value in (self.sector, self.system, self.situation, self.results, self.quote, self.learnings)
        )

    def text(self) -> str:
        parts = [self.name, self.sector, self.system, self.situation, self.quote, self.learnings]
        parts.extend(self.results)
        return " ".join(part for part in parts if part)


@dataclass(frozen=True)
class Offer:
    id: str
    name: str
    description: str = ""


@dataclass(frozen=True)
class Facts:
    company_name: str
    website: str
    positioning: str
    tone: str
    recognitions: tuple[str, ...]
    products: tuple[tuple[str, str, str], ...]  # id, naam, samenvatting
    sectors: tuple[str, ...]
    approved_claims: tuple[str, ...]
    offers: tuple[Offer, ...]
    ctas: dict
    public_numbers: tuple[str, ...]
    public_algorithm_notes: tuple[str, ...]
    cases: tuple[Case, ...]

    def case(self, case_id: str) -> Case | None:
        return next((case for case in self.cases if case.id == case_id), None)

    def offer(self, offer_id: str) -> Offer | None:
        return next((offer for offer in self.offers if offer.id == offer_id), None)

    def fact_lines(self) -> dict[str, str]:
        """Alle feiten met een vast id, zodat een concept kan noemen wat het gebruikte."""
        lines: dict[str, str] = {
            "company.positioning": self.positioning,
            "company.tone": self.tone,
        }
        for index, text in enumerate(self.recognitions, start=1):
            lines[f"company.recognition.{index}"] = text
        for pid, name, summary in self.products:
            lines[f"product.{pid}"] = f"{name}: {summary}"
        for index, text in enumerate(self.approved_claims, start=1):
            lines[f"claim.{index}"] = text
        for index, text in enumerate(self.public_numbers, start=1):
            lines[f"number.{index}"] = text
        for index, text in enumerate(self.public_algorithm_notes, start=1):
            lines[f"algorithm.{index}"] = text
        for offer in self.offers:
            lines[f"offer.{offer.id}"] = f"{offer.name}: {offer.description}".rstrip(": ")
        for case in self.cases:
            lines[f"case.{case.id}"] = case.text()
        return lines

    def known_ids(self) -> set[str]:
        return set(self.fact_lines())

    def text(self) -> str:
        """Alle toegestane brontekst, voor het controleren van getallen en namen."""
        return "\n".join(self.fact_lines().values())

    def strict_text(self) -> str:
        """Bronnen voor rendementscijfers: alleen publieke cijfers en cases."""
        parts = list(self.public_numbers)
        parts.extend(case.text() for case in self.cases)
        return "\n".join(parts)


@dataclass(frozen=True)
class Rotation:
    cluster_weeks: int = 6
    growth_factor: float = 1.5
    growth_min_extra: int = 3
    buy_weeks: int = 8
    min_return_weeks: int = 3  # ook een sterk gegroeid cluster komt niet eerder terug dan dit
    fresh_days: int = 10  # een cluster met een item van hooguit zoveel dagen oud is actueel ...
    fresh_factor: float = 1.5  # ... en krijgt zoveel keer voorrang


@dataclass(frozen=True)
class Focus:
    """Een doelgroep die tot een einddatum elke week één post krijgt."""

    id: str
    label: str
    until: date
    weekdays: tuple[str, ...]  # per cyclusweek (1 tot 4): op welke dag de focuspost valt
    topics: tuple[str, ...] = ()  # onderwerpen waaruit bij voorkeur een bron komt
    offer: str = ""  # aanbod voor een Buy-post
    briefing: str = ""  # pad naar een interne briefing (niet in git), gaat mee als context
    instruction: str = ""  # korte opdracht voor de schrijver


@dataclass(frozen=True)
class PlanConfig:
    timezone: str
    posts_per_week: int
    cycle_start: date
    slots: dict[str, str]
    flex_pattern: tuple[str, ...]
    buy_pool: tuple[str, ...]
    targets: dict[str, int]
    two_per_week: dict
    rotation: Rotation
    personas: dict[str, str]
    persona_overrides: dict[str, str]
    formats: dict[str, tuple[str, ...]]
    length: dict[str, tuple[int, int]]
    utm: dict[str, str]
    llm: dict = field(default_factory=dict)
    knowledge: dict = field(default_factory=dict)
    focus: tuple[Focus, ...] = ()
    publish_days: tuple[str, ...] = ()  # op welke dagen de posts van een week geplaatst worden (in volgorde)


@dataclass(frozen=True)
class ContentSettings:
    plan: PlanConfig
    facts: Facts


def load_content(root: Path) -> ContentSettings:
    return ContentSettings(
        plan=load_plan(root / "config" / "content_plan.yaml"),
        facts=load_facts(root / "config" / "friday_facts.yaml", root / "config" / "friday_cases.yaml"),
    )


def _read(path: Path) -> dict:
    if not path.exists():
        raise ConfigError(f"Bestand ontbreekt: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name} is geen geldige YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path.name} moet een mapping zijn.")
    return raw


def _list(raw: object, label: str) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{label} moet een lijst zijn.")
    return raw


def _strings(raw: object, label: str) -> tuple[str, ...]:
    return tuple(str(item).strip() for item in _list(raw, label) if str(item).strip())


def load_facts(facts_path: Path, cases_path: Path) -> Facts:
    raw = _read(facts_path)
    company = raw.get("company") or {}
    products = []
    for item in _list(raw.get("products"), "products"):
        if not isinstance(item, dict) or not item.get("id") or not item.get("name"):
            raise ConfigError("Elk product heeft id en name nodig.")
        products.append((str(item["id"]), str(item["name"]), str(item.get("summary") or "")))
    offers = []
    for item in _list(raw.get("offers"), "offers"):
        if not isinstance(item, dict) or not item.get("id") or not item.get("name"):
            raise ConfigError("Elk aanbod heeft id en name nodig.")
        offers.append(Offer(str(item["id"]), str(item["name"]), str(item.get("description") or "").strip()))

    cases: list[Case] = []
    seen: set[str] = set()
    for item in _list(_read(cases_path).get("cases"), "cases"):
        if not isinstance(item, dict) or not item.get("id") or not item.get("name"):
            raise ConfigError("Elke case heeft id en name nodig.")
        case_id = str(item["id"]).strip()
        if case_id in seen:
            raise ConfigError(f"case id komt vaker voor: {case_id}")
        seen.add(case_id)
        cases.append(
            Case(
                id=case_id,
                name=str(item["name"]).strip(),
                sector=str(item.get("sector") or "").strip(),
                system=str(item.get("system") or "").strip(),
                situation=str(item.get("situation") or "").strip(),
                results=_strings(item.get("results"), f"case {case_id}: results"),
                quote=str(item.get("quote") or "").strip(),
                learnings=str(item.get("learnings") or "").strip(),
            )
        )
    return Facts(
        company_name=str(company.get("name") or "Friday Energy"),
        website=str(company.get("website") or "").rstrip("/"),
        positioning=str(company.get("positioning") or ""),
        tone=str(company.get("tone") or ""),
        recognitions=_strings(company.get("recognitions"), "company.recognitions"),
        products=tuple(products),
        sectors=_strings(raw.get("sectors"), "sectors"),
        approved_claims=_strings(raw.get("approved_claims"), "approved_claims"),
        offers=tuple(offers),
        ctas=raw.get("ctas") or {},
        public_numbers=_strings(raw.get("public_numbers"), "public_numbers"),
        public_algorithm_notes=_strings(raw.get("public_algorithm_notes"), "public_algorithm_notes"),
        cases=tuple(cases),
    )


def load_plan(path: Path) -> PlanConfig:
    raw = _read(path)
    start = raw.get("cycle_start_date")
    if isinstance(start, datetime):
        start = start.date()
    elif isinstance(start, str):
        try:
            start = date.fromisoformat(start)
        except ValueError as exc:
            raise ConfigError("cycle_start_date moet een datum zijn (JJJJ-MM-DD).") from exc
    if not isinstance(start, date):
        raise ConfigError("cycle_start_date ontbreekt of is geen datum.")
    if start.weekday() != 1:
        raise ConfigError("cycle_start_date moet een dinsdag zijn.")

    per_week = raw.get("posts_per_week", 3)
    if per_week not in (2, 3):
        raise ConfigError("posts_per_week moet 2 of 3 zijn.")

    slots = {str(key): str(value) for key, value in (raw.get("slots") or {}).items()}
    for key in slots:
        if key not in WEEKDAYS:
            raise ConfigError(f"slots: onbekende dag '{key}'.")
    two = raw.get("two_per_week") or {}
    flex = tuple(str(item) for item in _list(raw.get("flex_pattern_by_cycle_week"), "flex_pattern_by_cycle_week"))
    if len(flex) != 4 or any(item not in PHASES for item in flex):
        raise ConfigError("flex_pattern_by_cycle_week moet vier fases bevatten.")
    for phase in (*slots.values(), *[v for k, v in two.items() if k in WEEKDAYS]):
        if phase not in (*PHASES, "flex"):
            raise ConfigError(f"onbekende fase '{phase}' in de planning.")

    rotation_raw = raw.get("rotation") or {}
    rotation = Rotation(
        cluster_weeks=int(rotation_raw.get("cluster_weeks", 6)),
        growth_factor=float(rotation_raw.get("growth_factor", 1.5)),
        growth_min_extra=int(rotation_raw.get("growth_min_extra", 3)),
        buy_weeks=int(rotation_raw.get("buy_weeks", 8)),
        min_return_weeks=int(rotation_raw.get("min_return_weeks", 3)),
        fresh_days=int(rotation_raw.get("fresh_days", 10)),
        fresh_factor=float(rotation_raw.get("fresh_factor", 1.5)),
    )
    personas = raw.get("personas") or {}
    persona_map = {phase: str(personas.get(phase) or "") for phase in PHASES}
    overrides = {str(k): str(v) for k, v in (personas.get("theme_overrides") or {}).items()}
    for value in (*persona_map.values(), *overrides.values()):
        if value not in PERSONAS:
            raise ConfigError(f"onbekende author_persona '{value}'.")
    formats_raw = raw.get("formats") or {}
    formats = {phase: tuple(str(f) for f in formats_raw.get(phase, ("text",))) for phase in PHASES}
    for phase, values in formats.items():
        if not values or any(value not in FORMATS for value in values):
            raise ConfigError(f"formats.{phase} bevat een onbekend format.")
    length_raw = raw.get("length") or {}
    length = {
        phase: (int((length_raw.get(phase) or [800, 1500])[0]), int((length_raw.get(phase) or [800, 1500])[1]))
        for phase in PHASES
    }
    targets = {phase: int((raw.get("targets_per_cycle") or {}).get(phase, 0)) for phase in PHASES}
    return PlanConfig(
        timezone=str(raw.get("timezone") or "Europe/Amsterdam"),
        posts_per_week=int(per_week),
        cycle_start=start,
        slots=slots,
        flex_pattern=flex,
        buy_pool=_strings(raw.get("buy_pool") or ["product_news", "cases", "offers"], "buy_pool"),
        targets=targets,
        two_per_week={str(k): v for k, v in two.items()},
        rotation=rotation,
        personas=persona_map,
        persona_overrides=overrides,
        formats=formats,
        length=length,
        utm={str(k): str(v) for k, v in (raw.get("utm") or {}).items()},
        llm=raw.get("llm") or {},
        knowledge=raw.get("knowledge") or {},
        focus=_focus(raw.get("focus") or []),
        publish_days=_publish_days(raw.get("publish_days") or []),
    )


def _focus(raw: object) -> tuple[Focus, ...]:
    if not isinstance(raw, list):
        raise ConfigError("focus moet een lijst zijn.")
    out: list[Focus] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not item.get("id") or not item.get("until"):
            raise ConfigError(f"focus {index}: id en until zijn nodig.")
        weekdays = tuple(str(d) for d in item.get("weekdays_by_cycle_week") or [])
        if len(weekdays) != 4 or any(d not in WEEKDAYS for d in weekdays):
            raise ConfigError(f"focus {item['id']}: weekdays_by_cycle_week moet vier dagen hebben (tue, thu, fri, ...).")
        until = item["until"]
        out.append(
            Focus(
                id=str(item["id"]),
                label=str(item.get("label") or item["id"]),
                until=until if isinstance(until, date) else date.fromisoformat(str(until)),
                weekdays=weekdays,
                topics=tuple(str(t) for t in item.get("topics") or []),
                offer=str(item.get("offer") or ""),
                briefing=str(item.get("briefing") or ""),
                instruction=str(item.get("instruction") or "").strip(),
            )
        )
    return tuple(out)


def _publish_days(raw: object) -> tuple[str, ...]:
    days = tuple(str(d) for d in raw) if isinstance(raw, list) else ()
    if any(d not in WEEKDAYS for d in days):
        raise ConfigError("publish_days: gebruik mon, tue, wed, thu, fri, sat of sun.")
    return days
