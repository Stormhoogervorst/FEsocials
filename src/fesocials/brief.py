from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fesocials.config import Frame, Topic
from fesocials.models import StoredSignal
from fesocials.text import AMSTERDAM, MONTHS, clip, contains_term, format_day

_LABELS = {"news": "nieuws", "reddit": "reddit", "linkedin": "linkedin"}


def render_brief(
    topics: tuple[Topic, ...] | list[Topic],
    signals: list[StoredSignal],
    *,
    generated: datetime,
    days: int,
    subreddits: tuple[str, ...] = (),
) -> str:
    local = generated.astimezone(AMSTERDAM)
    header = (
        f"# Signaalbrief\n"
        f"{local.day} {MONTHS[local.month - 1]} {local.year}, {local:%H:%M}"
        f" · laatste {days} dagen"
    )
    if not signals:
        return header + "\n\nNog niets in dit venster. Draai eerst `fesocials run`.\n"

    sections = [header, ""]
    for topic in topics:
        own = [signal for signal in signals if topic.id in signal.topic_ids]
        own.sort(key=_moment, reverse=True)
        sections.append(_topic_section(topic, own, generated=generated, days=days))
    feed = _feed_section([signal for signal in signals if signal.channel == "feed"])
    if feed:
        sections.append(feed)
    companies = _feed_section(
        [signal for signal in signals if signal.channel == "bedrijf"],
        "## Bedrijfspagina's",
    )
    if companies:
        sections.append(companies)
    groups = _subreddit_section(signals, _subreddit_names(topics, subreddits))
    if groups:
        sections.append(groups)
    return "\n".join(sections).rstrip() + "\n"


def _feed_section(signals: list[StoredSignal], heading: str = "## Je LinkedIn-feed") -> str:
    if not signals:
        return ""
    ordered = sorted(signals, key=_moment, reverse=True)
    lines = [heading, ""]
    for signal in ordered[:8]:
        who = signal.outlet or "LinkedIn"
        lines.append(f"- {format_day(_moment(signal))} · {who} · {clip(signal.title, 160)}")
        if signal.url:
            lines.append(f"  {signal.url}")
    lines.append("")
    return "\n".join(lines)


def _subreddit_names(topics: tuple[Topic, ...] | list[Topic], extra: tuple[str, ...]) -> list[str]:
    names: list[str] = []
    for name in (*extra, *(name for topic in topics for name in topic.subreddits)):
        clean_name = name.strip()
        if clean_name and clean_name not in names:
            names.append(clean_name)
    return names


def _subreddit_section(signals: list[StoredSignal], names: list[str]) -> str:
    if not names:
        return ""
    lines = ["## Subreddits", ""]
    for name in names:
        outlet = f"r/{name}"
        rows = [signal for signal in signals if signal.source == "reddit" and signal.outlet == outlet]
        rows.sort(key=_moment, reverse=True)
        lines.append(f"### {outlet}")
        if not rows:
            lines.append("Geen posts in de index.")
            lines.append("")
            continue
        for signal in rows[:8]:
            lines.append(f"- {format_day(_moment(signal))} · {clip(signal.title, 160)}")
            if signal.url:
                lines.append(f"  {signal.url}")
        lines.append("")
    return "\n".join(lines)


def _topic_section(topic: Topic, signals: list[StoredSignal], *, generated: datetime, days: int) -> str:
    lines = [f"## {topic.label}", _counts(signals), ""]
    if not signals:
        lines.append("Geen signalen in dit venster.")
        lines.append("")
        return "\n".join(lines)

    note = _stale_reddit_note(signals, generated, days)
    if note:
        lines.append(note)
        lines.append("")

    terms = _term_counts(signals, topic.watchwords or _frame_terms(topic))
    if terms:
        lines.append("Genoemd: " + " · ".join(f"{term} {count}" for term, count in terms))
        lines.append("")

    angles = _angles(signals, topic.frames)
    if angles:
        for angle in angles:
            lines.extend(_angle_lines(angle))
    else:
        lines.append("Geen terugkerend patroon in de teksten. Kies zelf een haak uit de signalen.")
        lines.append("")

    lines.extend(_comment_lines(signals))
    lines.append("### Signalen")
    visible = _pick(signals)
    for signal in visible:
        outlet = signal.outlet or _LABELS.get(signal.source, signal.source)
        lines.append(f"- {format_day(_moment(signal))} · {outlet} · {clip(signal.title, 160)}")
        if signal.url:
            lines.append(f"  {signal.url}")
    hidden = len(signals) - len(visible)
    if hidden:
        lines.append(f"- en nog {hidden} in de database")
    lines.append("")
    return "\n".join(lines)


def _comment_lines(signals: list[StoredSignal]) -> list[str]:
    comments = [signal for signal in signals if signal.channel == "reactie"]
    if not comments:
        return []
    comments.sort(key=_moment, reverse=True)
    lines = ["### Reacties", ""]
    for signal in comments[:8]:
        who = signal.outlet or signal.source
        lines.append(f"- {format_day(_moment(signal))} · {who} · {clip(signal.title, 180)}")
    lines.append("")
    return lines


def _pick(signals: list[StoredSignal]) -> list[StoredSignal]:
    """Houd nieuws en Reddit allebei zichtbaar als de index achterloopt op het nieuws."""
    others = [signal for signal in signals if signal.source != "reddit"]
    reddit = [signal for signal in signals if signal.source == "reddit"]
    reddit.sort(key=lambda signal: (signal.channel == "reactie", _reddit_rank(signal)))
    picked = others[:8]
    seen = {signal.id for signal in picked}
    reddit_kept = 0
    for signal in reddit:
        if signal.id in seen:
            reddit_kept += 1
            continue
        picked.append(signal)
        seen.add(signal.id)
        reddit_kept += 1
        if reddit_kept >= 8:
            break
    picked.sort(key=_moment, reverse=True)
    return picked


def _reddit_rank(signal: StoredSignal) -> int:
    title = signal.title.casefold()
    if "congest" in title or "aansluit" in title:
        return 0
    return 1


@dataclass(frozen=True)
class PostDraft:
    """Eén LinkedIn-post, klaar om te plakken."""

    topic: str
    title: str
    text: str
    source: str
    url: str


def build_posts(topics: tuple[Topic, ...] | list[Topic], signals: list[StoredSignal]) -> list[PostDraft]:
    posts: list[PostDraft] = []
    for topic in topics:
        own = [signal for signal in signals if topic.id in signal.topic_ids]
        for angle in _angles(own, topic.frames):
            frame: Frame = angle["frame"]
            hook: StoredSignal = angle["hook"]
            posts.append(
                PostDraft(
                    topic=topic.label,
                    title=frame.title,
                    text=_post_text(frame, hook),
                    source=f"{hook.outlet or hook.source}, {format_day(_moment(hook))}",
                    url=hook.url,
                )
            )
    return posts


def render_posts(posts: list[PostDraft], *, generated: datetime) -> str:
    local = generated.astimezone(AMSTERDAM)
    lines = [
        "# Posts",
        f"{local.day} {MONTHS[local.month - 1]} {local.year}, {local:%H:%M}",
        "",
    ]
    if not posts:
        lines.append("Geen posts. Er is geen haak die in de teksten terugkomt.")
        lines.append("")
        return "\n".join(lines)
    for post in posts:
        lines.extend(
            [
                f"## {post.title}",
                post.topic,
                "",
                post.text,
                "",
                f"Bron: {post.source}",
            ]
        )
        if post.url:
            lines.append(post.url)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _post_text(frame: Frame, hook: StoredSignal) -> str:
    parts = [_hook_sentence(hook)]
    if frame.observation:
        parts.append(frame.observation)
    if frame.question:
        parts.append(frame.question)
    return "\n\n".join(parts)


def _hook_sentence(hook: StoredSignal) -> str:
    title = clip(hook.title, 160).strip()
    if title and title[-1] not in ".?!":
        title += "."
    return f"Dit kwam langs op {format_day(_moment(hook))}: {title}"


def _counts(signals: list[StoredSignal]) -> str:
    if not signals:
        return "0 signalen"
    counts = Counter(signal.source for signal in signals)
    detail = " · ".join(
        f"{_LABELS[key]} {counts[key]}" for key in ("news", "reddit", "linkedin") if counts[key]
    )
    noun = "signaal" if len(signals) == 1 else "signalen"
    return f"{len(signals)} {noun} · {detail}" if detail else f"{len(signals)} {noun}"


def _term_counts(signals: list[StoredSignal], terms: tuple[str, ...]) -> list[tuple[str, int]]:
    rows: list[tuple[str, int]] = []
    for term in dict.fromkeys(terms):
        hits = sum(1 for signal in signals if contains_term(_text(signal), term))
        if hits:
            rows.append((term, hits))
    rows.sort(key=lambda item: (-item[1], item[0]))
    return rows[:8]


def _frame_terms(topic: Topic) -> tuple[str, ...]:
    terms: list[str] = []
    for frame in topic.frames:
        terms.extend(frame.match)
    return tuple(dict.fromkeys(terms))


def _angles(signals: list[StoredSignal], frames: tuple[Frame, ...]) -> list[dict]:
    scored = []
    for frame in frames:
        matched = [signal for signal in signals if any(contains_term(_text(signal), term) for term in frame.match)]
        if matched:
            scored.append((len(matched), frame, matched))
    scored.sort(key=lambda item: (-item[0], item[1].title))
    angles = []
    used: set[int] = set()
    for hits, frame, matched in scored[:3]:
        ordered = sorted(matched, key=_moment, reverse=True)
        titled = [signal for signal in ordered if any(contains_term(signal.title, term) for term in frame.match)]
        pool = titled or ordered
        hook = next((signal for signal in pool if signal.id not in used), pool[0])
        used.add(hook.id)
        angles.append({"frame": frame, "hits": hits, "hook": hook, "support": pool[:3]})
    return angles


def _angle_lines(angle: dict) -> list[str]:
    frame: Frame = angle["frame"]
    hook: StoredSignal = angle["hook"]
    hits = angle["hits"]
    mention = "1 signaal noemt dit." if hits == 1 else f"{hits} signalen noemen dit."
    lines = [
        f"### {frame.title}",
        mention,
        "",
        _hook_sentence(hook),
        f"Haak: {hook.outlet or hook.source}, {format_day(_moment(hook))}",
    ]
    if hook.url:
        lines.append(hook.url)
    if frame.observation:
        lines.extend(["", frame.observation])
    if frame.question:
        lines.extend(["", f"Vraag: {frame.question}"])
    others = [signal for signal in angle["support"] if signal.id != hook.id]
    if others:
        lines.extend(["", "Ook:"])
        for signal in others:
            lines.append(f"- {signal.outlet or signal.source}: {clip(signal.title, 140)}")
            if signal.url:
                lines.append(f"  {signal.url}")
    lines.append("")
    return lines


def _stale_reddit_note(signals: list[StoredSignal], generated: datetime, days: int) -> str:
    reddit = [signal for signal in signals if signal.source == "reddit"]
    if not reddit:
        return ""
    cutoff = generated.astimezone(timezone.utc) - timedelta(days=days)
    if any(_moment(signal) >= cutoff for signal in reddit):
        return ""
    newest = max(reddit, key=_moment)
    return (
        f"Geen Reddit-threads in de laatste {days} dagen. "
        f"De openbare index loopt achter; de nieuwste thread hier is van {format_day(_moment(newest))}."
    )


def _text(signal: StoredSignal) -> str:
    return f"{signal.title}\n{signal.body}"


def _moment(signal: StoredSignal) -> datetime:
    return signal.published_at or signal.fetched_at
