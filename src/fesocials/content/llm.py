from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Protocol

from fesocials.errors import ConfigError


class LLMError(Exception):
    """Het model gaf geen bruikbaar antwoord."""


class LLM(Protocol):
    """Alles wat een systeemprompt en een gebruikersbericht kan omzetten in tekst."""

    def complete(self, system: str, user: str, *, max_tokens: int | None = None) -> str: ...
    # Optioneel: complete(..., context=str) zet een vaste, gecachte context vóór de systeemprompt.


_API = "https://api.anthropic.com/v1/messages"
_VERSION = "2023-06-01"
_RETRY_STATUS = {408, 429, 500, 502, 503, 504, 529}


class AnthropicLLM:
    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        max_tokens: int = 3000,
        temperature: float | None = None,
        timeout: float = 120,
        min_tokens: int = 0,
    ) -> None:
        self._key = api_key
        self.model = model
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._timeout = timeout
        self._min_tokens = min_tokens  # ondergrens: een model dat meer nadenkt, krijgt nooit minder dan dit

    def complete(self, system: str, user: str, *, max_tokens: int | None = None, context: str = "") -> str:
        # De kennisbundel is groot en bij elke aanroep gelijk: als eerste blok, gecachet, zodat herhaalde
        # aanroepen binnen een run alleen de cache lezen.
        blocks = []
        if context:
            blocks.append({"type": "text", "text": context, "cache_control": {"type": "ephemeral"}})
        blocks.append({"type": "text", "text": system})
        payload = {
            "model": self.model,
            "max_tokens": max(max_tokens or self._max_tokens, self._min_tokens),
            "system": blocks,
            "messages": [{"role": "user", "content": user}],
        }
        # Nieuwere modellen weigeren `temperature`. Alleen meesturen als het expliciet is ingesteld.
        if self._temperature is not None:
            payload["temperature"] = self._temperature
        body = json.dumps(payload).encode("utf-8")
        last = ""
        for attempt in range(4):
            request = urllib.request.Request(
                _API,
                data=body,
                method="POST",
                headers={
                    "content-type": "application/json",
                    "x-api-key": self._key,
                    "anthropic-version": _VERSION,
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last = f"HTTP {exc.code}"
                if exc.code in _RETRY_STATUS and attempt < 3:
                    time.sleep(2 * (attempt + 1) ** 2)
                    continue
                raise LLMError(f"LLM weigerde het verzoek ({last}{_api_reason(exc)})") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                last = type(exc).__name__
                if attempt < 3:
                    time.sleep(2 * (attempt + 1) ** 2)
                    continue
                raise LLMError(f"LLM niet bereikt ({last})") from exc
            parts = [
                str(block.get("text") or "")
                for block in payload.get("content") or []
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            text = "".join(parts).strip()
            if not text:
                raise LLMError("LLM gaf een leeg antwoord")
            return text
        raise LLMError(f"LLM niet bereikt ({last})")


def _api_reason(exc: urllib.error.HTTPError) -> str:
    """De omschrijving die de API zelf geeft (type en melding), kort. Nooit de verzonden tekst."""
    try:
        error = json.loads(exc.read().decode("utf-8")).get("error") or {}
        kind = str(error.get("type") or "")
        message = str(error.get("message") or "")
    except Exception:
        return ""
    reason = ": ".join(part for part in (kind, message) if part)
    return f", {reason[:200]}" if reason else ""


def make_llm(root: Path, plan_llm: dict, *, role: str = "classify") -> LLM:
    """Model en sleutel komen uit de omgeving of uit data/ (die staat niet in git).

    role "classify" is voor het indelen van signalen (veel kleine taken, goedkoop model);
    role "writer" is voor schrijven, controleren en lessen (writer_model, valt terug op model)."""
    provider = str(plan_llm.get("provider") or "anthropic")
    if provider != "anthropic":
        raise ConfigError(f"LLM-provider '{provider}' wordt niet ondersteund. Gebruik: anthropic")
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        path = root / "data" / "anthropic_key.txt"
        if path.exists():
            lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
            key = next((line for line in lines if line and not line.startswith("#")), "")
    if not key:
        raise ConfigError(
            "Geen API-sleutel. Zet ANTHROPIC_API_KEY in de omgeving, of plak de sleutel op één regel "
            "in data/anthropic_key.txt (die file blijft lokaal)."
        )
    model = os.environ.get("LLM_MODEL", "").strip() or str(plan_llm.get("model") or "").strip()
    min_tokens = 0
    if role == "writer":
        writer = os.environ.get("WRITER_MODEL", "").strip() or str(plan_llm.get("writer_model") or "").strip()
        if writer:
            model = writer
            min_tokens = int(plan_llm.get("writer_max_tokens") or 0)
    if not model:
        raise ConfigError("Geen model. Zet LLM_MODEL in de omgeving of llm.model in config/content_plan.yaml.")
    return AnthropicLLM(
        key,
        model,
        max_tokens=int(plan_llm.get("max_tokens") or 3000),
        temperature=(float(plan_llm["temperature"]) if plan_llm.get("temperature") is not None else None),
        timeout=float(plan_llm.get("timeout_seconds") or 120),
        min_tokens=min_tokens,
    )


def parse_json(text: str) -> dict:
    """Haalt het eerste JSON-object uit een antwoord, ook als het model er tekst of ``` omheen zet."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        if isinstance(value, dict):
            return value
        start = text.find("{", start + 1)
    raise LLMError("geen JSON in het antwoord van het model")


def ask_json(
    llm: LLM, system: str, user: str, *, max_tokens: int | None = None, tries: int = 2, context: str = ""
) -> dict:
    """Vraagt om JSON en probeert één keer opnieuw als het antwoord er niet in zit."""
    last: Exception | None = None
    extra = {"context": context} if context else {}
    for _ in range(tries):
        try:
            return parse_json(llm.complete(system, user, max_tokens=max_tokens, **extra))
        except LLMError as exc:
            last = exc
    raise LLMError(str(last))
