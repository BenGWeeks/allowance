import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    StrictBool,
    conint,
    constr,
    field_validator,
    model_validator,
)

# "payment" pays a Lightning address; "sweep" moves a wallet's old balance into
# another wallet of the same LNbits account.
Kind = Literal["payment", "sweep"]
SWEEP_PROTECT_MAX_MINUTES = 7 * 24 * 60


class CreateAllowanceData(BaseModel):
    id: Optional[str] = ""
    name: str
    revision: int = 0
    wallet: Optional[str] = None
    lightning_address: str
    amount: float = 0
    currency: str = "sats"
    start_datetime: datetime
    frequency_type: str
    timezone_name: str = "UTC"
    next_payment_date: datetime
    memo: str
    active: bool = True
    end_datetime: Optional[datetime] = None
    lnurlpay: Optional[str] = None  # Retained for legacy records.
    total: float = 0
    created_at: Optional[datetime] = None
    kind: Kind = "payment"
    sweep_wallet: Optional[str] = None
    sweep_protect_minutes: int = 0

    @field_validator(
        "start_datetime", "next_payment_date", "end_datetime", "created_at"
    )
    @classmethod
    def timestamps_are_utc(cls, value):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    @field_validator("amount")
    @classmethod
    def amount_must_be_positive(cls, v):
        if not math.isfinite(v) or v <= 0:
            raise ValueError("Amount must be greater than 0")
        return v


class Allowance(BaseModel):
    id: str
    name: str
    revision: int = 0
    wallet: Optional[str] = None
    lightning_address: str
    amount: float = 0
    currency: str = "sats"
    start_datetime: datetime
    frequency_type: str
    timezone_name: str = "UTC"
    next_payment_date: datetime
    memo: Optional[str] = ""
    active: bool = True
    end_datetime: Optional[datetime] = None
    lnurlpay: Optional[str] = None  # Retained for legacy records.
    total: Optional[float] = 0
    created_at: Optional[datetime] = None
    kind: Kind = "payment"
    sweep_wallet: Optional[str] = None
    sweep_protect_minutes: int = 0
    pending_payment_hash: Optional[str] = None
    retry_count: int = 0
    retry_after: Optional[datetime] = None
    retry_deadline: Optional[datetime] = None
    retry_resume_date: Optional[datetime] = None
    last_error: Optional[str] = None
    last_error_time: Optional[datetime] = None
    last_success_time: Optional[datetime] = None

    @field_validator(
        "start_datetime",
        "next_payment_date",
        "end_datetime",
        "created_at",
        "last_error_time",
        "last_success_time",
        "retry_after",
        "retry_deadline",
        "retry_resume_date",
    )
    @classmethod
    def timestamps_are_utc(cls, value):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    @field_validator("amount")
    @classmethod
    def amount_must_be_positive(cls, v):
        if not math.isfinite(v) or v <= 0:
            raise ValueError("Amount must be greater than 0")
        return v

    # LNbits 1.7 passes NULL columns as None; keep the "" that payment snapshots expect.
    @field_validator("memo", mode="before")
    @classmethod
    def null_memo_is_empty(cls, value):
        return "" if value is None else value


Frequency = Literal[
    "once", "minutely", "hourly", "daily", "weekly", "monthly", "yearly"
]


class AllowanceUpdateRequest(BaseModel):
    """Only supplied fields are changed; null is reserved for clearing the end date."""

    id: Optional[str] = None
    wallet: Optional[str] = None
    revision: conint(strict=True, ge=0)
    name: Optional[
        constr(strict=True, strip_whitespace=True, min_length=1, max_length=200)
    ] = None
    lightning_address: Optional[
        constr(strict=True, strip_whitespace=True, min_length=1, max_length=2048)
    ] = None
    amount: Optional[float] = None
    currency: Optional[
        constr(strict=True, pattern=r"^(sats|satoshis|[A-Za-z]{3})$")
    ] = None
    memo: Optional[constr(strict=True, max_length=1000)] = None
    active: Optional[StrictBool] = None
    start_datetime: Optional[datetime] = None
    end_datetime: Optional[datetime] = None
    frequency_type: Optional[Frequency] = None
    timezone_name: Optional[constr(strict=True, max_length=100)] = None
    kind: Optional[Kind] = None
    sweep_wallet: Optional[
        constr(strict=True, strip_whitespace=True, min_length=1, max_length=64)
    ] = None
    sweep_protect_minutes: Optional[
        conint(strict=True, ge=0, le=SWEEP_PROTECT_MAX_MINUTES)
    ] = None

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def reject_null_fields(cls, values):
        if isinstance(values, dict):
            for key, value in values.items():
                if value is None and key != "end_datetime":
                    raise ValueError(f"{key} cannot be null")
        return values

    @field_validator("amount", mode="before")
    @classmethod
    def valid_amount(cls, value):
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("amount must be a finite positive number")
        amount = Decimal(str(value))
        if amount > Decimal("99999999.9999") or amount != amount.quantize(
            Decimal("0.0001")
        ):
            raise ValueError("amount must fit 8 integer and 4 decimal places")
        return value

    @field_validator("timezone_name")
    @classmethod
    def valid_timezone(cls, value):
        if value is None:
            return value
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError("Unknown IANA timezone") from exc
        return value

    @field_validator("start_datetime", "end_datetime", mode="before")
    @classmethod
    def iso_datetimes(cls, value):
        if value is not None and not isinstance(value, (str, datetime)):
            raise ValueError("date must be an ISO datetime")
        if isinstance(value, str) and "T" not in value.upper() and " " not in value:
            raise ValueError("date must be an ISO datetime")
        return value

    @field_validator("start_datetime", "end_datetime")
    @classmethod
    def utc_datetimes(cls, value):
        if value is None:
            return value
        return (
            value.replace(tzinfo=timezone.utc)
            if value.tzinfo is None
            else value.astimezone(timezone.utc)
        )


class AllowanceCreateRequest(AllowanceUpdateRequest):
    timezone_name: constr(strict=True, max_length=100) = "UTC"
    revision: Optional[conint(strict=True, ge=0)] = None
    name: constr(strict=True, strip_whitespace=True, min_length=1, max_length=200)
    lightning_address: Optional[
        constr(strict=True, strip_whitespace=True, min_length=1, max_length=2048)
    ] = None
    amount: float
    currency: constr(strict=True, pattern=r"^(sats|satoshis|[A-Za-z]{3})$") = "sats"
    memo: constr(strict=True, max_length=1000) = ""
    active: StrictBool = True
    start_datetime: datetime
    frequency_type: Frequency = "daily"
    kind: Kind = "payment"
    sweep_protect_minutes: conint(strict=True, ge=0, le=SWEEP_PROTECT_MAX_MINUTES) = 0

    @model_validator(mode="after")
    def fields_match_kind(self):
        if self.kind == "sweep":
            if self.lightning_address is not None:
                raise ValueError("A sweep has no Lightning address")
            if not self.sweep_wallet:
                raise ValueError("A sweep needs a destination wallet")
            if self.currency not in ("sats", "satoshis"):
                raise ValueError("A sweep amount is in sats")
        else:
            if not self.lightning_address:
                raise ValueError("lightning_address is required")
            if self.sweep_wallet is not None or self.sweep_protect_minutes:
                raise ValueError("Only a sweep has a destination wallet")
        return self


class PaymentRetryRequest(BaseModel):
    revision: int
    scheduled_at: int
    confirmed: Literal[True]
    # Acknowledges paying with the allowance's current details when they differ
    # from the ones recorded for this occurrence.
    use_current_details: StrictBool = False


class PaymentRetryCancelRequest(BaseModel):
    revision: int
    scheduled_at: int
