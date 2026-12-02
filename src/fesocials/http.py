from __future__ import annotations

import json
import logging

from fesocials.errors import SourceFailure


class Client:
    """HTTP via Scrapling. RSS en JSON hebben geen browser nodig."""

    def __init__(self) -> None:
        try:
            from scrapling.fetchers import FetcherSession
        except ImportError as exc:
            raise SourceFailure(
                "Scrapling is niet geïnstalleerd. Gebruik Python 3.13 en: pip install -e ."
            ) from exc
        self._manager = FetcherSession(
            impersonate="chrome",
            stealthy_headers=True,
            timeout=30,
            retries=2,
        )
        self._session = None

    def __enter__(self) -> "Client":
        # __enter__ geeft de echte sessie terug. De manager zelf heeft geen get().
        self._session = self._manager.__enter__()
        logging.getLogger("scrapling").setLevel(logging.WARNING)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._manager.__exit__(exc_type, exc, tb)
        self._session = None
        return False

    def get(self, url: str, headers: dict[str, str] | None = None):
        if self._session is None:
            raise SourceFailure("HTTP-sessie is niet geopend.")
        try:
            response = self._session.get(url, headers=headers or {})
        except SourceFailure:
            raise
        except Exception as exc:  # time-out, verbinding weg: één verzoek mislukt, niet de hele bron
            message = str(exc).split(". See https://curl.se")[0]
            raise SourceFailure(f"{type(exc).__name__} voor {url}: {message[:200]}") from exc
        status = int(response.status or 0)
        if status >= 400:
            raise SourceFailure(f"HTTP {status} voor {url}")
        return response


def response_bytes(response) -> bytes:
    body = response.body
    if isinstance(body, str):
        return body.encode("utf-8", errors="replace")
    return bytes(body)


def response_json(response):
    payload = response_bytes(response)
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise SourceFailure(f"geen JSON ({exc}): {payload[:160]!r}") from exc
