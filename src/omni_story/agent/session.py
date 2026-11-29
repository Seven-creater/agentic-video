"""One durable editorial session. Mutations and their receipts commit together."""

import fcntl
import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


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
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at REAL NOT NULL,
                tool TEXT NOT NULL, args TEXT NOT NULL, status TEXT NOT NULL, result TEXT);
        """)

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

    def call(self, name, args, execute):
        with self.lock():
            with self.db:
                self.db.execute(
                    "UPDATE events SET status='interrupted' WHERE status='started'"
                )
                row = self.db.execute(
                    "INSERT INTO events(at,tool,args,status) VALUES (?,?,?,'started')",
                    (time.time(), name, encode(args)),
                ).lastrowid
            try:
                with self.db:
                    result = execute()
                    self.db.execute(
                        "UPDATE events SET status='done',result=? WHERE id=?",
                        (encode(result), row),
                    )
                return result
            except Exception as error:
                with self.db:
                    self.db.execute(
                        "UPDATE events SET status='error',result=? WHERE id=?",
                        (encode(str(error)[:1400]), row),
                    )
                raise

    def recent(self, limit=8):
        return self.db.execute(
            'SELECT tool,status FROM events ORDER BY id DESC LIMIT ?', (limit,)
        ).fetchall()
