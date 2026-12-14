from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from fesocials.content.llm import LLM, LLMError, ask_json
from fesocials.content.planner import Planner, Selection, SlotPlan, slots_for_week, week_start
from fesocials.content.prompts import load_prompt
from fesocials.content.schema import validate_schema
from fesocials.content.settings import ContentSettings
from fesocials.content.store import Cluster, ContentStore, DraftRow
from fesocials.content.validators import (
    PLACEHOLDER,
    ValidationContext,
    blocking,
    hard,
    hard_review,
    draft_texts,
    validate_draft,
)
from fesocials.text import clip

WEEKDAYS_NL = {
    "mon": "maandag",
    "tue": "dinsdag",
    "wed": "woensdag",
    "thu": "donderdag",
    "fri": "vrijdag",
    "sat": "zaterdag",
    "sun": "zondag",
}
PERSONA_TEXT = {
    "directie": "de directie: een directeur of oprichter, ik-vorm, met een eigen standpunt",
    "sales_partner": "een collega van sales en partners: ik-vorm, vanuit gesprekken met klanten en partners",
    "techniek": "iemand van techniek: ik- of wij-vorm, legt uit hoe sturing werkt zonder het te vertroebelen",
    "bedrijfspagina": "de bedrijfspagina van Friday Energy: wij-vorm",
}
RECENT_POSTS = 30  # zoveel eerdere posts gaan mee als geheugen tegen herhaling
REVIEW_POSTS = 15  # zoveel eerdere posts krijgt de eindcontrole volledig te zien
DETAIL_POSTS = 12  # van zoveel recente posts ziet de schrijver ook de kern, niet alleen de opening
THEME_NL = {
    "markt_context": "marktcontext",
    "rendement_risico": "rendement en risico",
    "controle": "controle",
    "techniek_veiligheid": "techniek en veiligheid",
    "proces": "proces en uitbetaling",
    "bewijs": "bewijs",
    "product": "product",
}


@dataclass
class Generator:
    root: Path
    settings: ContentSettings
    content: ContentStore
    llm: LLM  # indelen en clusteren
    writer: LLM | None = None  # schrijven en controleren; zonder writer doet llm alles
    knowledge: str = ""  # de kennisbundel (canon en werkwijze), vaste context bij schrijven en review
    briefings: dict = field(default_factory=dict)  # focus-id -> interne briefing (niet in git)

    def context(self, selection: Selection) -> str:
        """Kennisbundel, plus de briefing van de focus als deze post voor een speciale doelgroep is."""
        brief = self.briefings.get(selection.focus.id, "") if selection.focus else ""
        if not brief:
            return self.knowledge
        return f"{self.knowledge}\n\n# Briefing voor deze doelgroep: {selection.focus.label}\n\n{brief}"

    @property
    def pen(self) -> LLM:
        return self.writer or self.llm

    def prompt(self, name: str) -> str:
        return load_prompt(self.root, name)


@dataclass
class SlotResult:
    slot: SlotPlan
    selection: Selection
    draft: DraftRow | None
    reused: bool = False


def plan_week(
    gen: Generator,
    anchor: date,
    *,
    force: bool = False,
    progress=None,
) -> list[SlotResult]:
    """Maakt (of hergebruikt) de concepten voor één postweek en legt vast wat ervoor is gebruikt."""
    planner = Planner(gen.settings.plan, gen.settings.facts, gen.content)
    results: list[SlotResult] = []
    for slot in slots_for_week(gen.settings.plan, week_start(anchor)):
        existing = gen.content.draft(slot.date)
        if existing and not force:
            results.append(SlotResult(slot, _selection_stub(slot, existing), existing, reused=True))
            continue
        if existing:
            gen.content.delete_draft(slot.date)
        found = _approved_draft(gen, planner, slot, progress)
        if isinstance(found, Selection):  # geen enkele kandidaat haalde de controle
            results.append(SlotResult(slot, found, None))
            continue
        selection, payload = found
        info = selection_info(selection)
        gen.content.save_draft(
            slot_date=slot.date,
            phase=selection.phase,
            fmt=selection.format,
            persona=selection.persona,
            fallback=selection.fallback,
            review_passed=bool(payload["review"]["passed"]),
            payload=payload,
            selection=info,
            usage=selection.usage(),
        )
        results.append(SlotResult(slot, selection, gen.content.draft(slot.date)))
    return results


MAX_CANDIDATES = 6  # zoveel bronnen per slot proberen voordat het slot leeg blijft


def _source_key(selection: Selection) -> str:
    if selection.buy:
        return f"{selection.buy.kind}:{selection.buy.id}"
    return f"cluster:{selection.cluster.id}" if selection.cluster else ""


def _phase_order(planner: Planner, slot: SlotPlan) -> list[str]:
    """Eerst de fase van het slot, dan de andere fases als uitwijk."""
    others = planner.fallback_order(slot) if slot.phase == "buy" else [p for p in ("trust", "discover") if p != slot.phase]
    return [slot.phase, *[p for p in others if p != slot.phase]]


def _approved_draft(gen: Generator, planner: Planner, slot: SlotPlan, progress=None):
    """Schrijft net zo lang kandidaten tot er één de controle haalt.

    Een afgekeurde kandidaat komt nooit in Slack: het volgende onderwerp (of daarna een andere fase)
    wordt geprobeerd. Lukt het na MAX_CANDIDATES bronnen niet, dan blijft het slot leeg en zegt de
    selectie waarom, in plaats van een slechte post te leveren."""
    planner.exclude = set()
    tried: list[str] = []
    last: Selection | None = None
    phases = _phase_order(planner, slot)
    phase_index = 0
    while len(tried) < MAX_CANDIDATES and phase_index < len(phases):
        phase = phases[phase_index]
        selection = planner.select(slot, None if phase == slot.phase else phase)
        last = selection
        key = _source_key(selection)
        if selection.problem or not key or key in planner.exclude:
            phase_index += 1  # deze fase heeft geen vrije bron meer
            continue
        if progress:
            progress(f"{slot.date} {selection.phase}: concept schrijven ({key})")
        try:
            payload = generate_draft(gen, selection)
        except LLMError as exc:
            payload = {"review": {"passed": False, "issues": [str(exc)]}}
        if payload["review"]["passed"] and not payload.get("placeholders"):
            return selection, payload
        if payload.get("placeholders"):  # niet kant-en-klaar: er moet nog iets ingevuld worden
            payload["review"]["issues"] = [f"nog in te vullen: {', '.join(payload['placeholders'])}", *payload["review"]["issues"]]
        planner.exclude.add(key)
        tried.append(key)
        if progress:
            first = (payload["review"].get("issues") or ["afgekeurd"])[0]
            progress(f"  afgekeurd, volgende bron: {str(first)[:120]}")
    stub = last or Selection(slot=slot, phase=slot.phase, format="text", persona="")
    stub.problem = (
        f"geen goedgekeurde post na {len(tried)} bronnen" if tried else (stub.problem or "geen vrije bron")
    )
    return stub


def _selection_stub(slot: SlotPlan, row: DraftRow) -> Selection:
    return Selection(slot=slot, phase=row.phase, format=row.format, persona=row.persona, fallback=row.fallback)


def selection_info(selection: Selection) -> dict:
    cluster = selection.cluster
    return {
        "theme": cluster.theme if cluster else "",
        "segment": cluster.segment if cluster else "",
        "cluster_id": cluster.id if cluster else "",
        "summary": source_summary(selection),
        "buy": (
            {"kind": selection.buy.kind, "id": selection.buy.id, "label": selection.buy.label}
            if selection.buy
            else None
        ),
        "warm_cluster_id": selection.warm_cluster.id if selection.warm_cluster else "",
        "trust_case": selection.trust_case.id if selection.trust_case else "",
        "notes": list(selection.notes),
        "rubric": selection.rubric,
        "weekday": selection.slot.weekday,
        "focus": selection.focus.id if selection.focus else "",
        "focus_label": selection.focus.label if selection.focus else "",
        "cycle_week": selection.slot.cycle_week,
    }


def source_summary(selection: Selection) -> str:
    """De bron in woorden, zonder namen."""
    if selection.cluster:
        theme = THEME_NL.get(selection.cluster.theme, selection.cluster.theme)
        return f"{selection.phase.capitalize()}, {theme}: {selection.cluster.summary()}"
    if selection.buy:
        names = {"news": "productnieuws", "case": "klantcase", "offer": "aanbod"}
        return f"Buy, {names.get(selection.buy.kind, selection.buy.kind)}: {selection.buy.label}"
    return selection.phase.capitalize()


# --- één concept ---------------------------------------------------------------------------


def generate_draft(gen: Generator, selection: Selection) -> dict:
    system = gen.prompt(f"draft_{selection.phase}")
    problems: list[str] = []
    draft: dict = {}
    attempts = 3
    for attempt in range(attempts):
        user = build_user_message(gen, selection, problems)
        try:
            raw = ask_json(gen.pen, system, user, max_tokens=6000, context=gen.context(selection))
        except LLMError as exc:
            problems = [f"Het model gaf geen bruikbaar antwoord ({exc})."]
            continue
        draft = assemble(gen, selection, raw)
        ctx = validation_context(gen, selection)
        found = validate_schema({**draft, "review": {"passed": True, "issues": []}})
        issues = validate_draft(draft, ctx)
        # Alleen harde regels (feiten, privacy, doelgroep, bestaand aanbod, herhaling) keuren af.
        # Zachte punten (toon, opbouw, lengte, opmaak) gaan als notitie mee: de redactie leest zelf na.
        errors = [*found, *[str(i) for i in hard(issues)]]
        soft = [str(i) for i in issues if i not in hard(issues)]
        review_issues: list[str] = []
        # Is het al kapot, dan kost een LLM-review alleen geld. Alleen de laatste ronde krijgt hem altijd.
        if not errors or attempt == attempts - 1:
            review_issues = llm_review(gen, selection, draft, ctx)
        review_hard = hard_review(review_issues)
        problems = [*errors, *review_hard]
        notes = [*soft, *[i for i in review_issues if i not in review_hard]]
        draft["review"] = {"passed": not problems, "issues": [*problems, *notes]}
        if not problems:
            return draft
    if not draft:
        raise LLMError("; ".join(problems) or "geen concept gegenereerd")
    return draft


SIGNATURE = "Volle stroom vooruit."


def with_signature(post: str) -> str:
    """De merksignatuur precies één keer, als losse slotregel; alleen de hashtags staan eronder."""
    lines = [line for line in post.split("\n") if line.strip().rstrip(".").lower() != SIGNATURE.rstrip(".").lower()]
    while lines and not lines[-1].strip():
        lines.pop()
    hashtags: list[str] = []
    if lines and re.fullmatch(r"(#[\w-]+\s*)+", lines[-1].strip()):
        hashtags = [lines.pop().strip()]
        while lines and not lines[-1].strip():
            lines.pop()
    if not lines:
        return post
    return "\n".join([*lines, "", SIGNATURE, *hashtags])


def assemble(gen: Generator, selection: Selection, raw: dict) -> dict:
    """Zet het antwoord van het model om in het vaste concept. Meta komt uit de planning, niet van het model."""
    fmt = selection.format
    post = with_signature(str(raw.get("post_text") or "").replace("\r\n", "\n").strip())
    slides = [
        {"title": str(s.get("title") or "").strip(), "text": str(s.get("text") or "").strip()}
        for s in (raw.get("carousel_slides") or [])
        if isinstance(s, dict)
    ]
    poll = raw.get("poll") if isinstance(raw.get("poll"), dict) else None
    chart = raw.get("chart") if isinstance(raw.get("chart"), dict) else None
    comment = None  # de post gaat zonder link en zonder voorgestelde eerste reactie
    cluster_ids = [c.id for c in (selection.cluster, selection.warm_cluster) if c]
    facts_used = [
        str(x).strip()
        for x in (raw.get("facts_used") or [])
        if str(x).strip() and not _is_cluster_ref(str(x), cluster_ids)
    ]
    for forced in _forced_facts(selection):
        if forced not in facts_used:
            facts_used.append(forced)
    draft = {
        "slot_date": selection.slot.date.isoformat(),
        "phase": selection.phase,
        "format": fmt,
        "author_persona": selection.persona,
        "hook": str(raw.get("hook") or "").strip(),
        "post_text": post,
        "carousel_slides": slides if fmt == "carousel" else [],
        "poll": poll if fmt == "poll" else None,
        "chart": chart if fmt == "chart" else None,
        "cta": (str(raw.get("cta")).strip() if raw.get("cta") else ""),
        "first_comment": comment or None,
        "suggested_replies": [str(x).strip() for x in (raw.get("suggested_replies") or []) if str(x).strip()][:3],
        "source_cluster_ids": cluster_ids,
        "facts_used": facts_used,
        "placeholders": [],
        "review": {"passed": False, "issues": []},
    }
    found: list[str] = []
    for text in [*draft_texts(draft), draft["first_comment"] or "", *draft["suggested_replies"]]:
        for match in PLACEHOLDER.findall(text):
            if match not in found:
                found.append(match)
    draft["placeholders"] = found
    return draft


def _is_cluster_ref(fact_id: str, cluster_ids: list[str]) -> bool:
    """Het model zet de eigen bron soms in facts_used ('c0069', 'cluster.c0069', 'bron.c0069').
    Dat is geen feit uit het feitenblad maar de bron zelf, die al in source_cluster_ids staat."""
    return fact_id.strip().rsplit(".", 1)[-1] in cluster_ids


def _forced_facts(selection: Selection) -> list[str]:
    ids: list[str] = []
    if selection.buy:
        prefix = {"news": "news", "case": "case", "offer": "offer"}[selection.buy.kind]
        ids.append(f"{prefix}.{selection.buy.id}")
    if selection.trust_case:
        ids.append(f"case.{selection.trust_case.id}")
    return ids


def validation_context(gen: Generator, selection: Selection) -> ValidationContext:
    facts = gen.settings.facts
    clusters = [c for c in (selection.cluster, selection.warm_cluster) if c]
    source_texts: list[str] = []
    raw_texts: list[str] = []
    authors: list[str] = []
    for cluster in clusters:
        source_texts.extend(gen.content.cluster_texts(cluster))
        source_texts.extend(cluster.phrases)
        for row in gen.content.cluster_signals(cluster):
            raw_texts.append(f"{row['title']} {row['body']}")
            if row["author"]:
                authors.append(str(row["author"]))
    news = None
    news_ids: set[str] = set()
    previous = gen.content.recent_posts(selection.slot.date, RECENT_POSTS)
    if selection.buy and selection.buy.kind == "news":
        news = gen.content.news_item(int(selection.buy.id))
        news_ids.add(f"news.{selection.buy.id}")
    return ValidationContext(
        facts=facts,
        phase=selection.phase,
        format=selection.format,
        slot_year=selection.slot.date.year,
        weekday=selection.slot.weekday,
        known_cluster_ids={c.id for c in gen.content.clusters()},
        source_texts=source_texts,
        raw_texts=raw_texts,
        author_names=authors,
        news=news,
        length=gen.settings.plan.length[selection.phase],
        rubric=selection.rubric,
        news_ids=news_ids,
        previous_hooks=[hook for _, _, hook, _ in previous if hook],
        previous_texts=[text for _, _, _, text in previous if text],
    )


# --- prompts voor het model ----------------------------------------------------------------


def build_user_message(gen: Generator, selection: Selection, problems: list[str]) -> str:
    facts = gen.settings.facts
    plan = gen.settings.plan
    slot = selection.slot
    lines: list[str] = [
        f"Slot: {WEEKDAYS_NL[slot.weekday]} {slot.date.isoformat()}, fase {selection.phase}, format {selection.format}.",
        f"Afzender (author_persona): {selection.persona}, dus {PERSONA_TEXT[selection.persona]}.",
    ]
    low, high = plan.length[selection.phase]
    if selection.format == "text":
        lines.append(f"Lengte van post_text: richtlijn {low} tot {high} tekens.")
    if selection.rubric:
        lines.append(f'Rubriek: "{selection.rubric}" (zie de regels).')
    lines.append("")
    lines.append("Feitenblad (id, tekst). Alleen hieruit en uit de bronnen hieronder mag je feiten halen:")
    for fact_id, text in facts.fact_lines().items():
        if fact_id.startswith("case.") and selection.phase != "buy" and not _is_trust_case(selection, fact_id):
            lines.append(f"[{fact_id}] (case beschikbaar in het casebestand)")
        else:
            lines.append(f"[{fact_id}] {text}")
    if not facts.public_numbers:
        lines.append("Er zijn geen publieke rendements- of terugverdientijdcijfers. Noem er geen.")
    if not facts.public_algorithm_notes:
        lines.append("Er zijn geen publieke notities over algoritmes. Zeg niets over hoe de sturing rekent.")
    lines.append("")
    for label, cluster in (("Bron-cluster", selection.cluster), ("Warme vragen van prospects (Buy)", selection.warm_cluster)):
        if cluster:
            lines.extend(_cluster_block(gen, label, cluster))
    if selection.cluster and selection.phase == "trust" and not selection.cluster.evidence_available:
        lines.append(
            "Er is geen bewijs om dit bezwaar stellig te beantwoorden. Maak er een open vraag aan de doelgroep van, "
            "zonder stellige claim."
        )
    if selection.trust_case:
        lines.append(f"Casus voor de carrousel (alleen deze case): {_case_block(selection.trust_case)}")
    if selection.buy:
        lines.extend(_buy_block(gen, selection))
    if selection.focus:
        focus = selection.focus
        lines.append("")
        lines.append(f"Doelgroep van deze post: {focus.label}. Schrijf voor deze lezer.")
        if focus.instruction:
            lines.append(focus.instruction)
        if gen.briefings.get(focus.id):
            lines.append("Volg de briefing voor deze doelgroep bovenaan. Wat daar [INTERN] heet, komt nooit in de post.")
    lines.extend(_history_block(gen, selection))
    lines.append("")
    lines.append("Alleen platte tekst: geen carrousel, poll of grafiek, geen link, first_comment is null.")
    if problems:
        lines.append("")
        lines.append("De vorige versie werd afgekeurd. Herschrijf het concept en los dit op:")
        lines.extend(f"- {problem}" for problem in problems)
    return "\n".join(lines)


def _history_block(gen: Generator, selection: Selection) -> list[str]:
    """Wat eerder is gepost en wat de redactie ervan leerde, zodat het volgende concept anders en beter is."""
    lines: list[str] = []
    lessons = gen.content.latest_lessons()
    if lessons:
        lines.append("")
        lines.append(
            "Lessen uit de feedback op eerdere posts. Volg ze, behalve waar ze botsen met de regels of het "
            "feitenblad: die gaan altijd voor. Een les is nooit een bron voor een feit."
        )
        lines.extend(f"- {lesson}" for lesson in lessons)
    previous = gen.content.recent_posts(selection.slot.date, RECENT_POSTS)
    if previous:
        lines.append("")
        lines.append(
            "Eerdere posts. Zeg niet opnieuw hetzelfde, ook niet in andere woorden: geen zelfde kernpunt, "
            "mechanisme-uitleg, voorbeeld of opening. Gaat je bron over hetzelfde als een eerdere post, kies dan "
            "een duidelijk ander punt uit die bron:"
        )
        for index, (day, phase, hook, text) in enumerate(previous):
            first = next((line for line in text.splitlines() if line.strip()), "")
            if index < DETAIL_POSTS:
                core = " ".join(line.strip() for line in text.splitlines() if line.strip())
                lines.append(f"- {day.isoformat()} {phase}: {clip(core, 350)}")
            else:
                lines.append(f"- {day.isoformat()} {phase}: {clip(hook or first, 160)}")
    return lines


def _is_trust_case(selection: Selection, fact_id: str) -> bool:
    return bool(selection.trust_case and fact_id == f"case.{selection.trust_case.id}")


def _cluster_block(gen: Generator, label: str, cluster: Cluster) -> list[str]:
    lines = [
        f"{label} {cluster.id}: {cluster.label}",
        f"  fase {cluster.phase}, thema {cluster.theme}, segment {cluster.segment}, rol {cluster.role}",
        f"  {cluster.frequency} keer gehoord in {len(cluster.sources)} bronnen, pijn {cluster.pain}, "
        f"bewijs beschikbaar: {'ja' if cluster.evidence_available else 'nee'}",
    ]
    if cluster.latest:
        lines.append(f"  nieuwste item: {cluster.latest.isoformat()} (is het recent, haak dan aan bij wat nu speelt)")
    if cluster.phrases:
        lines.append("  prospect_phrases: " + "; ".join(cluster.phrases))
    lines.append("  bronfragmenten (geanonimiseerd, soms ingekort; noem ze nooit als bron):")
    for text in gen.content.cluster_texts(cluster, limit=6):
        lines.append(f"  - {clip(text, 1500)}")
    return lines


def _case_block(case) -> str:
    return json.dumps(
        {
            "id": case.id,
            "name": case.name,
            "sector": case.sector or None,
            "system": case.system or None,
            "situation": case.situation or None,
            "results": list(case.results),
            "quote": case.quote or None,
            "learnings": case.learnings or None,
        },
        ensure_ascii=False,
    )


def _buy_block(gen: Generator, selection: Selection) -> list[str]:
    buy = selection.buy
    facts = gen.settings.facts
    if buy.kind == "case":
        case = facts.case(buy.id)
        return [
            f"Buy-bron: klantcase {buy.id} (alleen deze case; ontbrekende velden worden [INVULLEN: ...]): "
            f"{_case_block(case)}",
            "Gebruik als harde actie: gesprek aanvragen (bijvoorbeeld \"Plan een gesprek\").",
        ]
    if buy.kind == "offer":
        offer = facts.offer(buy.id)
        description = offer.description or "(nog geen beschrijving: gebruik [INVULLEN: ...])"
        action = {"partner": "partner worden"}.get(offer.id, "gesprek aanvragen")
        return [
            f"Buy-bron: aanbod {offer.id} ({offer.name}): {description}",
            f"Gebruik als harde actie: {action}.",
        ]
    item = gen.content.news_item(int(buy.id))
    return [
        f"Buy-bron: productnieuws {buy.id}.",
        f"  wat is er nieuw: {item.what}",
        f"  sector: {item.sector or '(niet opgegeven)'}",
        f"  uitkomst voor de klant: {item.outcome or '(niet opgegeven)'}",
        f"  bewijs: {item.evidence or '(geen)'}",
        f"  gewenste actie: {item.action or '(niet opgegeven: kies uit gesprek aanvragen of partner worden)'}",
    ]


def llm_review(gen: Generator, selection: Selection, draft: dict, ctx: ValidationContext) -> list[str]:
    system = gen.prompt("review")
    body = {key: value for key, value in draft.items() if key != "review"}
    facts = "\n".join(f"[{k}] {v}" for k, v in gen.settings.facts.fact_lines().items())
    parts = [f"Fase: {selection.phase}", f"Format: {selection.format}", "", "Feitenblad:", facts, ""]
    if ctx.source_texts:
        parts.append("Bron (geanonimiseerd):")
        parts.extend(f"- {clip(text, 300)}" for text in ctx.source_texts[:10])
        parts.append("")
    if ctx.news:
        parts.append(f"Nieuwsitem: {ctx.news.text()}")
        parts.append("")
    previous = gen.content.recent_posts(selection.slot.date, REVIEW_POSTS)
    if previous:
        parts.append("Eerdere posts (voor punt 13: zegt het concept inhoudelijk hetzelfde als een van deze?):")
        for day, phase, hook, text in previous:
            parts.append(f"- {day.isoformat()} {phase}: {clip(text or hook, 700)}")
        parts.append("")
    parts.append("Concept:")
    parts.append(json.dumps(body, ensure_ascii=False, indent=1))
    try:
        data = ask_json(gen.pen, system, "\n".join(parts), max_tokens=3000, context=gen.context(selection))
    except LLMError:
        return ["De review kon niet draaien. Controleer dit concept zelf."]
    if data.get("passed") is True:
        return []
    issues = [str(item).strip() for item in (data.get("issues") or []) if str(item).strip()]
    return issues or ["De review keurde het concept af zonder toelichting."]
