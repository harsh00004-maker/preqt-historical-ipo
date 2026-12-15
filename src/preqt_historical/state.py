"""SQLite idempotency state store for Preqt staging deal pushes."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


class StateStore:
    """Tracks ``(slug -> deal_id, last_step)`` in ``data/state.sqlite``."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deals (
                slug TEXT PRIMARY KEY,
                deal_id TEXT NOT NULL,
                last_step INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def get_deal(self, slug: str) -> Optional[tuple[str, int]]:
        """Return ``(deal_id, last_step)`` for ``slug`` or ``None``."""
        row = self.conn.execute(
            "SELECT deal_id, last_step FROM deals WHERE slug = ?",
            (slug,),
        ).fetchone()
        return (row[0], int(row[1])) if row else None

    def get_deal_id(self, slug: str) -> Optional[str]:
        row = self.get_deal(slug)
        return row[0] if row else None

    def upsert(self, slug: str, deal_id: str, last_step: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT INTO deals (slug, deal_id, last_step, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                deal_id = excluded.deal_id,
                last_step = excluded.last_step,
                updated_at = excluded.updated_at
            """,
            (slug, deal_id, last_step, now),
        )
        self.conn.commit()

    def count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM deals").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        self.conn.close()
