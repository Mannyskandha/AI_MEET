"""All storage: a SQLite file on this computer, or a Postgres database when deployed."""
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Kolkata")  # decides when a new day starts, wherever the app runs
SEND_LIMIT = 180  # seconds
MAIL_FORMAT = 3  # raise this when the stored mail layout changes, so older mails are written again
SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions (
  date TEXT, member TEXT, work TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (date, member));
CREATE TABLE IF NOT EXISTS mails (
  date TEXT PRIMARY KEY, content TEXT NOT NULL, source_hash TEXT NOT NULL, written_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sends (
  date TEXT, source_hash TEXT, status TEXT NOT NULL, member TEXT NOT NULL, sender TEXT NOT NULL,
  recipient TEXT NOT NULL, content TEXT NOT NULL, at TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (date, source_hash));
"""

# Send statuses: sending, sent, failed (Gmail did not send it, so it can be retried) and
# unsure (the connection dropped, so someone must check the Sent folder before retrying).


def now(offset=0):
    return (datetime.now(ZONE) + timedelta(seconds=offset)).isoformat(timespec="seconds")


def today():
    return now()[:10]


class Postgres:
    """Gives a Postgres connection the small part of sqlite3's interface used here."""

    def __init__(self, url):
        import psycopg
        from psycopg.rows import dict_row
        # Hosted databases pool connections, which does not work with prepared statements.
        self.db = psycopg.connect(url, row_factory=dict_row, autocommit=True, prepare_threshold=None,
                                  connect_timeout=15)
        self.close = self.db.close

    def execute(self, sql, values=()):
        return self.db.execute(sql.replace("?", "%s"), values)

    def begin(self):
        self.execute("BEGIN")
        self.execute("SELECT pg_advisory_xact_lock(72010)")  # one change at a time, like SQLite


class Sqlite(sqlite3.Connection):
    def begin(self):
        self.row_factory = sqlite3.Row
        self.execute("BEGIN IMMEDIATE")


class Store:
    def __init__(self, location):
        """`location` is a postgres:// address or the path of a local file."""
        self.location = str(location)
        self.hosted = self.location.startswith(("postgres://", "postgresql://"))
        if not self.hosted:
            Path(self.location).parent.mkdir(parents=True, exist_ok=True)
        with self._tx() as db:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)

    @contextmanager
    def _tx(self):
        db = (Postgres(self.location) if self.hosted
              else sqlite3.connect(self.location, timeout=15, isolation_level=None, factory=Sqlite))
        try:
            db.begin()
            yield db
            db.execute("COMMIT")
        finally:
            db.close()  # without a COMMIT, closing undoes the changes

    def save_submission(self, date, member, work):
        with self._tx() as db:
            db.execute("INSERT INTO submissions VALUES (?,?,?,?) ON CONFLICT (date, member) DO UPDATE SET"
                       " work=excluded.work, updated_at=excluded.updated_at", (date, member, work, now()))

    def day(self, date):
        """Everything for one date. `mail` is None unless it covers everything submitted so far."""
        with self._tx() as db:
            self._expire(db)
            submissions = self._submissions(db, date)
            row = db.execute("SELECT * FROM mails WHERE date=?", (date,)).fetchone()
            current = row and row["source_hash"] == self.source_hash(submissions)
            sends = db.execute("SELECT * FROM sends WHERE date=? ORDER BY at DESC", (date,)).fetchall()
            return {"submissions": submissions, "sends": [dict(r) for r in sends],
                    "mail": {**dict(row), "content": json.loads(row["content"])} if current else None}

    @staticmethod
    def _expire(db):
        """A mail still 'sending' after this long means the app stopped halfway."""
        db.execute("UPDATE sends SET status='unsure', error='The app stopped while sending.'"
                   " WHERE status='sending' AND at < ?", (now(-SEND_LIMIT),))

    @staticmethod
    def _submissions(db, date):
        rows = db.execute("SELECT * FROM submissions WHERE date=? ORDER BY member", (date,))
        return {r["member"]: dict(r) for r in rows}

    @staticmethod
    def source_hash(submissions):
        pairs = sorted((m, s["work"]) for m, s in submissions.items())
        return hashlib.sha256(json.dumps([MAIL_FORMAT, pairs]).encode()).hexdigest()

    def save_mail(self, date, content, source_hash):
        """Save the mail only if the submissions it was written from are still the latest."""
        with self._tx() as db:
            if self.source_hash(self._submissions(db, date)) == source_hash:
                db.execute("INSERT INTO mails VALUES (?,?,?,?) ON CONFLICT (date) DO UPDATE SET"
                       " content=excluded.content, source_hash=excluded.source_hash, written_at=excluded.written_at",
                           (date, json.dumps(content), source_hash, now()))

    def claim_send(self, date, source_hash, member, sender, recipient, checked):
        """Reserve this exact mail for sending. Only one caller wins, so it cannot go out twice.

        `checked` means a person confirmed that an unsure mail is not in the Sent folder.
        """
        with self._tx() as db:
            self._expire(db)
            mail = db.execute("SELECT * FROM mails WHERE date=?", (date,)).fetchone()
            if not mail or not mail["source_hash"] == source_hash == self.source_hash(self._submissions(db, date)):
                return None
            rows = db.execute("SELECT source_hash, status FROM sends WHERE date=?", (date,)).fetchall()
            blocked = ("sending", "sent") if checked else ("sending", "sent", "unsure")
            if any(r["status"] == "sending" or r["source_hash"] == source_hash and r["status"] in blocked
                   for r in rows):
                return None
            db.execute("INSERT INTO sends VALUES (?,?,?,?,?,?,?,?,'') ON CONFLICT (date, source_hash) DO UPDATE SET"
                       " status=excluded.status, member=excluded.member, sender=excluded.sender, recipient=excluded.recipient, content=excluded.content, at=excluded.at, error=excluded.error",
                       (date, source_hash, "sending", member, sender, recipient, mail["content"], now()))
            return json.loads(mail["content"])

    def finish_send(self, date, source_hash, status, error=""):
        with self._tx() as db:
            db.execute("UPDATE sends SET status=?, error=?, at=? WHERE date=? AND source_hash=?",
                       (status, error, now(), date, source_hash))
