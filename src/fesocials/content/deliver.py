from __future__ import annotations

from fesocials.content.feedback import INSTRUCTION, MARKER
from fesocials.content.generate import WEEKDAYS_NL, SlotResult
from fesocials.content.store import DraftRow
from fesocials.text import MONTHS

FORMAT_NL = {"text": "tekstpost", "carousel": "carrousel", "chart": "grafiek", "poll": "poll"}
PERSONA_NL = {
    "directie": "directie",
    "sales_partner": "sales/partner",
    "techniek": "techniek",
    "bedrijfspagina": "bedrijfspagina",
}


def _plain(text: str) -> dict:
    # mrkdwn uit: Slack laat de tekst staan zoals hij is, zodat hij zonder nabewerking te plakken is.
    return {"text": text, "mrkdwn": False}


def _day(row_date, weekday: str) -> str:
    return f"{WEEKDAYS_NL[weekday]} {row_date.day} {MONTHS[row_date.month - 1]}"


def _weekday_key(row: DraftRow) -> str:
    return str(row.selection.get("weekday") or ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[row.slot_date.weekday()])


def context_line(row: DraftRow) -> str:
    return " · ".join(
        [
            _day(row.slot_date, _weekday_key(row)),
            row.phase.capitalize(),
            FORMAT_NL.get(row.format, row.format),
            f"afzender: {PERSONA_NL.get(row.persona, row.persona)}",
        ]
    )


def flags(row: DraftRow) -> list[str]:
    out: list[str] = []
    placeholders = row.payload.get("placeholders") or []
    if placeholders:
        out.append(f"LET OP: {len(placeholders)} [INVULLEN]-placeholder(s). Vul die in vóór je plaatst.")
    if row.fallback:
        notes = [n for n in row.selection.get("notes") or [] if "fallback" in n.lower()]
        out.append("FALLBACK: " + (notes[0] if notes else "dit slot is op een andere fase ingevuld."))
    review = row.payload.get("review") or {}
    if not review.get("passed", False):
        out.append("REVIEW NIET GEHAALD:")
        out.extend(f"  - {issue}" for issue in review.get("issues") or [])
    else:
        warnings = [i for i in review.get("issues") or [] if str(i).startswith("(waarschuwing)")]
        out.extend(f"Let op: {issue}" for issue in warnings)
    return out


def week_messages(results: list[SlotResult], *, notice: str = "") -> list[dict]:
    if not results:
        return [_plain("Geen slots deze week.")]
    first, last = results[0].slot.date, results[-1].slot.date
    head = (
        f"Weekoverzicht · {first.day} {MONTHS[first.month - 1]} t/m {last.day} {MONTHS[last.month - 1]} "
        f"· cyclusweek {results[0].slot.cycle_week} van 4"
    )
    lines = [head, ""]
    if notice:
        lines.extend([notice, ""])
    for result in results:
        row = result.draft
        if row is None:
            lines.append(f"{_day(result.slot.date, result.slot.weekday)} · {result.slot.phase.capitalize()}")
            lines.append(f"  Geen concept: {result.selection.problem}")
            lines.append("")
            continue
        lines.append(context_line(row))
        lines.append(f"  Bron: {row.selection.get('summary') or '-'}")
        lines.append(f"  Hook: {row.payload.get('hook', '')}")
        for flag in flags(row):
            lines.append(f"  {flag}")
        lines.append("")
    lines.append("De volledige tekst volgt op elke postdag om 08:00. Er wordt nooit automatisch gepost.")
    return [_plain("\n".join(lines).rstrip())]


POSTS_INTRO = (
    "{count} LinkedIn-posts voor de week van {start}. Elke post staat klaar om te kopiëren; "
    "de foto voeg je zelf toe. Er wordt nooit automatisch gepost.\n"
    "Reageer op de regel boven een post met ✅ geplaatst, ✏️ aangepast geplaatst (definitieve tekst in de thread) "
    "of ❌ niet gebruikt (reden in de thread). Cijfers na een week in de thread, bijvoorbeeld: "
    "1200 vertoningen, 34 likes, 5 reacties."
)


def _warning(row: DraftRow) -> str:
    """Eén korte regel als er iets is wat je vóór het plaatsen moet doen, anders niets."""
    placeholders = row.payload.get("placeholders") or []
    if placeholders:
        return f"⚠️ Vul eerst in: {', '.join(placeholders)}"
    review = row.payload.get("review") or {}
    if not review.get("passed", False):
        issues = [str(i) for i in review.get("issues") or [] if not str(i).startswith("(waarschuwing)")]
        first = issues[0] if issues else "de controle keurde hem af"
        return "⚠️ Niet door de controle: " + (first if len(first) <= 200 else first[:197] + "...")
    return ""


def posts_messages(results: list[SlotResult]) -> list[dict]:
    """De posts van een week: per post een korte kopregel en daaronder de tekst als eigen bericht."""
    rows = [r.draft for r in results if r.draft]
    if not rows:
        problems = "; ".join(r.selection.problem for r in results if r.selection.problem) or "geen bronnen"
        return [_plain(f"Deze week geen posts: {problems}")]
    first = rows[0].slot_date
    intro = POSTS_INTRO.format(count=len(rows), start=f"{first.day} {MONTHS[first.month - 1]}")
    missing = [r for r in results if not r.draft]
    for result in missing:
        intro += (
            f"\nDe post voor {_day(result.slot.date, result.slot.weekday)} ontbreekt: "
            f"{result.selection.problem or 'geen bron'}."
        )
    messages = [_plain(intro)]
    for index, row in enumerate(rows, start=1):
        audience = f" · voor {row.selection['focus_label']}" if row.selection.get("focus_label") else ""
        head = f"Post {index} van {len(rows)}{audience} · plaatsen op {_day(row.slot_date, _weekday_key(row))} · {MARKER} {row.slot_date.isoformat()}"
        warning = _warning(row)
        if warning:
            head += "\n" + warning
        messages.append(_plain(head))
        messages.append(_plain(str(row.payload.get("post_text") or "")))
    return messages


def day_messages(row: DraftRow) -> list[dict]:
    payload = row.payload
    head = [context_line(row), f"Bron: {row.selection.get('summary') or '-'}"]
    head.extend(flags(row))
    head.extend(["", INSTRUCTION, f"{MARKER} {row.slot_date.isoformat()}"])
    # Alleen de kopregel en de tekst: geen slides, link of voorbereide antwoorden meer.
    return [_plain("\n".join(head)), _plain(str(payload.get("post_text") or ""))]
