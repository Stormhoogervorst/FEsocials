"""Nieuwsoverzichten als bron: een rubriekpagina met paginering, waarvan elk artikel meegaat.

Anders dan bij `sites.feeds` is er geen zoekwoordfilter: elk artikel van de laatste
`sites.max_age_days` dagen komt in de database, met de vaste onderwerpen van het overzicht plus
de onderwerpen waarvan het een zoekterm of watchword noemt. Het overzicht wordt pagina voor pagina
gelezen (`?page=2`, `?page=3`, ...) tot een pagina alleen nog oudere artikelen heeft, of tot
`max_pages`. Een artikel of overzicht dat niet antwoordt, geeft een waarschuwing en stopt de rest niet.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from fesocials.config import AppConfig, Listing
from fesocials.errors import SkipSource, SourceFailure
from fesocials.http import response_bytes
from fesocials.models import CollectOutcome, Signal
from fesocials.pipeline import pause
from fesocials.sources.pages import page_text
from fesocials.text import canonical_url, clean, clip, html_to_text, matches_queries

_HREF = re.compile(r"""href=["']([^"'#]+)["']""", re.I)
_LD_JSON = re.compile(r"""<script[^>]*type=["']application/ld\+json["'][^>]*>(.*?)</script>""", re.I | re.S)
_META = re.compile(r"""<meta\s[^>]*>""", re.I)
_ATTR = re.compile(r"""(\w[\w:-]*)\s*=\s*["']([^"']*)["']""")


def page_url(listing: Listing, number: int) -> str:
    """Adres van pagina `number` van het overzicht; pagina 1 is het adres zelf."""
    if number <= 1:
        return listing.url
    parts = urlsplit(listing.url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != listing.page_param]
    query.append((listing.page_param, str(number)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def article_links(html: str, base: str, pattern: str) -> list[str]:
    """Artikellinks op een overzicht, in volgorde en zonder dubbele."""
    matcher = re.compile(pattern)
    seen: dict[str, None] = {}
    for href in _HREF.findall(html):
        url = urljoin(base, href.replace("&amp;", "&"))
        if matcher.search(url):
            seen.setdefault(canonical_url(url), None)
    return list(seen)


def _meta(html: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for tag in _META.findall(html):
        attrs = {k.lower(): v for k, v in _ATTR.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key and "content" in attrs:
            found.setdefault(key, attrs["content"])
    return found


def _ld_values(html: str, key: str) -> list[str]:
    values: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if isinstance(node.get(key), str):
                values.append(node[key])
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    for block in _LD_JSON.findall(html):
        try:
            walk(json.loads(block))
        except (json.JSONDecodeError, ValueError):
            continue
    return values


def _parse_date(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def article(html: str) -> tuple[str, str, datetime | None]:
    """Kop, tekst en publicatiedatum van een artikel."""
    meta = _meta(html)
    stamp = None
    for value in (*_ld_values(html, "datePublished"), meta.get("article:published_time", "")):
        stamp = _parse_date(value) if value else None
        if stamp:
            break
    headlines = _ld_values(html, "headline")
    title = clean(html_to_text(headlines[0] if headlines else meta.get("og:title", "")))
    page_title, text = page_text(html)
    return title or page_title, text, stamp


class ListingSource:
    name = "listings"

    def collect(self, config: AppConfig, client) -> CollectOutcome:
        if not config.listings:
            raise SkipSource("geen nieuwsoverzichten in config.yaml onder sites.listings")
        signals: list[Signal] = []
        warnings: list[str] = []
        ok = False
        cutoff = datetime.now(timezone.utc) - timedelta(days=config.site_max_age_days)
        first = True
        for listing in config.listings:
            seen: set[str] = set()
            for number in range(1, listing.max_pages + 1):
                if not first:
                    pause(config.request_delay)
                first = False
                url = page_url(listing, number)
                try:
                    html = response_bytes(client.get(url)).decode("utf-8", errors="replace")
                except Exception as exc:  # een kapot overzicht mag de run niet stoppen
                    warnings.append(f"{listing.name} pagina {number}: {exc}")
                    break
                links = [link for link in article_links(html, url, listing.article_pattern) if link not in seen]
                if not links:
                    if number == 1:
                        warnings.append(f"{listing.name}: geen artikellinks gevonden op {url}")
                    break
                ok = True
                recent = 0
                for link in links:
                    seen.add(link)
                    pause(config.request_delay)
                    try:
                        title, text, stamp = article(
                            response_bytes(client.get(link)).decode("utf-8", errors="replace")
                        )
                    except Exception as exc:
                        warnings.append(f"{listing.name}: {exc}")
                        continue
                    if stamp and stamp < cutoff:
                        continue
                    recent += 1
                    if not title or len(text) < 200:
                        warnings.append(f"{listing.name}: bijna geen tekst in {link}")
                        continue
                    topics = list(listing.topics)
                    for topic in config.topics:
                        if topic.id not in topics and matches_queries(
                            f"{title} {text}", (*topic.queries, *topic.watchwords)
                        ):
                            topics.append(topic.id)
                    signals.append(
                        Signal(
                            source="news",
                            topic_ids=tuple(topics),
                            title=clip(title, 240),
                            body=clip(text, 4000),
                            url=link,
                            outlet=listing.name,
                            channel=f"listing:{listing.name}",
                            published_at=stamp,
                        )
                    )
                if not recent:  # deze pagina had alleen oudere artikelen: verder bladeren heeft geen zin
                    break
            else:
                warnings.append(f"{listing.name}: gestopt na max_pages ({listing.max_pages})")
        if not ok:
            raise SourceFailure("; ".join(warnings) or "geen enkel nieuwsoverzicht gelezen")
        return CollectOutcome(signals, warnings)
