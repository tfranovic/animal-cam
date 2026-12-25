"""Remembers which clips were seen and what was decided about them."""

import datetime as dt
import secrets
import sqlite3

from dateutil.parser import isoparse

# "approved" means approved while posting was off; they are queued once it is on.
PENDING, APPROVED, SKIPPED, EXPIRED, TOO_SHORT = (
    "pending", "approved", "skipped", "expired", "too_short")
QUEUED, PUBLISHING, POSTED, FAILED = "queued", "publishing", "posted", "failed"
REMOVED = "removed"  # posted by us, but no longer on Instagram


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
            for column in ("container", "posted_at", "media_id", "permalink"):  # added later
                if column not in columns:
                    self.db.execute(f"ALTER TABLE clips ADD COLUMN {column} TEXT")

    def new_clips(self, clips, since):
        """Unseen clips recorded after `since`, oldest first."""
        seen = {r[0] for r in self.db.execute("SELECT id FROM clips")}
        return sorted((c for c in clips if not c.get("deleted") and clip_id(c) not in seen
                       and isoparse(c["created_at"]) >= since),
                      key=lambda c: isoparse(c["created_at"]))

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

    def all(self):
        return self.db.execute("SELECT * FROM clips ORDER BY created_at").fetchall()

    def set(self, token, status, only_from=None):
        """Change a clip's status. Returns False if it wasn't in one of `only_from`."""
        old = self.get(token)
        if old is None or (only_from and old["status"] not in only_from):
            return False
        with self.db:
            self.db.execute("UPDATE clips SET status=? WHERE token=?", (status, token))
            if old["status"] == REMOVED:  # a repost must not be mistaken for the old post
                self.db.execute("UPDATE clips SET container=NULL, media_id=NULL, permalink=NULL, "
                                "posted_at=NULL WHERE token=?", (token,))
        return True

    def publishing(self, token, container):
        """Record that a queued clip is about to go out. False if it was skipped meanwhile."""
        with self.db:
            return self.db.execute(
                "UPDATE clips SET status=?, container=? WHERE token=? AND status=?",
                (PUBLISHING, container, token, QUEUED)).rowcount == 1

    def posted(self, token, media_id=None, permalink=None, when=None):
        with self.db:
            self.db.execute(
                "UPDATE clips SET status=?, posted_at=COALESCE(posted_at, ?), "
                "media_id=COALESCE(?, media_id), permalink=COALESCE(?, permalink) WHERE token=?",
                (POSTED, (when or now()).isoformat(), media_id, permalink, token))

    def posted_last_day(self):
        since = (now() - dt.timedelta(days=1)).isoformat()
        return self.db.execute("SELECT COUNT(*) FROM clips WHERE status IN (?,?) AND posted_at>?",
                               (POSTED, REMOVED, since)).fetchone()[0]
