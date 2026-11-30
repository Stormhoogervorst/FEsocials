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


def day_messages(row: DraftRow) -> list[dict]:
    payload = row.payload
    head = [context_line(row), f"Bron: {row.selection.get('summary') or '-'}"]
    head.extend(flags(row))
    head.extend(["", INSTRUCTION, f"{MARKER} {row.slot_date.isoformat()}"])
    messages = [_plain("\n".join(head)), _plain(str(payload.get("post_text") or ""))]

    extra: list[str] = []
    slides = payload.get("carousel_slides") or []
    if slides:
        extra.append("Slide-outline:")
        for index, slide in enumerate(slides, start=1):
            extra.append(f"{index}. {slide.get('title', '')}")
            if slide.get("text"):
                extra.append(f"   {slide['text']}")
        extra.append("")
    poll = payload.get("poll")
    if poll:
        extra.append(f"Poll: {poll.get('question', '')}")
        extra.extend(f"- {option}" for option in poll.get("options") or [])
        extra.append("")
    chart = payload.get("chart")
    if chart:
        extra.append(f"Datavraag: {chart.get('data_question', '')}")
        extra.append(f"Grafiek: {chart.get('description', '')}")
        extra.append("")
    if payload.get("first_comment"):
        extra.append("Voorstel eerste reactie (met link en UTM):")
        extra.append(str(payload["first_comment"]))
        extra.append("")
    replies = payload.get("suggested_replies") or []
    if replies:
        extra.append("Voorbereide antwoorden en vervolgvragen:")
        extra.extend(f"{index}. {reply}" for index, reply in enumerate(replies, start=1))
    if extra:
        messages.append(_plain("\n".join(extra).rstrip()))
    return messages
