"""One durable editorial session. Mutations and their receipts commit together."""

import fcntl
import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

CATALOG_TOOLS = ('search', 'scene', 'neighbors')


def encode(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


class Session:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / 'session.sqlite', timeout=30)
        with self.lock('schema'), self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS experience_offers (ref TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at REAL NOT NULL,
                    tool TEXT NOT NULL, args TEXT NOT NULL, status TEXT NOT NULL, result TEXT,
                    received_at REAL, finished_at REAL);
            """)
            columns = {row[1] for row in self.db.execute('PRAGMA table_info(events)')}
            for field in ('received_at', 'finished_at'):
                if field not in columns:
                    self.db.execute(f'ALTER TABLE events ADD COLUMN {field} REAL')

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.db.close()

    @contextmanager
    def lock(self, name='tool', blocking=True):
        with (self.root / (name + '.lock')).open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            yield stream

    def get(self, key, default=None):
        row = self.db.execute('SELECT value FROM state WHERE name=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self.db.execute(
            'INSERT OR REPLACE INTO state VALUES (?,?)', (key, encode(value))
        )

    def call(self, name, args, execute, received_at=None):
        received_at = time.time() if received_at is None else received_at
        catalog = name in CATALOG_TOOLS
        with self.lock('catalog' if catalog else 'tool'):
            # Only the previous owner of this lane can have abandoned these calls.
            condition = 'IN' if catalog else 'NOT IN'
            placeholders = ','.join('?' for _ in CATALOG_TOOLS)
            with self.db:
                self.db.execute(
                    f"UPDATE events SET status='interrupted' WHERE status='started' AND tool {condition} ({placeholders})",
                    CATALOG_TOOLS,
                )
                row = self.db.execute(
                    "INSERT INTO events(at,tool,args,status,received_at) VALUES (?,?,?,'started',?)",
                    (time.time(), name, encode(args), received_at),
                ).lastrowid
            try:
                with self.db:
                    result = execute()
                    self.db.execute(
                        "UPDATE events SET status='done',result=?,finished_at=? WHERE id=?",
                        (encode(result), time.time(), row),
                    )
                return result
            except Exception as error:
                with self.db:
                    self.db.execute(
                        "UPDATE events SET status='error',result=?,finished_at=? WHERE id=?",
                        (encode(str(error)[:1400]), time.time(), row),
                    )
                raise

    def recent(self, limit=8):
        return self.db.execute(
            'SELECT tool,status FROM events ORDER BY id DESC LIMIT ?', (limit,)
        ).fetchall()
