import asyncio
import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from agent.cloud_client import CloudSyncClient, CloudSyncError
from agent.config import AgentSettings
from agent.offline_queue import OfflineQueueStore
from agent.tally_xml import (
    TallyResponseLostError,
    TallyUnavailableError,
    TallyXMLClient,
    TallyXMLError,
)

logger = logging.getLogger(__name__)

# The Cloud API accepts at most 1000 rows per inbound request; stay well under it.
INBOUND_CHUNK_SIZE = 500
# The cloud accepts at most 100 invoices per request (each may carry a PDF).
INVOICE_CHUNK_SIZE = 100


def unknown_outcome_message(order_reference: str) -> str:
    return (
        f"Outcome unknown: the sync agent lost TallyPrime's response while writing "
        f"{order_reference}. Check whether Sales Order {order_reference} exists in TallyPrime "
        "before requeueing, or it will be duplicated."
    )


def _chunk(rows: list[Any], size: int = INBOUND_CHUNK_SIZE) -> list[list[Any]]:
    return [rows[i : i + size] for i in range(0, len(rows), size)]


def _complete_list(
    batch_type: str, rows: list[dict[str, Any]], invoice_window: tuple[date, date]
) -> dict[str, Any] | None:
    """What Tally has now, sent after the rows so the cloud can deactivate what was deleted
    (items, customers) or mark cancelled what was cancelled or deleted (invoices, within the
    export's date window)."""
    if batch_type == "catalog":
        return {"skus": [r["sku"] for r in rows]}
    if batch_type == "customers":
        return {
            "tally_ledger_guids": [
                r["tally_ledger_guid"] for r in rows if r.get("tally_ledger_guid")
            ],
            "whatsapp_phones": [r["whatsapp_phone"] for r in rows],
        }
    if batch_type == "invoices":
        start, end = invoice_window
        return {
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "vouchers": [
                {
                    "tally_voucher_no": r["tally_voucher_no"],
                    "tally_voucher_guid": r.get("tally_voucher_guid"),
                }
                for r in rows
            ],
        }
    return None


@dataclass
class SyncCycleReport:
    inbound_catalog_synced: int = 0
    inbound_customers_synced: int = 0
    inbound_invoices_synced: int = 0
    inbound_deactivated: int = 0
    outbound_written: int = 0
    outbound_acked: int = 0
    outbound_failed: int = 0
    inbound_batches_dropped: int = 0
    inbound_export_errors: int = 0
    outbound_needs_review: int = 0
    outbound_ack_rejected: int = 0


async def run_sync_cycle(
    *,
    tally: TallyXMLClient,
    cloud: CloudSyncClient,
    queue: OfflineQueueStore,
    invoice_lookback_days: int = 7,
) -> SyncCycleReport:
    """Execute one resilient two-way sync cycle with local SQLite offline queueing."""
    report = SyncCycleReport()

    # 1. Heartbeat (non-fatal if offline)
    try:
        await cloud.heartbeat()
    except CloudSyncError as exc:
        logger.warning("Cloud heartbeat failed: %s", exc)

    # 2. Export local TallyPrime data and stage into offline queue
    #    Each export is independent: one failing must not block the other or the outbound
    #    write-backs below.
    #    Customers go before invoices so an invoice's customer already exists in the cloud.
    today = date.today()
    invoice_window = (today - timedelta(days=invoice_lookback_days), today)

    async def export_invoices() -> list[dict[str, Any]]:
        return await tally.export_sales_invoices(invoice_lookback_days, today=today)

    exports = (
        ("catalog", "items", tally.export_stock_items, INBOUND_CHUNK_SIZE),
        ("customers", "customers", tally.export_debtors, INBOUND_CHUNK_SIZE),
        ("invoices", "invoices", export_invoices, INVOICE_CHUNK_SIZE),
    )
    for batch_type, key, export, chunk_size in exports:
        try:
            rows = await export()
        except TallyXMLError as exc:
            logger.warning("TallyPrime %s export failed: %s", batch_type, exc)
            report.inbound_export_errors += 1
            continue
        # A window with no invoices is normal (and must still clear older unsent ones, so a
        # deleted invoice is noticed); an empty catalog or customer list is not.
        if rows or batch_type == "invoices":
            queue.replace_inbound_snapshot(
                batch_type, [{key: chunk} for chunk in _chunk(rows, chunk_size)]
            )
            complete = _complete_list(batch_type, rows, invoice_window)
            if complete is not None:
                # Queued after the rows (and replacing any unsent older list), so it's only
                # sent once they have gone through. An empty catalog or customer export
                # sends nothing: it more likely means the wrong company than that everything
                # was deleted.
                queue.replace_inbound_snapshot(f"{batch_type}_complete", [complete])

    # 3. Flush queued inbound batches to Cloud
    for batch_id, batch_type, payload in queue.list_inbound_batches():
        try:
            if batch_type == "catalog":
                await cloud.push_catalog(payload["items"])
                report.inbound_catalog_synced += len(payload["items"])
            elif batch_type == "customers":
                await cloud.push_customers(payload["customers"])
                report.inbound_customers_synced += len(payload["customers"])
            elif batch_type == "invoices":
                await cloud.push_invoices(payload["invoices"])
                report.inbound_invoices_synced += len(payload["invoices"])
            elif batch_type in ("catalog_complete", "customers_complete", "invoices_complete"):
                if batch_type == "catalog_complete":
                    result = await cloud.complete_catalog(payload["skus"])
                elif batch_type == "customers_complete":
                    result = await cloud.complete_customers(
                        payload["tally_ledger_guids"], payload["whatsapp_phones"]
                    )
                else:
                    result = await cloud.complete_invoices(payload)
                report.inbound_deactivated += int(result.get("processed", 0))
                for error in result.get("errors") or []:
                    logger.warning("Cloud did not deactivate removed records: %s", error)
            queue.delete_inbound_batch(batch_id)
        except CloudSyncError as exc:
            if exc.is_permanent:
                # Retrying an invalid batch can never succeed and would block the queue forever.
                logger.error("Dropping rejected inbound batch %s: %s", batch_id, exc)
                queue.delete_inbound_batch(batch_id)
                report.inbound_batches_dropped += 1
                continue
            logger.warning("Failed to flush inbound batch %s: %s", batch_id, exc)
            break

    # 4. Pull newly confirmed outbound orders from Cloud into local SQLite queue
    try:
        outbound_orders = await cloud.pull_outbound_orders()
        for order in outbound_orders:
            queue.upsert_outbound_order(order)
    except CloudSyncError as exc:
        logger.warning("Failed to pull outbound orders: %s", exc)

    # 5. Process local outbound queue idempotently (never re-write already written vouchers!)
    tally_unavailable = False
    for entry in queue.list_pending_outbound():
        order_ref = entry["order_reference"]
        state = entry["state"]

        if state == "writing":
            # The agent stopped mid-write (crash, power cut). The voucher may already be in
            # Tally, so never re-send it; report it for a human to check.
            message = unknown_outcome_message(order_ref)
            queue.mark_outbound_failed(order_ref, message)
            report.outbound_needs_review += 1
            state = "failed"
            entry["error_message"] = message

        if state == "queued" and tally_unavailable:
            continue  # keep queued; retry next cycle (still flush pending ACKs below)

        if state == "queued":
            queue.mark_writing(order_ref)
            try:
                result = await tally.create_sales_order(entry["payload"])
                voucher_id = result.last_voucher_id or order_ref
                queue.mark_written_to_tally(order_ref, voucher_id)
                report.outbound_written += 1
                state = "written_to_tally"
                entry["tally_voucher_id"] = voucher_id
            except TallyUnavailableError as exc:
                # Tally closed / company not open: transient, never report as a failed order.
                logger.warning("TallyPrime unavailable, will retry %s: %s", order_ref, exc)
                queue.mark_queued(order_ref)
                tally_unavailable = True
                continue
            except TallyResponseLostError as exc:
                logger.error("Unknown TallyPrime outcome for %s: %s", order_ref, exc)
                message = unknown_outcome_message(order_ref)
                queue.mark_outbound_failed(order_ref, message)
                report.outbound_needs_review += 1
                state = "failed"
                entry["error_message"] = message
            except TallyXMLError as exc:
                queue.mark_outbound_failed(order_ref, str(exc))
                report.outbound_failed += 1
                state = "failed"
                entry["error_message"] = str(exc)

        if state == "written_to_tally":
            try:
                await cloud.ack_outbound_order(
                    order_reference=order_ref,
                    status="synced",
                    tally_voucher_id=entry["tally_voucher_id"],
                )
                queue.mark_outbound_acked(order_ref)
                report.outbound_acked += 1
            except CloudSyncError as exc:
                if exc.is_permanent:
                    _reject_ack(queue, report, order_ref, exc)
                else:
                    logger.warning(
                        "Cloud ACK failed for %s (will retry without re-writing Tally): %s",
                        order_ref,
                        exc,
                    )
        elif state == "failed":
            try:
                await cloud.ack_outbound_order(
                    order_reference=order_ref,
                    status="failed",
                    error_message=entry["error_message"],
                )
                queue.mark_outbound_acked(order_ref)
            except CloudSyncError as exc:
                if exc.is_permanent:
                    _reject_ack(queue, report, order_ref, exc)
                else:
                    logger.warning("Cloud failure-ACK failed for %s: %s", order_ref, exc)

    return report


def _reject_ack(
    queue: OfflineQueueStore, report: SyncCycleReport, order_ref: str, exc: CloudSyncError
) -> None:
    logger.error(
        "Cloud permanently rejected the ACK for %s; it will not be retried and needs "
        "manual reconciliation: %s",
        order_ref,
        exc,
    )
    queue.mark_ack_rejected(order_ref, f"ACK rejected by cloud: {exc}")
    report.outbound_ack_rejected += 1


async def run_forever() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = AgentSettings()
    tally = TallyXMLClient(
        tally_url=settings.tally_xml_url,
        company_name=settings.tally_company_name,
        default_godown=settings.tally_default_godown,
        timeout_seconds=settings.http_timeout_seconds,
        gateway_token=settings.tally_gateway_token,
    )
    cloud = CloudSyncClient(
        base_url=settings.cloud_api_base_url,
        device_token=settings.sync_agent_token,
        timeout_seconds=settings.http_timeout_seconds,
    )
    queue = OfflineQueueStore(settings.sqlite_db_path)

    logger.info(
        "Gunina TallyPrime Sync Agent started (interval=%ss)", settings.sync_interval_seconds
    )
    while True:
        try:
            report = await run_sync_cycle(
                tally=tally,
                cloud=cloud,
                queue=queue,
                invoice_lookback_days=settings.invoice_lookback_days,
            )
            logger.info("Sync cycle completed: %s", report)
        except Exception as exc:  # pragma: no cover
            logger.exception("Unhandled error in sync cycle: %s", exc)
        await asyncio.sleep(settings.sync_interval_seconds)


if __name__ == "__main__":
    asyncio.run(run_forever())
