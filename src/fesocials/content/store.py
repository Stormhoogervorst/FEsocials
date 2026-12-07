from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

_TIME = "%Y-%m-%d %H:%M:%S"


def _day(value: str) -> date | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _now() -> str:
    return datetime.now(timezone.utc).strftime(_TIME)


@dataclass
class Feedback:
    """Wat er met een concept gebeurde: status, de geplaatste tekst en de cijfers."""

    slot_date: date
    status: str = ""  # geplaatst, aangepast, afgewezen, of leeg (nog niets gezegd)
    phase: str = ""
    format: str = ""
    theme: str = ""
    hook: str = ""
    draft_text: str = ""
    final_text: str = ""
    note: str = ""
    impressions: int | None = None
    likes: int | None = None
    comments: int | None = None
    reposts: int | None = None
    clicks: int | None = None
    slack_ts: str = ""


@dataclass(frozen=True)
class Analysis:
    relevant: bool
    text_anonymized: str
    segment: str
    role: str
    phase: str
    theme: str
    emotion: str
    pain: int
    evidence_available: bool
    prospect_phrases: tuple[str, ...]


@dataclass(frozen=True)
class AnalysedItem:
    signal_id: int
    source: str
    channel: str
    analysis: Analysis


@dataclass(frozen=True)
class Cluster:
    id: str
    phase: str
    theme: str
    label: str
    frequency: int
    sources: tuple[str, ...]
    pain: float
    segment: str
    role: str
    evidence_available: bool
    phrases: tuple[str, ...]
    item_ids: tuple[int, ...] = ()
    latest: date | None = None  # datum van het nieuwste item (publicatie, anders ophaaldatum)

    @property
    def priority(self) -> float:
        return round(self.frequency * self.pain, 2)

    def summary(self) -> str:
        """Bron in woorden, zonder namen."""
        count = len(self.sources)
        noun = "bron" if count == 1 else "bronnen"
        return f"{self.label}, {self.frequency} keer gehoord in {count} {noun}"


@dataclass(frozen=True)
class NewsItem:
    id: int
    what: str
    sector: str
    outcome: str
    evidence: str
    action: str

    def text(self) -> str:
        return " ".join(part for part in (self.what, self.sector, self.outcome, self.evidence, self.action) if part)


@dataclass(frozen=True)
class DraftRow:
    id: int
    slot_date: date
    phase: str
    format: str
    persona: str
    fallback: bool
    review_passed: bool
    payload: dict
    selection: dict
    delivered_week_at: str | None
    delivered_day_at: str | None


@dataclass(frozen=True)
class Usage:
    used_on: date
    frequency: int | None


class ContentStore:
    """Tabellen voor de contentfunnel. Leeft naast `signals` in dezelfde SQLite-database."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def clone_in_memory(self) -> "ContentStore":
        """Een wegwerpkopie voor een dry-run: alles wat daarin gebeurt, verdwijnt weer."""
        target = sqlite3.connect(":memory:")
        self.conn.backup(target)
        return ContentStore(target)

    # --- analyse ---------------------------------------------------------------------------

    def unclassified(self, limit: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT s.* FROM signals s
            LEFT JOIN item_analysis a ON a.signal_id = s.id
            WHERE a.signal_id IS NULL
            ORDER BY COALESCE(s.published_at, s.fetched_at) DESC, s.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    def save_analysis(self, signal_id: int, analysis: Analysis) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO item_analysis (
                signal_id, relevant, text_anonymized, segment, role, phase, theme, emotion,
                pain, evidence_available, prospect_phrases, classified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signal_id,
                int(analysis.relevant),
                analysis.text_anonymized,
                analysis.segment,
                analysis.role,
                analysis.phase,
                analysis.theme,
                analysis.emotion,
                analysis.pain,
                int(analysis.evidence_available),
                json.dumps(list(analysis.prospect_phrases), ensure_ascii=False),
                _now(),
            ),
        )
        self.conn.commit()

    def unclustered(self) -> list[AnalysedItem]:
        rows = self.conn.execute(
            """
            SELECT s.id AS sid, s.source, s.channel, a.*
            FROM item_analysis a
            JOIN signals s ON s.id = a.signal_id
            LEFT JOIN cluster_items ci ON ci.signal_id = a.signal_id
            WHERE a.relevant = 1 AND ci.signal_id IS NULL
            ORDER BY a.signal_id
            """
        ).fetchall()
        return [self._item(row) for row in rows]

    def item(self, signal_id: int) -> AnalysedItem | None:
        row = self.conn.execute(
            "SELECT s.id AS sid, s.source, s.channel, a.* FROM item_analysis a "
            "JOIN signals s ON s.id = a.signal_id WHERE a.signal_id = ?",
            (signal_id,),
        ).fetchone()
        return self._item(row) if row else None

    @staticmethod
    def _item(row: sqlite3.Row) -> AnalysedItem:
        return AnalysedItem(
            signal_id=int(row["sid"]),
            source=str(row["source"]),
            channel=str(row["channel"]),
            analysis=Analysis(
                relevant=bool(row["relevant"]),
                text_anonymized=str(row["text_anonymized"]),
                segment=str(row["segment"]),
                role=str(row["role"]),
                phase=str(row["phase"]),
                theme=str(row["theme"]),
                emotion=str(row["emotion"]),
                pain=int(row["pain"]),
                evidence_available=bool(row["evidence_available"]),
                prospect_phrases=tuple(json.loads(row["prospect_phrases"] or "[]")),
            ),
        )

    # --- clusters --------------------------------------------------------------------------

    def create_cluster(self, phase: str, theme: str, label: str) -> str:
        cursor = self.conn.execute(
            "INSERT INTO clusters (phase, theme, label, created_at) VALUES (?, ?, ?, ?)",
            (phase, theme, label, _now()),
        )
        self.conn.commit()
        return cluster_key(int(cursor.lastrowid))

    def assign(self, signal_id: int, cluster_id: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO cluster_items (signal_id, cluster_id) VALUES (?, ?)",
            (signal_id, cluster_number(cluster_id)),
        )
        self.conn.commit()

    def clusters(self, phase: str | None = None) -> list[Cluster]:
        sql = "SELECT * FROM clusters"
        params: tuple = ()
        if phase:
            sql += " WHERE phase = ?"
            params = (phase,)
        heads = self.conn.execute(sql, params).fetchall()
        clusters = [self._build(head) for head in heads]
        return [cluster for cluster in clusters if cluster is not None]

    def cluster(self, cluster_id: str) -> Cluster | None:
        head = self.conn.execute(
            "SELECT * FROM clusters WHERE id = ?", (cluster_number(cluster_id),)
        ).fetchone()
        return self._build(head) if head else None

    def _build(self, head: sqlite3.Row) -> Cluster | None:
        rows = self.conn.execute(
            """
            SELECT s.id AS sid, s.source, a.segment, a.role, a.pain, a.evidence_available,
                   a.prospect_phrases, COALESCE(s.published_at, s.fetched_at) AS seen
            FROM cluster_items ci
            JOIN item_analysis a ON a.signal_id = ci.signal_id
            JOIN signals s ON s.id = ci.signal_id
            WHERE ci.cluster_id = ?
            ORDER BY s.id
            """,
            (int(head["id"]),),
        ).fetchall()
        if not rows:
            return None
        phrases: Counter[str] = Counter()
        for row in rows:
            for phrase in json.loads(row["prospect_phrases"] or "[]"):
                phrases[str(phrase)] += 1
        segments = Counter(str(r["segment"]) for r in rows if str(r["segment"]) != "onbekend")
        roles = Counter(str(r["role"]) for r in rows if str(r["role"]) != "onbekend")
        yes = sum(int(r["evidence_available"]) for r in rows)
        return Cluster(
            id=cluster_key(int(head["id"])),
            phase=str(head["phase"]),
            theme=str(head["theme"]),
            label=str(head["label"]),
            frequency=len(rows),
            sources=tuple(sorted({str(r["source"]) for r in rows})),
            pain=round(sum(int(r["pain"]) for r in rows) / len(rows), 2),
            segment=segments.most_common(1)[0][0] if segments else "onbekend",
            role=roles.most_common(1)[0][0] if roles else "onbekend",
            evidence_available=yes * 2 > len(rows),
            phrases=tuple(phrase for phrase, _ in phrases.most_common(8)),
            item_ids=tuple(int(r["sid"]) for r in rows),
            latest=max((_day(r["seen"]) for r in rows if r["seen"]), default=None),
        )

    def cluster_signals(self, cluster: Cluster, limit: int = 8) -> list[sqlite3.Row]:
        """Originele signalen van een cluster, alleen voor de privacycontrole."""
        marks = ",".join("?" for _ in cluster.item_ids[:50])
        if not marks:
            return []
        return self.conn.execute(
            f"SELECT * FROM signals WHERE id IN ({marks}) ORDER BY id DESC LIMIT ?",
            (*cluster.item_ids[:50], limit * 4),
        ).fetchall()

    def cluster_topics(self, cluster: Cluster) -> set[str]:
        marks = ",".join("?" for _ in cluster.item_ids)
        if not marks:
            return set()
        rows = self.conn.execute(
            f"SELECT DISTINCT topic_id FROM signal_topics WHERE signal_id IN ({marks})", cluster.item_ids
        ).fetchall()
        return {str(row["topic_id"]) for row in rows}

    def cluster_texts(self, cluster: Cluster, limit: int = 8) -> list[str]:
        marks = ",".join("?" for _ in cluster.item_ids)
        rows = self.conn.execute(
            f"SELECT text_anonymized FROM item_analysis WHERE signal_id IN ({marks}) "
            "ORDER BY pain DESC, signal_id DESC LIMIT ?",
            (*cluster.item_ids, limit),
        ).fetchall()
        return [str(row["text_anonymized"]) for row in rows]

    # --- productnieuws ---------------------------------------------------------------------

    def add_news(self, what: str, sector: str, outcome: str, evidence: str, action: str) -> int:
        cursor = self.conn.execute(
            "INSERT INTO product_news (what, sector, outcome, evidence, action, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (what, sector, outcome, evidence, action, _now()),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def news(self, unused_only: bool = False) -> list[NewsItem]:
        rows = self.conn.execute("SELECT * FROM product_news ORDER BY id DESC").fetchall()
        items = [
            NewsItem(int(r["id"]), r["what"], r["sector"], r["outcome"], r["evidence"], r["action"])
            for r in rows
        ]
        if unused_only:
            items = [item for item in items if self.last_usage("news", str(item.id)) is None]
        return items

    def news_item(self, news_id: int) -> NewsItem | None:
        return next((item for item in self.news() if item.id == news_id), None)

    # --- concepten en gebruik --------------------------------------------------------------

    def save_draft(
        self,
        *,
        slot_date: date,
        phase: str,
        fmt: str,
        persona: str,
        fallback: bool,
        review_passed: bool,
        payload: dict,
        selection: dict,
        usage: list[tuple[str, str, str, int | None]],
    ) -> int:
        """Slaat een concept op en legt vast wat ervoor is gebruikt. Vervangt een eerder concept."""
        self.delete_draft(slot_date)
        cursor = self.conn.execute(
            """
            INSERT INTO drafts (slot_date, phase, format, persona, fallback, review_passed,
                                payload, selection, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                slot_date.isoformat(),
                phase,
                fmt,
                persona,
                int(fallback),
                int(review_passed),
                json.dumps(payload, ensure_ascii=False),
                json.dumps(selection, ensure_ascii=False),
                _now(),
            ),
        )
        draft_id = int(cursor.lastrowid)
        for kind, item_id, role, frequency in usage:
            self.conn.execute(
                "INSERT INTO usage (draft_id, kind, item_id, role, used_on, frequency) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (draft_id, kind, item_id, role, slot_date.isoformat(), frequency),
            )
        self.conn.commit()
        return draft_id

    def delete_draft(self, slot_date: date) -> None:
        self.conn.execute("DELETE FROM drafts WHERE slot_date = ?", (slot_date.isoformat(),))
        self.conn.commit()

    def draft(self, slot_date: date) -> DraftRow | None:
        row = self.conn.execute(
            "SELECT * FROM drafts WHERE slot_date = ?", (slot_date.isoformat(),)
        ).fetchone()
        return self._draft(row) if row else None

    def drafts_between(self, start: date, end: date) -> list[DraftRow]:
        rows = self.conn.execute(
            "SELECT * FROM drafts WHERE slot_date BETWEEN ? AND ? ORDER BY slot_date",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return [self._draft(row) for row in rows]

    def last_draft_before(self, moment: date) -> DraftRow | None:
        row = self.conn.execute(
            "SELECT * FROM drafts WHERE slot_date < ? ORDER BY slot_date DESC LIMIT 1",
            (moment.isoformat(),),
        ).fetchone()
        return self._draft(row) if row else None

    def drafts_before(self, moment: date, limit: int) -> list[DraftRow]:
        rows = self.conn.execute(
            "SELECT * FROM drafts WHERE slot_date < ? ORDER BY slot_date DESC LIMIT ?",
            (moment.isoformat(), limit),
        ).fetchall()
        return [self._draft(row) for row in rows]

    def mark_delivered(self, slot_date: date, kind: str) -> None:
        column = "delivered_week_at" if kind == "week" else "delivered_day_at"
        self.conn.execute(
            f"UPDATE drafts SET {column} = ? WHERE slot_date = ?", (_now(), slot_date.isoformat())
        )
        self.conn.commit()

    def last_usage(self, kind: str, item_id: str, role: str | None = None) -> Usage | None:
        sql = "SELECT used_on, frequency FROM usage WHERE kind = ? AND item_id = ?"
        params: list = [kind, item_id]
        if role:
            sql += " AND role = ?"
            params.append(role)
        sql += " ORDER BY used_on DESC, id DESC LIMIT 1"
        row = self.conn.execute(sql, params).fetchone()
        if not row:
            return None
        return Usage(date.fromisoformat(row["used_on"]), row["frequency"])

    def phase_counts(self, start: date, end: date) -> Counter:
        rows = self.conn.execute(
            "SELECT phase, COUNT(*) AS n FROM drafts WHERE slot_date BETWEEN ? AND ? GROUP BY phase",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        return Counter({row["phase"]: int(row["n"]) for row in rows})

    # --- feedback en lessen ----------------------------------------------------------------

    def save_feedback(self, feedback: Feedback) -> None:
        """Legt vast wat er met een concept is gebeurd. Een tweede sync overschrijft de eerste."""
        self.conn.execute(
            """
            INSERT INTO feedback (slot_date, status, phase, format, theme, hook, draft_text, final_text,
                                  note, impressions, likes, comments, reposts, clicks, slack_ts, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slot_date) DO UPDATE SET
                status = excluded.status, phase = excluded.phase, format = excluded.format,
                theme = excluded.theme, hook = excluded.hook, draft_text = excluded.draft_text,
                final_text = excluded.final_text, note = excluded.note,
                impressions = excluded.impressions, likes = excluded.likes, comments = excluded.comments,
                reposts = excluded.reposts, clicks = excluded.clicks, slack_ts = excluded.slack_ts,
                updated_at = excluded.updated_at
            """,
            (
                feedback.slot_date.isoformat(),
                feedback.status,
                feedback.phase,
                feedback.format,
                feedback.theme,
                feedback.hook,
                feedback.draft_text,
                feedback.final_text,
                feedback.note,
                feedback.impressions,
                feedback.likes,
                feedback.comments,
                feedback.reposts,
                feedback.clicks,
                feedback.slack_ts,
                _now(),
            ),
        )
        self.conn.commit()

    def feedback(self, since: date | None = None) -> list[Feedback]:
        sql = "SELECT * FROM feedback"
        params: list = []
        if since:
            sql += " WHERE slot_date >= ?"
            params.append(since.isoformat())
        rows = self.conn.execute(sql + " ORDER BY slot_date", params).fetchall()
        return [
            Feedback(
                slot_date=date.fromisoformat(r["slot_date"]),
                status=r["status"],
                phase=r["phase"],
                format=r["format"],
                theme=r["theme"],
                hook=r["hook"],
                draft_text=r["draft_text"],
                final_text=r["final_text"],
                note=r["note"],
                impressions=r["impressions"],
                likes=r["likes"],
                comments=r["comments"],
                reposts=r["reposts"],
                clicks=r["clicks"],
                slack_ts=r["slack_ts"],
            )
            for r in rows
        ]

    def socialapi_sent(self, slot_date: date, fingerprint: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM socialapi WHERE slot_date = ? AND fingerprint = ?", (slot_date.isoformat(), fingerprint)
        ).fetchone()
        return row is not None

    def save_socialapi(self, slot_date: date, fingerprint: str, post_id: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO socialapi (slot_date, fingerprint, post_id, sent_at) VALUES (?, ?, ?, ?)",
            (slot_date.isoformat(), fingerprint, post_id, _now()),
        )
        self.conn.commit()

    def slack_input_seen(self, ts: str) -> bool:
        return self.conn.execute("SELECT 1 FROM slack_inputs WHERE ts = ?", (ts,)).fetchone() is not None

    def mark_slack_input(self, ts: str, kind: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO slack_inputs (ts, kind, added_at) VALUES (?, ?, ?)", (ts, kind, _now())
        )
        self.conn.commit()

    def save_lessons(self, lessons: list[str], based_on: int) -> None:
        self.conn.execute(
            "INSERT INTO lessons (lessons, based_on, created_at) VALUES (?, ?, ?)",
            (json.dumps(lessons, ensure_ascii=False), based_on, _now()),
        )
        self.conn.commit()

    def latest_lessons(self) -> list[str]:
        row = self.conn.execute("SELECT lessons FROM lessons ORDER BY id DESC LIMIT 1").fetchone()
        return list(json.loads(row["lessons"])) if row else []

    def recent_posts(self, before: date, limit: int = 30) -> list[tuple[date, str, str, str]]:
        """Eerdere posts (datum, fase, hook, tekst), met de geplaatste tekst waar die bekend is."""
        final = {f.slot_date: f for f in self.feedback()}
        posts = []
        for row in self.drafts_before(before, limit):
            known = final.get(row.slot_date)
            if known and known.status == "afgewezen":
                continue
            text = (known.final_text if known and known.final_text else "") or str(row.payload.get("post_text") or "")
            posts.append((row.slot_date, row.phase, str(row.payload.get("hook") or ""), text))
        return posts

    @staticmethod
    def _draft(row: sqlite3.Row) -> DraftRow:
        return DraftRow(
            id=int(row["id"]),
            slot_date=date.fromisoformat(row["slot_date"]),
            phase=row["phase"],
            format=row["format"],
            persona=row["persona"],
            fallback=bool(row["fallback"]),
            review_passed=bool(row["review_passed"]),
            payload=json.loads(row["payload"]),
            selection=json.loads(row["selection"]),
            delivered_week_at=row["delivered_week_at"],
            delivered_day_at=row["delivered_day_at"],
        )

    def _migrate(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS item_analysis (
                signal_id INTEGER PRIMARY KEY REFERENCES signals(id) ON DELETE CASCADE,
                relevant INTEGER NOT NULL,
                text_anonymized TEXT NOT NULL,
                segment TEXT NOT NULL,
                role TEXT NOT NULL,
                phase TEXT NOT NULL,
                theme TEXT NOT NULL,
                emotion TEXT NOT NULL,
                pain INTEGER NOT NULL,
                evidence_available INTEGER NOT NULL,
                prospect_phrases TEXT NOT NULL,
                classified_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS clusters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phase TEXT NOT NULL,
                theme TEXT NOT NULL,
                label TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cluster_items (
                signal_id INTEGER PRIMARY KEY REFERENCES signals(id) ON DELETE CASCADE,
                cluster_id INTEGER NOT NULL REFERENCES clusters(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS product_news (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                what TEXT NOT NULL,
                sector TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL DEFAULT '',
                evidence TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slot_date TEXT NOT NULL UNIQUE,
                phase TEXT NOT NULL,
                format TEXT NOT NULL,
                persona TEXT NOT NULL,
                fallback INTEGER NOT NULL DEFAULT 0,
                review_passed INTEGER NOT NULL DEFAULT 0,
                payload TEXT NOT NULL,
                selection TEXT NOT NULL,
                created_at TEXT NOT NULL,
                delivered_week_at TEXT,
                delivered_day_at TEXT
            );
            CREATE TABLE IF NOT EXISTS usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                item_id TEXT NOT NULL,
                role TEXT NOT NULL,
                used_on TEXT NOT NULL,
                frequency INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_usage_item ON usage (kind, item_id);
            CREATE TABLE IF NOT EXISTS feedback (
                slot_date TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT '',
                phase TEXT NOT NULL DEFAULT '',
                format TEXT NOT NULL DEFAULT '',
                theme TEXT NOT NULL DEFAULT '',
                hook TEXT NOT NULL DEFAULT '',
                draft_text TEXT NOT NULL DEFAULT '',
                final_text TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                impressions INTEGER,
                likes INTEGER,
                comments INTEGER,
                reposts INTEGER,
                clicks INTEGER,
                slack_ts TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS socialapi (
                slot_date TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                post_id TEXT NOT NULL DEFAULT '',
                sent_at TEXT NOT NULL,
                PRIMARY KEY (slot_date, fingerprint)
            );
            CREATE TABLE IF NOT EXISTS slack_inputs (
                ts TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                added_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lessons TEXT NOT NULL,
                based_on INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        self.conn.commit()


def cluster_key(number: int) -> str:
    return f"c{number:04d}"


def cluster_number(key: str) -> int:
    return int(str(key).lstrip("c"))
