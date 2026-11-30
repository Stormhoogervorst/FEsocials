from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from fesocials.brief import PostDraft
from fesocials.errors import ConfigError, SourceFailure
from fesocials.text import AMSTERDAM, MONTHS

_WEBHOOK_PREFIX = "https://hooks.slack.com/services/"


def webhook_url(root: Path, channel: str = "live") -> str:
    """Leest de webhook uit de omgeving of uit data/slack_webhook.txt.

    Voor het testkanaal geldt SLACK_WEBHOOK_URL_TEST of data/slack_webhook_test.txt. Het testkanaal
    valt nooit terug op het echte kanaal."""
    suffix = "_TEST" if channel == "test" else ""
    env = os.environ.get(f"SLACK_WEBHOOK_URL{suffix}", "").strip()
    if env:
        return _validate(env)
    path = root / "data" / ("slack_webhook_test.txt" if channel == "test" else "slack_webhook.txt")
    if not path.exists():
        return ""
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    url = next((line for line in lines if line and not line.startswith("#")), "")
    if not url:
        return ""
    return _validate(url)


def slack_messages(posts: list[PostDraft], *, generated: datetime) -> list[dict]:
    local = generated.astimezone(AMSTERDAM)
    when = f"{local.day} {MONTHS[local.month - 1]} {local.year}"
    if not posts:
        text = f"Geen posts op {when}. Er is geen haak die in de teksten terugkomt."
        return [{"text": text}]
    noun = "post" if len(posts) == 1 else "posts"
    intro = f"{len(posts)} {noun} · {when}"
    messages = [
        {
            "text": intro,
            "blocks": [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*{intro}*\nElk bericht hieronder is één post. Kopieer de tekst naar LinkedIn.",
                    },
                }
            ],
        }
    ]
    messages.extend(_message(post) for post in posts)
    return messages


def deliver(url: str, messages: list[dict]) -> int:
    sent = 0
    for message in messages:
        if sent:
            time.sleep(0.4)
        _post(url, message)
        sent += 1
    return sent


def _message(post: PostDraft) -> dict:
    body = post.text.replace("```", "'''")
    source = post.source
    if post.url:
        source = f"<{post.url}|{post.source}>"
    return {
        "text": f"{post.title}\n\n{post.text}\n\nBron: {post.source}",
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": post.title[:150], "emoji": False},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"```\n{body}\n```"},
            },
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": f"Bron: {source}"}],
            },
        ],
    }


def _validate(url: str) -> str:
    if not url.startswith(_WEBHOOK_PREFIX):
        raise ConfigError(
            "De Slack-webhook moet beginnen met https://hooks.slack.com/services/"
        )
    return url


def _post(url: str, message: dict) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(message).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            status = int(response.status)
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:180]
        raise SourceFailure(f"Slack weigerde het bericht (HTTP {exc.code}). {detail}") from exc
    except urllib.error.URLError as exc:
        raise SourceFailure(f"Slack niet bereikt: {exc.reason}") from exc
    if status >= 400 or body.strip() not in {"ok", ""}:
        raise SourceFailure(f"Slack-antwoord: {body[:180]}")
