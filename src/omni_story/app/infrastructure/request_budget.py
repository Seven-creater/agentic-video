"""Reserve each outbound attempt under one cross-process SQLite transaction."""

import json
import sqlite3
from contextlib import closing

RATE_LIMITED = "rate_limited_before_generation"


def response_status(response):
    usage = response.get("usage") or {}
    if isinstance(usage.get("total_tokens"), int):
        return "received"
    error = response.get("error") or {}
    if not response.get("choices") and str(error.get("code")) in {"429", "1302"}:
        if str(error["code"]) == "1302":
            return RATE_LIMITED
        try:
            detail = json.loads(error.get("message", ""))
        except (ValueError, TypeError):
            detail = {}
        if (
            isinstance(detail, dict)
            and isinstance(detail.get("error"), dict)
            and str(detail["error"].get("code")) == "1302"
        ):
            return RATE_LIMITED
    return "unknown_usage"


class BudgetExceeded(RuntimeError):
    pass


class RequestBudget:
    def __init__(self, path, scope, calls, tokens):
        self.path, self.scope, self.calls, self.tokens = path, scope, calls, tokens
        with closing(self.connect()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS attempts(scope TEXT,key TEXT,reserve INTEGER,used INTEGER,status TEXT,PRIMARY KEY(scope,key))"
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    def reserve(self, key, amount):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM attempts WHERE scope=? AND key=?", (self.scope, key)
            ).fetchone():
                count, cost = db.execute(
                    "SELECT count(*),coalesce(sum(coalesce(used,reserve)),0) FROM attempts WHERE scope=?",
                    (self.scope,),
                ).fetchone()
                if count + 1 > self.calls or cost + amount > self.tokens:
                    raise BudgetExceeded(
                        f"预算不足: 已占 {count}/{self.calls} 请求、{cost}/{self.tokens} token，本次预留 {amount}"
                    )
                db.execute(
                    "INSERT INTO attempts VALUES(?,?,?,NULL,?)",
                    (self.scope, key, amount, "pending"),
                )
            db.commit()

    def cancel_unsent(self, key):
        with closing(self.connect()) as db:
            db.execute(
                "DELETE FROM attempts WHERE scope=? AND key=? AND status='pending'",
                (self.scope, key),
            )

    def snapshot(self):
        with closing(self.connect()) as db:
            count, known, reserve, unknown, limited = db.execute(
                "SELECT count(*),coalesce(sum(used),0),coalesce(sum(CASE WHEN used IS NULL THEN reserve ELSE 0 END),0),coalesce(sum(CASE WHEN used IS NULL AND status<>? THEN 1 ELSE 0 END),0),coalesce(sum(CASE WHEN status=? THEN 1 ELSE 0 END),0) FROM attempts WHERE scope=?",
                (RATE_LIMITED, RATE_LIMITED, self.scope),
            ).fetchone()
        return {
            "max_requests": self.calls,
            "remaining_requests": self.calls - count,
            "known_tokens": known,
            "remaining_unreserved_tokens": self.tokens - known - reserve,
            "unsettled_requests": unknown,
            "rate_limited_requests": limited,
        }

    def restore(self, key, usage, unknown_reserve, status=None):
        status = status or ("received" if usage is not None else "unknown_usage")
        with closing(self.connect()) as db:
            db.execute(
                "INSERT OR IGNORE INTO attempts VALUES(?,?,?,?,?)",
                (
                    self.scope,
                    key,
                    0
                    if status == RATE_LIMITED
                    else usage
                    if usage is not None
                    else unknown_reserve,
                    usage,
                    status,
                ),
            )

    def settle(self, key, usage, status):
        with closing(self.connect()) as db:
            db.execute(
                "UPDATE attempts SET used=?,status=?,reserve=CASE WHEN ?=? THEN 0 ELSE reserve END WHERE scope=? AND key=?",
                (usage, status, status, RATE_LIMITED, self.scope, key),
            )
