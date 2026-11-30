from __future__ import annotations

from fesocials.config import AppConfig, Topic
from fesocials.errors import SourceFailure
from fesocials.http import response_bytes
from fesocials.models import CollectOutcome, Signal
from fesocials.pipeline import pause
from fesocials.sources.feeds import FeedItem, google_news_rss, parse_feed
from fesocials.text import clip, matches_queries


class NewsSource:
    name = "news"

    def collect(self, config: AppConfig, client) -> CollectOutcome:
        signals: list[Signal] = []
        warnings: list[str] = []
        ok = False
        first = True
        for topic in config.topics:
            for query in topic.queries:
                if not first:
                    pause(config.request_delay)
                first = False
                try:
                    response = client.get(google_news_rss(query))
                    items = parse_feed(response_bytes(response))
                except SourceFailure as exc:
                    warnings.append(f"{topic.id} / {query}: {exc}")
                    continue
                ok = True
                kept = _keep(items, topic, config.news_per_query)
                if items and not kept:
                    warnings.append(
                        f"{topic.id} / {query}: {len(items)} resultaten, geen enkele noemt de zoekterm"
                    )
                signals.extend(_signals(kept, topic, "news", "google-news"))
        if not ok:
            raise SourceFailure("; ".join(warnings) or "geen nieuwsfeeds gelezen")
        return CollectOutcome(signals, warnings)


def _keep(items: list[FeedItem], topic: Topic, limit: int) -> list[FeedItem]:
    kept: list[FeedItem] = []
    for item in items:
        if not item.title or not item.url:
            continue
        if not matches_queries(f"{item.title} {item.body}", topic.queries):
            continue
        kept.append(item)
        if len(kept) >= limit:
            break
    return kept


def _signals(items: list[FeedItem], topic: Topic, source: str, channel: str) -> list[Signal]:
    return [
        Signal(
            source=source,
            topic_ids=(topic.id,),
            title=clip(item.title, 240),
            body=clip(item.body, 4000),
            url=item.url,
            outlet=item.outlet,
            channel=channel,
            published_at=item.published_at,
        )
        for item in items
    ]
