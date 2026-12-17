"""Read-only alert event feed independent of the live candidate list."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

RETENTION = 7 * 24 * 60 * 60


class AlertJournal:
    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("""CREATE TABLE IF NOT EXISTS discovery_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            alert_id TEXT NOT NULL UNIQUE,
            observed_at REAL NOT NULL,
            payload TEXT NOT NULL
        )""")
        return db

    def record(self, candidates, observed_at):
        rows = [(c["alert_id"], observed_at, json.dumps(c, allow_nan=False)) for c in candidates]
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM discovery_events WHERE observed_at < ?", (observed_at - RETENTION,))
            db.executemany(
                "INSERT OR IGNORE INTO discovery_events (alert_id, observed_at, payload) VALUES (?, ?, ?)",
                rows,
            )

    def read(self, after, limit, now):
        with closing(self._connect()) as db:
            rows = db.execute("""SELECT seq, observed_at, payload FROM discovery_events
                WHERE seq > ? AND observed_at >= ? ORDER BY seq LIMIT ?""",
                (after, now - RETENTION, limit + 1)).fetchall()
            latest = db.execute("SELECT MAX(seq) FROM discovery_events").fetchone()[0]
        page = rows[:limit]
        out = [{"seq": seq, "first_seen": stamp, "signal": json.loads(payload)}
               for seq, stamp, payload in page]
        return {"events": out, "next_cursor": out[-1]["seq"] if out else after,
                "has_more": len(rows) > limit,
                "cursor_may_be_reset": latest is None and after > 0 or latest is not None and latest < after}
