from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import replace
from urllib.parse import urlencode

from fesocials.config import AppConfig, Company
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
    out.push({text, url: href, author, comments});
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
    """Berichten via een sessie die je zelf in de browser aanmaakt. Geen profielen."""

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


async def save_linkedin_session(path) -> None:
    BrowserManager, wait_for_manual_login = _imports()
    path.parent.mkdir(parents=True, exist_ok=True)
    async with BrowserManager(headless=False) as browser:
        await browser.page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")
        print("Log in in het browservenster. Dit wacht maximaal 5 minuten.")
        await wait_for_manual_login(browser.page, timeout=300_000)
        await browser.save_session(str(path))
    path.chmod(0o600)


async def _collect(config: AppConfig) -> CollectOutcome:
    logging.getLogger("linkedin_scraper").setLevel(logging.WARNING)
    BrowserManager, _wait = _imports()
    from linkedin_scraper import AuthenticationError, CompanyPostsScraper, RateLimitError

    signals: list[Signal] = []
    warnings: list[str] = []
    try:
        async with BrowserManager(headless=config.linkedin_headless) as browser:
            await browser.load_session(str(config.linkedin_session))
            await _ensure_logged_in(browser.page)
            try:
                feed = await _read_feed(browser.page, config.linkedin_feed_posts)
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
            scraper = CompanyPostsScraper(browser.page)
            for index, company in enumerate(config.companies):
                if index:
                    await asyncio.sleep(config.linkedin_delay)
                try:
                    posts = await scraper.scrape(company.url, limit=config.linkedin_posts_per_company)
                except (AuthenticationError, RateLimitError) as exc:
                    raise SourceFailure(f"LinkedIn stopte het ophalen: {exc}") from exc
                except Exception as exc:
                    warnings.append(f"{company.name}: {exc}")
                    posts = []
                kept = _company_posts(posts, company, config)
                if kept:
                    signals.extend(kept)
                    continue
                try:
                    await browser.page.goto(
                        company.url.rstrip("/") + "/posts/",
                        wait_until="domcontentloaded",
                        timeout=45000,
                    )
                    rows = await _read_feed(browser.page, config.linkedin_posts_per_company)
                except SourceFailure:
                    raise
                except Exception as exc:
                    warnings.append(f"{company.name}: {exc}")
                    continue
                if rows:
                    signals.extend(
                        posts_from_feed(rows, config, channel="bedrijf", outlet=company.name)
                    )
                else:
                    warnings.append(f"{company.name}: geen posts geladen")
            for topic in config.topics:
                await asyncio.sleep(config.linkedin_delay)
                try:
                    found = await _search(browser.page, topic.queries[0], config.linkedin_search_results)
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
            warnings.extend(await _enrich_comments(browser.page, signals, config))
    except SourceFailure:
        raise
    except Exception as exc:
        hint = str(exc)
        if "Executable doesn't exist" in hint or "browserType.launch" in hint:
            hint += " — draai: playwright install chromium"
        raise SourceFailure(hint) from exc
    return CollectOutcome(signals, warnings)


def _company_posts(posts, company: Company, config: AppConfig) -> list[Signal]:
    signals: list[Signal] = []
    for post in posts:
        text = clean(getattr(post, "text", "") or "")
        matched = tuple(topic.id for topic in config.topics if matches_queries(text, topic.queries))
        if len(text) < 20:
            continue
        url = str(getattr(post, "linkedin_url", "") or "")
        signals.extend(
            with_comments(
                Signal(
                    source="linkedin",
                    topic_ids=matched,
                    title=clip(text.split(". ")[0], 180),
                    body=clip(text, 4000),
                    url=url,
                    outlet=company.name,
                    channel="bedrijf",
                    score=getattr(post, "reactions_count", None),
                    comments=getattr(post, "comments_count", None),
                ),
                [],
                config,
            )
        )
    return signals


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
                }
            else:
                if not current["url"] and row.get("url"):
                    current["url"] = str(row.get("url") or "")
                for comment in comments:
                    if comment not in current["comments"]:
                        current["comments"].append(comment)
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
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(2500)
    if _blocked(page.url):
        raise SourceFailure(
            "LinkedIn vroeg opnieuw om een login of een controle. Draai fesocials login. "
            "Zet linkedin.headless op false als het venster meteen dichtvalt."
        )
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
        except SourceFailure:
            raise
        except Exception as exc:
            warnings.append(f"reacties: {exc}")
            rebuilt.append(signal)
            continue
        fresh = [text for text in texts if text not in signal.body]
        rebuilt.extend(with_comments(signal, fresh, config))
    signals[:] = rebuilt
    return warnings


async def _read_post_comments(page, url: str, limit: int) -> list[str]:
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(1500)
    if _blocked(page.url):
        raise SourceFailure(
            "De LinkedIn-sessie is verlopen of geblokkeerd. Draai opnieuw: fesocials login"
        )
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


async def _ensure_logged_in(page) -> None:
    await page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(1500)
    if _blocked(page.url):
        raise SourceFailure(
            "De LinkedIn-sessie is verlopen of geblokkeerd. Draai opnieuw: fesocials login"
        )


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
