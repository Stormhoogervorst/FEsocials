from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from fesocials.config import AppConfig
from fesocials.errors import SkipSource, SourceFailure
from fesocials.models import CollectOutcome, Signal
from fesocials.text import clean, clip, matches_queries

_BLOCKED = ("/login", "/authwall", "/checkpoint", "/challenge", "/uas/login")
_EXTRACT_JS = """
() => {
  const nodes = [...document.querySelectorAll(
    '[data-testid="expandable-text-box"], .update-components-text, .feed-shared-update-v2__commentary, .break-words'
  )];
  const out = [];
  const seen = new Set();
  for (const node of nodes) {
    const text = (node.innerText || "").replace(/\\s+/g, " ").trim();
    if (text.length < 40 || seen.has(text)) continue;
    seen.add(text);
    const card = node.closest(
      '[data-urn], [data-id], article, .feed-shared-update-v2, [role="listitem"]'
    ) || node.parentElement;
    let urn = "";
    let walk = card;
    for (let i = 0; i < 8 && walk; i++) {
      const attr = (walk.getAttribute && (walk.getAttribute("data-urn") || walk.getAttribute("data-id"))) || "";
      const match = String(attr).match(/urn:li:activity:\\d+/);
      if (match) {
        urn = match[0];
        break;
      }
      walk = walk.parentElement;
    }
    let href = urn ? "https://www.linkedin.com/feed/update/" + urn + "/" : "";
    let author = "";
    const comments = [];
    if (card) {
      if (!href) {
        const link = card.querySelector('a[href*="/feed/update/"], a[href*="activity"], a[href*="/posts/"]');
        if (link) href = link.href || "";
      }
      const actor = card.querySelector('a[href*="/in/"], a[href*="/company/"]');
      if (actor) author = (actor.innerText || "").split("\\n")[0].trim();
      for (const commentNode of card.querySelectorAll(
        ".comments-comment-item__main-content, article.comments-comment-entity"
      )) {
        const comment = (commentNode.innerText || "").replace(/\\s+/g, " ").trim();
        if (comment.length < 30 || comments.includes(comment) || comment === text) continue;
        comments.push(comment);
        if (comments.length >= 8) break;
      }
    }
    const links = [];
    if (card) {
      for (const a of card.querySelectorAll("a[href]")) {
        const target = a.href || "";
        if (target.startsWith("http") && !links.includes(target)) links.push(target);
        if (links.length >= 20) break;
      }
    }
    out.push({text, url: href, author, comments, links});
  }
  return out;
}
"""

_COMMENT_JS = """
() => {
  const comments = [];
  for (const node of document.querySelectorAll(
    ".comments-comment-item__main-content, article.comments-comment-entity"
  )) {
    const comment = (node.innerText || "").replace(/\\s+/g, " ").trim();
    if (comment.length < 30 || comments.includes(comment)) continue;
    comments.push(comment);
  }
  return comments;
}
"""


class LinkedInSessionSource:
    """Berichten via een sessie die je zelf in de browser aanmaakt: je feed, bedrijfspagina's, zoeken en
    de activiteit van de profielen in `linkedin.profiles_file`, plus de artikelen die zij delen."""

    name = "linkedin-session"

    def collect(self, config: AppConfig, client) -> CollectOutcome:
        del client
        if not config.linkedin_enabled:
            raise SkipSource("LinkedIn-sessie staat uit in config.yaml")
        if not config.linkedin_session.exists():
            raise SkipSource(
                "geen sessie. Openbare index staat bij linkedin-open. "
                "Voor je feed, bedrijfspagina's en zoeken: pip install -e '.[linkedin]', "
                "daarna playwright install chromium, daarna fesocials login"
            )
        return asyncio.run(_collect(config))


@asynccontextmanager
async def _browser(*, headless: bool, session=None):
    """Eén manier om Chromium te starten, voor inloggen én ophalen.

    LinkedIn en Cloudflare vergelijken de browser waarmee je inlogt met de browser
    die daarna de cookies gebruikt. Daarom delen beide dezelfde instellingen. De
    gewone headless-modus van Playwright wordt door Cloudflare tegengehouden; de
    nieuwe headless-modus (channel chromium) komt wel door.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise SourceFailure(
            "playwright ontbreekt. Installeer met: pip install -e '.[linkedin]' "
            "en daarna: playwright install chromium"
        ) from exc
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=headless,
            channel="chromium",
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            major = browser.version.split(".")[0]
            context = await browser.new_context(
                storage_state=str(session) if session else None,
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 900},
                locale="nl-NL",
            )
            page = await context.new_page()
            yield context, page
        finally:
            await browser.close()


async def save_linkedin_session(path) -> None:
    _BrowserManager, wait_for_manual_login = _imports()
    path.parent.mkdir(parents=True, exist_ok=True)
    async with _browser(headless=False) as (context, page):
        await page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")
        print("Log in in het browservenster. Dit wacht maximaal 5 minuten.")
        await wait_for_manual_login(page, timeout=300_000)
        await page.wait_for_timeout(3000)
        await context.storage_state(path=str(path))
    path.chmod(0o600)


async def _collect(config: AppConfig) -> CollectOutcome:
    logging.getLogger("linkedin_scraper").setLevel(logging.WARNING)
    _imports()

    signals: list[Signal] = []
    warnings: list[str] = []
    try:
        async with _browser(
            headless=config.linkedin_headless, session=config.linkedin_session
        ) as (_context, page):
            await _ensure_logged_in(page)
            try:
                feed = await _read_feed(page, config.linkedin_feed_posts)
            except SourceFailure:
                raise
            except Exception as exc:
                warnings.append(f"feed: {exc}")
                feed = []
            if feed:
                signals.extend(posts_from_feed(feed, config))
            else:
                warnings.append(
                    "feed: geen posts. Zet linkedin.headless op false als het venster leeg blijft."
                )
            walled = 0
            for index, company in enumerate(config.companies):
                await asyncio.sleep(config.linkedin_delay)
                try:
                    await _open(page, company.url.rstrip("/") + "/posts/")
                    rows = await _read_feed(page, config.linkedin_posts_per_company)
                except SourceFailure as exc:
                    walled += 1
                    warnings.append(f"{company.name}: {exc}")
                    if walled >= 2:
                        warnings.append("bedrijfspagina's overgeslagen: LinkedIn vraagt om een login")
                        break
                    continue
                except Exception as exc:
                    warnings.append(f"{company.name}: {exc}")
                    continue
                if rows:
                    signals.extend(
                        posts_from_feed(rows, config, channel="bedrijf", outlet=company.name)
                    )
                else:
                    warnings.append(f"{company.name}: geen posts geladen")
            profile_signals, profile_links, profile_warnings = await _read_profiles(page, config)
            signals.extend(profile_signals)
            warnings.extend(profile_warnings)
            for topic in config.topics:
                await asyncio.sleep(config.linkedin_delay)
                try:
                    found = await _search(page, topic.queries[0], config.linkedin_search_results)
                except SourceFailure:
                    raise
                except Exception as exc:
                    warnings.append(f"zoeken {topic.id}: {exc}")
                    continue
                for item in found:
                    text = clean(item.get("text"))
                    if not matches_queries(text, topic.queries):
                        continue
                    signals.extend(
                        with_comments(
                            Signal(
                                source="linkedin",
                                topic_ids=(topic.id,),
                                title=clip(text.split(". ")[0], 180),
                                body=clip(text, 4000),
                                url=str(item.get("url") or ""),
                                outlet="LinkedIn",
                                channel="zoeken",
                            ),
                            item.get("comments") or [],
                            config,
                        )
                    )
            warnings.extend(await _enrich_comments(page, signals, config))
            articles, article_warnings = await _read_articles(page, profile_links, config)
            signals.extend(articles)
            warnings.extend(article_warnings)
    except SourceFailure:
        raise
    except Exception as exc:
        hint = str(exc)
        if "Executable doesn't exist" in hint or "browserType.launch" in hint:
            hint += " — draai: playwright install chromium"
        raise SourceFailure(hint) from exc
    return CollectOutcome(signals, warnings)


def posts_from_feed(
    rows: list[dict],
    config: AppConfig,
    *,
    channel: str = "feed",
    outlet: str = "",
) -> list[Signal]:
    signals: list[Signal] = []
    for row in rows:
        text = clean(str(row.get("text") or ""))
        if len(text) < 40:
            continue
        matched = tuple(topic.id for topic in config.topics if matches_queries(text, topic.queries))
        author = clean(str(row.get("author") or ""))
        signals.extend(
            with_comments(
                Signal(
                    source="linkedin",
                    topic_ids=matched,
                    title=clip(text.split(". ")[0], 180),
                    body=clip(text, 4000),
                    url=str(row.get("url") or ""),
                    author=author,
                outlet=outlet or author or "LinkedIn",
                channel=channel,
                ),
                row.get("comments") or [],
                config,
            )
        )
    return signals


def with_comments(signal: Signal, comments: list, config: AppConfig) -> list[Signal]:
    """Hangt reactietekst aan een post en bewaart elke reactie apart."""
    texts: list[str] = []
    for raw in comments:
        text = clean(str(raw))
        if len(text) < 30 or text in texts or text in signal.body:
            continue
        texts.append(clip(text, 500))
    if texts:
        signal = replace(
            signal,
            body=clip(
                signal.body + "\n\nReacties:\n" + "\n".join(f"- {text}" for text in texts),
                8000,
            ),
            comments=len(texts),
        )
    rows = [signal]
    for text in texts:
        matched = signal.topic_ids or tuple(
            topic.id for topic in config.topics if matches_queries(text, topic.queries)
        )
        rows.append(
            Signal(
                source=signal.source,
                topic_ids=matched,
                title=clip(text, 180),
                body=text,
                url=_comment_url(signal.url, text),
                outlet=signal.outlet,
                channel="reactie",
            )
        )
    return rows


def _comment_url(url: str, text: str) -> str:
    digest = hashlib.sha256(text.encode()).hexdigest()[:12]
    if not url:
        return ""
    join = "&" if "?" in url else "?"
    return f"{url}{join}reactie={digest}"


async def _read_feed(page, limit: int) -> list[dict]:
    if _blocked(page.url):
        raise SourceFailure(
            "De LinkedIn-sessie is verlopen of geblokkeerd. Draai opnieuw: fesocials login"
        )
    found: dict[str, dict] = {}
    rounds = min(24, max(8, (limit + 2) // 2))
    expanded = False
    for round_index in range(rounds):
        rows = await page.evaluate(_EXTRACT_JS)
        for row in rows or []:
            text = clean(str(row.get("text") or ""))
            if len(text) < 40 or text.casefold().startswith(("promoted", "gesponsord", "advertentie")):
                continue
            comments = [clean(str(item)) for item in (row.get("comments") or []) if clean(str(item))]
            current = found.get(text)
            if current is None:
                found[text] = {
                    "text": text,
                    "url": str(row.get("url") or ""),
                    "author": clean(str(row.get("author") or "")),
                    "comments": comments,
                    "links": [str(link) for link in (row.get("links") or [])],
                }
            else:
                if not current["url"] and row.get("url"):
                    current["url"] = str(row.get("url") or "")
                for comment in comments:
                    if comment not in current["comments"]:
                        current["comments"].append(comment)
                for link in row.get("links") or []:
                    if str(link) not in current["links"]:
                        current["links"].append(str(link))
            if len(found) >= limit and expanded:
                return list(found.values())
        if round_index >= 4 and not found:
            break
        if not expanded and found:
            await _expand_visible_comments(page, min(limit, 15))
            expanded = True
            await page.wait_for_timeout(1500)
            continue
        await page.evaluate("window.scrollBy(0, Math.min(window.innerHeight || 800, 1400))")
        await page.wait_for_timeout(1200)
        if round_index > 2 and len(found) >= limit:
            break
    return list(found.values())


async def _expand_visible_comments(page, limit: int) -> None:
    await page.evaluate(
        """(max) => {
          const buttons = [...document.querySelectorAll("button")].filter((node) => {
            const label = ((node.getAttribute("aria-label") || "") + " " + (node.innerText || "")).toLowerCase();
            return /\\d/.test(label) && (label.includes("comment") || label.includes("reactie"));
          });
          buttons.slice(0, max).forEach((node) => node.click());
        }""",
        limit,
    )


async def _search(page, query: str, limit: int) -> list[dict]:
    url = "https://www.linkedin.com/search/results/content/?" + urlencode({"keywords": query})
    await _open(page, url)
    kept: list[dict] = []
    seen: set[str] = set()
    for _ in range(min(8, max(3, (limit + 3) // 4))):
        rows = await page.evaluate(_EXTRACT_JS)
        for row in rows or []:
            text = clean(str(row.get("text") or ""))
            folded = text.casefold()
            if not text or text in seen or folded.startswith(("promoted", "gesponsord", "advertentie")):
                continue
            seen.add(text)
            kept.append(
                {
                    "text": text,
                    "url": str(row.get("url") or ""),
                    "comments": [clean(str(item)) for item in (row.get("comments") or [])],
                }
            )
            if len(kept) >= limit:
                return kept
        await page.evaluate("window.scrollBy(0, Math.min(window.innerHeight || 800, 1400))")
        await page.wait_for_timeout(1200)
    return kept


async def _enrich_comments(page, signals: list[Signal], config: AppConfig) -> list[str]:
    warnings: list[str] = []
    candidates = [signal for signal in signals if signal.channel != "reactie" and _post_url(signal.url)]
    candidates.sort(key=lambda signal: (0 if signal.topic_ids else 1))
    wanted = {signal.url for signal in candidates[: config.linkedin_comment_posts]}
    rebuilt: list[Signal] = []
    for signal in signals:
        if signal.channel == "reactie" or signal.url not in wanted:
            rebuilt.append(signal)
            continue
        wanted.discard(signal.url)
        await asyncio.sleep(config.linkedin_delay)
        try:
            texts = await _read_post_comments(page, signal.url, config.linkedin_comments_per_post)
        except SourceFailure as exc:
            # De posts zijn al binnen. Een muur bij het lezen van reacties mag die niet kwijtmaken.
            warnings.append(f"reacties: {exc}")
            rebuilt.append(signal)
            wanted.clear()
            continue
        except Exception as exc:
            warnings.append(f"reacties: {exc}")
            rebuilt.append(signal)
            continue
        fresh = [text for text in texts if text not in signal.body]
        rebuilt.extend(with_comments(signal, fresh, config))
    signals[:] = rebuilt
    return warnings


async def _read_post_comments(page, url: str, limit: int) -> list[str]:
    await _open(page, url)
    for _ in range(2):
        clicked = await page.evaluate(
            """() => {
              const button = [...document.querySelectorAll("button")].find((node) =>
                /meer reacties|load more comments|meer comments/i.test(node.innerText || "")
              );
              if (!button) return false;
              button.click();
              return true;
            }"""
        )
        if not clicked:
            break
        await page.wait_for_timeout(1200)
    rows = await page.evaluate(_COMMENT_JS)
    texts: list[str] = []
    for raw in rows or []:
        text = clean(str(raw))
        if len(text) < 30 or text in texts:
            continue
        texts.append(clip(text, 500))
        if len(texts) >= limit:
            break
    return texts


def _post_url(url: str) -> bool:
    folded = url.casefold()
    return "linkedin.com" in folded and (
        "/feed/update/" in folded or "activity" in folded or "/posts/" in folded
    )


_POST_SELECTOR = (
    '[data-testid="expandable-text-box"], .update-components-text, '
    ".feed-shared-update-v2__commentary"
)


async def _open(page, url: str) -> None:
    """Opent een pagina en wacht tot de posts er staan, of tot duidelijk is dat ze niet komen."""
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    # Cloudflare toont eerst een controlepagina die na een paar seconden vanzelf verdwijnt.
    for _ in range(8):
        if "just a moment" not in (await page.title()).casefold():
            break
        await page.wait_for_timeout(2000)
    if _blocked(page.url):
        raise SourceFailure(
            "De LinkedIn-sessie is verlopen of geblokkeerd. Draai opnieuw: fesocials login"
        )
    try:
        await page.wait_for_selector(_POST_SELECTOR, timeout=15000)
    except Exception:
        pass


async def _ensure_logged_in(page) -> None:
    await _open(page, "https://www.linkedin.com/feed/")


def _blocked(url: str) -> bool:
    return any(part in url for part in _BLOCKED)


def _imports():
    try:
        from linkedin_scraper import BrowserManager, wait_for_manual_login
    except ImportError as exc:
        raise SourceFailure(
            "linkedin-scraper ontbreekt. Installeer met: pip install -e '.[linkedin]' "
            "en daarna: playwright install chromium"
        ) from exc
    return BrowserManager, wait_for_manual_login


# --- Profielen en de artikelen die zij delen ---------------------------------------------------

_LINKEDIN_HOSTS = ("linkedin.com", "www.linkedin.com", "nl.linkedin.com")
_SKIP_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".pdf")


def load_profiles(path) -> list[str]:
    """Profiel-URL's uit het bestand: één per regel, # is commentaar. Ontbreekt het bestand: geen profielen."""
    if path is None or not Path(path).exists():
        return []
    profiles: list[str] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        url = line.split("#", 1)[0].strip()
        if "/in/" not in url:
            continue
        url = url.split("?", 1)[0].rstrip("/") + "/"
        if url not in profiles:
            profiles.append(url)
    return profiles


def shared_link(url: str) -> str:
    """Een link uit een post die naar een artikel wijst, of "" als het dat niet is.

    Links naar profielen, hashtags, bedrijfspagina's en de post zelf vallen weg. LinkedIn-artikelen
    (/pulse/) en verkorte links (lnkd.in) blijven, en een omleiding via linkedin.com/redir wordt uitgepakt."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if host in _LINKEDIN_HOSTS or host.endswith(".linkedin.com"):
        if parts.path.startswith(("/redir", "/redirect", "/safety/go")):
            target = dict(parse_qsl(parts.query)).get("url", "")
            return shared_link(unquote(target)) if target else ""
        if parts.path.startswith("/pulse/"):
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        return ""
    if host == "lnkd.in":
        return url
    if parts.path.lower().endswith(_SKIP_EXTENSIONS):
        return ""
    if host.endswith(("licdn.com", "google.com", "bing.com")):
        return ""
    return url


async def _read_profiles(page, config: AppConfig) -> tuple[list[Signal], list[str], list[str]]:
    """Posts en reposts van elk profiel, en de links die erin staan."""
    signals: list[Signal] = []
    links: list[str] = []
    warnings: list[str] = []
    profiles = load_profiles(config.linkedin_profiles_file)
    if config.linkedin_profiles_file and not profiles:
        warnings.append(f"profielen: geen profiel-URL's in {config.linkedin_profiles_file}")
    for number, url in enumerate(profiles, start=1):
        label = f"profiel {number}"  # geen naam in het log
        await asyncio.sleep(config.linkedin_delay)
        try:
            await _open(page, url + "recent-activity/all/")
            rows = await _read_feed(page, config.linkedin_posts_per_profile)
        except SourceFailure as exc:
            warnings.append(f"{label}: {exc}")
            if _blocked(page.url):
                break
            continue
        except Exception as exc:
            warnings.append(f"{label}: {type(exc).__name__}: {exc}")
            continue
        if not rows:
            warnings.append(f"{label}: geen posts geladen")
            continue
        signals.extend(posts_from_feed(rows[: config.linkedin_posts_per_profile], config, channel="profiel"))
        for row in rows[: config.linkedin_posts_per_profile]:
            for raw in row.get("links") or []:
                link = shared_link(str(raw))
                if link and link not in links:
                    links.append(link)
    return signals, links, warnings


async def _read_articles(page, links: list[str], config: AppConfig) -> tuple[list[Signal], list[str]]:
    """Opent de gedeelde artikelen en bewaart ze als nieuws. Een artikel dat niet opent, slaat hij over."""
    from fesocials.sources.listings import article

    signals: list[Signal] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for link in links[: config.linkedin_profile_articles]:
        await asyncio.sleep(config.linkedin_delay)
        try:
            await page.goto(link, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(1500)
            final = page.url
            if urlsplit(final).netloc.lower() == "lnkd.in":  # tussenpagina "deze link gaat buiten LinkedIn"
                target = await page.evaluate(
                    """() => { const a = [...document.querySelectorAll('a[href^="http"]')]
                        .find((n) => !/lnkd\\.in|linkedin\\.com/.test(n.href)); return a ? a.href : ""; }"""
                )
                if not target:
                    continue
                await page.goto(target, wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(1500)
                final = page.url
            final = shared_link(final)
            if not final or final in seen or urlsplit(final).netloc.lower() == "lnkd.in":
                continue
            seen.add(final)
            title, text, stamp = article(await page.content())
        except Exception as exc:
            warnings.append(f"gedeeld artikel {urlsplit(link).netloc}: {type(exc).__name__}")
            continue
        if not title or len(text) < 300:
            continue
        topics = tuple(
            topic.id for topic in config.topics if matches_queries(f"{title} {text}", (*topic.queries, *topic.watchwords))
        )
        signals.append(
            Signal(
                source="news",
                topic_ids=topics,
                title=clip(title, 240),
                body=clip(text, 4000),
                url=final,
                outlet=urlsplit(final).netloc.lower().removeprefix("www."),
                channel="profiel-artikel",
                published_at=stamp,
            )
        )
    return signals, warnings
