"""Publish minimal, permission-checked copies through the Telegram outbox."""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    MetaData,
    String,
    Table,
    Uuid,
    and_,
    exists,
    insert,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (
    AmexCardAccount,
    AmexStatementImport,
    AmexStatementImportItem,
    Documento,
    Empleado,
    ExpenseReport,
    TelegramNotificationOutbox,
)
from .access_control_service import can_access_path
from .amex_expense_service import FINANCE_AMEX_ROLES

logger = logging.getLogger(__name__)

COPY_TYPE = "authorized_informational_copy"
COPY_HEADER = "Copia informativa de SamChat"
SOURCE_EMPLOYEE = UUID("6380f16d-2b89-491c-8457-c5b80c319a0f")
COPY_EMPLOYEES = (
    UUID("d87a03c1-7023-4b25-9867-2e2e8301e2aa"),
    UUID("11bb2f54-363e-49b0-8e12-12e36b51e84a"),
)
DOCUMENT_EVENTS = {
    "workflow_send_approver": ("enviado", "enviado_en", "Solicitud de aprobación"),
    "solicitud_paid_requester": ("pagado", "pagado_en", "Transferencia pagada"),
    "solicitud_paid_approver": ("pagado", "pagado_en", "Transferencia pagada"),
    "finance_pending_payment": (
        "aprobado",
        "aprobado_en",
        "Solicitud pendiente de pago",
    ),
    "finance_odilon_approve": ("aprobado", "aprobado_en", "Solicitud aprobada"),
}
AMEX_EVENT = "amex_reconciliation"
# Owner-run migration. Keep this table outside startup-managed ORM metadata.
copy_context = Table(
    "telegram_informational_copy_context",
    MetaData(),
    Column("outbox_id", Uuid, primary_key=True),
    Column("family", String(40), nullable=False),
    Column("object_id", Uuid, nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("period_start", Date),
)


@dataclass(frozen=True)
class CopyEvent:
    family: str
    object_id: UUID
    occurred_at: datetime
    period_start: date | None = None

    def outbox_id(self, employee_id: UUID) -> UUID:
        # Different original audiences can describe the same transition.
        family = {
            "solicitud_paid_requester": "transfer_paid",
            "solicitud_paid_approver": "transfer_paid",
            "finance_pending_payment": "transfer_approved",
            "finance_odilon_approve": "transfer_approved",
        }.get(self.family, self.family)
        version = self.period_start or utc(self.occurred_at)
        return uuid5(
            NAMESPACE_URL,
            f"samchat:telegram-copy:{family}:{self.object_id}:{version}:{employee_id}",
        )


def utc(value: datetime) -> datetime:
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def activation_time() -> datetime | None:
    raw = os.getenv("SAMCHAT_TELEGRAM_COPIES_START_AT", "").strip()
    if not raw:
        return None
    try:
        start = datetime.fromisoformat(raw)
    except ValueError:
        logger.warning("Telegram informational copies: invalid activation timestamp")
        return None
    if start.tzinfo is None:
        logger.warning("Telegram informational copies: activation requires a timezone")
        return None
    return start


def audit_skip(family: str, reason: str) -> None:
    logger.info(
        "Telegram informational copy skipped: family=%s reason=%s", family, reason
    )


def audit_original_family(family: str, employee_id: UUID | None) -> None:
    if employee_id != SOURCE_EMPLOYEE or activation_time() is None:
        return
    if family in DOCUMENT_EVENTS or family.startswith(
        "amex_reconciliation_validation_authorization_"
    ):
        return
    known = {
        "budget_control_pending",
        "workflow_notification_monitor_alert",
        "workflow_approve_requester",
        "workflow_reject_requester",
        "beneficiary_onboarding_area_review",
        "beneficiary_onboarding_final_review",
        "beneficiary_onboarding_decision",
    }
    audit_skip(family if family in known else "other", "no_scoped_copy_policy")


async def _employee_for_copy(
    session: AsyncSession, employee_id: UUID, expected_chat: int | None = None
) -> Empleado | None:
    if employee_id not in COPY_EMPLOYEES:
        return None
    employee = await session.get(Empleado, employee_id, populate_existing=True)
    if employee is None or not employee.activo:
        return None
    chat = employee.telegram_user_id
    if not chat or chat <= 0 or (expected_chat is not None and chat != expected_chat):
        return None
    shared = await session.scalar(
        select(
            exists().where(
                Empleado.id != employee_id, Empleado.telegram_user_id == chat
            )
        )
    )
    return None if shared else employee


async def _document_text(
    session: AsyncSession, event: CopyEvent, employee: Empleado
) -> str | None:
    from ..routes.user_routes import can_read_document_detail

    state, timestamp_field, label = DOCUMENT_EVENTS[event.family]
    document = await session.get(Documento, event.object_id, populate_existing=True)
    if document is None or document.tipo not in {"SOLICITUD", "INFORME"}:
        return None
    if event.family != "workflow_send_approver" and document.tipo != "SOLICITUD":
        return None
    stamp = getattr(document, timestamp_field)
    if (
        document.estado != state
        or stamp is None
        or utc(stamp) != utc(event.occurred_at)
    ):
        return None
    path = f"/documentos/{event.object_id}"
    if not await can_access_path(session, employee, path, fail_closed=True):
        return None
    if not can_read_document_detail(document, employee):
        return None
    return f"{COPY_HEADER}\n{label}\nhttps://sam.chat{path}"


async def _amex_text(
    session: AsyncSession, event: CopyEvent, employee: Empleado
) -> str | None:
    from .amex_accounting_identity_service import (
        direct_amex_expense_condition,
        effective_direct_sources_available,
    )
    from .amex_direct_common import DirectAccessError, DirectConflict, load_statement
    from .amex_direct_effective_source_service import effective_sources_select

    period = event.period_start
    if period is None or period.day != 1 or period.year == 9999:
        return None
    if (
        employee.rol.strip().lower() not in FINANCE_AMEX_ROLES
        or not await can_access_path(
            session, employee, "/admin/gastos/amex/conciliacion", fail_closed=True
        )
    ):
        return None
    card = await session.get(AmexCardAccount, event.object_id, populate_existing=True)
    if card is None or not card.active:
        return None
    last4 = card.last4 or ""
    if len(last4) != 4 or not last4.isascii() or not last4.isdigit():
        return None
    end = date(period.year + (period.month == 12), period.month % 12 + 1, 1)
    active_charges = (
        ExpenseReport.origen == "amex_batch",
        ExpenseReport.estado_gasto == "activo",
        ExpenseReport.fecha >= datetime.combine(period, datetime.min.time()),
        ExpenseReport.fecha < datetime.combine(end, datetime.min.time()),
    )
    effective = await effective_direct_sources_available(session)
    direct_sources = (
        effective_sources_select() if effective else AmexStatementImportItem.__table__
    )
    direct_charge = exists(
        select(ExpenseReport.id)
        .join(direct_sources, direct_sources.c.imported_expense_id == ExpenseReport.id)
        .where(direct_sources.c.import_id == AmexStatementImport.id, *active_charges)
        .correlate(AmexStatementImport)
    )
    legacy_charge = exists(
        select(ExpenseReport.id)
        .join(
            AmexStatementImportItem,
            AmexStatementImportItem.imported_expense_id == ExpenseReport.id,
        )
        .where(
            AmexStatementImportItem.import_id == AmexStatementImport.id,
            *active_charges,
            ~direct_amex_expense_condition(ExpenseReport, effective_sources=effective),
        )
        .correlate(AmexStatementImport)
    )
    statements = (
        await session.execute(
            select(AmexStatementImport.id, AmexStatementImport.workflow_mode).where(
                AmexStatementImport.card_account_id == event.object_id,
                or_(
                    and_(AmexStatementImport.workflow_mode == "direct", direct_charge),
                    and_(AmexStatementImport.workflow_mode == "legacy", legacy_charge),
                ),
            )
        )
    ).all()
    if not statements:
        return None
    # A legacy table view cannot authorize a protected direct statement.
    for statement_id, mode in statements:
        if mode == "direct":
            try:
                await load_statement(
                    session, cast(UUID, employee.id), statement_id, "ver"
                )
            except (DirectAccessError, DirectConflict):
                return None

    return (
        f"{COPY_HEADER}\nConciliación AMEX validada · {period:%Y-%m}\n"
        f"Tarjeta ••••{last4}"
    )


async def _render(
    session: AsyncSession, event: CopyEvent, employee: Empleado
) -> str | None:
    if event.family in DOCUMENT_EVENTS:
        return await _document_text(session, event, employee)
    if event.family == AMEX_EVENT:
        return await _amex_text(session, event, employee)
    return None


async def rebuild_copy_text(
    session: AsyncSession, entry: TelegramNotificationOutbox
) -> str | None:
    start = activation_time()
    if (
        start is None
        or entry.recipient_empleado_id is None
        or entry.telegram_chat_id is None
    ):
        return None
    row = (
        (
            await session.execute(
                select(copy_context).where(copy_context.c.outbox_id == entry.id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or utc(row["occurred_at"]) < start:
        return None
    event = CopyEvent(
        row["family"], row["object_id"], row["occurred_at"], row["period_start"]
    )
    recipient_id = cast(UUID, entry.recipient_empleado_id)
    if event.outbox_id(recipient_id) != entry.id:
        return None
    employee = await _employee_for_copy(
        session, recipient_id, expected_chat=int(entry.telegram_chat_id)
    )
    return await _render(session, event, employee) if employee is not None else None


async def publish_copies(
    event: CopyEvent,
    source_recipients: Sequence[Empleado],
) -> None:
    """Isolate all copy transactions from the original notification."""
    start = activation_time()
    if start is None or utc(event.occurred_at) < start:
        return
    if not any(
        employee.id == SOURCE_EMPLOYEE and employee.activo and employee.telegram_user_id
        for employee in source_recipients
    ):
        return

    original_employees = {employee.id for employee in source_recipients}
    missing_recipients = [
        employee_id
        for employee_id in COPY_EMPLOYEES
        if employee_id not in original_employees
    ]
    if not missing_recipients:
        return

    from .documento_telegram import get_notification_session_maker
    from .telegram_outbox_service import send_copy_outbox_entry

    try:
        factory = get_notification_session_maker()
    except Exception:
        factory = None
    if factory is None:
        audit_skip(event.family, "outbox_unavailable")
        return
    original_chats = {employee.telegram_user_id for employee in source_recipients}
    for employee_id in missing_recipients:
        try:
            async with factory() as session:
                entry_id = event.outbox_id(employee_id)
                employee = await _employee_for_copy(session, employee_id)
                if employee is None or employee.telegram_user_id in original_chats:
                    audit_skip(event.family, "recipient_identity_or_chat")
                    continue
                if not await _render(session, event, employee):
                    audit_skip(event.family, "object_or_fields_not_authorized")
                    continue
                # Both the outbox and its private context commit together.
                # The primary key serializes concurrent producers of this event.
                created = await session.scalar(
                    pg_insert(TelegramNotificationOutbox)
                    .values(
                        id=entry_id,
                        notification_type=COPY_TYPE,
                        status="pending",
                        recipient_empleado_id=employee_id,
                        telegram_chat_id=employee.telegram_user_id,
                        header_text=COPY_HEADER,
                        created_at=datetime.now(timezone.utc),
                    )
                    .on_conflict_do_nothing(index_elements=["id"])
                    .returning(TelegramNotificationOutbox.id)
                )
                if created is not None:
                    await session.execute(
                        insert(copy_context).values(
                            outbox_id=entry_id,
                            family=event.family,
                            object_id=event.object_id,
                            occurred_at=utc(event.occurred_at),
                            period_start=event.period_start,
                        )
                    )
                await session.commit()
                await send_copy_outbox_entry(session, entry_id)
        except Exception:
            # SQL/HTTP exception details may contain bound fields or credentials.
            logger.warning(
                "Telegram informational copy could not be processed: family=%s",
                event.family,
            )
