"""Terugkoppeling uit Slack, en lessen voor de volgende concepten.

Elk concept van de dag krijgt in Slack een regel "Concept-ID: JJJJ-MM-DD". Wie het concept
gebruikt, reageert met een emoji:

    ✅  geplaatst zoals het was
    ✏️  aangepast geplaatst (de definitieve tekst in de thread)
    ❌  niet gebruikt (de reden in de thread)

Cijfers komen later als antwoord in de thread, bijvoorbeeld "1200 vertoningen, 34 likes,
5 reacties". De server leest dit met een Slack-bottoken; LinkedIn wordt er niet voor gelezen.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fesocials.content.llm import LLM, LLMError, ask_json
from fesocials.content.store import ContentStore, Feedback
from fesocials.errors import ConfigError

MARKER = "Concept-ID:"
_MARKER_RE = re.compile(r"Concept-ID:\s*(\d{4}-\d{2}-\d{2})")
INSTRUCTION = (
    "Feedback: reageer met ✅ geplaatst, ✏️ aangepast geplaatst (definitieve tekst in de thread) "
    "of ❌ niet gebruikt (reden in de thread). Cijfers na een week in de thread, "
    "bijvoorbeeld: 1200 vertoningen, 34 likes, 5 reacties."
)

# Slack-namen van de emoji. De volgorde bepaalt wat wint als er meer dan één staat.
_STATUS_BY_REACTION = (
    ("aangepast", {"pencil2", "pencil", "memo", "writing_hand", "lower_left_fountain_pen"}),
    ("geplaatst", {"white_check_mark", "heavy_check_mark", "ballot_box_with_check", "white_tick"}),
    ("afgewezen", {"x", "no_entry", "no_entry_sign", "negative_squared_cross_mark", "-1", "thumbsdown"}),
)
_METRICS = {
    "impressions": r"vertoningen|impressies|impressions|weergaven|views",
    "likes": r"likes?|vind-ik-leuks?|reactions",
    "comments": r"reacties|reactie|comments?|opmerkingen",
    "reposts": r"reposts?|gedeeld|shares?",
    "clicks": r"klikken|kliks|clicks?",
}
_NUMBER = r"(\d{1,3}(?:[.\s]\d{3})+|\d+)"
# Hoe lang na de kopregel een bericht van de bot nog bij hetzelfde concept hoort.
_GROUP_SECONDS = 180


def status_from_reactions(names: set[str]) -> str:
    for status, emoji in _STATUS_BY_REACTION:
        if names & emoji:
            return status
    return ""


def parse_metrics(text: str) -> dict[str, int]:
    """Haalt cijfers uit vrije tekst: '1.200 vertoningen, 34 likes en 5 reacties'."""
    found: dict[str, int] = {}
    lowered = text.casefold()
    for key, words in _METRICS.items():
        match = re.search(rf"{_NUMBER}\s*(?:{words})\b", lowered) or re.search(
            rf"\b(?:{words})\s*[:=]?\s*{_NUMBER}", lowered
        )
        if match:
            found[key] = int(re.sub(r"[.\s]", "", match.group(1)))
    return found


def _is_metrics_only(text: str) -> bool:
    """Een antwoord dat alleen uit cijfers bestaat, is geen tekst en geen reden."""
    if not parse_metrics(text):
        return False
    rest = text.casefold()
    for words in _METRICS.values():
        rest = re.sub(rf"(?:{words})", " ", rest)
    rest = re.sub(rf"{_NUMBER}|[\s,.;:+=&-]|\ben\b|\band\b", " ", rest)
    return not rest.strip()


@dataclass
class ThreadSummary:
    status: str = ""
    final_text: str = ""
    note: str = ""
    metrics: dict[str, int] = field(default_factory=dict)
    ts: str = ""


def summarize(group: list[dict], replies: list[dict]) -> ThreadSummary:
    """Zet de berichten van één concept (kop, tekst, extra's) en de antwoorden om in feedback."""
    reactions: set[str] = set()
    for message in [*group, *replies]:
        for reaction in message.get("reactions") or []:
            reactions.add(str(reaction.get("name") or "").split("::")[0])
    status = status_from_reactions(reactions)
    metrics: dict[str, int] = {}
    texts: list[str] = []
    for reply in sorted(replies, key=lambda m: float(m.get("ts") or 0)):
        if reply.get("bot_id") or reply.get("subtype"):
            continue
        text = str(reply.get("text") or "").strip()
        if not text:
            continue
        metrics.update(parse_metrics(text))  # later antwoord wint: de cijfers groeien nog
        if not _is_metrics_only(text):
            texts.append(text)
    final_text = ""
    note_parts = list(texts)
    if texts and status in ("aangepast", "geplaatst"):
        longest = max(texts, key=len)
        if status == "aangepast" or len(longest) >= 280:
            final_text = longest
            note_parts.remove(longest)
            status = "aangepast"
    if not status and metrics:
        status = "geplaatst"  # cijfers zonder emoji: hij staat er blijkbaar
    return ThreadSummary(status, final_text, "\n".join(note_parts), metrics, str(group[0].get("ts") or ""))


def group_deliveries(messages: list[dict]) -> dict[date, list[list[dict]]]:
    """Koppelt Slack-berichten aan concepten via de Concept-ID in de kopregel.

    Is een concept vaker geleverd (bijvoorbeeld na een testrun met --force), dan komt elke levering als
    eigen groep terug, oudste eerst. Zo telt een reactie op een eerdere levering ook."""
    groups: dict[date, list[list[dict]]] = {}
    current: list[dict] | None = None
    started = 0.0
    for message in sorted(messages, key=lambda m: float(m.get("ts") or 0)):
        ts = float(message.get("ts") or 0)
        match = _MARKER_RE.search(str(message.get("text") or ""))
        if match:
            current = [message]
            started = ts
            groups.setdefault(date.fromisoformat(match.group(1)), []).append(current)
            continue
        if current is not None and message.get("bot_id") and ts - started <= _GROUP_SECONDS:
            current.append(message)
        else:
            current = None
    return groups


def group_concepts(messages: list[dict]) -> dict[date, list[dict]]:
    """De nieuwste levering per concept."""
    return {slot: deliveries[-1] for slot, deliveries in group_deliveries(messages).items()}


class SlackReader:
    """Leest een Slack-kanaal met een bottoken (scopes: channels:history of groups:history)."""

    def __init__(self, token: str, channel: str):
        self.token = token
        self.channel = channel

    def _get(self, method: str, **params) -> dict:
        query = urllib.parse.urlencode({"channel": self.channel, **params})
        request = urllib.request.Request(
            f"https://slack.com/api/{method}?{query}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode())
        if not data.get("ok"):
            error = data.get("error", "onbekende fout")
            hint = ""
            if error == "not_in_channel":
                hint = " Nodig de app uit in het kanaal: /invite @<naam van de app>."
            elif error == "missing_scope":
                hint = " Geef de app de scope channels:history (of groups:history voor een privékanaal)."
            raise ConfigError(f"Slack {method}: {error}.{hint}")
        return data

    def post(self, message: dict) -> None:
        """Plaatst een bericht in hetzelfde kanaal dat voor feedback wordt gelezen (scope chat:write)."""
        body = json.dumps({"channel": self.channel, **message}).encode("utf-8")
        request = urllib.request.Request(
            "https://slack.com/api/chat.postMessage",
            data=body,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode())
        if not data.get("ok"):
            error = data.get("error", "onbekende fout")
            hint = ""
            if error == "not_in_channel":
                hint = " Nodig de app uit in het kanaal: /invite @<naam van de app>."
            elif error == "missing_scope":
                hint = " Geef de app de scope chat:write en installeer hem opnieuw (Reinstall to Workspace)."
            raise ConfigError(f"Slack chat.postMessage: {error}.{hint}")

    def history(self, oldest: float) -> list[dict]:
        messages: list[dict] = []
        cursor = ""
        while True:
            params = {"oldest": f"{oldest:.6f}", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self._get("conversations.history", **params)
            messages.extend(data.get("messages") or [])
            cursor = (data.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                return messages

    def replies(self, ts: str) -> list[dict]:
        data = self._get("conversations.replies", ts=ts, limit=200)
        return [m for m in data.get("messages") or [] if m.get("ts") != ts]


def make_reader(root: Path) -> SlackReader | None:
    token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    channel = os.environ.get("SLACK_CHANNEL_ID", "").strip()
    if not token:
        path = root / "data" / "slack_bot_token.txt"
        token = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    if not channel:
        path = root / "data" / "slack_channel_id.txt"
        channel = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    if not token or not channel:
        return None
    return SlackReader(token, channel)


@dataclass
class SyncReport:
    concepts: int = 0
    with_feedback: int = 0
    statuses: dict[str, int] = field(default_factory=dict)


def sync_feedback(
    content: ContentStore, reader, *, days: int = 60, now: datetime | None = None, log=None
) -> SyncReport:
    now = now or datetime.now(timezone.utc)
    oldest = (now - timedelta(days=days)).timestamp()
    report = SyncReport()
    messages = reader.history(oldest)
    if log:
        log(f"Slack: {len(messages)} berichten gelezen in de laatste {days} dagen.")
    for slot, deliveries in group_deliveries(messages).items():
        report.concepts += 1
        if log:
            for index, candidate in enumerate(deliveries, start=1):
                names = sorted({str(r.get("name")) for m in candidate for r in m.get("reactions") or []})
                threads = sum(1 for m in candidate if m.get("reply_count"))
                log(f"  {slot} levering {index}: emoji {', '.join(names) or 'geen'}, threads {threads}")
        # De nieuwste levering waarop gereageerd is, telt. Een reactie op een oudere levering gaat niet verloren.
        summary: ThreadSummary | None = None
        group: list[dict] = []
        for candidate in reversed(deliveries):
            replies: list[dict] = []
            for message in candidate:
                if message.get("reply_count") or message.get("thread_ts"):
                    replies.extend(reader.replies(str(message.get("ts"))))
            found = summarize(candidate, replies)
            if found.status or found.metrics or found.note:
                summary, group = found, candidate
                break
        if summary is None:
            continue
        row = content.draft(slot)
        payload = row.payload if row else {}
        # De tekst waarop gereageerd is, staat in Slack; na een nieuwe levering kan de database al een andere hebben.
        delivered_text = next(
            (str(m.get("text") or "") for m in group[1:] if not _MARKER_RE.search(str(m.get("text") or ""))), ""
        )
        content.save_feedback(
            Feedback(
                slot_date=slot,
                status=summary.status,
                phase=row.phase if row else "",
                format=row.format if row else "",
                theme=str(row.selection.get("theme") or "") if row else "",
                hook=str(payload.get("hook") or ""),
                draft_text=delivered_text or str(payload.get("post_text") or ""),
                final_text=summary.final_text,
                note=summary.note,
                slack_ts=summary.ts,
                **{key: summary.metrics.get(key) for key in ("impressions", "likes", "comments", "reposts", "clicks")},
            )
        )
        report.with_feedback += 1
        report.statuses[summary.status or "alleen cijfers/opmerking"] = (
            report.statuses.get(summary.status or "alleen cijfers/opmerking", 0) + 1
        )
    return report


# --- lessen -----------------------------------------------------------------------------------

MIN_FEEDBACK = 3
MAX_LESSONS = 10


def engagement(item: Feedback) -> float | None:
    """Interactie per 1000 vertoningen. Reacties en reposts wegen zwaarder dan likes."""
    if not item.impressions:
        return None
    score = (item.likes or 0) + 3 * (item.comments or 0) + 3 * (item.reposts or 0) + 2 * (item.clicks or 0)
    return round(1000 * score / item.impressions, 1)


def stats_lines(items: list[Feedback]) -> list[str]:
    """Vaste cijfers per fase, format en thema, zodat het model niet zelf hoeft te rekenen."""
    lines: list[str] = []
    for label, key in (("fase", "phase"), ("format", "format"), ("thema", "theme")):
        groups: dict[str, list[Feedback]] = {}
        for item in items:
            groups.setdefault(getattr(item, key) or "onbekend", []).append(item)
        for name, group in sorted(groups.items()):
            used = sum(1 for g in group if g.status in ("geplaatst", "aangepast"))
            edited = sum(1 for g in group if g.status == "aangepast")
            rejected = sum(1 for g in group if g.status == "afgewezen")
            scores = [s for s in (engagement(g) for g in group) if s is not None]
            avg = f", gemiddeld {sum(scores) / len(scores):.1f} interacties per 1000 vertoningen" if scores else ""
            lines.append(
                f"{label} {name}: {len(group)} concepten, {used} geplaatst (waarvan {edited} aangepast), "
                f"{rejected} afgewezen{avg}"
            )
    return lines


def learn(content: ContentStore, llm: LLM, system: str, *, days: int = 120, today: date | None = None) -> list[str]:
    """Vat de feedback samen tot korte lessen en bewaart ze. Te weinig feedback: niets veranderen."""
    today = today or date.today()
    items = [f for f in content.feedback(today - timedelta(days=days)) if f.status or f.impressions]
    if len(items) < MIN_FEEDBACK:
        return []
    parts = ["Statistiek:", *stats_lines(items), "", "Concepten met feedback:"]
    for item in items:
        record = {
            "datum": item.slot_date.isoformat(),
            "fase": item.phase,
            "format": item.format,
            "thema": item.theme,
            "status": item.status or "onbekend",
            "hook": item.hook,
            "concept": item.draft_text[:900],
            "geplaatste_tekst": item.final_text[:900] if item.final_text else None,
            "opmerking": item.note[:400] or None,
            "interacties_per_1000": engagement(item),
            "vertoningen": item.impressions,
        }
        parts.append(json.dumps(record, ensure_ascii=False))
    previous = content.latest_lessons()
    if previous:
        parts.extend(["", "Huidige lessen (houd wat nog klopt, schrap wat de feedback tegenspreekt):"])
        parts.extend(f"- {lesson}" for lesson in previous)
    data = ask_json(llm, system, "\n".join(parts), max_tokens=4000)
    lessons = [str(x).strip() for x in data.get("lessons") or [] if str(x).strip()][:MAX_LESSONS]
    if not lessons:
        raise LLMError("het model gaf geen lessen terug")
    content.save_lessons(lessons, len(items))
    return lessons


# --- input via Slack ---------------------------------------------------------------------------

NEWS_PREFIX = re.compile(r"^\s*(?:product)?nieuws\s*:\s*", re.IGNORECASE)
MIN_INPUT = 20


def input_messages(messages: list[dict]) -> list[dict]:
    """Losse berichten van mensen in het kanaal: geen bot, geen antwoord in een thread, niet te kort."""
    out = []
    for message in messages:
        if message.get("bot_id") or message.get("subtype"):
            continue
        ts = str(message.get("ts") or "")
        if message.get("thread_ts") and message.get("thread_ts") != ts:
            continue  # een antwoord in een thread is feedback, geen input
        text = str(message.get("text") or "").strip()
        if len(text) < MIN_INPUT or _MARKER_RE.search(text):
            continue
        out.append(message)
    return sorted(out, key=lambda m: float(m.get("ts") or 0))


@dataclass
class InputReport:
    inputs: int = 0
    news: int = 0


def sync_inputs(store, content: ContentStore, reader, messages: list[dict], channel: str) -> InputReport:
    """Zet losse berichten in het kanaal om in input: een uitspraak of observatie wordt een signaal,
    een bericht dat begint met "Nieuws:" wordt productnieuws voor de Buy-posts. Elk bericht één keer;
    de bot bevestigt in de thread."""
    from fesocials.models import Signal
    from fesocials.text import clip

    report = InputReport()
    for message in input_messages(messages):
        ts = str(message.get("ts"))
        if content.slack_input_seen(ts):
            continue
        text = str(message.get("text") or "").strip()
        if NEWS_PREFIX.match(text):
            what = NEWS_PREFIX.sub("", text, count=1).strip()
            content.add_news(what, "", "", "", "")
            content.mark_slack_input(ts, "news")
            report.news += 1
            reply = "Toegevoegd als productnieuws. Het komt in aanmerking voor een Buy-post."
        else:
            # Geen naam van de afzender: alleen de tekst telt (geen persoonsgegevens in de database).
            store.ingest(
                [
                    Signal(
                        source="handmatig",
                        topic_ids=(),
                        title=clip(text.split(". ")[0], 180),
                        body=text,
                        url=f"https://slack.local/{channel}/{ts}",
                        outlet="Slack",
                        channel="slack",
                    )
                ]
            )
            content.mark_slack_input(ts, "input")
            report.inputs += 1
            reply = "Toegevoegd als input. Het telt mee bij het kiezen en schrijven van de volgende posts."
        try:
            reader.post({"thread_ts": ts, "text": reply})
        except Exception:
            pass  # zonder bevestiging is de input er toch
    return report
