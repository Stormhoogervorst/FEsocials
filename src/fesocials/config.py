from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from fesocials.errors import ConfigError

WINDOWS = {"hour", "day", "week", "month", "year"}


@dataclass(frozen=True)
class Frame:
    id: str
    match: tuple[str, ...]
    title: str
    observation: str
    question: str


@dataclass(frozen=True)
class Topic:
    id: str
    label: str
    queries: tuple[str, ...]
    subreddits: tuple[str, ...]
    watchwords: tuple[str, ...]
    frames: tuple[Frame, ...]


@dataclass(frozen=True)
class Company:
    name: str
    url: str


@dataclass(frozen=True)
class Site:
    name: str
    url: str  # RSS- of Atom-feed


@dataclass(frozen=True)
class Page:
    name: str
    url: str
    topics: tuple[str, ...] = ()  # onderwerpen die de pagina altijd krijgt


@dataclass(frozen=True)
class Listing:
    name: str
    url: str  # nieuwsoverzicht met paginering
    article_pattern: str  # regex voor de artikellinks op het overzicht
    topics: tuple[str, ...] = ()  # onderwerpen die elk artikel altijd krijgt
    page_param: str = "page"
    max_pages: int = 10


@dataclass(frozen=True)
class AppConfig:
    root: Path
    database: Path
    brief_path: Path
    brief_days: int
    request_delay: float
    news_per_query: int
    reddit_per_query: int
    reddit_comment_threads: int
    reddit_window: str
    reddit_subreddits: tuple[str, ...]
    linkedin_enabled: bool
    linkedin_session: Path
    linkedin_headless: bool
    linkedin_posts_per_company: int
    linkedin_search_results: int
    linkedin_feed_posts: int
    linkedin_comments_per_post: int
    linkedin_comment_posts: int
    linkedin_delay: float
    companies: tuple[Company, ...]
    topics: tuple[Topic, ...]
    # Stuurt `run` de oude sjabloonposts naar Slack? De contentfunnel (`fesocials content`) is los hiervan.
    slack_legacy_posts: bool = True
    sites: tuple[Site, ...] = ()
    site_max_age_days: int = 14
    site_per_feed: int = 15
    pages: tuple[Page, ...] = ()
    listings: tuple[Listing, ...] = ()
    # Profielen om te volgen: één URL per regel in dit bestand (in data/, niet in git: persoonsgegevens).
    linkedin_profiles_file: Path | None = None
    linkedin_posts_per_profile: int = 10
    linkedin_profile_articles: int = 20  # zoveel gedeelde artikelen per run openen


def load_config(path: Path) -> AppConfig:
    path = path.expanduser().resolve()
    if not path.exists():
        raise ConfigError(f"Config niet gevonden: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Config is geen geldige YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("Config moet een mapping zijn.")

    root = path.parent
    database = _path(root, _text(raw, "database", "data/signals.db"))
    brief_path = _path(root, _text(raw, "brief", "data/brief.md"))
    topics = _topics(raw.get("topics"))
    linkedin = raw.get("linkedin") or {}
    news = raw.get("news") or {}
    sites_raw = raw.get("sites") or {}
    if not isinstance(sites_raw, dict):
        raise ConfigError("sites moet een mapping zijn.")
    reddit = raw.get("reddit") or {}
    if not isinstance(linkedin, dict) or not isinstance(news, dict) or not isinstance(reddit, dict):
        raise ConfigError("news, reddit en linkedin moeten mappings zijn.")

    window = str(reddit.get("window") or "month")
    if window not in WINDOWS:
        raise ConfigError("reddit.window moet hour, day, week, month of year zijn.")

    return AppConfig(
        root=root,
        database=database,
        brief_path=brief_path,
        brief_days=_int(raw.get("days"), 14, "days"),
        request_delay=_float(raw.get("request_delay_seconds"), 1.0, "request_delay_seconds"),
        news_per_query=_int(news.get("per_query"), 15, "news.per_query"),
        reddit_per_query=_int(reddit.get("per_query"), 15, "reddit.per_query"),
        reddit_comment_threads=_int(reddit.get("comment_threads"), 5, "reddit.comment_threads"),
        reddit_window=window,
        reddit_subreddits=_strings(reddit.get("subreddits") or [], "reddit.subreddits", required=False),
        linkedin_enabled=bool(linkedin.get("enabled", True)),
        linkedin_session=_path(root, str(linkedin.get("session") or "data/linkedin_session.json")),
        linkedin_headless=bool(linkedin.get("headless", True)),
        linkedin_posts_per_company=_int(
            linkedin.get("posts_per_company"), 4, "linkedin.posts_per_company"
        ),
        linkedin_search_results=_int(linkedin.get("search_results"), 6, "linkedin.search_results"),
        linkedin_feed_posts=_int(linkedin.get("feed_posts"), 40, "linkedin.feed_posts"),
        linkedin_comments_per_post=_int(
            linkedin.get("comments_per_post"), 8, "linkedin.comments_per_post"
        ),
        linkedin_comment_posts=_int(linkedin.get("comment_posts"), 15, "linkedin.comment_posts"),
        linkedin_delay=_float(linkedin.get("delay_seconds"), 4.0, "linkedin.delay_seconds"),
        companies=_companies(linkedin.get("companies") or []),
        linkedin_profiles_file=(
            _path(root, str(linkedin["profiles_file"])) if linkedin.get("profiles_file") else None
        ),
        linkedin_posts_per_profile=_int(linkedin.get("posts_per_profile"), 10, "linkedin.posts_per_profile"),
        linkedin_profile_articles=_int(linkedin.get("profile_articles"), 20, "linkedin.profile_articles"),
        topics=topics,
        slack_legacy_posts=bool((raw.get("slack") or {}).get("legacy_posts", True)),
        sites=_sites(sites_raw.get("feeds") or []),
        site_max_age_days=_int(sites_raw.get("max_age_days"), 14, "sites.max_age_days"),
        site_per_feed=_int(sites_raw.get("per_feed"), 15, "sites.per_feed"),
        pages=_pages(sites_raw.get("pages") or []),
        listings=_listings(sites_raw.get("listings") or []),
    )


def _pages(raw: object) -> tuple[Page, ...]:
    if not isinstance(raw, list):
        raise ConfigError("sites.pages moet een lijst zijn.")
    pages: list[Page] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not item.get("name") or not item.get("url"):
            raise ConfigError(f"sites.pages {index}: name en url zijn nodig.")
        url = str(item["url"]).strip()
        if not url.startswith(("https://", "http://")):
            raise ConfigError(f"sites.pages {index}: url moet met https:// beginnen.")
        topics = item.get("topics") or []
        pages.append(Page(str(item["name"]).strip(), url, tuple(str(t) for t in topics)))
    return tuple(pages)


def _listings(raw: object) -> tuple[Listing, ...]:
    if not isinstance(raw, list):
        raise ConfigError("sites.listings moet een lijst zijn.")
    listings: list[Listing] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not item.get("name") or not item.get("url") or not item.get("article_pattern"):
            raise ConfigError(f"sites.listings {index}: name, url en article_pattern zijn nodig.")
        url = str(item["url"]).strip()
        if not url.startswith(("https://", "http://")):
            raise ConfigError(f"sites.listings {index}: url moet met https:// beginnen.")
        pattern = str(item["article_pattern"])
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(f"sites.listings {index}: article_pattern is geen geldige regex ({exc}).") from exc
        listings.append(
            Listing(
                name=str(item["name"]).strip(),
                url=url,
                article_pattern=pattern,
                topics=tuple(str(t) for t in item.get("topics") or []),
                page_param=str(item.get("page_param") or "page"),
                max_pages=_int(item.get("max_pages"), 10, f"sites.listings {index}: max_pages"),
            )
        )
    return tuple(listings)


def _sites(raw: object) -> tuple[Site, ...]:
    if not isinstance(raw, list):
        raise ConfigError("sites.feeds moet een lijst zijn.")
    sites: list[Site] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not item.get("name") or not item.get("url"):
            raise ConfigError(f"sites.feeds {index}: name en url zijn nodig.")
        url = str(item["url"]).strip()
        if not url.startswith(("https://", "http://")):
            raise ConfigError(f"sites.feeds {index}: url moet met https:// beginnen.")
        sites.append(Site(str(item["name"]).strip(), url))
    return tuple(sites)


def _topics(raw: object) -> tuple[Topic, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError("topics moet een niet-lege lijst zijn.")
    topics: list[Topic] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"topic {index} is geen mapping.")
        topic_id = str(item.get("id") or "").strip()
        label = str(item.get("label") or "").strip()
        queries = _strings(item.get("queries"), f"topic {topic_id or index}: queries")
        if not topic_id or not label:
            raise ConfigError(f"topic {index} mist id of label.")
        if topic_id in seen:
            raise ConfigError(f"topic id komt vaker voor: {topic_id}")
        seen.add(topic_id)
        topics.append(
            Topic(
                id=topic_id,
                label=label,
                queries=queries,
                subreddits=_strings(item.get("subreddits") or [], f"{topic_id}.subreddits", required=False),
                watchwords=_strings(item.get("watchwords") or [], f"{topic_id}.watchwords", required=False),
                frames=_frames(item.get("frames") or [], topic_id),
            )
        )
    return tuple(topics)


def _frames(raw: object, topic_id: str) -> tuple[Frame, ...]:
    if not isinstance(raw, list):
        raise ConfigError(f"{topic_id}.frames moet een lijst zijn.")
    frames: list[Frame] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"{topic_id} frame {index} is geen mapping.")
        match = _strings(item.get("match"), f"{topic_id} frame {index}: match")
        title = str(item.get("title") or "").strip()
        if not title:
            raise ConfigError(f"{topic_id} frame {index} mist title.")
        frames.append(
            Frame(
                id=str(item.get("id") or f"frame-{index}"),
                match=match,
                title=title,
                observation=str(item.get("observation") or "").strip(),
                question=str(item.get("question") or "").strip(),
            )
        )
    return tuple(frames)


def _companies(raw: object) -> tuple[Company, ...]:
    if not isinstance(raw, list):
        raise ConfigError("linkedin.companies moet een lijst zijn.")
    companies: list[Company] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"linkedin company {index} is geen mapping.")
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if not name or not url:
            raise ConfigError(f"linkedin company {index} mist name of url.")
        companies.append(Company(name=name, url=url))
    return tuple(companies)


def _strings(raw: object, label: str, required: bool = True) -> tuple[str, ...]:
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ConfigError(f"{label} moet een lijst zijn.")
    values = tuple(str(item).strip() for item in raw if str(item).strip())
    if required and not values:
        raise ConfigError(f"{label} is leeg.")
    return values


def _path(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    return root / path


def _text(raw: dict, key: str, default: str) -> str:
    value = raw.get(key, default)
    text = str(value).strip()
    if not text:
        raise ConfigError(f"{key} is leeg.")
    return text


def _int(value: object, default: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{label} moet een geheel getal zijn.")
    if value < 0:
        raise ConfigError(f"{label} mag niet negatief zijn.")
    return value


def _float(value: object, default: float, label: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{label} moet een getal zijn.")
    if value < 0:
        raise ConfigError(f"{label} mag niet negatief zijn.")
    return float(value)
