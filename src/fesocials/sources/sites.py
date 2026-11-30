"""Vaste websites als bron: vakmedia en nieuwsrubrieken met een RSS- of Atom-feed.

Alleen artikelen die over een van de onderwerpen gaan (zoektermen of watchwords uit config.yaml)
komen in de database. Zo blijft het bij batterijopslag, laadpleinen en netcongestie, ook als een
site over van alles schrijft. Een site die niet antwoordt, geeft een waarschuwing en stopt de rest niet.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fesocials.config import AppConfig, Topic
from fesocials.errors import SkipSource, SourceFailure
from fesocials.http import response_bytes
from fesocials.models import CollectOutcome, Signal
from fesocials.pipeline import pause
from fesocials.sources.feeds import FeedItem, parse_feed
from fesocials.text import clip, matches_queries


def topics_for(item: FeedItem, topics: tuple[Topic, ...]) -> tuple[str, ...]:
    text = f"{item.title} {item.body}"
    return tuple(topic.id for topic in topics if matches_queries(text, (*topic.queries, *topic.watchwords)))


class SiteSource:
    name = "sites"

    def collect(self, config: AppConfig, client) -> CollectOutcome:
        if not config.sites:
            raise SkipSource("geen websites in config.yaml onder sites.feeds")
        signals: list[Signal] = []
        warnings: list[str] = []
        ok = False
        cutoff = datetime.now(timezone.utc) - timedelta(days=config.site_max_age_days)
        for index, site in enumerate(config.sites):
            if index:
                pause(config.request_delay)
            try:
                items = parse_feed(response_bytes(client.get(site.url)))
            except SourceFailure as exc:
                warnings.append(f"{site.name}: {exc}")
                continue
            except Exception as exc:  # een kapotte site mag de run niet stoppen
                warnings.append(f"{site.name}: {type(exc).__name__}: {exc}")
                continue
            ok = True
            kept = 0
            for item in items:
                if not item.title or not item.url:
                    continue
                if item.published_at and item.published_at < cutoff:
                    continue
                topic_ids = topics_for(item, config.topics)
                if not topic_ids:
                    continue
                signals.append(
                    Signal(
                        source="news",
                        topic_ids=topic_ids,
                        title=clip(item.title, 240),
                        body=clip(item.body, 4000),
                        url=item.url,
                        outlet=item.outlet or site.name,
                        channel=f"site:{site.name}",
                        published_at=item.published_at,
                    )
                )
                kept += 1
                if kept >= config.site_per_feed:
                    break
        if not ok:
            raise SourceFailure("; ".join(warnings) or "geen enkele website gelezen")
        return CollectOutcome(signals, warnings)
