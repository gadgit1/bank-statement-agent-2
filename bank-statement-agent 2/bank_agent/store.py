import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .models import AppError, State


def now():
    return datetime.now(timezone.utc)


def stamp():
    return now().isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, client_id TEXT NOT NULL,
                    version INTEGER NOT NULL, data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS requests (
                    client_id TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL,
                    digest TEXT NOT NULL, status INTEGER NOT NULL, response TEXT NOT NULL,
                    PRIMARY KEY(client_id, scope, key)
                );
                CREATE TABLE IF NOT EXISTS actions (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, client_id TEXT NOT NULL,
                    decision TEXT NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS flags (
                    client_id TEXT NOT NULL, subscription_id TEXT NOT NULL,
                    merchant TEXT NOT NULL, amount_rub TEXT NOT NULL,
                    action_id TEXT NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY(client_id, subscription_id)
                );
                PRAGMA user_version=1;
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def create(self, principal):
        state = State(
            session_id="s_" + uuid4().hex,
            client_id=principal.client_id,
            account_id=principal.account_id,
            created_at=stamp(),
            updated_at=stamp(),
        )
        with self.connect() as db:
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?)",
                (state.session_id, state.client_id, state.version, state.model_dump_json()),
            )
        return state

    def load(self, sid, principal):
        with self.connect() as db:
            row = db.execute(
                "SELECT data FROM sessions WHERE id=? AND client_id=?", (sid, principal.client_id)
            ).fetchone()
        if row is None:
            raise AppError("session_not_found", "Диалог не найден", 404)
        state = State.model_validate_json(row["data"])
        if state.account_id != principal.account_id:
            raise AppError("session_not_found", "Диалог не найден", 404)
        return state

    def _save(self, db, state):
        old = state.version
        state.version += 1
        state.updated_at = stamp()
        changed = db.execute(
            "UPDATE sessions SET version=?, data=? WHERE id=? AND version=?",
            (state.version, state.model_dump_json(), state.session_id, old),
        )
        if changed.rowcount != 1:
            state.version = old
            raise AppError("state_conflict", "Состояние изменилось. Повторите запрос")

    def save(self, state):
        with self.connect() as db:
            self._save(db, state)

    def cached(self, client, scope, key, body_hash):
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM requests WHERE client_id=? AND scope=? AND key=?", (client, scope, key)
            ).fetchone()
        if row is None:
            return None
        if row["digest"] != body_hash:
            raise AppError("idempotency_conflict", "Этот ключ уже использован для другого запроса")
        return row["status"], json.loads(row["response"])

    def _cache(self, db, state, scope, key, body_hash, status, response):
        db.execute(
            "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?)",
            (state.client_id, scope, key, body_hash, status, json.dumps(response, ensure_ascii=False)),
        )

    def finish(self, state, scope, key, body_hash, status, response):
        state.last_result = response
        if state.run:
            state.run.phase = "finished"
        with self.connect() as db:
            self._save(db, state)
            self._cache(db, state, scope, key, body_hash, status, response)

    def receipt(self, action_id, state):
        with self.connect() as db:
            row = db.execute(
                "SELECT result FROM actions WHERE id=? AND session_id=? AND client_id=?",
                (action_id, state.session_id, state.client_id),
            ).fetchone()
        return json.loads(row["result"]) if row else None

    def confirm(self, state, decision, scope, key, body_hash, response):
        pending = state.pending
        if pending is None:
            raise AppError("stale_action", "Карточка устарела")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if decision == "approve":
                db.execute(
                    "INSERT INTO flags VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(client_id, subscription_id) DO NOTHING",
                    (
                        state.client_id,
                        pending.args["subscription_id"],
                        pending.card["merchant"],
                        pending.card["amount_rub"],
                        pending.action_id,
                        stamp(),
                    ),
                )
            db.execute(
                "INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?)",
                (
                    pending.action_id,
                    state.session_id,
                    state.client_id,
                    decision,
                    json.dumps(response, ensure_ascii=False),
                    stamp(),
                ),
            )
            state.pending = None
            state.last_result = response
            self._save(db, state)
            self._cache(db, state, scope, key, body_hash, 200, response)

    def flags(self, client):
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT subscription_id,merchant,amount_rub,action_id,created_at FROM flags "
                    "WHERE client_id=? ORDER BY subscription_id",
                    (client,),
                )
            ]

    def actions(self, state):
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT id,decision,created_at FROM actions WHERE session_id=? AND client_id=? ORDER BY created_at",
                    (state.session_id, state.client_id),
                )
            ]
