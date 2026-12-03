"""Vaste webpagina's als bron: regels, ontheffingen en uitleg die geen nieuwsfeed hebben.

Elke run haalt de pagina op en bewaart de hoofdtekst. De URL is de sleutel, dus een pagina die
verandert, wordt bijgewerkt en niet dubbel opgeslagen. Een pagina die niet antwoordt, geeft een
waarschuwing en stopt de rest niet.
"""

from __future__ import annotations

import re

from fesocials.config import AppConfig
from fesocials.errors import SkipSource, SourceFailure
from fesocials.http import response_bytes
from fesocials.models import CollectOutcome, Signal
from fesocials.pipeline import pause
from fesocials.text import clean, clip, html_to_text, matches_queries

_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_MAIN = re.compile(r"<(main|article)\b[^>]*>(.*)</\1>", re.I | re.S)
_BODY = re.compile(r"<body\b[^>]*>(.*)</body>", re.I | re.S)
_NOISE = re.compile(r"<(nav|header|footer|aside|script|style|noscript)\b[^>]*>.*?</\1>", re.I | re.S)


def page_text(html: str) -> tuple[str, str]:
    """Titel en hoofdtekst van een pagina, zonder menu, kop- en voettekst."""
    title = clean(html_to_text(_TITLE.search(html).group(1))) if _TITLE.search(html) else ""
    match = _MAIN.search(html) or _BODY.search(html)
    inner = match.group(match.lastindex) if match else html
    return title, html_to_text(_NOISE.sub(" ", inner))


class PageSource:
    name = "pages"

    def collect(self, config: AppConfig, client) -> CollectOutcome:
        if not config.pages:
            raise SkipSource("geen pagina's in config.yaml onder sites.pages")
        signals: list[Signal] = []
        warnings: list[str] = []
        for index, page in enumerate(config.pages):
            if index:
                pause(config.request_delay)
            try:
                html = response_bytes(client.get(page.url)).decode("utf-8", errors="replace")
            except SourceFailure as exc:
                warnings.append(f"{page.name}: {exc}")
                continue
            except Exception as exc:  # een kapotte pagina mag de run niet stoppen
                warnings.append(f"{page.name}: {type(exc).__name__}: {exc}")
                continue
            title, text = page_text(html)
            if len(text) < 200:
                warnings.append(f"{page.name}: bijna geen tekst gevonden")
                continue
            topics = list(page.topics)
            for topic in config.topics:
                if topic.id not in topics and matches_queries(f"{title} {text}", (*topic.queries, *topic.watchwords)):
                    topics.append(topic.id)
            signals.append(
                Signal(
                    source="news",
                    topic_ids=tuple(topics),
                    title=clip(title or page.name, 240),
                    body=clip(text, 4000),
                    url=page.url,
                    outlet=page.name,
                    channel=f"page:{page.name}",
                )
            )
        if not signals and warnings:
            raise SourceFailure("; ".join(warnings))
        return CollectOutcome(signals, warnings)
