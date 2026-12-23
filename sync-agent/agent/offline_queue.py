import json
import sqlite3
from pathlib import Path
from typing import Any


class OfflineQueueStore:
    """SQLite queue ensuring zero data loss & idempotent Tally write-backs across outages."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS inbound_batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outbound_orders (
                    order_reference TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    tally_voucher_id TEXT,
                    error_message TEXT,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

    def enqueue_inbound_batch(self, batch_type: str, payload: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO inbound_batches (batch_type, payload_json) VALUES (?, ?)",
                (batch_type, json.dumps(payload)),
            )

    def replace_inbound_snapshot(self, batch_type: str, chunks: list[dict[str, Any]]) -> None:
        """Atomically replace all unsent batches of this type with a fresh full snapshot.

        Each export is the complete Tally state, so older unsent snapshots are superseded;
        keeping them would grow the queue without bound during a cloud outage.
        """
        with self._connect() as conn:
            conn.execute("DELETE FROM inbound_batches WHERE batch_type = ?", (batch_type,))
            conn.executemany(
                "INSERT INTO inbound_batches (batch_type, payload_json) VALUES (?, ?)",
                [(batch_type, json.dumps(chunk)) for chunk in chunks],
            )

    def list_inbound_batches(self) -> list[tuple[int, str, dict[str, Any]]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, batch_type, payload_json FROM inbound_batches ORDER BY id ASC"
            ).fetchall()
            return [
                (int(r["id"]), str(r["batch_type"]), json.loads(r["payload_json"])) for r in rows
            ]

    def delete_inbound_batch(self, batch_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM inbound_batches WHERE id = ?", (batch_id,))

    def upsert_outbound_order(self, order: dict[str, Any]) -> str:
        """Insert order if unseen; return local state so Tally writes are never duplicated.

        An order whose failure was already reported to the cloud (acked, or ack rejected,
        without a voucher) only comes back from the cloud once someone requeues it there,
        so it is reset to ``queued`` for another write attempt. Orders written to Tally
        are never re-queued.
        """
        order_ref = str(order["order_reference"])
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state, tally_voucher_id FROM outbound_orders WHERE order_reference = ?",
                (order_ref,),
            ).fetchone()
            if row is not None:
                if row["state"] in ("acked", "ack_rejected") and row["tally_voucher_id"] is None:
                    conn.execute(
                        """
                        UPDATE outbound_orders
                        SET state = 'queued', payload_json = ?, error_message = NULL,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE order_reference = ?
                        """,
                        (json.dumps(order), order_ref),
                    )
                    return "queued"
                return str(row["state"])
            conn.execute(
                """
                INSERT INTO outbound_orders (order_reference, payload_json, state)
                VALUES (?, ?, 'queued')
                """,
                (order_ref, json.dumps(order)),
            )
            return "queued"

    def _set_state(self, order_reference: str, state: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE outbound_orders SET state = ?, updated_at = CURRENT_TIMESTAMP
                WHERE order_reference = ?
                """,
                (state, order_reference),
            )

    def mark_writing(self, order_reference: str) -> None:
        """Persisted before sending the voucher to Tally. If the agent dies mid-write, the
        order is found in this state and treated as an unknown outcome, never re-sent."""
        self._set_state(order_reference, "writing")

    def mark_queued(self, order_reference: str) -> None:
        """Undo ``writing`` when the request provably never reached Tally."""
        self._set_state(order_reference, "queued")

    def mark_written_to_tally(self, order_reference: str, tally_voucher_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE outbound_orders
                SET state = 'written_to_tally',
                    tally_voucher_id = ?,
                    error_message = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE order_reference = ?
                """,
                (tally_voucher_id, order_reference),
            )

    def mark_outbound_failed(self, order_reference: str, error_message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE outbound_orders
                SET state = 'failed',
                    error_message = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE order_reference = ?
                """,
                (error_message, order_reference),
            )

    def mark_outbound_acked(self, order_reference: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE outbound_orders
                SET state = 'acked', updated_at = CURRENT_TIMESTAMP
                WHERE order_reference = ?
                """,
                (order_reference,),
            )

    def mark_ack_rejected(self, order_reference: str, error_message: str) -> None:
        """The cloud permanently refused this ACK (e.g. order cancelled meanwhile, or a
        different voucher already recorded). Retrying cannot succeed, so stop sending it;
        the local row keeps the voucher id for a human to reconcile."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE outbound_orders
                SET state = 'ack_rejected', error_message = ?, updated_at = CURRENT_TIMESTAMP
                WHERE order_reference = ?
                """,
                (error_message, order_reference),
            )

    def list_pending_outbound(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT order_reference, payload_json, state, tally_voucher_id, error_message
                FROM outbound_orders
                WHERE state IN ('queued', 'writing', 'written_to_tally', 'failed')
                ORDER BY updated_at ASC
                """
            ).fetchall()
            return [
                {
                    "order_reference": str(r["order_reference"]),
                    "payload": json.loads(r["payload_json"]),
                    "state": str(r["state"]),
                    "tally_voucher_id": r["tally_voucher_id"],
                    "error_message": r["error_message"],
                }
                for r in rows
            ]
