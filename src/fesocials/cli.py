from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fesocials.brief import build_posts, render_brief, render_posts
from fesocials.config import AppConfig, load_config
from fesocials.errors import ConfigError, SourceFailure
from fesocials.models import RunReport
from fesocials.pipeline import execute
from fesocials.slack import deliver, slack_messages, webhook_url
from fesocials.sources.listings import ListingSource
from fesocials.sources.pages import PageSource
from fesocials.sources.sites import SiteSource
from fesocials.sources import (
    LinkedInPublicSource,
    LinkedInSessionSource,
    NewsSource,
    RedditSource,
)
from fesocials.store import Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fesocials",
        description="Haal signalen uit nieuws, Reddit en LinkedIn en maak een brief voor posts.",
    )
    parser.add_argument("--config", default="config.yaml", help="Pad naar config.yaml")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Haal bronnen op en werk database en brief bij")
    run.add_argument("--only", help="news, sites, pages, reddit, linkedin, linkedin-open of linkedin-session")
    run.add_argument("--topic", help="Alleen dit onderwerp ophalen")
    run.add_argument("--days", type=int, help="Venster voor de brief, in dagen")
    run.set_defaults(func=cmd_run)

    brief = commands.add_parser("brief", help="Toon de brief en schrijf hem weg")
    brief.add_argument("--topic", help="Alleen dit onderwerp")
    brief.add_argument("--days", type=int, help="Venster in dagen")
    brief.add_argument("--out", help="Ander pad voor de brief")
    brief.set_defaults(func=cmd_brief)

    signals = commands.add_parser("signals", help="Toon opgeslagen signalen")
    signals.add_argument("--topic")
    signals.add_argument("--limit", type=int, default=20)
    signals.set_defaults(func=cmd_signals)

    login = commands.add_parser("login", help="Log zelf in bij LinkedIn en bewaar de sessie lokaal")
    login.set_defaults(func=cmd_login)

    slack = commands.add_parser("slack", help="Stuur de posts naar Slack")
    slack.add_argument("--topic", help="Alleen dit onderwerp")
    slack.add_argument("--days", type=int, help="Venster in dagen")
    slack.set_defaults(func=cmd_slack)

    from fesocials.content.commands import register

    register(commands)

    args = parser.parse_args(argv)
    if getattr(args, "days", None) is not None and args.days < 1:
        print("--days moet minstens 1 zijn.")
        return 1
    if getattr(args, "limit", None) is not None and args.limit < 1:
        print("--limit moet minstens 1 zijn.")
        return 1
    return args.func(args)


def cmd_run(args) -> int:
    config = _config(args)
    if args.topic:
        config = _only_topic(config, args.topic)
    if args.days:
        config = replace(config, brief_days=args.days)
    store = Store(config.database)
    try:
        try:
            reports = execute(config, _sources(args.only), store)
        except SourceFailure as exc:
            print(exc)
            return 1
        _print_reports(reports)
        text = _brief_text(config, store, args.topic)
        _write(config.brief_path, text)
        print(f"\nOpgeslagen in {config.database}")
        print(f"Brief: {config.brief_path}")
        if config.slack_legacy_posts:
            _send_posts(config, store, args.topic)
        worked = [item for item in reports if not item.note and not item.error]
        if any(item.error for item in reports) and not worked:
            return 1
        return 0
    finally:
        store.close()


def cmd_brief(args) -> int:
    config = _config(args)
    if args.topic:
        _only_topic(config, args.topic)
    if args.days:
        config = replace(config, brief_days=args.days)
    if args.out:
        config = replace(config, brief_path=Path(args.out))
    store = Store(config.database)
    try:
        text = _brief_text(config, store, args.topic)
    finally:
        store.close()
    _write(config.brief_path, text)
    print(text, end="" if text.endswith("\n") else "\n")
    return 0


def cmd_signals(args) -> int:
    config = _config(args)
    if args.topic:
        _only_topic(config, args.topic)
    store = Store(config.database)
    try:
        rows = store.latest(args.limit, args.topic)
    finally:
        store.close()
    if not rows:
        print("Nog geen signalen.")
        return 0
    for row in rows:
        moment = row.published_at or row.fetched_at
        outlet = row.outlet or "-"
        print(f"{_stamp(moment)}  {row.source:<16} {outlet[:24]:<24} {row.title}")
    return 0


def cmd_slack(args) -> int:
    config = _config(args)
    if args.topic:
        _only_topic(config, args.topic)
    if args.days:
        config = replace(config, brief_days=args.days)
    store = Store(config.database)
    try:
        sent = _send_posts(config, store, args.topic, required=True)
    finally:
        store.close()
    return 0 if sent else 1


def cmd_login(args) -> int:
    from fesocials.sources.linkedin_session import save_linkedin_session

    config = _config(args)
    try:
        asyncio.run(save_linkedin_session(config.linkedin_session))
    except SourceFailure as exc:
        print(exc)
        return 1
    print(f"Sessie opgeslagen in {config.linkedin_session}")
    print("Die file bevat je logincookies. Hij staat in data/ en hoort niet in git.")
    return 0


def _sources(only: str | None):
    catalog = {
        "news": NewsSource(),
        "sites": SiteSource(),
        "pages": PageSource(),
        "listings": ListingSource(),
        "reddit": RedditSource(),
        "linkedin-open": LinkedInPublicSource(),
        "linkedin-session": LinkedInSessionSource(),
    }
    if not only:
        return list(catalog.values())
    names: list[str] = []
    for part in only.split(","):
        name = part.strip()
        if not name:
            continue
        if name == "linkedin":
            names.extend(("linkedin-open", "linkedin-session"))
        elif name in catalog:
            names.append(name)
        else:
            known = "news, sites, pages, listings, reddit, linkedin, linkedin-open, linkedin-session"
            raise SystemExit(f"onbekende bron '{name}'. Kies uit: {known}")
    return [catalog[name] for name in dict.fromkeys(names)]


def _config(args) -> AppConfig:
    try:
        return load_config(Path(args.config))
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc


def _only_topic(config: AppConfig, topic_id: str) -> AppConfig:
    matched = tuple(topic for topic in config.topics if topic.id == topic_id)
    if not matched:
        known = ", ".join(topic.id for topic in config.topics)
        raise SystemExit(f"onbekend onderwerp '{topic_id}'. Bekend: {known}")
    return replace(config, topics=matched)


def _brief_text(config: AppConfig, store: Store, topic_id: str | None) -> str:
    topics, signals = _brief_signals(config, store, topic_id)
    return render_brief(
        topics,
        signals,
        generated=datetime.now(timezone.utc),
        days=config.brief_days,
        subreddits=config.reddit_subreddits,
    )


def _brief_signals(config: AppConfig, store: Store, topic_id: str | None):
    topics = config.topics
    since = datetime.now(timezone.utc) - timedelta(days=config.brief_days)
    signals = store.since(since)
    if topic_id:
        topics = tuple(topic for topic in topics if topic.id == topic_id)
        signals = [
            signal
            for signal in signals
            if topic_id in signal.topic_ids or signal.channel in {"feed", "subreddit"}
        ]
    present = {signal.fingerprint for signal in signals}
    older = store.since(datetime.now(timezone.utc) - timedelta(days=366))
    signals.extend(
        signal
        for signal in older
        if signal.source == "reddit" and signal.fingerprint not in present
    )
    return topics, signals


def _print_reports(reports: list[RunReport]) -> None:
    for report in reports:
        if report.note:
            print(f"{report.source:<18} overgeslagen: {report.note}")
        elif report.error:
            print(f"{report.source:<18} mislukt: {report.error}")
        else:
            print(f"{report.source:<18} {report.new} nieuw, {report.refreshed} bijgewerkt")
        for warning in report.warnings or []:
            print(f"{'':<18} waarschuwing: {warning}")


def _send_posts(config: AppConfig, store: Store, topic_id: str | None, required: bool = False) -> bool:
    topics, signals = _brief_signals(config, store, topic_id)
    generated = datetime.now(timezone.utc)
    posts = build_posts(topics, signals)
    path = config.root / "data" / "posts.md"
    _write(path, render_posts(posts, generated=generated))
    print(f"Posts: {path}")
    try:
        url = webhook_url(config.root)
    except ConfigError as exc:
        print(exc)
        return False
    if not url:
        print("Nog geen Slack-webhook. Plak de URL in data/slack_webhook.txt en draai: fesocials slack")
        return not required
    try:
        count = deliver(url, slack_messages(posts, generated=generated))
    except SourceFailure as exc:
        print(exc)
        return False
    print(f"Slack: {count} berichten verstuurd.")
    return True


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _stamp(moment: datetime) -> str:
    from fesocials.text import format_stamp

    return format_stamp(moment)
