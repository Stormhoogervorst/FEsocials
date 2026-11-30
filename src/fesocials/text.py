from __future__ import annotations

import hashlib
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

AMSTERDAM = ZoneInfo("Europe/Amsterdam")
MONTHS = (
    "jan",
    "feb",
    "mrt",
    "apr",
    "mei",
    "jun",
    "jul",
    "aug",
    "sep",
    "okt",
    "nov",
    "dec",
)

_SPACE = re.compile(r"\s+")


def clean(text: str | None) -> str:
    if not text:
        return ""
    return _SPACE.sub(" ", text.replace("\xa0", " ")).strip()


def squash(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"script", "style"}:
            self._skip = True
        if tag in {"br", "p", "div", "li", "tr", "h1", "h2", "h3"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._skip = False

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(value: str) -> str:
    parser = _HTMLText()
    parser.feed(value or "")
    parser.close()
    return clean(" ".join(parser.parts))


def canonical_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return raw
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
    ]
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def fingerprint(source: str, url: str, title: str, body: str) -> str:
    identity = canonical_url(url)
    if not identity:
        identity = squash(f"{title}\n{body}")[:180]
    digest = hashlib.sha256(f"{source}\n{identity}".encode()).hexdigest()
    return digest


def contains_term(text: str, term: str) -> bool:
    if not term.strip():
        return False
    if term.casefold() in text.casefold():
        return True
    token = squash(term)
    return len(token) >= 4 and token in squash(text)


def matches_queries(text: str, queries: tuple[str, ...] | list[str]) -> bool:
    hay = text.casefold()
    squashed = squash(text)
    for query in queries:
        if query.casefold() in hay:
            return True
        words = [word for word in query.split() if len(word) >= 4]
        if words and all(squash(word) in squashed for word in words):
            return True
    return False


def split_outlet(title: str) -> tuple[str, str]:
    if " - " not in title:
        return title, ""
    head, tail = title.rsplit(" - ", 1)
    tail = tail.strip()
    if 1 < len(tail) <= 40 and head.strip():
        return head.strip(), tail
    return title, ""


def format_day(moment: datetime) -> str:
    local = moment.astimezone(AMSTERDAM)
    return f"{local.day} {MONTHS[local.month - 1]}"


def format_stamp(moment: datetime) -> str:
    local = moment.astimezone(AMSTERDAM)
    return f"{local.day} {MONTHS[local.month - 1]} {local:%H:%M}"
