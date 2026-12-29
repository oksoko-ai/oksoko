"""Project-scoped, append-only accounting for bounded spend in one currency."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from oksoko.models import MAX_SQLITE_INTEGER
from oksoko.platform import get_platform

_UNITS = 10**9
_DAY = 86400


class SpendCapExceeded(ValueError):
    """The requested maximum would exceed a configured spend cap."""


def _units(amount: int | float | Decimal) -> int:
    if type(amount) not in (int, float, Decimal):
        raise ValueError("Invalid spend amount")
    value = Decimal(str(amount))
    if not value.is_finite() or not 0 <= value <= MAX_SQLITE_INTEGER // _UNITS:
        raise ValueError("Invalid spend amount")
    if value and value.adjusted() < -9:
        raise ValueError("Spend amounts support at most nine decimal places")
    numerator, denominator = value.as_integer_ratio()
    units, remainder = divmod(numerator * _UNITS, denominator)
    if remainder:
        raise ValueError("Spend amounts support at most nine decimal places")
    return units


def _amount(units: int) -> Decimal:
    whole, fraction = divmod(units, _UNITS)
    return Decimal(f"{whole}.{fraction:09d}")


def _identifier(value: str) -> str:
    # User-supplied identifiers are never written to SQLite or echoed in errors.
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        raise ValueError("Invalid spend ledger identifier")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SpendCaps:
    per_task: float | Decimal = 0.0
    per_day: float | Decimal = 0.0
    per_project: float | Decimal = 0.0


@dataclass(frozen=True)
class SpendSummary:
    reserved: Decimal
    settled: Decimal
    day_committed: Decimal


@dataclass(frozen=True)
class SimulatedCall:
    maximum: Decimal
    actual: Decimal
    replayed: bool


def _offline_meter(text: str, unit_price: int) -> int:
    """Pure local work only. The simulated meter bills one unit per Unicode code point."""
    return len(text) * unit_price


class SpendLedger:
    """Reserve before launch and mark launched immediately before the external action.

    An unlaunched reservation expires via release_stale. After launch is marked,
    the maximum stays committed until settlement, even if the process crashes.
    """

    def __init__(
        self, data_dir: Path, project_id: str, *, caps: SpendCaps = SpendCaps(),
        paid_fallback_acknowledged: bool = False,
    ) -> None:
        if type(paid_fallback_acknowledged) is not bool:
            raise ValueError("Expected a boolean paid fallback acknowledgement")
        self._paid_fallback_acknowledged = paid_fallback_acknowledged
        self._project = _identifier(project_id)
        self._caps = (_units(caps.per_task), _units(caps.per_day), _units(caps.per_project))
        platform = get_platform()
        platform.require_state_writes()
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = platform.lstat(data_dir)
        if (not stat.S_ISDIR(info.st_mode) or not platform.is_owned_by_current_user(info)
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("Spend ledger requires a private data directory")
        self.path = data_dir / "spend.db"
        fd = platform.open_nofollow(self.path, os.O_CREAT | os.O_RDWR, nonblocking=True)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not platform.is_owned_by_current_user(info) or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError("Unsafe spend ledger file")
        finally:
            os.close(fd)
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                info = platform.lstat(self.path.with_name(self.path.name + suffix))
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not platform.is_owned_by_current_user(info) or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError("Unsafe spend ledger sidecar")
        with closing(self._connect()) as db:
            # Two CLI processes can race the first switch to WAL. SQLite's
            # busy timeout does not cover a journal-mode lock upgrade.
            deadline = time.monotonic() + 15
            while True:
                try:
                    mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                    break
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
            if mode != "wal":
                raise RuntimeError("Spend ledger requires SQLite WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS spend_entries (
                    project TEXT NOT NULL,
                    reservation TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('reserve', 'launch', 'settle', 'release')),
                    created INTEGER NOT NULL,
                    task TEXT,
                    units INTEGER NOT NULL CHECK (units >= 0),
                    PRIMARY KEY (project, reservation, kind)
                ) WITHOUT ROWID
            """)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path.absolute().as_uri() + "?mode=rw", uri=True,
                               isolation_level=None, timeout=15)

    @contextmanager
    def _transaction(self):
        with closing(self._connect()) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def _totals(self, db, task: str | None, now: int) -> tuple[int, int, int, int]:
        day_start = now - now % _DAY
        rows = db.execute("""
            SELECT r.task, r.units, s.units, COALESCE(l.created, s.created)
            FROM spend_entries AS r
            LEFT JOIN spend_entries AS s
                ON s.project = r.project AND s.reservation = r.reservation AND s.kind = 'settle'
            LEFT JOIN spend_entries AS l
                ON l.project = r.project AND l.reservation = r.reservation AND l.kind = 'launch'
            WHERE r.project = ? AND r.kind = 'reserve'
              AND NOT EXISTS (
                  SELECT 1 FROM spend_entries AS e
                  WHERE e.project = r.project AND e.reservation = r.reservation
                    AND e.kind = 'release'
              )
        """, (self._project,))
        task_used = day_used = reserved = settled = 0
        for task_key, maximum, actual, charged_at in rows:
            # Open entries count against today's cap even if reserved yesterday.
            # Settled charges belong to the UTC day of launch (or settlement when no launch was marked).
            used = maximum if actual is None else actual
            task_used += used if task == task_key else 0
            if actual is None:
                reserved += maximum
                day_used += maximum
            else:
                settled += actual
                if charged_at >= day_start:
                    day_used += actual
        return task_used, day_used, reserved, settled

    def _append(self, db, reservation: str, kind: str, now: int, units: int = 0, task: str | None = None):
        db.execute("INSERT INTO spend_entries VALUES (?, ?, ?, ?, ?, ?)",
                   (self._project, reservation, kind, now, task, units))

    def _reserve(self, db, task: str, maximum_units: int, now: int) -> str:
        reservation = uuid.uuid4().hex
        task_used, day_used, reserved, settled = self._totals(db, task, now)
        for scope, used, cap in zip(("task", "day", "project"),
                                    (task_used, day_used, reserved + settled), self._caps, strict=True):
            if maximum_units and used + maximum_units > cap:
                raise SpendCapExceeded(f"Spend {scope} cap exceeded")
        self._append(db, reservation, "reserve", now, maximum_units, task)
        return reservation

    def reserve(self, task_id: str, maximum: int | float | Decimal) -> str:
        task = _identifier(task_id)
        maximum_units = _units(maximum)
        with self._transaction() as db:
            return self._reserve(db, task, maximum_units, int(time.time()))

    def simulate(self, task_id: str, idempotency_key: str, text: str, unit_price: Decimal) -> SimulatedCall:
        """Reserve a UTF-8 byte ceiling, run the offline meter once and settle atomically.

        The meter is bounded, pure and synchronous. No provider or user-supplied
        callback can run under the writer lock. A crash rolls back the whole simulation.
        """
        task, key = _identifier(task_id), _identifier(idempotency_key)
        if (not task_id.strip() or not idempotency_key.strip() or not isinstance(text, str)
                or not text or len(text) > 65536):
            raise ValueError("Supply a task, idempotency key and 1 to 65536 characters to simulate")
        price = _units(unit_price)
        encoded = text.encode("utf-8")
        maximum = len(encoded) * price
        if maximum > MAX_SQLITE_INTEGER:
            raise ValueError("Simulated maximum exceeds the ledger range")
        request = hashlib.sha256(f"{task}:{price}:".encode() + encoded).hexdigest()
        with self._transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS simulated_calls (
                    project TEXT NOT NULL, key_digest TEXT NOT NULL,
                    request_digest TEXT NOT NULL, reservation TEXT NOT NULL,
                    PRIMARY KEY (project, key_digest)
                ) WITHOUT ROWID
            """)
            previous = db.execute(
                "SELECT request_digest, reservation FROM simulated_calls WHERE project = ? AND key_digest = ?",
                (self._project, key),
            ).fetchone()
            if previous:
                if previous[0] != request:
                    raise ValueError("Simulation key already belongs to another request")
                entries = self._entries(db, previous[1])
                return SimulatedCall(_amount(entries["reserve"]), _amount(entries["settle"]), True)
            now = int(time.time())
            reservation = self._reserve(db, task, maximum, now)
            db.execute("INSERT INTO simulated_calls VALUES (?, ?, ?, ?)", (self._project, key, request, reservation))
            self._append(db, reservation, "launch", now)
            actual = _offline_meter(text, price)
            self._append(db, reservation, "settle", now, actual)
            return SimulatedCall(_amount(maximum), _amount(actual), False)

    def _entries(self, db, reservation: str) -> dict[str, int]:
        if (not isinstance(reservation, str) or len(reservation) != 32
                or any(char not in "0123456789abcdef" for char in reservation)):
            raise ValueError("Invalid spend reservation")
        entries = dict(db.execute("SELECT kind, units FROM spend_entries WHERE project = ? AND reservation = ?",
                                  (self._project, reservation)))
        if "reserve" not in entries or "release" in entries:
            raise ValueError("Spend reservation is unavailable")
        return entries

    def mark_launched(self, reservation: str) -> None:
        """Claim the reservation once. A stale release and launch cannot both win."""
        with self._transaction() as db:
            entries = self._entries(db, reservation)
            if entries.keys() != {"reserve"}:
                raise ValueError("Spend reservation can no longer launch")
            now = int(time.time())
            if entries["reserve"] > 0:
                if not self._paid_fallback_acknowledged:
                    raise ValueError("Paid launch requires operator acknowledgement")
                task, = db.execute("""
                    SELECT task FROM spend_entries WHERE project = ? AND reservation = ? AND kind = 'reserve'
                """, (self._project, reservation)).fetchone()
                task_used, day_used, reserved, settled = self._totals(db, task, now)
                if any(used > cap for used, cap in zip(
                    (task_used, day_used, reserved + settled), self._caps, strict=True,
                )):
                    raise SpendCapExceeded("Paid launch exceeds configured caps")
            self._append(db, reservation, "launch", now)

    def settle(self, reservation: str, actual: int | float | Decimal | None = None) -> Decimal:
        """Record actual spend, conservatively using the maximum if it is unknown."""
        with self._transaction() as db:
            entries = self._entries(db, reservation)
            units = entries["reserve"] if actual is None else _units(actual)
            if "settle" in entries:
                if entries["settle"] != units:
                    raise ValueError("Spend reservation already settled at a different amount")
            else:
                self._append(db, reservation, "settle", int(time.time()), units)
        return _amount(units)

    def release_stale(self, older_than_seconds: int = 900) -> int:
        """Append releases for this project's old, unlaunched reservations."""
        if type(older_than_seconds) is not int or not 0 <= older_than_seconds <= MAX_SQLITE_INTEGER:
            raise ValueError("Invalid spend reservation age")
        with self._transaction() as db:
            now = int(time.time())
            return db.execute("""
                INSERT INTO spend_entries
                SELECT r.project, r.reservation, 'release', ?, NULL, 0
                FROM spend_entries AS r
                WHERE r.project = ? AND r.kind = 'reserve' AND r.created <= ?
                  AND NOT EXISTS (
                      SELECT 1 FROM spend_entries AS e
                      WHERE e.project = r.project AND e.reservation = r.reservation AND e.kind != 'reserve'
                  )
            """, (now, self._project, now - older_than_seconds)).rowcount

    def summary(self) -> SpendSummary:
        with closing(self._connect()) as db:
            _, day, reserved, settled = self._totals(db, None, int(time.time()))
        return SpendSummary(_amount(reserved), _amount(settled), _amount(day))
