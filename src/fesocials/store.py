from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from fesocials.models import Signal, StoredSignal

_TIME = "%Y-%m-%d %H:%M:%S"


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def close(self) -> None:
        self.conn.close()

    def ingest(self, signals: list[Signal]) -> tuple[int, int]:
        new = 0
        refreshed = 0
        now = _format(datetime.now(timezone.utc))
        try:
            for signal in signals:
                row = self.conn.execute(
                    "SELECT id FROM signals WHERE fingerprint = ?",
                    (signal.fingerprint,),
                ).fetchone()
                published = _format(signal.published_at) if signal.published_at else None
                if row is None:
                    cursor = self.conn.execute(
                        """
                        INSERT INTO signals (
                            fingerprint, source, title, body, url, author, outlet, channel,
                            published_at, fetched_at, score, comments
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            signal.fingerprint,
                            signal.source,
                            signal.title,
                            signal.body,
                            signal.url,
                            signal.author,
                            signal.outlet,
                            signal.channel,
                            published,
                            now,
                            signal.score,
                            signal.comments,
                        ),
                    )
                    signal_id = int(cursor.lastrowid)
                    new += 1
                else:
                    signal_id = int(row["id"])
                    self.conn.execute(
                        """
                        UPDATE signals SET
                            title = ?,
                            body = ?,
                            url = ?,
                            author = ?,
                            outlet = ?,
                            channel = ?,
                            published_at = COALESCE(?, published_at),
                            score = ?,
                            comments = ?
                        WHERE id = ?
                        """,
                        (
                            signal.title,
                            signal.body,
                            signal.url,
                            signal.author,
                            signal.outlet,
                            signal.channel,
                            published,
                            signal.score,
                            signal.comments,
                            signal_id,
                        ),
                    )
                    refreshed += 1
                for topic_id in signal.topic_ids:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO signal_topics (signal_id, topic_id) VALUES (?, ?)",
                        (signal_id, topic_id),
                    )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return new, refreshed

    def since(self, moment: datetime) -> list[StoredSignal]:
        stored = self._load("SELECT * FROM signals ORDER BY COALESCE(published_at, fetched_at) DESC")
        return [item for item in stored if (item.published_at or item.fetched_at) >= moment]

    def latest(self, limit: int, topic_id: str | None = None) -> list[StoredSignal]:
        if topic_id:
            rows = self.conn.execute(
                """
                SELECT s.* FROM signals s
                JOIN signal_topics st ON st.signal_id = s.id
                WHERE st.topic_id = ?
                ORDER BY s.id DESC
                LIMIT ?
                """,
                (topic_id, limit),
            ).fetchall()
            return self._map(rows)
        return self._load(
            "SELECT * FROM signals ORDER BY id DESC LIMIT ?",
            (limit,),
        )

    def _load(self, sql: str, params: tuple = ()) -> list[StoredSignal]:
        return self._map(self.conn.execute(sql, params).fetchall())

    def _map(self, rows: list[sqlite3.Row]) -> list[StoredSignal]:
        if not rows:
            return []
        ids = [int(row["id"]) for row in rows]
        placeholders = ",".join("?" for _ in ids)
        links = self.conn.execute(
            f"SELECT signal_id, topic_id FROM signal_topics WHERE signal_id IN ({placeholders}) ORDER BY signal_id, rowid",
            ids,
        ).fetchall()
        topics: dict[int, list[str]] = {signal_id: [] for signal_id in ids}
        for link in links:
            topics[int(link["signal_id"])].append(str(link["topic_id"]))
        return [
            StoredSignal(
                id=int(row["id"]),
                fingerprint=str(row["fingerprint"]),
                source=str(row["source"]),
                topic_ids=tuple(topics.get(int(row["id"]), [])),
                title=str(row["title"]),
                body=str(row["body"]),
                url=str(row["url"]),
                author=str(row["author"]),
                outlet=str(row["outlet"]),
                channel=str(row["channel"]),
                published_at=_parse(row["published_at"]),
                fetched_at=_parse(row["fetched_at"]) or datetime.now(timezone.utc),
                score=row["score"],
                comments=row["comments"],
            )
            for row in rows
        ]

    def _migrate(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                url TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT '',
                outlet TEXT NOT NULL DEFAULT '',
                channel TEXT NOT NULL DEFAULT '',
                published_at TEXT,
                fetched_at TEXT NOT NULL,
                score INTEGER,
                comments INTEGER
            );
            CREATE TABLE IF NOT EXISTS signal_topics (
                signal_id INTEGER NOT NULL REFERENCES signals(id) ON DELETE CASCADE,
                topic_id TEXT NOT NULL,
                PRIMARY KEY (signal_id, topic_id)
            );
            CREATE INDEX IF NOT EXISTS idx_signals_published ON signals (published_at);
            CREATE INDEX IF NOT EXISTS idx_signals_fetched ON signals (fetched_at);
            """
        )
        self.conn.commit()


def _format(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime(_TIME)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, _TIME).replace(tzinfo=timezone.utc)
