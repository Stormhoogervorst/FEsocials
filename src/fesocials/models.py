from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from fesocials.text import fingerprint as make_fingerprint


@dataclass(frozen=True)
class Signal:
    source: str
    topic_ids: tuple[str, ...]
    title: str
    body: str
    url: str
    author: str = ""
    outlet: str = ""
    channel: str = ""
    published_at: datetime | None = None
    score: int | None = None
    comments: int | None = None

    @property
    def fingerprint(self) -> str:
        return make_fingerprint(self.source, self.url, self.title, self.body)


@dataclass(frozen=True)
class StoredSignal:
    id: int
    fingerprint: str
    source: str
    topic_ids: tuple[str, ...]
    title: str
    body: str
    url: str
    author: str
    outlet: str
    channel: str
    published_at: datetime | None
    fetched_at: datetime
    score: int | None
    comments: int | None


@dataclass
class CollectOutcome:
    signals: list[Signal]
    warnings: list[str]


@dataclass
class RunReport:
    source: str
    new: int = 0
    refreshed: int = 0
    note: str = ""
    error: str = ""
    warnings: list[str] | None = None
