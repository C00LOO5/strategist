"""SQLite dispatch receipts and a single writer per workflow run."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from strategist.graph.models import DispatchRecord


@contextmanager
def run_lock(database: Path, run_id: str) -> Iterator[None]:
    """Keep concurrent coordinators from advancing the same run checkpoint."""
    lock_path = database.with_name(f"{database.name}.{run_id}.lock")
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ValueError(
                    f"Workflow {run_id} already has an active coordinator."
                ) from exc
        else:
            import fcntl

            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError(
                    f"Workflow {run_id} already has an active coordinator."
                ) from exc
        # Closing the descriptor releases the lock, including after process death.
        yield


class DispatchJournal:
    """Durable intent precedes each external call. A missing receipt is ambiguous."""

    def __init__(self, database: Path) -> None:
        self.database = database

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        # LangGraph writes its checkpoints on another connection.
        with (
            closing(sqlite3.connect(self.database, timeout=15)) as connection,
            connection,
        ):
            connection.execute("PRAGMA synchronous=FULL")
            yield connection

    def setup(self) -> None:
        with self._connection() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS workflow_dispatches (
                    run_id TEXT NOT NULL,
                    job_key TEXT NOT NULL,
                    record TEXT NOT NULL,
                    PRIMARY KEY (run_id, job_key)
                )
            """)

            connection.execute(
                "CREATE TABLE IF NOT EXISTS workflow_cancellations (run_id TEXT PRIMARY KEY)"
            )

    def cancelled(self, run_id: str) -> bool:
        with self._connection() as connection:
            # Milestone 3 databases do not have this optional table yet.
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'workflow_cancellations'"
            ).fetchone()
            return (
                table is not None
                and connection.execute(
                    "SELECT 1 FROM workflow_cancellations WHERE run_id = ?", (run_id,)
                ).fetchone()
                is not None
            )

    def cancel(self, run_id: str) -> None:
        self.setup()
        with self._connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO workflow_cancellations VALUES (?)", (run_id,)
            )

    def records(self, run_id: str) -> dict[str, DispatchRecord]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT job_key, record FROM workflow_dispatches WHERE run_id = ? ORDER BY rowid",
                (run_id,),
            ).fetchall()
        return {key: DispatchRecord.model_validate_json(record) for key, record in rows}

    def reserve(self, run_id: str, key: str, record: DispatchRecord) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO workflow_dispatches SELECT ?, ?, ? "
                "WHERE NOT EXISTS (SELECT 1 FROM workflow_cancellations WHERE run_id = ?)",
                (run_id, key, record.model_dump_json(), run_id),
            )
        return cursor.rowcount == 1

    def save_receipt(self, run_id: str, key: str, record: DispatchRecord) -> None:
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE workflow_dispatches SET record = ? WHERE run_id = ? AND job_key = ?",
                (record.model_dump_json(), run_id, key),
            )
        if cursor.rowcount != 1:
            raise RuntimeError("The dispatch receipt has no corresponding intent.")
