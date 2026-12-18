"""Durable per-account commands and position ownership, separate from audit history."""

import os
import sqlite3
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Iterator

from ..sqlite_util import connect
from .models import Order, OrderCommand, Position, Refused, decimal_text


def _position(row: sqlite3.Row) -> Position:
    opened = Order.model_validate_json(row["result"])
    return Position(
        position_id=row["position_id"],
        units=Decimal(row["units"]),
        strategy_id=opened.strategy_id,
        symbol=opened.symbol,
        product=opened.product,
        leverage=opened.leverage,
        instrument_id=opened.instrument_id,
        opening_order_id=opened.opening_order_ids.get(row["position_id"]),
        opening_order_type_id=opened.opening_order_type_id,
    )


_POSITION = """SELECT position_id, units, result FROM etoro_positions
               JOIN etoro_commands ON opened_by = command_id"""


class Ledger:
    def __init__(self, path: Path):
        self.path = str(path.resolve())
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        # Check before enabling WAL. A misconfigured path must not alter another daemon's DB.
        with closing(sqlite3.connect(self.path)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables - {"etoro_account", "etoro_commands", "etoro_positions"}:
                raise ValueError("Use a dedicated eToro database")
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS etoro_account (scope TEXT PRIMARY KEY)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS etoro_commands (
                    command_id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL,
                    instrument TEXT NOT NULL, payload TEXT NOT NULL,
                    result TEXT NOT NULL, active INTEGER NOT NULL
                )""")
            db.execute("""
                CREATE INDEX IF NOT EXISTS etoro_active
                ON etoro_commands(strategy_id, instrument) WHERE active=1""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS etoro_positions (
                    position_id INTEGER PRIMARY KEY,
                    opened_by TEXT NOT NULL REFERENCES etoro_commands(command_id),
                    units TEXT NOT NULL
                )""")

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with closing(connect(self.path)) as db:
            with db:
                db.execute("PRAGMA foreign_keys=ON")
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def bind(self, scope: str) -> None:
        with self._transaction() as db:
            row = db.execute("SELECT scope FROM etoro_account").fetchone()
            if row is None:
                db.execute("INSERT INTO etoro_account VALUES (?)", (scope,))
            elif row["scope"] != scope:
                raise Refused(503, "This database belongs to another account or environment")

    @staticmethod
    def _duplicate(db: sqlite3.Connection, cmd: OrderCommand) -> Order | None:
        row = db.execute(
            "SELECT payload,result FROM etoro_commands WHERE command_id=?", (cmd.command_id,)
        ).fetchone()
        if row is None:
            return None
        # Preserve the canonical payload of unit orders saved before USD sizing.
        if row["payload"] != cmd.model_dump_json(exclude_none=True):
            raise Refused(409, "Command ID already used with different parameters")
        return Order.model_validate_json(row["result"])

    def duplicate(self, cmd: OrderCommand) -> Order | None:
        with self._transaction(write=False) as db:
            return self._duplicate(db, cmd)

    def get(self, strategy: str, command_id: str) -> Order:
        with self._transaction(write=False) as db:
            row = db.execute(
                "SELECT result FROM etoro_commands WHERE command_id=? AND strategy_id=?",
                (command_id, strategy),
            ).fetchone()
        if not row:
            raise Refused(404, "Unknown order")
        return Order.model_validate_json(row["result"])

    def pending(self, strategy: str) -> list[Order]:
        with self._transaction(write=False) as db:
            rows = db.execute(
                "SELECT result FROM etoro_commands WHERE strategy_id=? AND active=1",
                (strategy,),
            )
            return [Order.model_validate_json(row["result"]) for row in rows]

    def positions(self, strategy: str) -> list[Position]:
        with self._transaction(write=False) as db:
            rows = db.execute(
                _POSITION + " WHERE strategy_id=? AND units!='0' ORDER BY position_id", (strategy,)
            )
            return [_position(row) for row in rows]

    def owned(self, strategy: str, position_id: int) -> Position:
        with self._transaction(write=False) as db:
            row = db.execute(
                _POSITION + " WHERE strategy_id=? AND position_id=? AND units!='0'",
                (strategy, position_id),
            ).fetchone()
        if not row:
            raise Refused(409, "No open position owned by this strategy")
        return _position(row)

    def reserve(self, cmd: OrderCommand, order: Order) -> tuple[Order, bool]:
        """Commit the UUID before any remote mutation. No timed expiry or automatic release."""
        with self._transaction() as db:
            existing = self._duplicate(db, cmd)
            if existing:
                return existing, False
            instrument = str(order.instrument_id or order.symbol)
            pending = db.execute(
                "SELECT result FROM etoro_commands WHERE strategy_id=? AND instrument=? AND active=1",
                (cmd.strategy_id, instrument),
            )
            for row in pending:
                # A delayed stop edit must never prevent an explicit full exit.
                active = Order.model_validate_json(row["result"])
                if cmd.action != "close" or active.action != "set_margin_stop":
                    raise Refused(409, "Reconcile the pending order for this instrument first")
            if cmd.action != "open":
                # Another worker could have changed the balance during the broker preflight.
                row = db.execute(
                    "SELECT units FROM etoro_positions WHERE position_id=?", (cmd.position_id,)
                ).fetchone()
                if not row or Decimal(row["units"]) != order.before_units:
                    raise Refused(409, "Position changed during validation")
            inserted = db.execute(
                "INSERT INTO etoro_commands VALUES (?,?,?,?,?,1)",
                (
                    cmd.command_id,
                    cmd.strategy_id,
                    instrument,
                    cmd.model_dump_json(exclude_none=True),
                    order.model_dump_json(),
                ),
            )
            if order.mode == "paper":
                # Synthetic fills are an atomic local transaction. No invented market price.
                order = order.model_copy(
                    update={"status": "filled", "filled_units": order.requested_units}
                )
                opened = {}
                if cmd.action == "open":
                    pid = inserted.lastrowid
                    if pid is None:
                        raise sqlite3.DatabaseError("Missing paper position ID")
                    order.position_ids = [pid]
                    opened[pid] = cmd.units
                self._save(db, order, opened)
                return order, False
            return order, True

    @staticmethod
    def _save(db: sqlite3.Connection, order: Order, opened: dict[int, Decimal]) -> None:
        db.execute(
            "UPDATE etoro_commands SET result=?, active=? WHERE command_id=?",
            (order.model_dump_json(), not order.terminal, order.command_id),
        )
        for pid, units in opened.items():
            saved = db.execute(
                """
                INSERT INTO etoro_positions(position_id,opened_by,units) VALUES (?,?,?)
                ON CONFLICT(position_id) DO UPDATE SET units=excluded.units
                WHERE etoro_positions.opened_by=excluded.opened_by""",
                (pid, order.command_id, decimal_text(units)),
            )
            if not saved.rowcount:
                raise Refused(502, "Inconsistent position ownership from eToro")
        if order.action in ("reduce", "close") and order.filled_units:
            # Close-order lookups are cumulative. Never subtract a partial fill twice.
            if order.before_units is None:
                raise sqlite3.DatabaseError("Missing original balance for an exit")
            remaining = order.before_units - order.filled_units
            db.execute(
                "UPDATE etoro_positions SET units=? WHERE position_id=?",
                (decimal_text(remaining), order.position_ids[0]),
            )
            if not remaining:
                edits = db.execute(
                    "SELECT result FROM etoro_commands WHERE strategy_id=? AND active=1",
                    (order.strategy_id,),
                ).fetchall()
                for row in edits:
                    edit = Order.model_validate_json(row["result"])
                    if edit.action == "set_margin_stop" and edit.position_ids == order.position_ids:
                        edit.status = "superseded"
                        db.execute(
                            "UPDATE etoro_commands SET result=?, active=0 WHERE command_id=?",
                            (edit.model_dump_json(), edit.command_id),
                        )

    def save(
        self, previous: Order, updated: Order, opened: dict[int, Decimal] | None = None
    ) -> Order:
        """Commit both records or neither. A concurrent polling result can never roll back a fill."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT result FROM etoro_commands WHERE command_id=?", (previous.command_id,)
            ).fetchone()
            current = Order.model_validate_json(row["result"])
            if current.terminal or current != previous:
                return current
            self._save(db, updated, opened or {})
            return updated
