from __future__ import annotations

import sys
import time
from datetime import date, datetime
from pathlib import Path

from fesocials.config import AppConfig
from fesocials.content.classify import classify_pending, cluster_pending
from fesocials.content.deliver import day_messages, posts_messages, week_messages
from fesocials.content.feedback import engagement, learn, make_reader, stats_lines, sync_feedback, sync_inputs
from fesocials.content.generate import Generator, SlotResult, plan_week
from fesocials.content.knowledge import load_knowledge
from fesocials.content.socialapi import account_id, api_key, forward_drafts, list_accounts
from fesocials.content.llm import LLMError, make_llm
from fesocials.content.planner import week_start
from fesocials.content.prompts import load_prompt
from fesocials.content.settings import PHASES, load_content
from fesocials.content.store import ContentStore
from fesocials.errors import ConfigError, SourceFailure
from fesocials.models import Signal
from fesocials.slack import deliver, webhook_url
from fesocials.store import Store
from fesocials.text import AMSTERDAM, clip


def register(commands) -> None:
    content = commands.add_parser(
        "content",
        help="Postconcepten volgens de funnel Discover, Trust en Buy (er wordt nooit gepost)",
    )
    sub = content.add_subparsers(dest="content_command", required=True)

    add = sub.add_parser("add", help="Voeg zelf een uitspraak toe (bijvoorbeeld uit een salesgesprek)")
    add.add_argument("text", help="De tekst, of - om van stdin te lezen")
    add.add_argument("--source", default="salesgesprek", help="Herkomst in woorden, zonder naam")
    add.set_defaults(func=cmd_add)

    news = sub.add_parser("news", help="Productnieuws voor de Buy-posts")
    news_sub = news.add_subparsers(dest="news_command", required=True)
    news_add = news_sub.add_parser("add", help="Voeg een nieuwsitem toe")
    news_add.add_argument("--what", required=True, help="Wat is er nieuw")
    news_add.add_argument("--sector", default="", help="Voor welke sector")
    news_add.add_argument("--outcome", default="", help="Welke uitkomst voor de klant")
    news_add.add_argument("--evidence", default="", help="Bewijs (optioneel)")
    news_add.add_argument("--action", default="", help="Gewenste actie")
    news_add.set_defaults(func=cmd_news_add)
    news_list = news_sub.add_parser("list", help="Toon nieuwsitems")
    news_list.set_defaults(func=cmd_news_list)

    refresh = sub.add_parser("refresh", help="Classificeer en cluster nieuwe input")
    refresh.add_argument("--limit", type=int, default=100, help="Hoeveel nieuwe items maximaal")
    refresh.set_defaults(func=cmd_refresh)

    clusters = sub.add_parser("clusters", help="Toon de beste clusters per fase")
    clusters.add_argument("--top", type=int, default=5)
    clusters.add_argument("--refresh", action="store_true", help="Eerst nieuwe input verwerken")
    clusters.set_defaults(func=cmd_clusters)

    plan = sub.add_parser("plan", help="Maak de concepten voor een week")
    plan.add_argument("--week-of", help="Een datum (JJJJ-MM-DD) in de gewenste week; standaard vandaag")
    plan.add_argument("--dry-run", action="store_true", help="Niets opslaan en niets versturen")
    plan.add_argument("--force", action="store_true", help="Bestaande concepten opnieuw maken")
    plan.add_argument("--no-refresh", action="store_true", help="Geen nieuwe input verwerken")
    plan.set_defaults(func=cmd_plan)

    send = sub.add_parser("deliver", help="Stuur de posts van de week (week) of één concept met details (day) naar Slack")
    send.add_argument("--kind", choices=("week", "day"), required=True)
    send.add_argument("--date", help="Datum (JJJJ-MM-DD); standaard vandaag")
    send.add_argument("--channel", choices=("test", "live"), default="test")
    send.add_argument("--force", action="store_true", help="Concepten opnieuw maken")
    send.add_argument("--resend", action="store_true", help="Een week die al geleverd is, toch opnieuw naar Slack sturen")
    send.add_argument("--print", dest="print_only", action="store_true", help="Alleen tonen, niet versturen")
    send.set_defaults(func=cmd_deliver)

    feedback = sub.add_parser("feedback", help="Lees de feedback (emoji en thread) op de concepten uit Slack")
    feedback.add_argument("--days", type=int, default=60, help="Hoe ver terug in Slack (dagen)")
    feedback.add_argument("--verbose", action="store_true", help="Toon per concept welke leveringen en emoji er zijn")
    feedback.set_defaults(func=cmd_feedback)

    learn = sub.add_parser("learn", help="Lees de feedback en maak er lessen van voor de volgende concepten")
    learn.add_argument("--no-sync", action="store_true", help="Slack niet eerst uitlezen")
    learn.set_defaults(func=cmd_learn)

    accounts = sub.add_parser("socialapi-accounts", help="Toon de accounts in SocialAPI, met hun id")
    accounts.set_defaults(func=cmd_socialapi_accounts)

    lessons = sub.add_parser("lessons", help="Toon de huidige lessen en de feedback per concept")
    lessons.set_defaults(func=cmd_lessons)


# --- hulpjes -------------------------------------------------------------------------------


def _today() -> date:
    return datetime.now(AMSTERDAM).date()


def _parse_date(value: str | None) -> date:
    if not value:
        return _today()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise SystemExit(f"'{value}' is geen datum. Gebruik JJJJ-MM-DD.")


def _open(config: AppConfig) -> tuple[Store, ContentStore]:
    store = Store(config.database)
    return store, ContentStore(store.conn)


def _generator(config: AppConfig, content: ContentStore) -> Generator:
    settings = load_content(config.root)
    try:
        llm = make_llm(config.root, settings.plan.llm)
        writer = make_llm(config.root, settings.plan.llm, role="writer")
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc
    try:
        knowledge = load_knowledge(config.root, settings.plan.knowledge)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not knowledge:
        print("Let op: geen kennisbundel gevonden (data/kennisbundel.md); de posts worden zonder canon geschreven.")
    briefings: dict[str, str] = {}
    for focus in settings.plan.focus:
        if not focus.briefing:
            continue
        path = config.root / focus.briefing
        if path.exists():
            briefings[focus.id] = path.read_text(encoding="utf-8")
        else:
            print(f"Let op: briefing voor {focus.label} ontbreekt ({focus.briefing}); de focuspost wordt zonder briefing geschreven.")
    return Generator(config.root, settings, content, llm, writer, knowledge, briefings)


def _refresh(gen: Generator, limit: int) -> None:
    report = classify_pending(
        gen.content,
        gen.llm,
        gen.prompt("classify"),
        gen.settings.facts,
        limit=limit,
        progress=print,
    )
    clustered = cluster_pending(gen.content, gen.llm, gen.prompt("cluster"))
    print(
        f"Classificatie: {report.done} verwerkt, {report.skipped} overgeslagen, "
        f"{report.failed} mislukt (volgende keer opnieuw). Clusters: {clustered} items ingedeeld."
    )


def _guard(func):
    def wrapper(args) -> int:
        try:
            return func(args)
        except (ConfigError, LLMError, SourceFailure) as exc:
            print(exc)
            return 1

    return wrapper


# --- commando's ----------------------------------------------------------------------------


def _config(args) -> AppConfig:
    from fesocials.cli import _config as load

    return load(args)


@_guard
def cmd_add(args) -> int:
    config = _config(args)
    text = sys.stdin.read() if args.text == "-" else args.text
    text = text.strip()
    if len(text) < 20:
        print("Die tekst is te kort om iets mee te doen.")
        return 1
    signal = Signal(
        source="handmatig",
        topic_ids=(),
        title=clip(text.split(". ")[0], 180),
        body=text,
        url="",
        outlet=args.source,
        channel="handmatig",
    )
    store, _content = _open(config)
    try:
        new, _ = store.ingest([signal])
    finally:
        store.close()
    print("Toegevoegd. Draai `fesocials content refresh` om het te classificeren." if new else "Dit stond er al.")
    return 0


@_guard
def cmd_news_add(args) -> int:
    config = _config(args)
    store, content = _open(config)
    try:
        news_id = content.add_news(args.what, args.sector, args.outcome, args.evidence, args.action)
    finally:
        store.close()
    print(f"Nieuwsitem {news_id} toegevoegd. Het komt in de Buy-pool.")
    return 0


@_guard
def cmd_news_list(args) -> int:
    config = _config(args)
    store, content = _open(config)
    try:
        items = content.news()
        if not items:
            print("Nog geen productnieuws. Voeg toe met: fesocials content news add --what ...")
            return 0
        for item in items:
            used = content.last_usage("news", str(item.id))
            state = f"gebruikt op {used.used_on}" if used else "nog niet gebruikt"
            print(f"{item.id}  {state}  {clip(item.what, 100)}")
    finally:
        store.close()
    return 0


@_guard
def cmd_refresh(args) -> int:
    config = _config(args)
    store, content = _open(config)
    try:
        _refresh(_generator(config, content), args.limit)
    finally:
        store.close()
    return 0


@_guard
def cmd_clusters(args) -> int:
    config = _config(args)
    store, content = _open(config)
    try:
        if args.refresh:
            _refresh(_generator(config, content), 100)
        total = 0
        for phase in PHASES:
            ranked = sorted(content.clusters(phase), key=lambda c: (-c.priority, -c.frequency, c.id))
            print(f"\n{phase.capitalize()} ({len(ranked)} clusters)")
            for cluster in ranked[: args.top]:
                total += 1
                evidence = "bewijs" if cluster.evidence_available else "geen bewijs"
                used = content.last_usage("cluster", cluster.id)
                state = f", gebruikt {used.used_on}" if used else ""
                print(
                    f"  {cluster.id}  prioriteit {cluster.priority:<6} {cluster.frequency}x in "
                    f"{len(cluster.sources)} bron(nen), pijn {cluster.pain}, {evidence}{state}"
                )
                print(f"        {cluster.theme}: {cluster.label}")
                if cluster.phrases:
                    print(f"        zegt: {'; '.join(cluster.phrases[:4])}")
        if not total:
            print("\nNog geen clusters. Draai eerst: fesocials content refresh")
    finally:
        store.close()
    return 0


def _print_results(results: list[SlotResult]) -> None:
    from fesocials.content.deliver import context_line, flags

    for result in results:
        print("=" * 72)
        row = result.draft
        if row is None:
            print(f"{result.slot.date} {result.slot.phase}: geen concept ({result.selection.problem})")
            continue
        print(context_line(row) + ("  [bestond al]" if result.reused else ""))
        print(f"Bron: {row.selection.get('summary') or '-'}")
        print(f"Cluster: {', '.join(row.payload.get('source_cluster_ids') or []) or '-'}")
        print(f"Feiten: {', '.join(row.payload.get('facts_used') or []) or '-'}")
        for note in row.selection.get("notes") or []:
            print(f"Planning: {note}")
        for flag in flags(row):
            print(flag)
        print("-" * 72)
        print(row.payload.get("post_text", ""))
        for slide in row.payload.get("carousel_slides") or []:
            print(f"  [slide] {slide.get('title')}: {slide.get('text')}")
        if row.payload.get("poll"):
            poll = row.payload["poll"]
            print(f"  [poll] {poll['question']} / " + " / ".join(poll["options"]))
        if row.payload.get("first_comment"):
            print(f"  [eerste reactie] {row.payload['first_comment']}")


@_guard
def cmd_plan(args) -> int:
    config = _config(args)
    anchor = _parse_date(args.week_of)
    store, content = _open(config)
    try:
        gen = _generator(config, content)
        if not args.no_refresh:
            _refresh(gen, 100)
        if args.dry_run:
            gen.content = content.clone_in_memory()
        results = plan_week(gen, anchor, force=args.force or args.dry_run, progress=print)
        _print_results(results)
        if args.dry_run:
            print("\nDry-run: niets opgeslagen en niets verstuurd.")
        return 0
    finally:
        store.close()


def _send(config: AppConfig, channel: str, messages: list[dict]) -> bool:
    # Zijn bottoken en kanaal-ID ingesteld, dan post de bot in hetzelfde kanaal dat hij voor feedback leest.
    # Zo kunnen posten en lezen nooit uit elkaar lopen. Anders: de webhook, zoals voorheen.
    reader = make_reader(config.root)
    if reader is not None:
        for index, message in enumerate(messages):
            if index:
                time.sleep(0.4)
            reader.post(message)
        print(f"Slack (kanaal {reader.channel}): {len(messages)} berichten verstuurd.")
        return True
    try:
        url = webhook_url(config.root, channel)
    except ConfigError as exc:
        print(exc)
        return False
    if not url:
        hint = (
            "data/slack_webhook_test.txt of SLACK_WEBHOOK_URL_TEST"
            if channel == "test"
            else "data/slack_webhook.txt of SLACK_WEBHOOK_URL"
        )
        print(f"Geen Slack-webhook voor het {channel}kanaal. Zet die in {hint}.")
        return False
    count = deliver(url, messages)
    print(f"Slack ({channel}): {count} berichten verstuurd.")
    return True


@_guard
def cmd_deliver(args) -> int:
    config = _config(args)
    when = _parse_date(args.date)
    store, content = _open(config)
    try:
        gen = _generator(config, content)
        _refresh(gen, 100)
        results = plan_week(gen, when, force=args.force, progress=print)
        if args.kind == "week":
            drafts = [r.draft for r in results if r.draft]
            if drafts and all(d.delivered_week_at for d in drafts) and not (args.force or args.resend or args.print_only):
                print(
                    "Deze week is al geleverd (de posts staan al in Slack). Niets opnieuw verstuurd. "
                    "Gebruik --resend om ze toch opnieuw te sturen, of --force om nieuwe posts te laten schrijven."
                )
                return 0
            messages = posts_messages(results, gen.settings.plan.publish_days)
            marked = [r.draft.slot_date for r in results if r.draft]
        else:
            row = next((r.draft for r in results if r.slot.date == when and r.draft), None)
            if row is None:
                slot_ok = any(r.slot.date == when for r in results)
                print("Geen concept voor deze dag." if slot_ok else "Er is geen postslot op deze dag.")
                return 0
            messages = day_messages(row)
            marked = [row.slot_date]
        if args.print_only:
            for message in messages:
                print("-" * 72)
                print(message["text"])
            return 0
        if not _send(config, args.channel, messages):
            return 1
        for day in marked:
            content.mark_delivered(day, args.kind)
        if args.kind == "week":
            _forward_socialapi(config, content, [r.draft for r in results if r.draft])
        return 0
    finally:
        store.close()


def _forward_socialapi(config: AppConfig, content: ContentStore, rows) -> None:
    """Zet de posts als concept door naar SocialAPI, als daar een sleutel voor is. Nooit publiceren."""
    key = api_key(config.root)
    if not key or not rows:
        return
    report = forward_drafts(content, rows, key, account=account_id(config.root))
    if report.sent:
        print(f"SocialAPI: {len(report.sent)} concept(en) klaargezet (niet gepubliceerd).")
    if report.skipped:
        print(f"SocialAPI: {report.skipped} concept(en) stonden er al.")
    for error in report.errors:
        print(f"socialapi mislukt: {error}")  # "mislukt:" geeft een storingsmelding in Slack


def _sync(config: AppConfig, content: ContentStore, days: int = 60, verbose: bool = False, store: Store | None = None) -> bool:
    reader = make_reader(config.root)
    if reader is None:
        print(
            "Geen Slack-bottoken of kanaal-ID: feedback wordt niet gelezen. "
            "Zet SLACK_BOT_TOKEN en SLACK_CHANNEL_ID (of data/slack_bot_token.txt en data/slack_channel_id.txt)."
        )
        return False
    report = sync_feedback(content, reader, days=days, log=print if verbose else None)
    if store is not None:
        from datetime import timedelta, timezone

        oldest = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
        added = sync_inputs(store, content, reader, reader.history(oldest), reader.channel)
        if added.inputs or added.news:
            print(f"Slack: {added.inputs} input, {added.news} productnieuws toegevoegd.")
    statuses = ", ".join(f"{n} {status}" for status, n in sorted(report.statuses.items())) or "nog geen"
    print(f"Slack: {report.concepts} concepten gevonden, {report.with_feedback} met feedback ({statuses}).")
    return True


@_guard
def cmd_feedback(args) -> int:
    config = _config(args)
    store, content = _open(config)
    try:
        _sync(config, content, args.days, args.verbose, store)
        return 0
    finally:
        store.close()


@_guard
def cmd_learn(args) -> int:
    config = _config(args)
    store, content = _open(config)
    try:
        if not args.no_sync:
            _sync(config, content, store=store)
        gen = _generator(config, content)
        lessons = learn(content, gen.pen, gen.prompt("learn"), today=_today())
        if not lessons:
            print("Te weinig feedback om iets te leren (minstens 3 concepten met een emoji of cijfers). Niets veranderd.")
            return 0
        print("Nieuwe lessen voor de volgende concepten:")
        for lesson in lessons:
            print(f"- {lesson}")
        return 0
    finally:
        store.close()


@_guard
def cmd_lessons(args) -> int:
    config = _config(args)
    store, content = _open(config)
    try:
        lessons = content.latest_lessons()
        print("Huidige lessen:" if lessons else "Nog geen lessen.")
        for lesson in lessons:
            print(f"- {lesson}")
        items = content.feedback()
        if items:
            print("\nFeedback:")
            for line in stats_lines(items):
                print(f"  {line}")
            print()
            for item in items:
                score = engagement(item)
                extra = f", {item.impressions} vertoningen, {score} per 1000" if item.impressions else ""
                print(f"  {item.slot_date} {item.phase:<8} {item.status or '-':<10}{extra}  {clip(item.hook, 70)}")
        return 0
    finally:
        store.close()


@_guard
def cmd_socialapi_accounts(args) -> int:
    config = _config(args)
    key = api_key(config.root)
    if not key:
        print("Geen SOCIAL_API_KEY ingesteld.")
        return 1
    for account in list_accounts(key):
        print(
            f"{account.get('id')}  {account.get('platform')}  {account.get('connection_type') or ''}  "
            f"{account.get('name') or account.get('username') or ''}  ({account.get('status')})"
        )
    print("Zet het id van de LinkedIn-bedrijfspagina (connection_type organization) in SOCIAL_API_ACCOUNT_ID.")
    return 0
