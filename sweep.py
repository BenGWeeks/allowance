"""Sweep a wallet's old balance into another wallet of the same LNbits account.

A sweep pays an internal invoice created on the destination wallet, so no HTTP
request, Lightning address or routing fee is involved. Only sats that were in the
source wallet before the occurrence's scheduled time (less the protect window)
are moved, so a top-up that arrives at or after that time is never swept.
"""

from datetime import datetime, timedelta, timezone
from typing import Literal

from lnbits.core.crud import get_payments, get_standalone_payment, get_wallet
from lnbits.core.models import Wallet
from lnbits.core.services import create_invoice, fee_reserve_total, pay_invoice
from loguru import logger

from .crud import (
    claim_payment,
    get_allowance,
    record_payment_log,
    release_unsent_claim,
    update_allowance_error,
    update_allowance_success,
)
from .models import Allowance

SWEEP_DESTINATION_ERROR = "The destination must be another wallet of the same account"
# Internal invoices only exist inside LNbits; a short expiry clears unpaid ones
# left by failed attempts.
SWEEP_INVOICE_EXPIRY = 600
# An invoice can be created before the scheduled time and settled after it, so
# incoming payments are read from well before the protect window.
INCOMING_LOOKBACK = timedelta(hours=24)
# LNbits' own page maximum. One query, no offset paging: pages over a sort with
# ties can skip rows, and a skipped receipt would be swept.
INCOMING_LIMIT = 1000
# A claim with no outgoing payment is only treated as unsent once it is older
# than one scheduler poll, so an attempt still paying in another LNbits process
# keeps its claim. Attempts in this process are tracked exactly in _in_flight.
STALE_CLAIM = timedelta(seconds=60)
_in_flight: dict[str, int] = {}

SweepResult = bool | Literal["empty"] | None


class SweepDestinationError(ValueError):
    def __init__(self):
        super().__init__(SWEEP_DESTINATION_ERROR)


async def validate_sweep_wallets(source_id: str | None, destination_id: str | None):
    """Both wallets exist, are plain wallets and belong to the source's user.

    Every failure raises the same error, so the check is not an oracle for
    wallet ids. The owner is taken from the source wallet, never from the caller.
    """
    if not source_id or not destination_id or source_id == destination_id:
        raise SweepDestinationError()
    source = _plain_wallet(await get_wallet(source_id))
    destination = _plain_wallet(await get_wallet(destination_id))
    if source.user != destination.user:
        raise SweepDestinationError()
    return source, destination


def _plain_wallet(wallet: Wallet | None) -> Wallet:
    # Shared, fiat and on-chain wallets are refused.
    if wallet is None or wallet.deleted or not wallet.is_lightning_wallet:
        raise SweepDestinationError()
    return wallet


def _utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def sweepable_sats(
    allowance: Allowance, balance_msat: int, incoming, fee=fee_reserve_total
) -> tuple[int, bool]:
    """Return (sats to sweep, whether the cap applied).

    Sats received at or after the protect time stay in the wallet, judged by the
    later of the payment's creation and settlement times.
    """
    protect_from = allowance.next_payment_date - timedelta(
        minutes=allowance.sweep_protect_minutes
    )
    new_msat = sum(
        payment.amount
        for payment in incoming
        if payment.amount > 0
        and payment.success
        and max(_utc(payment.time), _utc(payment.updated_at)) >= protect_from
    )
    old_msat = balance_msat - new_msat
    if old_msat < 1000:
        return 0, False
    cap = int(allowance.amount)
    sats = min(cap, old_msat // 1000)
    capped = old_msat // 1000 > cap
    # Leave room for any service fee LNbits charges on internal payments.
    low, high = 0, sats
    while low < high:
        middle = (low + high + 1) // 2
        if middle * 1000 + fee(middle * 1000, internal=True) <= old_msat:
            low = middle
        else:
            high = middle - 1
    return low, capped


async def recent_incoming(wallet_id: str, since: datetime) -> list:
    """Successful incoming payments since a time, in one query.

    LNbits returns 10 payments unless a limit is given. A full page may hide
    receipts, and undercounting them could sweep new sats: refuse instead.
    """
    payments = await get_payments(
        wallet_id=wallet_id,
        incoming=True,
        complete=True,
        since=int(since.timestamp()),
        limit=INCOMING_LIMIT,
    )
    if len(payments) >= INCOMING_LIMIT:
        raise ValueError("Too many recent incoming payments to sweep safely")
    return payments


def sweep_extra(allowance: Allowance) -> dict:
    return {
        "tag": "allowance",
        "allowance_id": allowance.id,
        "allowance_name": allowance.name,
        "sweep": True,
        "scheduled": True,
        "scheduled_at": int(allowance.next_payment_date.timestamp()),
    }


def sweep_diagnostic(stage: str, error: Exception) -> tuple[str, str]:
    from .tasks import payment_diagnostic

    if isinstance(error, SweepDestinationError):
        return "sweep_destination_invalid", SWEEP_DESTINATION_ERROR + "."
    return payment_diagnostic(stage, error)


async def resolve_sweep_claim(
    allowance: Allowance, *, attempt_finished: bool = False, refresh: bool = False
) -> bool | None:
    """Settle a claimed sweep without paying again.

    An internal payment is written as successful in one step, so no outgoing
    record on the source wallet means nothing was sent: the claim is released and
    the occurrence retried with a fresh balance and invoice. An outgoing record
    of this occurrence is reconciled as for any payment.
    """
    from .tasks import owns_payment, reconcile_payment, retry_unsent_payment

    payment_hash = allowance.pending_payment_hash
    if not payment_hash:
        return None
    if not attempt_finished and _in_flight.get(allowance.id):
        # This process is still paying it; however long that takes, never pay twice.
        return None
    try:
        outgoing = await get_standalone_payment(
            payment_hash, wallet_id=allowance.wallet
        )
        if outgoing is None and not attempt_finished:
            invoice = await get_standalone_payment(payment_hash, incoming=True)
            if invoice is not None:
                created = max(_utc(invoice.time), _utc(invoice.created_at))
                if datetime.now(timezone.utc) - created < STALE_CLAIM:
                    return None
    except Exception:
        logger.warning("Could not inspect allowance sweep status")
        return None
    if outgoing is None:
        result = await retry_unsent_payment(allowance)
        if result is False and await release_unsent_claim(allowance):
            # Out of retry time and nothing was sent: record the failure without
            # the unpaid invoice's hash, so it can still be retried by hand.
            allowance.pending_payment_hash = None
        return result
    if owns_payment(allowance, outgoing):
        return await reconcile_payment(allowance, refresh=refresh)
    await update_allowance_error(
        allowance,
        "Payment outcome is unknown. Check status before retrying.",
        int(datetime.now(timezone.utc).timestamp()),
        stage="payment_submission",
        code="outcome_unknown",
    )
    return None


async def execute_sweep(allowance: Allowance) -> SweepResult:
    """
    Return True when swept, "empty" when there was nothing to sweep, False for a
    terminal failure and None while pending or retrying.
    """
    from .tasks import due_attempt

    ready, result = await due_attempt(
        allowance, get_allowance, pending=resolve_sweep_claim
    )
    if not ready:
        return result
    _in_flight[allowance.id] = _in_flight.get(allowance.id, 0) + 1
    try:
        return await _attempt_sweep(allowance)
    finally:
        _in_flight[allowance.id] -= 1
        if not _in_flight[allowance.id]:
            del _in_flight[allowance.id]


async def _attempt_sweep(allowance: Allowance) -> SweepResult:
    from .tasks import owns_payment, retry_unsent_payment

    stage = "sweep_destination"
    try:
        source, destination = await validate_sweep_wallets(
            allowance.wallet, allowance.sweep_wallet
        )

        stage = "sweep_balance"
        protect_from = allowance.next_payment_date - timedelta(
            minutes=allowance.sweep_protect_minutes
        )
        incoming = await recent_incoming(source.id, protect_from - INCOMING_LOOKBACK)
        sats, capped = sweepable_sats(
            allowance, source.balance_msat, incoming, fee_reserve_total
        )
        if sats < 1:
            return "empty"

        stage = "sweep_invoice"
        memo = allowance.memo or allowance.name
        invoice = await create_invoice(
            wallet_id=destination.id,
            amount=sats,
            currency="sat",
            memo=memo,
            expiry=SWEEP_INVOICE_EXPIRY,
            internal=True,
            extra=sweep_extra(allowance),
        )
        if invoice.amount != sats * 1000:
            raise ValueError("Invoice amount does not match the requested amount")
        if not await claim_payment(allowance, invoice.payment_hash):
            return None
        allowance.pending_payment_hash = invoice.payment_hash

        stage = "payment_submission"
        payment = await pay_invoice(
            wallet_id=source.id,
            payment_request=invoice.bolt11,
            max_sat=sats,
            description=memo,
            tag="allowance",
            extra=sweep_extra(allowance),
        )
        if not owns_payment(allowance, payment):
            raise ValueError("Invoice belongs to a different payment attempt")
        if not payment.success:
            # Internal payments settle at once; anything else is checked later.
            return await resolve_sweep_claim(allowance, attempt_finished=True)
        await update_allowance_success(
            allowance, int(datetime.now(timezone.utc).timestamp())
        )
        if capped:
            await record_payment_log(
                allowance,
                "sweep",
                "sweep_capped",
                f"Sweep capped at {sats} sats; the rest stays in the wallet.",
            )
        await record_payment_log(
            allowance,
            "sweep",
            "swept",
            f"Swept {sats} sats to wallet {destination.name}.",
        )
        return True

    except Exception as exc:
        code, message = sweep_diagnostic(stage, exc)
        logger.warning("Allowance sweep attempt failed: stage={} code={}", stage, code)
        await update_allowance_error(
            allowance,
            message,
            int(datetime.now(timezone.utc).timestamp()),
            stage=stage,
            code=code,
        )
        if allowance.pending_payment_hash:
            return await resolve_sweep_claim(allowance, attempt_finished=True)
        return await retry_unsent_payment(allowance)
