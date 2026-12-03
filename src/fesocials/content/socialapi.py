"""De posts van de week als concept doorzetten naar SocialAPI (social-api.ai).

Alleen concepten: geen publish_now en geen scheduled_at. Er wordt dus nooit automatisch gepost; de
redactie plant of publiceert zelf in SocialAPI. De sleutel staat in SOCIAL_API_KEY (of
data/social_api_key.txt) en nooit in git. Elk concept wordt één keer doorgezet: een tweede levering
van dezelfde tekst stuurt niets nieuws; een nieuw geschreven tekst wel.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from fesocials.content.store import ContentStore, DraftRow

BASE_URL = "https://api.social-api.ai/v1"


def api_key(root: Path) -> str:
    key = os.environ.get("SOCIAL_API_KEY", "").strip()
    if not key:
        path = root / "data" / "social_api_key.txt"
        key = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    return key


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def account_id(root: Path) -> str:
    """Het SocialAPI-account (de LinkedIn-bedrijfspagina) waarvoor de concepten klaarstaan."""
    value = os.environ.get("SOCIAL_API_ACCOUNT_ID", "").strip()
    if not value:
        path = root / "data" / "social_api_account_id.txt"
        value = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    return value


def list_accounts(key: str, base_url: str = BASE_URL) -> list[dict]:
    request = urllib.request.Request(f"{base_url}/accounts", headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        body = json.loads(response.read().decode("utf-8") or "{}")
    return list(body.get("data") or [])


def create_draft(key: str, text: str, base_url: str = BASE_URL, account: str = "") -> str:
    """Maakt één concept aan en geeft het id terug. Nooit publish_now of scheduled_at: een concept gaat
    niet live. Met een account staat het concept al klaar voor die pagina."""
    body = {"text": text}
    if account:
        body["targets"] = [{"account_id": account}]
    request = urllib.request.Request(
        f"{base_url}/posts",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    return str(data.get("id") or data.get("post_id") or "")


@dataclass
class ForwardReport:
    sent: list[str] = field(default_factory=list)
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def forward_drafts(
    content: ContentStore, rows: list[DraftRow], key: str, send=create_draft, account: str = ""
) -> ForwardReport:
    report = ForwardReport()
    for row in rows:
        text = str(row.payload.get("post_text") or "").strip()
        if not text:
            continue
        fingerprint = _fingerprint(text)
        if content.socialapi_sent(row.slot_date, fingerprint):
            report.skipped += 1
            continue
        try:
            post_id = send(key, text, account=account) if account else send(key, text)
        except Exception as exc:  # één mislukt concept stopt de rest niet
            report.errors.append(f"{row.slot_date}: {str(exc)[:200]}")
            continue
        content.save_socialapi(row.slot_date, fingerprint, post_id)
        report.sent.append(post_id or "?")
    return report
