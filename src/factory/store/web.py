"""The web login: one account and its sessions. Times are epoch seconds."""

from __future__ import annotations

from factory.store.db import Database


class WebRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    # -- account
    def account(self) -> tuple[str, int, float | None] | None:
        """(password_hash, failures, blocked_until), or None while no password is set."""
        rows = self.db.query("SELECT password_hash, failures, blocked_until FROM web_account WHERE id=1")
        if not rows:
            return None
        r = rows[0]
        return str(r["password_hash"]), int(r["failures"]), r["blocked_until"]

    def set_password(self, password_hash: str, *, now: float) -> None:
        """Store the hash, lift any block and end every session."""
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO web_account(id, password_hash, set_at) VALUES (1, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET password_hash=excluded.password_hash,"
                " set_at=excluded.set_at, failures=0, blocked_until=NULL",
                (password_hash, now),
            )
            c.execute("DELETE FROM web_sessions")

    def set_failures(self, failures: int, blocked_until: float | None) -> None:
        with self.db.tx() as c:
            c.execute(
                "UPDATE web_account SET failures=?, blocked_until=? WHERE id=1", (failures, blocked_until)
            )

    # -- sessions
    def add_session(self, token_hash: str, *, now: float, expires_at: float) -> None:
        """Also drops the sessions that have expired."""
        with self.db.tx() as c:
            c.execute("DELETE FROM web_sessions WHERE expires_at<=?", (now,))
            c.execute(
                "INSERT INTO web_sessions(token_hash, created_at, expires_at) VALUES (?,?,?)",
                (token_hash, now, expires_at),
            )

    def session_expiry(self, token_hash: str, *, now: float) -> float | None:
        rows = self.db.query(
            "SELECT expires_at FROM web_sessions WHERE token_hash=? AND expires_at>?", (token_hash, now)
        )
        return float(rows[0]["expires_at"]) if rows else None

    def delete_session(self, token_hash: str) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM web_sessions WHERE token_hash=?", (token_hash,))
