"""Remembers which clips were seen and what was decided about them."""

import datetime as dt
import secrets
import sqlite3

from dateutil.parser import isoparse

# "approved" means approved while posting was off; those clips are never posted later.
PENDING, APPROVED, SKIPPED, EXPIRED, TOO_SHORT = (
    "pending", "approved", "skipped", "expired", "too_short")
QUEUED, PUBLISHING, POSTED, FAILED = "queued", "publishing", "posted", "failed"


def now():
    return dt.datetime.now(dt.timezone.utc)


def clip_id(clip):
    return str(clip.get("id") or clip["media"])


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS clips (id TEXT PRIMARY KEY, token TEXT UNIQUE, "
                "camera TEXT, created_at TEXT, seen_at TEXT, status TEXT, reason TEXT, file TEXT)")
            columns = {r["name"] for r in self.db.execute("PRAGMA table_info(clips)")}
            for column in ("container", "posted_at"):  # added in 0.2.0
                if column not in columns:
                    self.db.execute(f"ALTER TABLE clips ADD COLUMN {column} TEXT")
            self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('started_at', ?)",
                            (now().isoformat(),))

    def new_clips(self, clips):
        """Unseen clips, oldest first. The very first run also takes the newest old clip."""
        started = isoparse(self.db.execute(
            "SELECT value FROM meta WHERE key='started_at'").fetchone()[0])
        seen = {r[0] for r in self.db.execute("SELECT id FROM clips")}
        clips = sorted((c for c in clips if not c.get("deleted")),
                       key=lambda c: isoparse(c["created_at"]))
        fresh = [c for c in clips
                 if clip_id(c) not in seen and isoparse(c["created_at"]) >= started]
        return fresh or (clips[-1:] if not seen else [])

    def add(self, clip, status, reason, file):
        token = secrets.token_hex(8)
        with self.db:
            self.db.execute("INSERT INTO clips (id, token, camera, created_at, seen_at, status, "
                            "reason, file) VALUES (?,?,?,?,?,?,?,?)",
                            (clip_id(clip), token, clip["device_name"], clip["created_at"],
                             now().isoformat(), status, reason, file))
        return self.get(token)

    def get(self, token):
        return self.db.execute("SELECT * FROM clips WHERE token=?", (token,)).fetchone()

    def decide(self, token, status):
        """Settle a pending clip once. Returns the row, or None if already settled."""
        with self.db:
            changed = self.db.execute("UPDATE clips SET status=? WHERE token=? AND status=?",
                                      (status, token, PENDING)).rowcount
        return self.get(token) if changed else None

    def with_status(self, status):
        return self.db.execute(
            "SELECT * FROM clips WHERE status=? ORDER BY created_at", (status,)).fetchall()

    def pending(self):
        return self.with_status(PENDING)

    def set(self, token, status):
        with self.db:
            self.db.execute("UPDATE clips SET status=? WHERE token=?", (status, token))

    def publishing(self, token, container):
        with self.db:
            self.db.execute("UPDATE clips SET status=?, container=? WHERE token=?",
                            (PUBLISHING, container, token))

    def posted(self, token):
        with self.db:
            self.db.execute("UPDATE clips SET status=?, posted_at=? WHERE token=?",
                            (POSTED, now().isoformat(), token))

    def posted_last_day(self):
        since = (now() - dt.timedelta(days=1)).isoformat()
        return self.db.execute("SELECT COUNT(*) FROM clips WHERE status=? AND posted_at>?",
                               (POSTED, since)).fetchone()[0]
