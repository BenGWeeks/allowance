from datetime import datetime, timedelta, timezone
from http import HTTPStatus

from fastapi import APIRouter, Depends, Query
from httpx import InvalidURL
from lnbits.core.crud import get_user
from lnbits.core.models import Wallet, WalletTypeInfo
from lnbits.decorators import (
    require_admin_key,
    require_invoice_key,
)
from loguru import logger
from starlette.exceptions import HTTPException

from .crud import (
    AllowanceConflictError,
    AllowanceLimitError,
    create_allowance,
    delete_allowance,
    get_all_active_allowances,
    get_allowance,
    get_allowances,
    update_allowance,
)
from .models import (
    AllowanceCreateRequest,
    AllowanceUpdateRequest,
    CreateAllowanceData,
    PaymentRetryCancelRequest,
    PaymentRetryRequest,
)
from .sweep import (
    SWEEP_DESTINATION_ERROR,
    SweepDestinationError,
    validate_sweep_wallets,
)
from .tasks import lightning_address_url

allowance_api_router = APIRouter()


async def check_sweep_destination(source_id: str | None, destination_id) -> None:
    try:
        await validate_sweep_wallets(source_id, destination_id)
    except SweepDestinationError:
        raise HTTPException(422, SWEEP_DESTINATION_ERROR) from None


def get_wallet_id(wallet: Wallet | WalletTypeInfo) -> str:
    """Authentication dependencies return WalletTypeInfo, wrapping the wallet."""
    return wallet.wallet.id if isinstance(wallet, WalletTypeInfo) else wallet.id


def get_wallet_user(wallet: Wallet | WalletTypeInfo) -> str:
    return wallet.wallet.user if isinstance(wallet, WalletTypeInfo) else wallet.user


@allowance_api_router.get("/api/v1/wallet-info", status_code=HTTPStatus.OK)
async def api_wallet_info(
    wallet: WalletTypeInfo = Depends(require_invoice_key),
):
    """Get basic wallet info for the current user."""
    wallet_id = get_wallet_id(wallet)

    return {
        "id": wallet_id,
        "name": (
            getattr(wallet, "name", "Wallet")
            if hasattr(wallet, "name")
            else (
                getattr(wallet.wallet, "name", "Wallet")
                if hasattr(wallet, "wallet")
                else "Wallet"
            )
        ),
    }


@allowance_api_router.get("/api/v1/allowance", status_code=HTTPStatus.OK)
async def api_allowances(  # noqa: C901
    wallet: WalletTypeInfo = Depends(require_admin_key),
    all_wallets: bool = Query(False),
):
    """Get allowances for all of the user's wallets."""
    wallet_user = get_wallet_user(wallet)

    try:
        user = await get_user(wallet_user)
        if not user:
            logger.error("Allowance operation: api_allowances")
            return []

        user_wallet_ids = [w.id for w in user.wallets]

        if all_wallets and not user.super_user:
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail="Only the superuser can view all users' allowances",
            )

        if all_wallets:
            allowances = await get_all_active_allowances()
        else:
            allowances = await get_allowances(user_wallet_ids)

        result = []
        for allowance in allowances:
            data = allowance.model_dump()

            for field in [
                "start_datetime",
                "end_datetime",
                "next_payment_date",
                "created_at",
            ]:
                if data.get(field):
                    if isinstance(data[field], datetime):
                        data[field] = data[field].isoformat()
                    elif isinstance(data[field], (int, float)):
                        data[field] = datetime.fromtimestamp(
                            data[field], tz=timezone.utc
                        ).isoformat()

            result.append(data)

        return result

    except HTTPException:
        raise
    except Exception:
        logger.error("Allowance operation: api_allowances")
        raise HTTPException(503, "Could not load allowances") from None


@allowance_api_router.get("/api/v1/allowance/{allowance_id}", status_code=HTTPStatus.OK)
async def api_allowance(
    allowance_id: str,
    wallet: WalletTypeInfo = Depends(require_invoice_key),
):
    """Get a specific allowance by ID."""
    allowance = await get_allowance(allowance_id)

    if not allowance:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail="Allowance not found"
        )

    if allowance.wallet != get_wallet_id(wallet):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail="Not authorized to view this allowance",
        )

    data = allowance.model_dump()

    for field in ["start_datetime", "end_datetime", "next_payment_date", "created_at"]:
        if data.get(field):
            if isinstance(data[field], datetime):
                data[field] = data[field].isoformat()
            elif isinstance(data[field], (int, float)):
                data[field] = datetime.fromtimestamp(
                    data[field], tz=timezone.utc
                ).isoformat()

    return data


def validate_schedule_input(
    data: dict, *, activating: bool = True, changed: set | None = None
):
    """Validate dates together, including existing fields on a partial update."""
    from lnbits.utils.exchange_rates import allowed_currencies

    changed = (
        {"amount", "currency", "lightning_address"} if changed is None else changed
    )
    currency = data.get("currency", "sats")
    if (
        "currency" in changed
        and currency not in ("sats", "satoshis")
        and currency.upper() not in allowed_currencies()
    ):
        raise HTTPException(422, "Unsupported currency")
    try:
        # A sweep pays a wallet of the same account, never a Lightning address.
        if "lightning_address" in changed and data.get("kind") != "sweep":
            lightning_address_url(data["lightning_address"])
    except (ValueError, TypeError, InvalidURL):
        raise HTTPException(422, "Invalid Lightning address or LNURL") from None
    end = data.get("end_datetime")
    if end is not None and end < data["start_datetime"]:
        raise HTTPException(422, "end_datetime must not precede start_datetime")
    if (
        activating
        and data.get("active", True)
        and end is not None
        and end < datetime.now(timezone.utc)
    ):
        raise HTTPException(
            422, "Cannot activate an allowance whose end date has passed"
        )
    if (
        changed.intersection({"amount", "currency"})
        and data.get("currency", "sats") in ("sats", "satoshis")
        and not float(data["amount"]).is_integer()
    ):
        raise HTTPException(422, "Satoshi amounts must be whole numbers")


LOCKED_FIELDS = (
    "id",
    "wallet",
    "start_datetime",
    "frequency_type",
    "timezone_name",
    "kind",
)


def check_locked_fields(allowance, changes: dict) -> None:
    """Refuse changes to fields fixed at creation, or that the kind does not use."""
    for field in LOCKED_FIELDS:
        if field in changes and changes[field] != getattr(allowance, field):
            raise HTTPException(422, f"Cannot change {field} of an existing allowance")
    if allowance.kind == "sweep":
        if changes.get("lightning_address", "") != "":
            raise HTTPException(422, "A sweep has no Lightning address")
        if changes.get("currency", "sats") not in ("sats", "satoshis"):
            raise HTTPException(422, "A sweep amount is in sats")
    elif "sweep_wallet" in changes or changes.get("sweep_protect_minutes", 0):
        raise HTTPException(422, "Only a sweep has a destination wallet")


@allowance_api_router.put("/api/v1/allowance/{allowance_id}")
async def api_allowance_update(
    allowance_id: str,
    data: AllowanceUpdateRequest,
    wallet: WalletTypeInfo = Depends(require_admin_key),
):
    allowance = await get_allowance(allowance_id)
    if not allowance:
        raise HTTPException(404, "Allowance not found")
    if allowance.wallet != get_wallet_id(wallet):
        user = await get_user(get_wallet_user(wallet))
        if not user or not user.super_user:
            raise HTTPException(403, "Not authorized to update this allowance")
    changes = data.model_dump(exclude_unset=True)
    check_locked_fields(allowance, changes)
    merged = {**allowance.model_dump(), **changes}
    if merged.get("memo") is None:
        merged["memo"] = ""
    if merged.get("total") is None:
        merged["total"] = 0
    payment_changes = {
        key for key, value in changes.items() if value != getattr(allowance, key)
    }
    if not allowance.active and merged["active"]:
        payment_changes.update({"amount", "currency", "lightning_address"})
        payment_changes.add("sweep_wallet")
    validate_schedule_input(
        merged,
        activating=not allowance.active or changes.get("active") is True,
        changed=payment_changes,
    )
    if allowance.kind == "sweep" and "sweep_wallet" in payment_changes:
        # Checked against the source wallet's owner, so a super user editing
        # someone else's sweep cannot point it at a foreign wallet either.
        await check_sweep_destination(allowance.wallet, merged["sweep_wallet"])
    try:
        updated = await update_allowance(CreateAllowanceData(**merged))
        return updated.model_dump()
    except AllowanceConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


@allowance_api_router.post("/api/v1/allowance", status_code=HTTPStatus.CREATED)
async def api_allowance_create(
    data: AllowanceCreateRequest,
    wallet: WalletTypeInfo = Depends(require_admin_key),
):
    wallet_id = get_wallet_id(wallet)
    if data.wallet is not None and data.wallet != wallet_id:
        raise HTTPException(403, "Wallet does not match the authenticated wallet")
    now = datetime.now(timezone.utc)
    if data.start_datetime < now + timedelta(minutes=1):
        raise HTTPException(
            422, "start_datetime must be at least 1 minute in the future"
        )
    values = data.model_dump(exclude={"id", "revision", "wallet"})
    if data.kind == "sweep":
        await check_sweep_destination(wallet_id, data.sweep_wallet)
        values["lightning_address"] = ""
    validate_schedule_input(values)
    try:
        allowance = await create_allowance(
            CreateAllowanceData(
                **values,
                wallet=wallet_id,
                next_payment_date=data.start_datetime,
                created_at=now,
            )
        )
    except AllowanceLimitError as exc:
        raise HTTPException(422, str(exc)) from exc
    return allowance.model_dump()


@allowance_api_router.delete(
    "/api/v1/allowance/{allowance_id}", status_code=HTTPStatus.OK
)
async def api_allowance_delete(
    allowance_id: str,
    wallet: WalletTypeInfo = Depends(require_admin_key),
):
    """Delete an allowance."""
    allowance = await get_allowance(allowance_id)
    if not allowance:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail="Allowance not found"
        )

    if allowance.wallet != get_wallet_id(wallet):
        user = await get_user(get_wallet_user(wallet))
        if not user or not user.super_user:
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail="Not authorized to delete this allowance",
            )

    try:
        await delete_allowance(allowance_id)
        return {"message": f"Allowance {allowance_id} deleted successfully"}

    except Exception as e:
        logger.error("Allowance operation: api_allowance_delete")
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail="Failed to delete allowance",
        ) from e


@allowance_api_router.get("/api/v1/rate/{currency}", status_code=HTTPStatus.OK)
async def api_currency_rate(
    currency: str,
    wallet: WalletTypeInfo = Depends(require_invoice_key),
):
    """Get currency conversion rate to sats."""
    from lnbits.utils.exchange_rates import (
        allowed_currencies,
        get_fiat_rate_and_price_satoshis,
    )

    if currency.upper() not in allowed_currencies():
        raise HTTPException(status_code=400, detail="Unsupported currency")
    try:
        rate, price = await get_fiat_rate_and_price_satoshis(currency.upper())
        if not (rate > 0 and price > 0):
            raise ValueError("LNbits returned an unavailable fiat quote")
        return {"currency": currency.upper(), "rate": rate, "btc_price": price}
    except Exception as e:
        logger.warning("Allowance operation: api_currency_rate")
        raise HTTPException(
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            detail="Could not fetch currency rate",
        ) from e


@allowance_api_router.post(
    "/api/v1/allowance/test-scheduler", status_code=HTTPStatus.OK
)
async def api_test_scheduler(
    wallet: WalletTypeInfo = Depends(require_admin_key),
):
    """Test that the scheduler is running and can see allowances."""
    try:
        allowances = await get_all_active_allowances()

        user_allowances = [a for a in allowances if a.wallet == get_wallet_id(wallet)]

        now = datetime.now(timezone.utc)
        due_allowances = []
        upcoming_allowances = []

        for allowance in user_allowances:
            next_payment = allowance.next_payment_date
            if isinstance(next_payment, (int, float)):
                next_payment = datetime.fromtimestamp(next_payment, tz=timezone.utc)
            elif next_payment and next_payment.tzinfo is None:
                next_payment = next_payment.replace(tzinfo=timezone.utc)

            if next_payment and next_payment <= now:
                due_allowances.append(
                    {
                        "id": allowance.id,
                        "name": allowance.name,
                        "next_payment": (
                            next_payment.isoformat() if next_payment else None
                        ),
                        "amount": allowance.amount,
                        "lightning_address": allowance.lightning_address,
                    }
                )
            else:
                upcoming_allowances.append(
                    {
                        "id": allowance.id,
                        "name": allowance.name,
                        "next_payment": (
                            next_payment.isoformat() if next_payment else None
                        ),
                        "amount": allowance.amount,
                        "lightning_address": allowance.lightning_address,
                    }
                )

        return {
            "scheduler_status": "running",
            "total_active_allowances": len(user_allowances),
            "user_active_allowances": len(user_allowances),
            "due_for_payment": due_allowances,
            "upcoming_payments": upcoming_allowances,
            "current_time": now.isoformat(),
        }

    except Exception as e:
        logger.error("Allowance operation: api_test_scheduler")
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail="Error testing scheduler",
        ) from e


@allowance_api_router.post("/api/v1/allowance/{allowance_id}/reconcile")
async def api_allowance_reconcile(
    allowance_id: str, wallet: WalletTypeInfo = Depends(require_admin_key)
):
    """Check a claimed payment without initiating a new payment, even if paused."""
    from .crud import finish_payment_attempt
    from .schedule import next_occurrence
    from .tasks import reconcile_payment

    allowance = await get_allowance(allowance_id)
    if not allowance:
        raise HTTPException(404, "Allowance not found")
    if allowance.wallet != get_wallet_id(wallet):
        raise HTTPException(403, "Not authorized to reconcile this allowance")
    if not allowance.pending_payment_hash:
        return {"pending": False, "message": "No unresolved payment"}
    if allowance.kind == "sweep":
        from .sweep import resolve_sweep_claim

        result = await resolve_sweep_claim(allowance, refresh=True)
        released = await get_allowance(allowance_id)
        if result is None and released and not released.pending_payment_hash:
            return {
                "pending": False,
                "message": "No sweep was sent for this occurrence. It will be "
                "attempted again with the current balance.",
            }
    else:
        result = await reconcile_payment(allowance, refresh=True)
    if result is None:
        return {
            "pending": True,
            "message": "Payment remains unresolved. No new payment was sent. "
            "If LNbits has no record, ask the server operator to verify the "
            "funding-source payment before changing the claim.",
        }
    await finish_payment_attempt(
        allowance,
        next_occurrence(
            allowance.start_datetime,
            allowance.frequency_type,
            datetime.now(timezone.utc),
            allowance.timezone_name,
        ),
        result,
    )
    return {
        "pending": False,
        "success": result,
        "message": "Payment status confirmed; schedule updated",
    }


@allowance_api_router.get("/api/v1/allowance/{allowance_id}/history")
async def api_allowance_history(
    allowance_id: str,
    wallet: WalletTypeInfo = Depends(require_invoice_key),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    from .crud import get_payment_history

    allowance = await get_allowance(allowance_id)
    if not allowance:
        raise HTTPException(404, "Allowance not found")
    if allowance.wallet != get_wallet_id(wallet):
        raise HTTPException(403, "Not authorized to view this history")
    return await get_payment_history(allowance_id, limit, offset)


@allowance_api_router.get("/api/v1/allowance/{allowance_id}/logs")
async def api_allowance_logs(
    allowance_id: str,
    wallet: WalletTypeInfo = Depends(require_invoice_key),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    from .crud import get_payment_logs

    allowance = await get_allowance(allowance_id)
    if not allowance:
        raise HTTPException(404, "Allowance not found")
    if allowance.wallet != get_wallet_id(wallet):
        raise HTTPException(403, "Not authorized to view these logs")
    return await get_payment_logs(allowance_id, limit, offset)


@allowance_api_router.get("/api/v1/health")
async def api_allowance_health(wallet: WalletTypeInfo = Depends(require_invoice_key)):
    from .crud import get_scheduler_health

    heartbeat = await get_scheduler_health()
    now = int(datetime.now(timezone.utc).timestamp())
    last = max(heartbeat.get("last_completed") or 0, heartbeat.get("last_started") or 0)
    scheduler_ok = now - last <= 180 and heartbeat.get("state") != "error"
    allowances = await get_allowances(get_wallet_id(wallet))
    overdue = sum(
        a.active and a.next_payment_date.timestamp() < now - 180 for a in allowances
    )
    pending = sum(bool(a.pending_payment_hash) for a in allowances)
    return {
        "healthy": scheduler_ok and not overdue and not pending,
        "scheduler_ok": scheduler_ok,
        "last_completed": heartbeat.get("last_completed"),
        "overdue": overdue,
        "pending": pending,
    }


@allowance_api_router.get("/api/v1/allowance/{allowance_id}/occurrences")
async def api_payment_occurrences(
    allowance_id: str, wallet: WalletTypeInfo = Depends(require_invoice_key)
):
    import json

    from .crud import get_payment_history, get_payment_logs
    from .payment_retry import details_changed, payment_snapshot, retry_block_reason

    allowance = await get_allowance(allowance_id)
    if not allowance:
        raise HTTPException(404, "Allowance not found")
    if allowance.wallet != get_wallet_id(wallet):
        raise HTTPException(403, "Not authorized to view these payments")
    rows = await get_payment_history(allowance_id)
    due = int(allowance.next_payment_date.timestamp())
    if allowance.active or allowance.pending_payment_hash or allowance.retry_after:
        rows = [row for row in rows if row["scheduled_at"] != due]
        rows.insert(
            0,
            {
                "id": f"{allowance.id}:{due}",
                "scheduled_at": due,
                "completed_at": None,
                "outcome": "current",
                "current": True,
                "retry_snapshot": payment_snapshot(allowance),
            },
        )
    logs = await get_payment_logs(allowance_id, 200)
    now = datetime.now(timezone.utc)
    for row in rows:
        row["details"] = (
            json.loads(row["retry_snapshot"]) if row.get("retry_snapshot") else None
        )
        # can_retry assumes the caller confirms the current details when they
        # differ; details_changed tells it that this confirmation is required.
        row["details_changed"] = not row.get("current") and details_changed(
            allowance, row
        )
        row["retry_block_reason"] = retry_block_reason(
            allowance, row, now, use_current_details=True
        )
        row["can_retry"] = row["retry_block_reason"] is None
        row["events"] = [
            log for log in logs if log["scheduled_at"] == row["scheduled_at"]
        ]
        row.pop("retry_snapshot", None)
    return rows


@allowance_api_router.post("/api/v1/allowance/{allowance_id}/retry", status_code=202)
async def api_retry_occurrence(
    allowance_id: str,
    data: PaymentRetryRequest,
    wallet: WalletTypeInfo = Depends(require_admin_key),
):
    from .crud import AllowanceConflictError, db
    from .payment_retry import request_retry

    allowance = await get_allowance(allowance_id)
    if not allowance:
        raise HTTPException(404, "Allowance not found")
    if allowance.wallet != get_wallet_id(wallet):
        raise HTTPException(403, "Not authorized to retry this payment")
    if (
        data.scheduled_at == int(allowance.next_payment_date.timestamp())
        and allowance.retry_after
    ):
        occurrence = {"scheduled_at": data.scheduled_at, "current": True}
    else:
        saved = await db.fetchone(
            f"SELECT * FROM {db.references_schema}payment_history "
            "WHERE allowance_id = :id AND scheduled_at = :due",
            {"id": allowance_id, "due": data.scheduled_at},
        )
        if not saved:
            raise HTTPException(404, "Recorded payment not found")
        occurrence = dict(saved)
    try:
        await request_retry(
            allowance, occurrence, data.revision, data.use_current_details
        )
    except AllowanceConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    return {
        "message": (
            "Payment queued for this skipped occurrence. "
            "The regular schedule is preserved."
            if occurrence.get("outcome") == "skipped"
            else "Retry queued for this payment. The regular schedule is preserved."
        )
    }


@allowance_api_router.post("/api/v1/allowance/{allowance_id}/retry/cancel")
async def api_cancel_retry(
    allowance_id: str,
    data: PaymentRetryCancelRequest,
    wallet: WalletTypeInfo = Depends(require_admin_key),
):
    from .crud import AllowanceConflictError
    from .payment_retry import cancel_retry

    allowance = await get_allowance(allowance_id)
    if not allowance:
        raise HTTPException(404, "Allowance not found")
    if allowance.wallet != get_wallet_id(wallet):
        raise HTTPException(403, "Not authorized to cancel this retry")
    try:
        await cancel_retry(allowance, data.revision, data.scheduled_at)
    except AllowanceConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    now = datetime.now(timezone.utc)
    regular_due = (
        allowance.active
        and allowance.retry_resume_date <= now
        and not (allowance.end_datetime and allowance.end_datetime <= now)
    )
    return {
        "message": "Retry cancelled. Nothing was sent for that payment and the "
        "regular schedule is preserved."
        + (" The regular payment is now due." if regular_due else "")
    }
