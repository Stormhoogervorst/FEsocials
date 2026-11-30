from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode
from xml.etree import ElementTree

from fesocials.errors import SourceFailure
from fesocials.text import clean, html_to_text


class FeedItem:
    def __init__(
        self,
        title: str,
        body: str,
        url: str,
        published_at: datetime | None,
        outlet: str,
        source_url: str,
    ) -> None:
        self.title = title
        self.body = body
        self.url = url
        self.published_at = published_at
        self.outlet = outlet
        self.source_url = source_url


def google_news_rss(query: str) -> str:
    return "https://news.google.com/rss/search?" + urlencode(
        {"q": query, "hl": "nl", "gl": "NL", "ceid": "NL:nl"}
    )


def bing_web_rss(query: str, count: int) -> str:
    return "https://www.bing.com/search?" + urlencode(
        {"q": query, "format": "rss", "count": str(count)}
    )


def parse_feed(payload: bytes) -> list[FeedItem]:
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError as exc:
        snippet = payload[:120]
        raise SourceFailure(f"geen RSS ({exc}). Begin van antwoord: {snippet!r}") from exc

    if _local(root.tag) == "feed":
        return [_atom_entry(node) for node in _named(root, "entry")]
    channel = next(iter(_named(root, "channel")), root)
    return [_rss_item(node) for node in _named(channel, "item")]


def _rss_item(node: ElementTree.Element) -> FeedItem:
    raw_title = clean(_text(node, "title"))
    title, guessed = _split_title(raw_title)
    outlet = clean(_text(node, "source")) or guessed
    return FeedItem(
        title=title or raw_title,
        body=html_to_text(_text(node, "description")),
        url=clean(_text(node, "link")),
        published_at=_parse_date(_text(node, "pubDate")),
        outlet=outlet,
        source_url=_attr(node, "source", "url"),
    )


def _atom_entry(node: ElementTree.Element) -> FeedItem:
    title = clean(_text(node, "title"))
    link = ""
    for child in list(node):
        if _local(child.tag) == "link" and child.attrib.get("href"):
            rel = child.attrib.get("rel", "alternate")
            if rel == "alternate":
                link = child.attrib["href"]
                break
    if not link:
        link = _attr(node, "link", "href")
    published = _parse_date(_text(node, "published") or _text(node, "updated"))
    return FeedItem(
        title=title,
        body=html_to_text(_text(node, "summary") or _text(node, "content")),
        url=link,
        published_at=published,
        outlet="",
        source_url="",
    )


def _split_title(title: str) -> tuple[str, str]:
    from fesocials.text import split_outlet

    return split_outlet(title)


def _parse_date(value: str) -> datetime | None:
    value = value.strip()
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def _named(node: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    return [child for child in list(node) if _local(child.tag) == name]


def _text(node: ElementTree.Element, name: str) -> str:
    for child in _named(node, name):
        return "".join(child.itertext()).strip()
    return ""


def _attr(node: ElementTree.Element, name: str, attr: str) -> str:
    for child in _named(node, name):
        return child.attrib.get(attr, "")
    return ""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]
