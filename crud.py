from contextlib import asynccontextmanager
from datetime import datetime, timezone
from time import time_ns
from typing import Literal, Optional, Union

from lnbits.db import POSTGRES, SQLITE, Connection, Database, dict_to_model
from lnbits.helpers import urlsafe_short_hash
from loguru import logger
from sqlalchemy import text

from .models import Allowance, CreateAllowanceData


class AllowanceDatabase(Database):
    """Bind epochs as UTC wall-clock values for our legacy TIMESTAMP columns."""

    def timestamp_placeholder(self, key: str) -> str:
        placeholder = super().timestamp_placeholder(key)
        if self.type == POSTGRES:
            return f"({placeholder} AT TIME ZONE 'UTC')"
        return placeholder


db = AllowanceDatabase("ext_allowance")


class TransactionConnection(Connection):
    """Leave commit/rollback to the transaction, unlike LNbits Connection.execute."""

    async def execute(self, query: str, values: Optional[dict] = None):
        params = self.rewrite_values(values) if values else {}
        return await self.conn.execute(text(self.rewrite_query(query)), params)


@asynccontextmanager
async def transaction(database):
    if isinstance(database, Database):
        async with database.connect() as connection:
            async with transaction(connection) as atomic:
                yield atomic
    else:
        atomic = TransactionConnection(
            database.conn, database.type, database.name, database.schema
        )
        if database.conn.in_transaction():
            async with database.conn.begin_nested():
                yield atomic
        else:
            async with database.conn.begin():
                # SQLite's legacy driver does not begin a transaction for DDL.
                if database.type == SQLITE:
                    await database.conn.exec_driver_sql("BEGIN")
                yield atomic


class AllowanceLimitError(Exception):
    pass


MAX_ALLOWANCES_PER_WALLET = 100


async def create_allowance(data: CreateAllowanceData) -> Allowance:
    from datetime import datetime

    data.id = urlsafe_short_hash()

    start_ts: Union[datetime, int] = data.start_datetime
    if isinstance(start_ts, datetime):
        start_ts = int(start_ts.timestamp())

    next_ts: Union[datetime, int] = data.next_payment_date
    if isinstance(next_ts, datetime):
        next_ts = int(next_ts.timestamp())

    end_ts: Optional[Union[datetime, int]] = data.end_datetime
    if end_ts and isinstance(end_ts, datetime):
        end_ts = int(end_ts.timestamp())

    created_ts: Optional[Union[datetime, int]] = data.created_at
    if created_ts and isinstance(created_ts, datetime):
        created_ts = int(created_ts.timestamp())

    if end_ts is None:
        sql = f"""
        INSERT INTO {db.references_schema}maintable
        (id, name, wallet, lightning_address, amount, currency,
         start_datetime, frequency_type, timezone_name, next_payment_date, memo,
         active, end_datetime, created_at,
         kind, sweep_wallet, sweep_protect_minutes)
        VALUES (:id, :name, :wallet, :lightning_address, :amount, :currency,
         {db.timestamp_placeholder("start_datetime")}, :frequency_type, :timezone_name,
         {db.timestamp_placeholder("next_payment_date")}, :memo,
         :active, NULL, {db.timestamp_placeholder("created_at")},
         :kind, :sweep_wallet, :sweep_protect_minutes)
        """
    else:
        sql = f"""
        INSERT INTO {db.references_schema}maintable
        (id, name, wallet, lightning_address, amount, currency,
         start_datetime, frequency_type, timezone_name, next_payment_date, memo,
         active, end_datetime, created_at,
         kind, sweep_wallet, sweep_protect_minutes)
        VALUES (:id, :name, :wallet, :lightning_address, :amount, :currency,
         {db.timestamp_placeholder("start_datetime")}, :frequency_type, :timezone_name,
         {db.timestamp_placeholder("next_payment_date")}, :memo,
         :active, {db.timestamp_placeholder("end_datetime")},
         {db.timestamp_placeholder("created_at")},
         :kind, :sweep_wallet, :sweep_protect_minutes)
        """

    async with transaction(db) as conn:
        await conn.execute(
            f"INSERT INTO {db.references_schema}wallet_limits "
            "(wallet) VALUES (:wallet) "
            "ON CONFLICT (wallet) DO UPDATE SET wallet = excluded.wallet",
            {"wallet": data.wallet},
        )
        row = await conn.fetchone(
            f"SELECT COUNT(*) AS count FROM {db.references_schema}maintable "
            "WHERE wallet = :wallet",
            {"wallet": data.wallet},
        )
        if row["count"] >= MAX_ALLOWANCES_PER_WALLET:
            raise AllowanceLimitError("Maximum 100 allowances per wallet")
        await conn.execute(
            sql,
            {
                "id": data.id,
                "name": data.name,
                "wallet": data.wallet,
                "lightning_address": data.lightning_address,
                "amount": data.amount,
                "currency": data.currency,
                "start_datetime": start_ts,
                "frequency_type": data.frequency_type,
                "timezone_name": data.timezone_name,
                "next_payment_date": next_ts,
                "memo": data.memo,
                "active": data.active,
                "end_datetime": end_ts,
                "created_at": created_ts or int(datetime.now().timestamp()),
                "kind": data.kind,
                "sweep_wallet": data.sweep_wallet,
                "sweep_protect_minutes": data.sweep_protect_minutes,
            },
        )
    return Allowance(**data.model_dump())


async def get_allowance(allowance_id: str) -> Optional[Allowance]:
    return await db.fetchone(
        f"SELECT * FROM {db.references_schema}maintable WHERE id = :id",
        {"id": allowance_id},
        Allowance,
    )


async def get_allowances(wallet_ids: Union[str, list[str]]) -> list[Allowance]:
    if isinstance(wallet_ids, str):
        wallet_ids = [wallet_ids]
    if not wallet_ids:
        return []
    values = {f"wallet_{i}": wallet for i, wallet in enumerate(wallet_ids)}
    placeholders = ", ".join(f":{key}" for key in values)
    return await db.fetchall(
        f"SELECT * FROM {db.references_schema}maintable "
        f"WHERE wallet IN ({placeholders}) "
        "ORDER BY created_at DESC",
        values,
        model=Allowance,
    )


class AllowanceConflictError(Exception):
    """The record changed after the caller read it."""


async def update_allowance(data: CreateAllowanceData) -> Allowance:
    """Update editable fields without overwriting scheduler-owned state."""
    current = await get_allowance(data.id)
    if current and current.retry_resume_date:
        from .payment_retry import payment_snapshot

        if (
            payment_snapshot(current) != payment_snapshot(data)
            or current.end_datetime != data.end_datetime
        ):
            raise AllowanceConflictError(
                "Payment details cannot change during an occurrence retry. "
                + (
                    "A payment is awaiting confirmation; check its status first. "
                    if current.pending_payment_hash
                    else "Cancel the retry in the payment history to edit them. "
                )
                + "You can still pause or resume this allowance."
            )
        result = await db.execute(
            f"UPDATE {db.references_schema}maintable SET name = :name, "
            "active = :active, revision = revision + 1 "
            "WHERE id = :id AND revision = :revision",
            {
                "id": data.id,
                "revision": data.revision,
                "name": data.name,
                "active": data.active,
            },
        )
        if result.rowcount != 1:
            raise AllowanceConflictError("Allowance changed; reload before saving")
        return await get_allowance(data.id)
    result = await db.execute(
        f"UPDATE {db.references_schema}maintable SET "
        "name = :name, lightning_address = :lightning_address, "
        "amount = :amount, currency = :currency, memo = :memo, active = :active, "
        "sweep_wallet = :sweep_wallet, "
        "sweep_protect_minutes = :sweep_protect_minutes, "
        "retry_after = NULL, retry_deadline = NULL, retry_count = 0, "
        f"end_datetime = {db.timestamp_placeholder('end')}, revision = revision + 1 "
        "WHERE id = :id AND revision = :revision AND retry_resume_date IS NULL",
        {
            "id": data.id,
            "revision": data.revision,
            "name": data.name,
            "lightning_address": data.lightning_address,
            "amount": data.amount,
            "currency": data.currency,
            "memo": data.memo,
            "active": data.active,
            "sweep_wallet": data.sweep_wallet,
            "sweep_protect_minutes": data.sweep_protect_minutes,
            "end": int(data.end_datetime.timestamp()) if data.end_datetime else None,
        },
    )
    if result.rowcount != 1:
        raise AllowanceConflictError("Allowance changed; reload before saving")
    updated = await get_allowance(data.id)
    if updated is None:
        raise AllowanceConflictError("Allowance was deleted")
    return updated


async def delete_allowance(allowance_id: str) -> None:
    async with transaction(db) as conn:
        await conn.execute(
            f"DELETE FROM {db.references_schema}payment_history "
            "WHERE allowance_id = :id",
            {"id": allowance_id},
        )
        await conn.execute(
            f"DELETE FROM {db.references_schema}payment_logs WHERE allowance_id = :id",
            {"id": allowance_id},
        )
        await conn.execute(
            f"DELETE FROM {db.references_schema}maintable WHERE id = :id",
            {"id": allowance_id},
        )


async def update_next_payment_date(allowance_id: str, next_payment_date) -> None:
    """Update only the next payment date for an allowance"""
    from datetime import datetime

    if isinstance(next_payment_date, datetime):
        next_payment_ts = int(next_payment_date.timestamp())
    else:
        next_payment_ts = next_payment_date

    await db.execute(
        f"""
        UPDATE {db.references_schema}maintable
        SET next_payment_date = {db.timestamp_placeholder("next_payment_ts")},
            revision = revision + 1
        WHERE id = :id
        """,
        {"id": allowance_id, "next_payment_ts": next_payment_ts},
    )


async def deactivate_allowance(
    allowance_id: str, revision: Optional[int] = None
) -> None:
    """Deactivate an allowance"""
    await db.execute(
        f"""
        UPDATE {db.references_schema}maintable
        SET active = false, revision = revision + 1
        WHERE id = :id AND (CAST(:revision AS INTEGER) IS NULL OR revision = :revision)
        """,
        {"id": allowance_id, "revision": revision},
    )


async def get_all_active_allowances() -> list[Allowance]:
    rows = await db.fetchall(
        f"SELECT * FROM {db.references_schema}maintable "
        "WHERE active = true OR pending_payment_hash IS NOT NULL "
        "ORDER BY next_payment_date"
    )
    allowances = []
    for row in rows:
        try:
            allowances.append(dict_to_model(dict(row), Allowance))
        except Exception:
            logger.error(
                "Skipping invalid allowance row {}; operator repair required", row["id"]
            )
    return allowances


def payment_state_filter(allowance: Allowance):
    condition = (
        "pending_payment_hash = :hash"
        if allowance.pending_payment_hash
        else "pending_payment_hash IS NULL AND revision = :revision"
    )
    return (
        f"id = :id AND {condition} "
        f"AND next_payment_date = {db.timestamp_placeholder('due')}",
        {
            "id": allowance.id,
            "hash": allowance.pending_payment_hash,
            "revision": allowance.revision,
            "due": int(allowance.next_payment_date.timestamp()),
        },
    )


async def update_allowance_error(
    allowance: Allowance,
    error_message: str,
    error_time: int,
    *,
    stage: str = "payment",
    code: str = "payment_error",
) -> bool:
    """Record diagnostics only while this occurrence still owns the claim."""
    condition, values = payment_state_filter(allowance)
    async with transaction(db) as conn:
        result = await conn.execute(
            f"UPDATE {db.references_schema}maintable SET last_error = :error_message, "
            f"last_error_time = {db.timestamp_placeholder('error_time')} "
            f"WHERE {condition}",
            {**values, "error_message": error_message, "error_time": error_time},
        )
        if result.rowcount == 1:
            await _append_payment_log(conn, allowance, stage, code, error_message)
        return result.rowcount == 1


async def update_allowance_success(allowance: Allowance, success_time: int) -> bool:
    """Record success only while the observed occurrence still owns the claim."""
    condition, values = payment_state_filter(allowance)
    result = await db.execute(
        f"UPDATE {db.references_schema}maintable SET last_error = NULL, "
        "last_error_time = NULL, "
        f"last_success_time = {db.timestamp_placeholder('success_time')} "
        f"WHERE {condition}",
        {**values, "success_time": success_time},
    )
    return result.rowcount == 1


async def release_unsent_claim(allowance: Allowance) -> bool:
    """Drop the claim of an attempt confirmed unsent, keeping the revision.

    The occurrence is then finished without a payment hash, so its history does
    not claim a payment was submitted.
    """
    if not allowance.pending_payment_hash:
        return False
    condition, values = payment_state_filter(allowance)
    result = await db.execute(
        f"UPDATE {db.references_schema}maintable SET pending_payment_hash = NULL "
        f"WHERE {condition}",
        values,
    )
    return result.rowcount == 1


async def clear_allowance_error(allowance_id: str) -> None:
    """Manually clear error information for an allowance"""
    await db.execute(
        f"""
        UPDATE {db.references_schema}maintable
        SET last_error = NULL,
            last_error_time = NULL
        WHERE id = :allowance_id
        """,
        {"allowance_id": allowance_id},
    )


async def claim_payment(allowance: Allowance, payment_hash: str) -> bool:
    """Claim this due occurrence before handing its invoice to LNbits."""
    result = await db.execute(
        f"UPDATE {db.references_schema}maintable "
        "SET pending_payment_hash = :hash "
        "WHERE id = :id AND pending_payment_hash IS NULL "
        "AND active = true AND revision = :revision "
        f"AND start_datetime <= {db.timestamp_placeholder('now')} "
        f"AND next_payment_date <= {db.timestamp_placeholder('now')} "
        "AND (retry_after IS NULL OR "
        f"retry_after <= {db.timestamp_placeholder('now')}) "
        "AND (end_datetime IS NULL OR "
        f"end_datetime >= {db.timestamp_placeholder('now')}) "
        f"AND next_payment_date = {db.timestamp_placeholder('due')}",
        {
            "id": allowance.id,
            "hash": payment_hash,
            "revision": allowance.revision,
            "now": int(datetime.now(timezone.utc).timestamp()),
            "due": int(allowance.next_payment_date.timestamp()),
        },
    )
    return result.rowcount == 1


Outcome = Union[bool, Literal["empty"], None]


def _outcome_record(outcome: Outcome) -> tuple[str, str]:
    if outcome == "empty":
        return "empty", "Nothing to sweep."
    if outcome:
        return "succeeded", "Payment succeeded."
    return "failed", "Payment occurrence ended without success."


async def finish_payment_attempt(
    allowance: Allowance, next_date, outcome: Outcome = None
) -> None:
    """Atomically release this attempt and advance or finish its schedule.

    outcome is True (paid), False (failed), "empty" (a sweep found nothing to move)
    or None (no history row).
    """
    values = {
        "id": allowance.id,
        "hash": allowance.pending_payment_hash,
        "revision": allowance.revision,
        "due": int(allowance.next_payment_date.timestamp()),
    }
    condition = (
        "pending_payment_hash = :hash"
        if allowance.pending_payment_hash
        else "pending_payment_hash IS NULL AND revision = :revision"
    )
    if allowance.retry_resume_date:
        # The regular occurrence keeps its own attempt even when an older retry
        # ran up to or past it; the worker then treats it as any overdue payment.
        next_date = allowance.retry_resume_date
    if next_date is None:
        assignment = "active = false"
    else:
        assignment = f"next_payment_date = {db.timestamp_placeholder('next')}"
        values["next"] = int(next_date.timestamp())
    if (
        allowance.retry_resume_date
        and allowance.end_datetime
        and allowance.end_datetime <= datetime.now(timezone.utc)
    ):
        assignment += ", active = false"
    async with transaction(db) as conn:
        result = await conn.execute(
            f"UPDATE {db.references_schema}maintable SET {assignment}, "
            "pending_payment_hash = NULL, retry_count = 0, retry_after = NULL, "
            "retry_deadline = NULL, retry_resume_date = NULL, "
            "revision = revision + 1 WHERE id = :id "
            f"AND {condition} "
            f"AND next_payment_date = {db.timestamp_placeholder('due')}",
            values,
        )
        if result.rowcount == 1 and outcome is not None:
            from .payment_retry import payment_snapshot

            label, message = _outcome_record(outcome)
            await conn.execute(
                f"INSERT INTO {db.references_schema}payment_history "
                "(id, allowance_id, scheduled_at, completed_at, outcome, "
                "payment_hash, retry_snapshot) "
                "VALUES (:event, :id, :due, :completed, :outcome, :hash, :snapshot) "
                "ON CONFLICT (id) DO UPDATE SET completed_at = excluded.completed_at, "
                "outcome = excluded.outcome, payment_hash = excluded.payment_hash"
                # A retried occurrence keeps its recorded details unless it was paid,
                # so a later retry of a failure still has to confirm any difference.
                + (", retry_snapshot = excluded.retry_snapshot" if outcome else ""),
                {
                    "event": f"{allowance.id}:{values['due']}",
                    "id": allowance.id,
                    "due": values["due"],
                    "completed": int(datetime.now(timezone.utc).timestamp()),
                    "outcome": label,
                    "snapshot": payment_snapshot(allowance),
                    "hash": allowance.pending_payment_hash,
                },
            )

            await _append_payment_log(conn, allowance, "completion", label, message)


async def record_payment_log(allowance: Allowance, stage, code, message) -> None:
    """Add one diagnostic line to the allowance's current occurrence."""
    async with transaction(db) as conn:
        await _append_payment_log(conn, allowance, stage, code, message)


async def get_payment_history(allowance_id: str, limit: int = 50, offset: int = 0):
    rows = await db.fetchall(
        f"SELECT * FROM {db.references_schema}payment_history "
        "WHERE allowance_id = :id ORDER BY completed_at DESC, id DESC "
        "LIMIT :limit OFFSET :offset",
        {"id": allowance_id, "limit": limit, "offset": offset},
    )
    return [dict(row) for row in rows]


async def _append_payment_log(conn, allowance, stage, code, message, retry_at=None):
    await conn.execute(
        f"INSERT INTO {db.references_schema}payment_logs "
        "(id, allowance_id, scheduled_at, recorded_at, stage, code, message, retry_at) "
        "VALUES (:event, :id, :due, :now, :stage, :code, :message, :retry)",
        {
            "event": f"{time_ns()}-{urlsafe_short_hash()}",
            "id": allowance.id,
            "due": int(allowance.next_payment_date.timestamp()),
            "now": int(datetime.now(timezone.utc).timestamp()),
            "stage": stage,
            "code": code,
            "message": message,
            "retry": retry_at,
        },
    )
    await conn.execute(
        f"DELETE FROM {db.references_schema}payment_logs WHERE allowance_id = :id "
        f"AND id IN (SELECT id FROM {db.references_schema}payment_logs "
        "WHERE allowance_id = :id ORDER BY recorded_at DESC, id DESC "
        "LIMIT 1000 OFFSET 200)",
        {"id": allowance.id},
    )


async def get_payment_logs(allowance_id: str, limit: int = 50, offset: int = 0):
    rows = await db.fetchall(
        f"SELECT * FROM {db.references_schema}payment_logs "
        "WHERE allowance_id = :id ORDER BY recorded_at DESC, id DESC "
        "LIMIT :limit OFFSET :offset",
        {"id": allowance_id, "limit": limit, "offset": offset},
    )
    return [dict(row) for row in rows]


async def record_scheduler_heartbeat(state: str):
    field = "last_started" if state == "running" else "last_completed"
    await db.execute(
        f"UPDATE {db.references_schema}scheduler_health "
        f"SET {field} = :now, state = :state WHERE id = 'worker'",
        {"now": int(datetime.now(timezone.utc).timestamp()), "state": state},
    )


async def get_scheduler_health():
    row = await db.fetchone(
        f"SELECT * FROM {db.references_schema}scheduler_health WHERE id = 'worker'"
    )
    return dict(row) if row else {}


async def defer_payment(
    allowance: Allowance, retry_at: datetime, deadline: datetime
) -> bool:
    """Only the attempt owner may release a confirmed unsent claim for retry."""
    condition, values = payment_state_filter(allowance)
    async with transaction(db) as conn:
        result = await conn.execute(
            f"UPDATE {db.references_schema}maintable SET pending_payment_hash = NULL, "
            "retry_count = retry_count + 1, revision = revision + 1, "
            f"retry_after = {db.timestamp_placeholder('retry_at')}, "
            f"retry_deadline = {db.timestamp_placeholder('deadline')} "
            f"WHERE {condition}",
            {
                **values,
                "retry_at": int(retry_at.timestamp()),
                "deadline": int(deadline.timestamp()),
            },
        )
        if result.rowcount == 1:
            await _append_payment_log(
                conn,
                allowance,
                "retry",
                "retry_scheduled",
                "Payment confirmed unsent; another attempt is scheduled.",
                int(retry_at.timestamp()),
            )
        return result.rowcount == 1
