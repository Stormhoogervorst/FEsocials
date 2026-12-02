from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fesocials.config import AppConfig
from fesocials.errors import SourceFailure
from fesocials.http import response_json
from fesocials.models import CollectOutcome, Signal
from fesocials.pipeline import pause
from fesocials.text import clean, clip, matches_queries

# reddit.com blokkeert script-verkeer. Subreddits komen uit Arctic Shift.
# Een bredere trefwoordzoektocht gaat via PullPush als die index meewerkt.
_WINDOWS = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(days=7),
    "month": timedelta(days=31),
    "year": timedelta(days=366),
}


class RedditPost:
    def __init__(
        self,
        title: str,
        body: str,
        url: str,
        author: str,
        subreddit: str,
        created_at: datetime | None,
        score: int | None,
        comments: int | None,
        post_id: str = "",
    ) -> None:
        self.title = title
        self.body = body
        self.url = url
        self.author = author
        self.subreddit = subreddit
        self.created_at = created_at
        self.score = score
        self.comments = comments
        self.post_id = post_id


class RedditComment:
    def __init__(
        self,
        body: str,
        url: str,
        author: str,
        subreddit: str,
        created_at: datetime | None,
        link_id: str,
    ) -> None:
        self.body = body
        self.url = url
        self.author = author
        self.subreddit = subreddit
        self.created_at = created_at
        self.link_id = link_id


class RedditSource:
    name = "reddit"

    def collect(self, config: AppConfig, client) -> CollectOutcome:
        cutoff = datetime.now(timezone.utc) - _WINDOWS[config.reddit_window]
        after = int(cutoff.timestamp())
        # Zonder datumgrens loopt Arctic Shift bij zoeken in een grote subreddit vast.
        after_date = cutoff.strftime("%Y-%m-%d")
        signals: list[Signal] = []
        warnings: list[str] = []
        ok = False
        first = True
        subreddits = _configured_subreddits(config)

        timeouts = 0  # opeenvolgende time-outs: ligt de index plat, dan de rest overslaan

        def fetch(url: str):
            nonlocal first, timeouts
            if timeouts >= 3:
                raise SourceFailure("Arctic Shift reageert niet (drie time-outs op rij); rest van Reddit overgeslagen")
            if not first:
                pause(max(config.request_delay, 3))
            first = False
            # Arctic Shift geeft 422 ("Timeout, slow down") als de server het druk heeft.
            # Dat is tijdelijk: even wachten en opnieuw proberen.
            for attempt in range(3):
                try:
                    payload = response_json(client.get(url))
                    timeouts = 0
                    return payload
                except SourceFailure as exc:
                    timed_out = "Timeout" in str(exc) or "timed out" in str(exc)
                    if timed_out:
                        timeouts += 1
                        if timeouts >= 3:
                            raise
                    if not (timed_out or any(code in str(exc) for code in ("HTTP 422", "HTTP 429"))) or attempt == 2:
                        raise
                    pause(8 * (attempt + 1))

        for subreddit in subreddits:
            try:
                payload = fetch(_arctic_posts_url(subreddit, config.reddit_per_query))
                found = [
                    post
                    for post in parse_pullpush_submissions(payload)
                    if _recent(post.created_at, cutoff)
                ]
            except SourceFailure as exc:
                warnings.append(f"r/{subreddit}: {exc}")
                continue
            ok = True
            if not found:
                warnings.append(f"r/{subreddit}: geen posts in de index")
                continue
            signals.extend(_listing_signals(found[: config.reddit_per_query], subreddit, config))

        for topic in config.topics:
            posts: list[RedditPost] = []
            for subreddit in subreddits:
                for query in topic.queries:
                    try:
                        payload = fetch(
                            _arctic_posts_url(
                                subreddit, config.reddit_per_query, title=query, after=after_date
                            )
                        )
                        found = parse_pullpush_submissions(payload)
                    except SourceFailure as exc:
                        warnings.append(f"{topic.id} / r/{subreddit} / {query}: {exc}")
                        # De server houdt het niet vol: de rest voor deze subreddit slaan we over.
                        break
                    ok = True
                    posts.extend(post for post in found if _recent(post.created_at, cutoff))
            if topic.queries:
                query = topic.queries[0]
                try:
                    payload = fetch(
                        _pullpush_url("submission", query, config.reddit_per_query, after, None)
                    )
                    found = parse_pullpush_submissions(payload)
                except SourceFailure as exc:
                    warnings.append(f"{topic.id} / zoeken / {query}: {exc}")
                else:
                    ok = True
                    posts.extend(post for post in found if _recent(post.created_at, cutoff))
            comments: list[RedditComment] = []
            comment_failed: set[str] = set()
            for query in topic.queries:
                for subreddit in subreddits:
                    if subreddit in comment_failed:
                        continue
                    try:
                        payload = fetch(
                            _arctic_comments_url(
                                subreddit,
                                query,
                                max(12, config.reddit_comment_threads * 2),
                                after=after_date,
                            )
                        )
                        found_comments = parse_pullpush_comments(payload)
                    except SourceFailure as exc:
                        warnings.append(f"{topic.id} / r/{subreddit} / reacties / {query}: {exc}")
                        comment_failed.add(subreddit)
                        continue
                    ok = True
                    comments.extend(item for item in found_comments if _recent(item.created_at, cutoff))
            unique = _dedupe_posts(posts, topic)
            _attach_comments(unique, comments, config.reddit_comment_threads)
            if posts and not unique:
                warnings.append(f"{topic.id}: Reddit-resultaten noemden de zoekterm niet")
            topic_signals = _to_signals(unique[: config.reddit_per_query], topic)
            topic_signals.extend(_comment_signals(comments, unique, topic, config.reddit_comment_threads))
            signals.extend(topic_signals)
        if not ok:
            raise SourceFailure("; ".join(warnings) or "Reddit niet gelezen")
        return CollectOutcome(signals, warnings)


def parse_listing(payload) -> list[RedditPost]:
    if not isinstance(payload, dict) or "data" not in payload:
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("message") or payload.get("reason") or "")
        raise SourceFailure(message or "onverwacht Reddit-antwoord")
    children = payload["data"].get("children") or []
    return [
        _post_from_mapping(child.get("data") or {}, permalink_key="permalink")
        for child in children
        if isinstance(child, dict) and child.get("kind") == "t3" and (child.get("data") or {}).get("permalink")
    ]


def parse_pullpush_submissions(payload) -> list[RedditPost]:
    return [_post_from_mapping(row) for row in _rows(payload) if row.get("permalink") and row.get("title")]


def parse_pullpush_comments(payload) -> list[RedditComment]:
    comments: list[RedditComment] = []
    for row in _rows(payload):
        body = _readable(row.get("body"))
        if len(body) < 40:
            continue
        link_id = str(row.get("link_id") or "")
        if link_id.startswith("t3_"):
            link_id = link_id[3:]
        permalink = str(row.get("permalink") or "")
        if not permalink:
            continue
        comments.append(
            RedditComment(
                body=clip(body, 500),
                url=_absolute(permalink),
                author=str(row.get("author") or ""),
                subreddit=str(row.get("subreddit") or ""),
                created_at=_timestamp(row.get("created_utc")),
                link_id=link_id,
            )
        )
    return comments


def parse_comments(payload) -> list[str]:
    if not isinstance(payload, list) or len(payload) < 2:
        return []
    listing = payload[1]
    if not isinstance(listing, dict):
        return []
    comments: list[str] = []
    for child in listing.get("data", {}).get("children") or []:
        if not isinstance(child, dict) or child.get("kind") != "t1":
            continue
        data = child.get("data") or {}
        if data.get("stickied"):
            continue
        if str(data.get("author") or "") in {"AutoModerator", "automoderator"}:
            continue
        body = _readable(data.get("body"))
        if len(body) < 40:
            continue
        comments.append(clip(body, 500))
        if len(comments) >= 8:
            break
    return comments


def _post_from_mapping(data: dict, permalink_key: str = "permalink") -> RedditPost:
    permalink = str(data.get(permalink_key) or "")
    selftext = _readable(data.get("selftext"))
    return RedditPost(
        title=clean(data.get("title")),
        body=selftext,
        url=_absolute(permalink),
        author=str(data.get("author") or ""),
        subreddit=str(data.get("subreddit") or ""),
        created_at=_timestamp(data.get("created_utc")),
        score=_count(data.get("score")),
        comments=_count(data.get("num_comments")),
        post_id=str(data.get("id") or ""),
    )


def _rows(payload) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("error") or payload.get("message") or "")
        raise SourceFailure(message or "onverwacht Reddit-antwoord")
    return [row for row in payload["data"] if isinstance(row, dict)]


def _dedupe_posts(posts: list[RedditPost], topic) -> list[RedditPost]:
    unique: list[RedditPost] = []
    seen: set[str] = set()
    for post in posts:
        if not post.url or post.url in seen:
            continue
        if not matches_queries(f"{post.title} {post.body}", topic.queries):
            continue
        seen.add(post.url)
        unique.append(post)
    return unique


def _attach_comments(posts: list[RedditPost], comments: list[RedditComment], limit: int) -> None:
    grouped: dict[str, list[str]] = {}
    for comment in comments:
        if comment.link_id:
            grouped.setdefault(comment.link_id, []).append(comment.body)
    attached = 0
    for post in posts:
        texts = grouped.get(post.post_id) or []
        if not texts:
            continue
        post.body = _with_comments(post.body, texts[: max(8, limit)])
        attached += 1
        if attached >= limit:
            break


def _comment_signals(comments: list[RedditComment], posts: list[RedditPost], topic, limit: int) -> list[Signal]:
    known = {post.post_id for post in posts if post.post_id}
    signals: list[Signal] = []
    seen: set[str] = set()
    for comment in comments:
        if comment.link_id in known or comment.url in seen:
            continue
        if not matches_queries(comment.body, topic.queries):
            continue
        title = _comment_title(comment.body, topic.queries)
        if not title:
            continue
        seen.add(comment.url)
        outlet = f"r/{comment.subreddit}" if comment.subreddit else "Reddit"
        signals.append(
            Signal(
                source="reddit",
                topic_ids=(topic.id,),
                title=title,
                body=comment.body,
                url=comment.url.rstrip("/"),
                author=comment.author,
                outlet=outlet,
                channel="reactie",
                published_at=comment.created_at,
            )
        )
        if len(signals) >= limit:
            break
    return signals


def _comment_title(body: str, queries) -> str:
    parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", body) if part.strip()]
    for part in parts:
        if len(part) >= 40 and matches_queries(part, queries):
            return clip(part, 180)
    return ""


def _with_comments(body: str, comments: list[str]) -> str:
    parts = [body] if body else []
    if comments:
        parts.append("Reacties:\n" + "\n".join(f"- {comment}" for comment in comments))
    return clip("\n\n".join(parts), 4000)


def _to_signals(posts: list[RedditPost], topic) -> list[Signal]:
    signals: list[Signal] = []
    for post in posts:
        outlet = f"r/{post.subreddit}" if post.subreddit else "Reddit"
        signals.append(
            Signal(
                source="reddit",
                topic_ids=(topic.id,),
                title=clip(post.title, 240),
                body=clip(post.body, 4000),
                url=post.url.rstrip("/"),
                author=post.author,
                outlet=outlet,
                channel=outlet,
                published_at=post.created_at,
                score=post.score,
                comments=post.comments,
            )
        )
    return signals


def _configured_subreddits(config: AppConfig) -> list[str]:
    names: list[str] = list(config.reddit_subreddits)
    for topic in config.topics:
        names.extend(topic.subreddits)
    return list(dict.fromkeys(name.strip() for name in names if name.strip()))


def _listing_signals(posts: list[RedditPost], subreddit: str, config: AppConfig) -> list[Signal]:
    signals: list[Signal] = []
    outlet = f"r/{subreddit}"
    for post in posts:
        matched = tuple(
            topic.id
            for topic in config.topics
            if matches_queries(f"{post.title} {post.body}", topic.queries)
        )
        signals.append(
            Signal(
                source="reddit",
                topic_ids=matched,
                title=clip(post.title, 240),
                body=clip(post.body, 4000),
                url=post.url.rstrip("/"),
                author=post.author,
                outlet=outlet,
                channel="subreddit",
                published_at=post.created_at,
                score=post.score,
                comments=post.comments,
            )
        )
    return signals


def _arctic_posts_url(
    subreddit: str, limit: int, title: str | None = None, after: str | None = None
) -> str:
    params = {"subreddit": subreddit, "limit": str(limit), "sort": "desc"}
    if title:
        params["title"] = title
        if after:
            params["after"] = after
    return "https://arctic-shift.photon-reddit.com/api/posts/search?" + urlencode(params)


def _arctic_comments_url(subreddit: str, body: str, limit: int, after: str | None = None) -> str:
    params = {"subreddit": subreddit, "body": body, "limit": str(limit), "sort": "desc"}
    if after:
        params["after"] = after
    return "https://arctic-shift.photon-reddit.com/api/comments/search?" + urlencode(params)


def _pullpush_url(kind: str, query: str, limit: int, after: int, subreddit: str | None) -> str:
    params = {
        "q": query,
        "size": str(limit),
        "sort": "desc",
        "sort_type": "created_utc",
        "after": str(after),
    }
    if subreddit:
        params["subreddit"] = subreddit
    return f"https://api.pullpush.io/reddit/search/{kind}/?" + urlencode(params)


def _absolute(permalink: str) -> str:
    if permalink.startswith("http://") or permalink.startswith("https://"):
        return permalink
    if not permalink.startswith("/"):
        permalink = "/" + permalink
    return "https://www.reddit.com" + permalink


def _readable(value) -> str:
    text = clean(value)
    if text in {"[removed]", "[deleted]"}:
        return ""
    return text


def _timestamp(value) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, timezone.utc).replace(microsecond=0)
    return None


def _recent(moment: datetime | None, cutoff: datetime) -> bool:
    return moment is None or moment >= cutoff


def _count(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None
