from __future__ import annotations

from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from fesocials.config import AppConfig
from fesocials.errors import SourceFailure
from fesocials.http import response_bytes
from fesocials.models import CollectOutcome, Signal
from fesocials.pipeline import pause
from fesocials.sources.feeds import FeedItem, bing_web_rss, google_news_rss, parse_feed
from fesocials.sources.news import _signals
from fesocials.text import clean, clip, matches_queries


class LinkedInPublicSource:
    """Openbare LinkedIn-verwijzingen via zoekmachines. Scrapling haalt de pagina op."""

    name = "linkedin-open"

    def collect(self, config: AppConfig, client) -> CollectOutcome:
        signals: list[Signal] = []
        warnings: list[str] = []
        ok = False
        first = True
        for topic in config.topics:
            query = f"{topic.queries[0]} site:linkedin.com"
            found: list[FeedItem] = []
            for label, url in (
                ("bing", bing_web_rss(query, config.news_per_query)),
                ("google", google_news_rss(query)),
            ):
                if not first:
                    pause(config.request_delay)
                first = False
                try:
                    response = client.get(url)
                    items = parse_feed(response_bytes(response))
                except SourceFailure as exc:
                    warnings.append(f"{topic.id} / {label}: {exc}")
                    continue
                ok = True
                found.extend(item for item in items if _is_linkedin(item))
            if len(found) < 3:
                if not first:
                    pause(config.request_delay)
                first = False
                try:
                    page = client.get(_ddg_url(query))
                except SourceFailure as exc:
                    warnings.append(f"{topic.id} / duckduckgo: {exc}")
                else:
                    ok = True
                    try:
                        found.extend(parse_ddg(page))
                    except Exception as exc:
                        warnings.append(f"{topic.id} / duckduckgo: {exc}")
            kept = []
            seen: set[str] = set()
            for item in found:
                if not item.url or item.url in seen:
                    continue
                if not _is_linkedin(item):
                    continue
                if not matches_queries(f"{item.title} {item.body}", topic.queries):
                    continue
                seen.add(item.url)
                kept.append(item)
                if len(kept) >= config.news_per_query:
                    break
            if not kept:
                warnings.append(f"{topic.id}: geen openbare LinkedIn-pagina's gevonden")
            signals.extend(_signals(kept, topic, "linkedin", "openbaar"))
        if not ok:
            raise SourceFailure("; ".join(warnings) or "openbare LinkedIn-index niet gelezen")
        return CollectOutcome(signals, warnings)


def parse_ddg(page) -> list[FeedItem]:
    nodes = _css(page, ".result") or _css(page, ".web-result")
    items: list[FeedItem] = []
    for node in nodes:
        links = _css(node, "a.result__a") or _css(node, "a")
        if not links:
            continue
        link = links[0]
        title = _node_text(link)
        snippets = _css(node, ".result__snippet")
        snippet = _node_text(snippets[0]) if snippets else ""
        url = _unwrap(_href(link))
        if not title or "linkedin.com" not in url.casefold():
            continue
        items.append(
            FeedItem(
                title=clip(title, 240),
                body=snippet,
                url=url,
                published_at=None,
                outlet="LinkedIn",
                source_url=url,
            )
        )
    return items


def _css(node, selector: str) -> list:
    try:
        found = node.css(selector)
    except Exception:
        return []
    return list(found or [])


def _node_text(node) -> str:
    value = getattr(node, "text", "")
    if callable(value):
        try:
            value = value()
        except Exception:
            value = ""
    if not value:
        picked = _css(node, "::text")
        if picked:
            value = getattr(picked[0], "text", "") or str(picked[0])
    return clean(str(value or ""))


def _ddg_url(query: str) -> str:
    return "https://html.duckduckgo.com/html/?" + urlencode({"q": query})


def _is_linkedin(item: FeedItem) -> bool:
    if "linkedin.com" in f"{item.url} {item.source_url}".casefold():
        return True
    return item.outlet.casefold() in {"linkedin", "www.linkedin.com"}


def _href(link) -> str:
    try:
        return str(link["href"] or "")
    except (KeyError, TypeError):
        attrib = getattr(link, "attrib", {}) or {}
        return str(attrib.get("href") or "")


def _unwrap(href: str) -> str:
    href = href.strip()
    if href.startswith("//"):
        href = "https:" + href
    parts = urlsplit(href)
    query = dict(parse_qsl(parts.query))
    if "uddg" in query:
        return unquote(query["uddg"])
    return href
