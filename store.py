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
MAIL_FORMAT = 11  # raise this when stored mail output changes, so older mails are written again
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
CREATE TABLE IF NOT EXISTS teams (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, manager_name TEXT NOT NULL, manager_email TEXT NOT NULL,
  owner_email TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_manager_versions (
  team_id TEXT PRIMARY KEY, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS team_sender_credentials (
  team_id TEXT PRIMARY KEY, sender_email TEXT NOT NULL, password_encrypted TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_members (
  team_id TEXT NOT NULL, email TEXT NOT NULL, name TEXT NOT NULL, code_hash TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (team_id, email));
CREATE TABLE IF NOT EXISTS team_submissions (
  team_id TEXT NOT NULL, date TEXT NOT NULL, member TEXT NOT NULL, work TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (team_id, date, member));
CREATE TABLE IF NOT EXISTS team_mails (
  team_id TEXT NOT NULL, date TEXT NOT NULL, content TEXT NOT NULL, source_hash TEXT NOT NULL, written_at TEXT NOT NULL,
  PRIMARY KEY (team_id, date));
CREATE TABLE IF NOT EXISTS team_sends (
  team_id TEXT NOT NULL, date TEXT NOT NULL, source_hash TEXT NOT NULL, status TEXT NOT NULL, member TEXT NOT NULL,
  sender TEXT NOT NULL, recipient TEXT NOT NULL, content TEXT NOT NULL, at TEXT NOT NULL,
  error TEXT NOT NULL DEFAULT '', PRIMARY KEY (team_id, date, source_hash));
"""

# Send statuses: waiting (it can still be undone), undone, sending, sent, failed (Gmail did not send it, so it can be
# retried) and unsure (the connection dropped, so someone must check the Sent folder before retrying).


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
        """A mail still 'waiting' or 'sending' after this long means the app stopped halfway."""
        db.execute("UPDATE sends SET status='failed', error='The app stopped before sending.'"
                   " WHERE status='waiting' AND at < ?", (now(-SEND_LIMIT),))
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

    @staticmethod
    def _team_manager_revision(db, team_id):
        row = db.execute("SELECT revision FROM team_manager_versions WHERE team_id=?", (team_id,)).fetchone()
        return row["revision"] if row else 0

    @classmethod
    def _team_source_hash(cls, submissions, manager_name, manager_email, revision):
        if revision == 0:
            return cls.source_hash(submissions)
        pairs = sorted((m, s["work"]) for m, s in submissions.items())
        return hashlib.sha256(json.dumps(
            [MAIL_FORMAT, pairs, manager_name, manager_email, revision]).encode()).hexdigest()

    def team_source_hash(self, team_id, submissions):
        with self._tx() as db:
            manager = db.execute("SELECT manager_name, manager_email FROM teams WHERE id=?",
                                 (team_id,)).fetchone()
            if not manager:
                raise ValueError(f"Unknown team: {team_id}")
            return self._team_source_hash(submissions, manager["manager_name"], manager["manager_email"],
                                          self._team_manager_revision(db, team_id))

    def save_mail(self, date, content, source_hash):
        """Save the mail only if the submissions it was written from are still the latest."""
        with self._tx() as db:
            if self.source_hash(self._submissions(db, date)) != source_hash:
                return False
            db.execute("INSERT INTO mails VALUES (?,?,?,?) ON CONFLICT (date) DO UPDATE SET"
                       " content=excluded.content, source_hash=excluded.source_hash, written_at=excluded.written_at",
                       (date, json.dumps(content), source_hash, now()))
            return True

    def edit_mail(self, date, source_hash, content):
        """Save a person's changes to the mail. False if the work changed meanwhile, or the mail is being or was sent."""
        with self._tx() as db:
            self._expire(db)
            busy = db.execute("SELECT 1 FROM sends WHERE date=? AND (status IN ('waiting', 'sending') OR"
                              " source_hash=? AND status IN ('sent', 'unsure'))", (date, source_hash)).fetchone()
            if busy or self.source_hash(self._submissions(db, date)) != source_hash:
                return False
            return db.execute("UPDATE mails SET content=?, written_at=? WHERE date=? AND source_hash=?",
                              (json.dumps(content), now(), date, source_hash)).rowcount == 1

    def clear_day(self, date, source_hash):
        """Delete the day's mail and everyone's work. False if the work changed meanwhile, or a mail is being sent.
        What was sent stays on record."""
        with self._tx() as db:
            self._expire(db)
            busy = db.execute("SELECT 1 FROM sends WHERE date=? AND status IN ('waiting', 'sending')", (date,)).fetchone()
            if busy or self.source_hash(self._submissions(db, date)) != source_hash:
                return False
            db.execute("DELETE FROM submissions WHERE date=?", (date,))
            db.execute("DELETE FROM mails WHERE date=?", (date,))
            return True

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
            blocked = ("sent",) if checked else ("sent", "unsure")
            if any(r["status"] in ("waiting", "sending") or r["source_hash"] == source_hash and r["status"] in blocked
                   for r in rows):
                return None
            db.execute("INSERT INTO sends VALUES (?,?,?,?,?,?,?,?,'') ON CONFLICT (date, source_hash) DO UPDATE SET"
                       " status=excluded.status, member=excluded.member, sender=excluded.sender, recipient=excluded.recipient, content=excluded.content, at=excluded.at, error=excluded.error",
                       (date, source_hash, "waiting", member, sender, recipient, mail["content"], now()))
            return json.loads(mail["content"])

    def _move(self, date, source_hash, before, after, member=None):
        """Change the status only if it is still `before`. Says whether it changed."""
        with self._tx() as db:
            sql = "UPDATE sends SET status=?, at=?" + (", member=?" if member else "")
            values = [after, now()] + ([member] if member else [])
            return db.execute(sql + " WHERE date=? AND source_hash=? AND status=?",
                              (*values, date, source_hash, before)).rowcount == 1

    def undo_send(self, date, source_hash, member):
        """Stop a mail that is still waiting. False if it has already started sending."""
        return self._move(date, source_hash, "waiting", "undone", member)

    def start_send(self, date, source_hash):
        """Begin the real sending, unless someone pressed Undo first."""
        return self._move(date, source_hash, "waiting", "sending")

    def finish_send(self, date, source_hash, status, error=""):
        with self._tx() as db:
            db.execute("UPDATE sends SET status=?, error=?, at=? WHERE date=? AND source_hash=?",
                       (status, error, now(), date, source_hash))

    def create_team(self, team_id, name, manager_name, manager_email, owner_email, owner_name, owner_code_hash,
                    sender_email, password_encrypted):
        with self._tx() as db:
            db.execute("INSERT INTO teams VALUES (?,?,?,?,?,?)",
                       (team_id, name, manager_name, manager_email, owner_email, now()))
            db.execute("INSERT INTO team_members VALUES (?,?,?,?,?,?)",
                       (team_id, owner_email, owner_name, owner_code_hash, "owner", now()))
            db.execute("INSERT INTO team_manager_versions VALUES (?,0)", (team_id,))
            db.execute("INSERT INTO team_sender_credentials VALUES (?,?,?)",
                       (team_id, sender_email, password_encrypted))

    def team(self, team_id):
        with self._tx() as db:
            row = db.execute("SELECT * FROM teams WHERE id=?", (team_id,)).fetchone()
            return dict(row) if row else None

    def team_sender(self, team_id):
        with self._tx() as db:
            row = db.execute("SELECT * FROM team_sender_credentials WHERE team_id=?", (team_id,)).fetchone()
            return dict(row) if row else None

    def save_team_sender(self, team_id, sender_email, password_encrypted):
        with self._tx() as db:
            db.execute("INSERT INTO team_sender_credentials VALUES (?,?,?)"
                       " ON CONFLICT (team_id) DO UPDATE SET sender_email=excluded.sender_email,"
                       " password_encrypted=excluded.password_encrypted",
                       (team_id, sender_email, password_encrypted))

    def update_team_manager(self, team_id, manager_name, manager_email):
        with self._tx() as db:
            db.execute("UPDATE teams SET manager_name=?, manager_email=? WHERE id=?",
                       (manager_name, manager_email, team_id))
            row = db.execute("SELECT revision FROM team_manager_versions WHERE team_id=?",
                             (team_id,)).fetchone()
            revision = (row["revision"] if row else 0) + 1
            db.execute("INSERT INTO team_manager_versions VALUES (?,?)"
                       " ON CONFLICT (team_id) DO UPDATE SET revision=excluded.revision",
                       (team_id, revision))

    def authenticate_team_member(self, code_hash):
        with self._tx() as db:
            row = db.execute("SELECT * FROM team_members WHERE code_hash=?", (code_hash,)).fetchone()
            return dict(row) if row else None

    def team_member(self, team_id, email):
        with self._tx() as db:
            row = db.execute("SELECT * FROM team_members WHERE team_id=? AND email=?", (team_id, email)).fetchone()
            return dict(row) if row else None

    def team_members(self, team_id):
        with self._tx() as db:
            rows = db.execute("SELECT * FROM team_members WHERE team_id=? ORDER BY name", (team_id,)).fetchall()
            return [dict(row) for row in rows]

    def add_team_member(self, team_id, email, name, code_hash, role="member"):
        with self._tx() as db:
            db.execute("INSERT INTO team_members VALUES (?,?,?,?,?,?)",
                       (team_id, email, name, code_hash, role, now()))

    def remove_team_member(self, team_id, email):
        with self._tx() as db:
            db.execute("DELETE FROM team_members WHERE team_id=? AND email=? AND role='member'",
                       (team_id, email))

    def team_day(self, team_id, date):
        with self._tx() as db:
            db.execute("UPDATE team_sends SET status='failed', error='The app stopped before sending.'"
                       " WHERE team_id=? AND status='waiting' AND at < ?", (team_id, now(-SEND_LIMIT)))
            db.execute("UPDATE team_sends SET status='unsure', error='The app stopped while sending.'"
                       " WHERE team_id=? AND status='sending' AND at < ?", (team_id, now(-SEND_LIMIT)))
            submissions = self._team_submissions(db, team_id, date)
            manager = db.execute("SELECT manager_name, manager_email FROM teams WHERE id=?",
                                 (team_id,)).fetchone()
            revision = self._team_manager_revision(db, team_id)
            row = db.execute("SELECT * FROM team_mails WHERE team_id=? AND date=?", (team_id, date)).fetchone()
            current = row and manager and row["source_hash"] == self._team_source_hash(
                submissions, manager["manager_name"], manager["manager_email"], revision)
            sends = db.execute("SELECT * FROM team_sends WHERE team_id=? AND date=? ORDER BY at DESC",
                               (team_id, date)).fetchall()
            return {"submissions": submissions, "sends": [dict(r) for r in sends],
                    "mail": {**dict(row), "content": json.loads(row["content"])} if current else None}

    @staticmethod
    def _team_submissions(db, team_id, date):
        rows = db.execute("SELECT * FROM team_submissions WHERE team_id=? AND date=? ORDER BY member",
                          (team_id, date))
        return {r["member"]: dict(r) for r in rows}

    def save_team_submission(self, team_id, date, member, work):
        with self._tx() as db:
            db.execute("INSERT INTO team_submissions VALUES (?,?,?,?,?) ON CONFLICT (team_id, date, member)"
                       " DO UPDATE SET work=excluded.work, updated_at=excluded.updated_at",
                       (team_id, date, member, work, now()))

    def save_team_mail(self, team_id, date, content, source_hash):
        with self._tx() as db:
            manager = db.execute("SELECT manager_name, manager_email FROM teams WHERE id=?",
                                 (team_id,)).fetchone()
            revision = self._team_manager_revision(db, team_id)
            if not manager or self._team_source_hash(self._team_submissions(db, team_id, date),
                                                     manager["manager_name"], manager["manager_email"],
                                                     revision) != source_hash:
                return False
            db.execute("INSERT INTO team_mails VALUES (?,?,?,?,?) ON CONFLICT (team_id, date)"
                       " DO UPDATE SET content=excluded.content, source_hash=excluded.source_hash,"
                       " written_at=excluded.written_at",
                       (team_id, date, json.dumps(content), source_hash, now()))
            return True

    def edit_team_mail(self, team_id, date, source_hash, content):
        with self._tx() as db:
            busy = db.execute("SELECT 1 FROM team_sends WHERE team_id=? AND date=? AND (status IN ('waiting', 'sending')"
                              " OR source_hash=? AND status IN ('sent', 'unsure'))",
                              (team_id, date, source_hash)).fetchone()
            manager = db.execute("SELECT manager_name, manager_email FROM teams WHERE id=?", (team_id,)).fetchone()
            if busy or not manager or self._team_source_hash(
                    self._team_submissions(db, team_id, date), manager["manager_name"], manager["manager_email"],
                    self._team_manager_revision(db, team_id)) != source_hash:
                return False
            return db.execute("UPDATE team_mails SET content=?, written_at=? WHERE team_id=? AND date=? AND source_hash=?",
                              (json.dumps(content), now(), team_id, date, source_hash)).rowcount == 1

    def clear_team_day(self, team_id, date, source_hash):
        with self._tx() as db:
            busy = db.execute("SELECT 1 FROM team_sends WHERE team_id=? AND date=? AND status IN ('waiting', 'sending')",
                              (team_id, date)).fetchone()
            manager = db.execute("SELECT manager_name, manager_email FROM teams WHERE id=?", (team_id,)).fetchone()
            if busy or not manager or self._team_source_hash(
                    self._team_submissions(db, team_id, date), manager["manager_name"], manager["manager_email"],
                    self._team_manager_revision(db, team_id)) != source_hash:
                return False
            db.execute("DELETE FROM team_submissions WHERE team_id=? AND date=?", (team_id, date))
            db.execute("DELETE FROM team_mails WHERE team_id=? AND date=?", (team_id, date))
            return True

    def claim_team_send(self, team_id, date, source_hash, member, sender, recipient, checked):
        with self._tx() as db:
            db.execute("UPDATE team_sends SET status='failed', error='The app stopped before sending.'"
                       " WHERE team_id=? AND status='waiting' AND at < ?", (team_id, now(-SEND_LIMIT)))
            db.execute("UPDATE team_sends SET status='unsure', error='The app stopped while sending.'"
                       " WHERE team_id=? AND status='sending' AND at < ?", (team_id, now(-SEND_LIMIT)))
            mail = db.execute("SELECT * FROM team_mails WHERE team_id=? AND date=?", (team_id, date)).fetchone()
            manager = db.execute("SELECT manager_name, manager_email FROM teams WHERE id=?",
                                 (team_id,)).fetchone()
            revision = self._team_manager_revision(db, team_id)
            if not mail or not manager or not mail["source_hash"] == source_hash == self._team_source_hash(
                    self._team_submissions(db, team_id, date), manager["manager_name"],
                    manager["manager_email"], revision):
                return None
            rows = db.execute("SELECT source_hash, status FROM team_sends WHERE team_id=? AND date=?",
                              (team_id, date)).fetchall()
            blocked = ("sent",) if checked else ("sent", "unsure")
            if any(r["status"] in ("waiting", "sending") or
                   r["source_hash"] == source_hash and r["status"] in blocked for r in rows):
                return None
            db.execute("INSERT INTO team_sends VALUES (?,?,?,?,?,?,?,?,?, '')"
                       " ON CONFLICT (team_id, date, source_hash) DO UPDATE SET status=excluded.status,"
                       " member=excluded.member, sender=excluded.sender, recipient=excluded.recipient,"
                       " content=excluded.content, at=excluded.at, error=excluded.error",
                       (team_id, date, source_hash, "waiting", member, sender, recipient, mail["content"], now()))
            return json.loads(mail["content"])

    def _move_team_send(self, team_id, date, source_hash, before, after, member=None):
        with self._tx() as db:
            sql = "UPDATE team_sends SET status=?, at=?" + (", member=?" if member else "")
            values = [after, now()] + ([member] if member else [])
            return db.execute(sql + " WHERE team_id=? AND date=? AND source_hash=? AND status=?",
                              (*values, team_id, date, source_hash, before)).rowcount == 1

    def undo_team_send(self, team_id, date, source_hash, member):
        return self._move_team_send(team_id, date, source_hash, "waiting", "undone", member)

    def start_team_send(self, team_id, date, source_hash):
        return self._move_team_send(team_id, date, source_hash, "waiting", "sending")

    def finish_team_send(self, team_id, date, source_hash, status, error=""):
        with self._tx() as db:
            db.execute("UPDATE team_sends SET status=?, error=?, at=?"
                       " WHERE team_id=? AND date=? AND source_hash=?",
                       (status, error, now(), team_id, date, source_hash))
