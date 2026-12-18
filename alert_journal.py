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
        db.execute("""CREATE TABLE IF NOT EXISTS alert_delivery (
            alert_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            first_seen REAL NOT NULL,
            last_sent REAL,
            send_count INTEGER NOT NULL DEFAULT 0,
            acknowledged INTEGER NOT NULL DEFAULT 0,
            acknowledged_at REAL,
            first_qualified REAL,
            alert_created REAL,
            delivery_confirmed_at REAL,
            delivery_detail TEXT,
            phone_received_at REAL
        )""")
        # Migrate pre-Dec-18 databases in place.
        cols = {r[1] for r in db.execute(
            "PRAGMA table_info(alert_delivery)")}
        for name, kind in (("first_qualified", "REAL"),
                           ("alert_created", "REAL"),
                           ("delivery_confirmed_at", "REAL"),
                           ("delivery_detail", "TEXT"),
                           ("phone_received_at", "REAL")):
            if name not in cols:
                db.execute(
                    f"ALTER TABLE alert_delivery ADD COLUMN {name} {kind}")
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

    def due_deliveries(self, candidates, now, repeat_seconds=300, max_sends=4):
        """Persist new alerts and return unacknowledged alerts due to send.

        max_sends=4 means one initial delivery plus three escalations.
        """
        with closing(self._connect()) as db, db:
            for item in candidates:
                latency = item.get("latency") or {}
                db.execute("""INSERT INTO alert_delivery
                    (alert_id, payload, first_seen, first_qualified,
                     alert_created) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(alert_id) DO UPDATE SET
                        payload=excluded.payload,
                        first_qualified=COALESCE(
                            alert_delivery.first_qualified,
                            excluded.first_qualified),
                        alert_created=COALESCE(
                            alert_delivery.alert_created,
                            excluded.alert_created)""",
                    (item["alert_id"], json.dumps(item, allow_nan=False),
                     latency.get("first_seen") or now,
                     latency.get("first_qualified"),
                     latency.get("alert_created")))
            rows = db.execute("""SELECT alert_id, payload, send_count
                FROM alert_delivery
                WHERE acknowledged=0 AND send_count < ?
                  AND (last_sent IS NULL OR last_sent <= ?)
                ORDER BY first_seen""", (max_sends, now - repeat_seconds)).fetchall()
        return [{"alert_id": alert_id, "signal": json.loads(payload),
                 "delivery_number": count + 1,
                 "escalation": max(0, count)}
                for alert_id, payload, count in rows]

    def mark_delivery(self, alert_id, now, delivered, detail=""):
        # Webhook success confirms endpoint delivery only. Phone
        # receipt is set solely by acknowledge(), never inferred.
        with closing(self._connect()) as db, db:
            db.execute("""UPDATE alert_delivery
                SET last_sent=?, send_count=send_count+1,
                    delivery_confirmed_at=CASE WHEN ?
                        THEN COALESCE(delivery_confirmed_at, ?)
                        ELSE delivery_confirmed_at END,
                    delivery_detail=?
                WHERE alert_id=?""",
                (now, 1 if delivered else 0, now, detail, alert_id))
        return {"alert_id": alert_id, "delivered": bool(delivered),
                "detail": detail,
                "delivery_confirmed_at": now if delivered else None,
                "phone_received_at": None}

    def acknowledge(self, alert_id, now):
        with closing(self._connect()) as db, db:
            cur = db.execute("""UPDATE alert_delivery
                SET acknowledged=1, acknowledged_at=?,
                    phone_received_at=COALESCE(phone_received_at, ?)
                WHERE alert_id=?""", (now, now, alert_id))
        return cur.rowcount > 0

    def delivery_status(self, alert_id):
        with closing(self._connect()) as db:
            row = db.execute("""SELECT send_count, acknowledged, last_sent,
                acknowledged_at, first_seen, first_qualified,
                alert_created, delivery_confirmed_at, delivery_detail,
                phone_received_at FROM alert_delivery WHERE alert_id=?""",
                (alert_id,)).fetchone()
        if not row:
            return {"alert_id": alert_id, "status": "UNKNOWN",
                    "delivery_confirmed": False, "phone_received": False}
        return {"alert_id": alert_id, "send_count": row[0],
                "acknowledged": bool(row[1]), "last_sent": row[2],
                "acknowledged_at": row[3],
                "latency": {"first_seen": row[4],
                            "first_qualified": row[5],
                            "alert_created": row[6],
                            "delivery_confirmed_at": row[7],
                            "phone_received": row[9]},
                "delivery_confirmed": row[7] is not None,
                "delivery_detail": row[8],
                "phone_received": row[9] is not None}

