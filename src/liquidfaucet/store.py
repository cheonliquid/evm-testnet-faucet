"""What the faucet has given, in SQLite: one row per drip with the member, address, time, transaction and amount. A
test token drip also records the token, its nonce, the block it was sent at, whether its receipt showed it minted, and
when (and at which head block) its nonce was first seen used. The table is read only to enforce the daily limits.

A native coin drip has token ''. Rows written before tokens existed are all native coin and confirmed. Amounts are
stored as text because they exceed 2^63, and summed here."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

COLUMNS = (
    ("token", "TEXT NOT NULL DEFAULT ''"),
    ("confirmed", "INTEGER NOT NULL DEFAULT 1"),
    ("nonce", "INTEGER"),
    ("block", "INTEGER"),
    ("gone_at", "INTEGER"),
    ("gone_block", "INTEGER"),
    ("logs_to", "INTEGER"),
)


@dataclass(frozen=True)
class Unconfirmed:
    tx: str
    address: str
    at: int
    nonce: int
    block: int
    amount: int
    gone_at: int | None
    gone_block: int | None
    logs_to: int | None


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS drips (id INTEGER PRIMARY KEY, member TEXT NOT NULL, address TEXT NOT NULL, "
            "at INTEGER NOT NULL, tx TEXT NOT NULL, amount TEXT NOT NULL)"
        )
        have = {row[1] for row in self._db.execute("PRAGMA table_info(drips)")}
        for name, kind in COLUMNS:
            if name not in have:
                self._db.execute(f"ALTER TABLE drips ADD COLUMN {name} {kind}")  # noqa: S608 - fixed names above
        self._db.execute("CREATE INDEX IF NOT EXISTS drips_at ON drips (at)")
        self._db.execute("CREATE INDEX IF NOT EXISTS drips_token ON drips (token, confirmed)")

    def count(self, since: int, member: str | None = None, address: str | None = None, token: str = "") -> int:
        """Drips of `token` ('' for the native coin) since `since`: one member's, one address's or everyone's.
        Unconfirmed drips count."""
        if member is not None:
            row = self._db.execute(
                "SELECT COUNT(*) FROM drips WHERE at > ? AND token = ? AND member = ?", (since, token, member)
            )
        elif address is not None:
            row = self._db.execute(
                "SELECT COUNT(*) FROM drips WHERE at > ? AND token = ? AND address = ?", (since, token, address)
            )
        else:
            row = self._db.execute("SELECT COUNT(*) FROM drips WHERE at > ? AND token = ?", (since, token))
        return int(row.fetchone()[0])

    def add(
        self,
        member: str,
        address: str,
        at: int,
        tx: str,
        amount: int,
        token: str = "",
        nonce: int | None = None,
        block: int | None = None,
    ) -> None:
        """Record a drip before it is sent. A token drip stays unconfirmed until its receipt shows it minted."""
        self._db.execute(
            "INSERT INTO drips (member, address, at, tx, amount, token, confirmed, nonce, block) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (member, address, at, tx, str(amount), token, 0 if token else 1, nonce, block),
        )

    def remove(self, tx: str) -> int:
        return self._db.execute("DELETE FROM drips WHERE tx = ?", (tx,)).rowcount

    def confirm(self, tx: str) -> int:
        return self._db.execute("UPDATE drips SET confirmed = 1, gone_at = NULL WHERE tx = ?", (tx,)).rowcount

    def mark_gone(self, tx: str, at: int, block: int) -> None:
        self._db.execute(
            "UPDATE drips SET gone_at = ?, gone_block = ? WHERE tx = ? AND gone_at IS NULL", (at, block, tx)
        )

    def mark_logs(self, tx: str, block: int) -> None:
        """How far its Dripped logs have been read (the next check continues from there)."""
        self._db.execute("UPDATE drips SET logs_to = ? WHERE tx = ?", (block, tx))

    def unconfirmed(self, token: str, since: int, limit: int) -> list[Unconfirmed]:
        """A token's unconfirmed drips since `since`, oldest first (older ones no longer count)."""
        rows = self._db.execute(
            "SELECT tx, address, at, nonce, block, amount, gone_at, gone_block, logs_to FROM drips "
            "WHERE token = ? AND confirmed = 0 AND at > ? ORDER BY id LIMIT ?",
            (token, since, limit),
        )
        return [
            Unconfirmed(tx, address, at, -1 if nonce is None else nonce, 0 if block is None else block, int(amount),
                        gone_at, gone_block, logs_to)
            for tx, address, at, nonce, block, amount, gone_at, gone_block, logs_to in rows
        ]

    def pending(self, token: str, latest_nonce: int, since: int) -> int:
        """The amount of a token this faucet sent since `since` that is unconfirmed and not yet in a block (its nonce
        not yet used). A drip already in a block is already reflected in what the chain says is left."""
        rows = self._db.execute(
            "SELECT amount FROM drips WHERE token = ? AND confirmed = 0 AND nonce >= ? AND at > ?",
            (token, latest_nonce, since),
        )
        return sum(int(amount) for (amount,) in rows)

    def close(self) -> None:
        self._db.close()
