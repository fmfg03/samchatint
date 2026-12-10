"""Identity shared by the payroll journal and the two existing import paths."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from calendar import monthrange
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Iterable, cast
from uuid import UUID

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import PayrollCoiImport, PayrollPeriod

ORIGIN = "payroll_coi_fast_track"
CENT = Decimal("0.01")
RESULT_ACCOUNT = re.compile(r"^(5[1-6]00|6[0-9]{3}|7[0-9]{3})(-|$)")
MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)
QUINCENA = re.compile(
    r"\b([12])(?:a|ra|da|er|era)?\.?\s+quincena\s+(?:de\s+)?"
    r"([a-z]+)\s+(?:de\s+)?(\d{4})\b"
)


class PayrollCoiConflict(ValueError):
    """The journal may already exist in another accounting entry point."""


def normalized_label(value: str) -> str:
    plain = "".join(
        char
        for char in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(char)
    )
    return " ".join(plain.split())


def is_payroll_journal(description: str | None) -> bool:
    return bool(
        re.match(
            r"^(?:poliza\s+(?:de\s+)?)?nomina\b", normalized_label(description or "")
        )
    )


def described_period(description: str) -> tuple[int, int, int] | None:
    match = QUINCENA.search(normalized_label(description))
    if not match:
        return None
    half, month, year = match.groups()
    if month not in MONTHS:
        return None
    return int(year), MONTHS.index(month) + 1, int(half)


def period_key(day: date) -> tuple[int, int, int]:
    return day.year, day.month, 1 if day.day <= 15 else 2


def same_payroll_period(period: PayrollPeriod):
    """Recognize the same quincena even if duplicate master rows exist."""
    year, month, half = period_key(cast(date, period.start_date))
    start = date(year, month, 1 if half == 1 else 16)
    end = date(year, month, 15 if half == 1 else monthrange(year, month)[1])
    return and_(
        PayrollPeriod.period_type == period.period_type,
        or_(
            and_(
                PayrollPeriod.fiscal_year == period.fiscal_year,
                PayrollPeriod.period_no == period.period_no,
            ),
            PayrollPeriod.start_date.between(start, end),
        ),
    )


def sha256_json(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def money(value: Decimal | float | None) -> Decimal:
    amount = Decimal(str(value)) if value is not None else Decimal(0)
    if not amount.is_finite():
        raise ValueError("El importe de la póliza debe ser finito.")
    return amount.quantize(CENT)


def movement_digest(
    rows: Iterable[tuple[str, str, Decimal | float | None, Decimal | float | None]],
) -> str:
    return sha256_json(
        sorted(
            (
                account.strip(),
                normalized_label(concept),
                str(money(debit)),
                str(money(credit)),
            )
            for account, concept, debit, credit in rows
        )
    )


def legacy_movement_digest(
    rows: Iterable[tuple[str, str, Decimal | float | None, Decimal | float | None]],
) -> str | None:
    """Fingerprint comparable journals without changing the legacy parser."""
    try:
        return movement_digest(rows)
    except (InvalidOperation, ValueError):
        return None


async def payroll_identity_lock(session: AsyncSession) -> None:
    """Serialize journal registration across the three entry points."""
    await session.execute(text("SELECT pg_advisory_xact_lock(1379907, 20261210)"))


async def fast_track_schema_exists(session: AsyncSession) -> bool:
    return bool(await session.scalar(text("SELECT to_regclass('payroll_coi_imports')")))


async def guard_native_payroll_posting(
    session: AsyncSession, *, period_id: UUID, employer_ids: set[UUID], complete: bool
) -> None:
    """Protect already registered fast-track journals when native payroll posts."""
    if not await fast_track_schema_exists(session):
        return
    await payroll_identity_lock(session)
    period = await session.get(PayrollPeriod, period_id)
    if period is None or period.period_type != "biweekly":
        return
    condition = (
        select(PayrollCoiImport.employer_id)
        .join(PayrollPeriod, PayrollCoiImport.period_id == PayrollPeriod.id)
        .where(same_payroll_period(period))
    )
    if complete:
        condition = condition.where(PayrollCoiImport.employer_id.in_(employer_ids))
    if await session.scalar(condition.limit(1)):
        raise PayrollCoiConflict(
            "La quincena ya tiene una póliza de Nómina → Pólizas COI. "
            "Revisa su recibo antes de volver a contabilizar."
        )


async def guard_legacy_coi_posting(
    session: AsyncSession,
    *,
    candidates: Iterable[tuple[str, str, date | None, str | None]],
    file_sha256: str,
) -> None:
    """Keep the generic COI importer from registering the fast-track source twice."""
    candidates = tuple(candidates)
    if not candidates or not await fast_track_schema_exists(session):
        return
    await payroll_identity_lock(session)
    entries = (
        await session.execute(
            select(PayrollCoiImport, PayrollPeriod).join(
                PayrollPeriod, PayrollCoiImport.period_id == PayrollPeriod.id
            )
        )
    ).all()
    for description, folio, accounting_date, digest in candidates:
        described = described_period(description)
        payroll_title = is_payroll_journal(description)
        for batch, period in entries:
            known_period = period_key(period.start_date)
            known_folio = folio and (
                folio == batch.reference
                or (payroll_title and folio == batch.source_folio)
            )
            same_period = payroll_title and (
                described == known_period
                or (
                    described is None
                    and accounting_date is not None
                    and period_key(accounting_date) == known_period
                )
            )
            same_document = file_sha256 == batch.file_sha256 or (
                digest in {batch.content_sha256, batch.posted_sha256}
                and (described is None or described == known_period)
            )
            if known_folio or same_period or same_document:
                raise PayrollCoiConflict(
                    "La carga COI coincide con una póliza de Nómina → Pólizas COI. "
                    "Revisa el recibo para evitar duplicar la contabilización."
                )
