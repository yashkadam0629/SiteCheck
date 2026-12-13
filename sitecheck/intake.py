"""WhatsApp Cloud API webhook intake: exactly-once, in-order processing.

Meta retries webhooks, so the same message can arrive twice, and deliveries are not
ordered. The inbox handles both:

  * Dedupe: the WhatsApp message id (wamid) is the primary key of the inbox table, so an
    insert of a message we already have is a no-op. Processing claims a row with a
    conditional UPDATE (pending -> processing), so two workers can never both process it.
  * Order: messages are released per sender in (timestamp, id) order, and only after a
    short hold window, so a message that arrives a few seconds late still slots into place.
    One that arrives after a later message was already processed is processed anyway and
    marked `late`; because verification is recomputed from all evidence for the PO, the
    result is the same as if it had arrived in order.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from typing import Callable


def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


def parse_messages(payload: dict) -> list[dict]:
    """Flatten a WhatsApp webhook payload into message dicts."""
    out = []
    for entry in payload.get("entry", []):
        for ch in entry.get("changes", []):
            if ch.get("field") != "messages":
                continue
            for m in ch.get("value", {}).get("messages", []) or []:
                out.append({"id": m["id"], "from": m["from"], "ts": int(m["timestamp"]), "type": m["type"],
                            "media_id": (m.get(m["type"]) or {}).get("id") if m["type"] in ("image", "document") else None,
                            "filename": (m.get("document") or {}).get("filename"),
                            "text": (m.get("text") or {}).get("body")})
    return out


class Inbox:
    def __init__(self, path=":memory:", hold_seconds: float = 5.0, clock=time.time):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("""CREATE TABLE IF NOT EXISTS inbox (
            id TEXT PRIMARY KEY, sender TEXT, ts INTEGER, payload TEXT, received_at REAL,
            status TEXT DEFAULT 'pending', late INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, error TEXT)""")
        self.db.execute("CREATE TABLE IF NOT EXISTS cursor (sender TEXT PRIMARY KEY, ts INTEGER, id TEXT)")
        self.hold, self.clock = hold_seconds, clock
        self.duplicates = 0

    def receive(self, msg: dict) -> bool:
        cur = self.db.execute("INSERT OR IGNORE INTO inbox (id, sender, ts, payload, received_at) VALUES (?,?,?,?,?)",
                              (msg["id"], msg["from"], msg["ts"], json.dumps(msg), self.clock()))
        if cur.rowcount == 0:
            self.duplicates += 1
            return False
        return True

    def drain(self, process: Callable[[dict], None], max_attempts: int = 3) -> list[str]:
        """Process every message whose hold window has passed, oldest first per sender."""
        done = []
        cutoff = self.clock() - self.hold
        rows = self.db.execute("SELECT id, sender, ts, payload FROM inbox WHERE status='pending' AND received_at<=? "
                               "ORDER BY sender, ts, id", (cutoff,)).fetchall()
        for mid, sender, ts, payload in rows:
            claimed = self.db.execute("UPDATE inbox SET status='processing', attempts=attempts+1 "
                                      "WHERE id=? AND status='pending'", (mid,)).rowcount
            if not claimed:
                continue
            c = self.db.execute("SELECT ts, id FROM cursor WHERE sender=?", (sender,)).fetchone()
            late = bool(c and (ts, mid) < (c[0], c[1]))
            try:
                process(json.loads(payload))
            except Exception as e:  # noqa: BLE001 - keep the message, retry later
                n = self.db.execute("SELECT attempts FROM inbox WHERE id=?", (mid,)).fetchone()[0]
                self.db.execute("UPDATE inbox SET status=?, error=? WHERE id=?",
                                ("failed" if n >= max_attempts else "pending", str(e), mid))
                continue
            self.db.execute("UPDATE inbox SET status='done', late=? WHERE id=?", (int(late), mid))
            if not late:
                self.db.execute("INSERT INTO cursor VALUES (?,?,?) ON CONFLICT(sender) DO UPDATE SET ts=?, id=?",
                                (sender, ts, mid, ts, mid))
            done.append(mid)
        return done

    def stats(self) -> dict:
        s = dict(self.db.execute("SELECT status, COUNT(*) FROM inbox GROUP BY status").fetchall())
        s["late"] = self.db.execute("SELECT COUNT(*) FROM inbox WHERE late=1").fetchone()[0]
        s["duplicates_ignored"] = self.duplicates
        return s
