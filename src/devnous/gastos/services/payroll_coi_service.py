"""Approved payroll accounting receipts for the Sports COI pilot."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import cast
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from ..models import (
    AccountingAuditLog,
    AccountingClosePeriod,
    AccountingImportRun,
    AccountingPoliza,
    AccountingPolizaLine,
    CuentaContable,
    Empleado,
    PayrollCoiImport,
    PayrollEmployer,
    PayrollPeriod,
)
from .access_control_service import (
    AccessControlLookupError,
    can_access_tool,
    explicit_tool_decision,
)
from .payroll_coi_identity import (
    ORIGIN,
    RESULT_ACCOUNT,
    PayrollCoiConflict,
    described_period,
    is_payroll_journal,
    legacy_movement_digest,
    money,
    movement_digest,
    normalized_label,
    payroll_identity_lock,
    period_key,
    same_payroll_period,
    sha256_json,
)
from .payroll_coi_workbook import (
    PayrollCoiWorkbook,
    PayrollCoiWorkbookLine,
    parse_payroll_coi_workbook,
    render_payroll_coi_workbook,
)

OPEN_PAYROLL_STATUSES = frozenset({"draft", "open", "calculated"})


class PayrollCoiAccessError(PermissionError):
    """The pilot's employer or stage authority was not available."""


@dataclass(frozen=True)
class SportsScope:
    employer_id: UUID
    preview: frozenset[UUID]
    accounting: frozenset[UUID]
    budget: frozenset[UUID]


@dataclass(frozen=True)
class AccountingPreviewRow:
    line: PayrollCoiWorkbookLine
    destination_code: str
    destination_name: str | None
    destination_id: UUID | None
    is_result: bool


@dataclass(frozen=True)
class AccountingPreview:
    digest: str
    rows: tuple[AccountingPreviewRow, ...]
    warnings: tuple[str, ...]
    blockers: tuple[str, ...]
    action: str
    debit: Decimal
    credit: Decimal
    result_total: Decimal
    source: PayrollCoiWorkbook
    period: PayrollPeriod
    employer: PayrollEmployer
    file_sha256: str
    content_sha256: str
    posted_sha256: str
    existing_id: UUID | None

    @property
    def description(self) -> str:
        return self.source.description

    @property
    def source_folio(self) -> str | None:
        return self.source.source_folio

    @property
    def declared_count(self) -> int | None:
        return self.source.declared_count


@dataclass(frozen=True)
class BatchLine:
    id: UUID
    row_number: int
    source_code: str
    destination_code: str
    concept: str
    movement_no: str | None
    debit: Decimal
    credit: Decimal
    is_result: bool


@dataclass(frozen=True)
class BatchView:
    id: UUID
    reference: str
    company_name: str
    policy_date: date
    period_label: str
    debit: Decimal
    credit: Decimal
    result_total: Decimal
    lines: tuple[BatchLine, ...]
    description: str
    source_folio: str | None
    review_note: str


@dataclass(frozen=True)
class BatchSummary:
    id: UUID
    reference: str
    policy_date: date


def _sports_scope() -> SportsScope | None:
    configured = os.environ.get("PAYROLL_COI_SPORTS_SCOPE", "").strip()
    if not configured:
        return None
    try:
        data = json.loads(configured)
        stages = {}
        for stage in ("preview", "accounting", "budget"):
            ids = data[stage + "_actor_ids"]
            if not isinstance(ids, list):
                raise ValueError
            stages[stage] = frozenset(UUID(value) for value in ids)
        return SportsScope(employer_id=UUID(data["employer_id"]), **stages)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise PayrollCoiAccessError(
            "El alcance de Nómina COI requiere configuración válida."
        ) from exc


async def require_payroll_coi_actor(
    session: AsyncSession,
    *,
    actor: Empleado,
    action: str,
    employer_id: UUID | None = None,
    lock: bool = False,
) -> PayrollEmployer:
    scope = _sports_scope()
    if scope is None or (employer_id is not None and employer_id != scope.employer_id):
        raise PayrollCoiAccessError("Empresa fuera del alcance de Nómina COI.")
    actors = {
        "read": scope.preview | scope.accounting | scope.budget,
        "preview": scope.preview | scope.accounting,
        "accounting": scope.accounting,
        "budget": scope.budget,
    }
    actor_id = getattr(actor, "id", None)
    if actor_id not in actors[action]:
        raise PayrollCoiAccessError(
            "Tu sesión no tiene acceso a esta operación de Nómina COI."
        )
    query = select(Empleado).where(Empleado.id == actor_id, Empleado.activo.is_(True))
    if lock:
        query = query.with_for_update(read=True)
    current = await session.scalar(query.execution_options(populate_existing=True))
    tool_action = "ver" if action in {"read", "preview"} else "editar"
    try:
        allowed = current is not None and (
            await explicit_tool_decision(session, current, "admin.nomina", "ver")
            is not False
            and await explicit_tool_decision(
                session, current, "admin.nomina", tool_action
            )
            is not False
            and await can_access_tool(session, current, "admin.nomina", tool_action)
        )
    except AccessControlLookupError as exc:
        raise PayrollCoiAccessError(
            "No fue posible verificar tu acceso a Nómina."
        ) from exc
    if not allowed:
        raise PayrollCoiAccessError(
            "La cuenta activa necesita el permiso vigente de Nómina."
        )
    employer_query = select(PayrollEmployer).where(
        PayrollEmployer.id == scope.employer_id, PayrollEmployer.active.is_(True)
    )
    if lock:
        employer_query = employer_query.with_for_update(read=True)
    employer = await session.scalar(employer_query)
    if employer is None:
        raise PayrollCoiAccessError(
            "El patrón configurado para Nómina COI está inactivo."
        )
    return employer


async def configured_employer(
    session: AsyncSession, *, actor: Empleado
) -> PayrollEmployer | None:
    if _sports_scope() is None:
        return None
    return await require_payroll_coi_actor(session, actor=actor, action="read")


async def ensure_no_parallel_journal(
    session: AsyncSession,
    *,
    period: PayrollPeriod,
    employer_id: UUID,
    source_description: str,
    source_folio: str | None,
    content_digests: tuple[str, ...] = (),
    file_sha256: str | None = None,
    movement_count: int | None = None,
) -> None:
    """Check earlier journal sources where identity evidence may be incomplete."""
    native_folios = [
        f"NOM-{year}-{number}"
        for year, number in (
            await session.execute(
                select(PayrollPeriod.fiscal_year, PayrollPeriod.period_no).where(
                    same_payroll_period(period)
                )
            )
        ).all()
    ]
    legacy_evidence: list[ColumnElement[bool]] = [
        AccountingPoliza.concepto.ilike("%nomina%"),
        AccountingPoliza.concepto.ilike("%nómina%"),
    ]
    if file_sha256:
        legacy_evidence.append(AccountingImportRun.source_sha256 == file_sha256)
    if movement_count is not None:
        legacy_evidence.append(AccountingPoliza.line_count_actual == movement_count)
    candidates = (
        await session.execute(
            select(
                AccountingPoliza,
                AccountingImportRun.summary_json,
                AccountingImportRun.source_sha256,
            )
            .outerjoin(
                AccountingImportRun,
                AccountingImportRun.id == AccountingPoliza.import_run_id,
            )
            .where(
                or_(
                    (AccountingPoliza.origen == "payroll")
                    & AccountingPoliza.numero_poliza.in_(native_folios),
                    (AccountingPoliza.origen == "coi_xlsx") & or_(*legacy_evidence),
                )
            )
        )
    ).all()
    key = period_key(cast(date, period.start_date))
    if any(
        file_sha256 and file_sha256 == prior_file for _, _, prior_file in candidates
    ):
        raise PayrollCoiConflict(
            "El mismo Excel ya se registró en otra carga contable."
        )
    comparable_ids = [
        policy.id
        for policy, _, _ in candidates
        if content_digests
        and policy.origen == "coi_xlsx"
        and policy.line_count_actual == movement_count
        and described_period(policy.concepto) in {None, key}
        and (
            policy.fecha_poliza is None or period_key(policy.fecha_poliza.date()) == key
        )
    ]
    by_journal = defaultdict(list)
    if comparable_ids:
        for policy_id, account, concept, debit, credit in (
            await session.execute(
                select(
                    AccountingPolizaLine.poliza_id,
                    AccountingPolizaLine.cuenta_codigo,
                    AccountingPolizaLine.concepto,
                    AccountingPolizaLine.debe,
                    AccountingPolizaLine.haber,
                ).where(AccountingPolizaLine.poliza_id.in_(comparable_ids))
            )
        ).all():
            by_journal[policy_id].append((account, concept or "", debit, credit))
    if any(
        legacy_movement_digest(lines) in content_digests
        for lines in by_journal.values()
        if len(lines) == movement_count
    ):
        raise PayrollCoiConflict(
            "Los movimientos ya figuran en una póliza de la carga general COI."
        )
    for poliza, summary, _ in candidates:
        if poliza.origen == "payroll":
            summary = summary or {}
            same_entity = str(employer_id) in (
                summary.get("payroll_employer_ids") or ()
            )
            if same_entity or summary.get("payroll_employers_complete") is not True:
                raise PayrollCoiConflict(
                    "La quincena ya tiene una póliza de prenómina "
                    "o de ámbito sin identificar. "
                    "Contabilidad debe conciliar la póliza existente."
                )
            continue
        description = poliza.concepto
        if not is_payroll_journal(description):
            continue
        referenced_period = described_period(description)
        same_period = referenced_period == key or (
            referenced_period is None
            and poliza.fecha_poliza is not None
            and period.start_date <= poliza.fecha_poliza.date() <= period.end_date
        )
        same_reference = bool(source_folio and poliza.numero_poliza == source_folio)
        same_label = normalized_label(description) == normalized_label(
            source_description
        )
        if (
            same_period
            or same_reference
            or (same_label and poliza.fecha_poliza is None)
        ):
            raise PayrollCoiConflict(
                "Existe una póliza de nómina candidata en la carga general COI. "
                "Contabilidad debe conciliar el registro previo antes de continuar."
            )


def _review_note(review_note: str) -> str:
    review_note = review_note.strip()
    if len(review_note) > 1000:
        raise ValueError("El motivo de revisión admite hasta 1,000 caracteres.")
    return review_note


async def _build_preview(
    session: AsyncSession,
    *,
    actor: Empleado,
    employer_id: UUID,
    period_id: UUID,
    policy_date: date,
    contents: bytes,
    corrections: dict[int, str],
    review_note: str,
    confirming: bool,
) -> AccountingPreview:
    employer = await require_payroll_coi_actor(
        session,
        actor=actor,
        action="accounting" if confirming else "preview",
        employer_id=employer_id,
        lock=confirming,
    )
    source = parse_payroll_coi_workbook(contents)
    if not is_payroll_journal(source.description):
        raise ValueError("El encabezado debe identificar una póliza de nómina.")
    query = select(PayrollPeriod).where(PayrollPeriod.id == period_id)
    if confirming:
        query = query.with_for_update()
    period = await session.scalar(query.execution_options(populate_existing=True))
    if period is None or period.period_type != "biweekly":
        raise ValueError("Selecciona una quincena existente.")
    known_period = described_period(source.description)
    if known_period and known_period != period_key(cast(date, period.start_date)):
        raise ValueError("La quincena del encabezado difiere del periodo seleccionado.")
    if policy_date.year != period.fiscal_year:
        raise ValueError("La fecha contable debe estar en el ejercicio de la quincena.")

    review_note = _review_note(review_note)
    if corrections.keys() - {line.row_number for line in source.lines}:
        raise ValueError("La corrección se refiere a un renglón inexistente.")
    codes = {
        line.row_number: corrections.get(line.row_number, line.account_code).strip()
        for line in source.lines
    }
    account_query = (
        select(CuentaContable)
        .where(
            CuentaContable.codigo.in_(set(codes.values())),
            CuentaContable.activo.is_(True),
        )
        .order_by(CuentaContable.id)
    )
    if confirming:
        account_query = account_query.with_for_update(read=True)
    accounts = {
        str(account.codigo): account
        for account in (
            await session.scalars(
                account_query.execution_options(populate_existing=True)
            )
        ).all()
    }
    rows = tuple(
        AccountingPreviewRow(
            line=line,
            destination_code=codes[line.row_number],
            destination_name=str(account.nombre) if account else None,
            destination_id=cast(UUID, account.id) if account else None,
            is_result=bool(account and RESULT_ACCOUNT.match(str(account.codigo))),
        )
        for line in source.lines
        for account in [accounts.get(codes[line.row_number])]
    )
    file_hash = hashlib.sha256(contents).hexdigest()
    content_hash = movement_digest(
        (line.account_code, line.concept, line.debit, line.credit)
        for line in source.lines
    )
    posted_hash = movement_digest(
        (row.destination_code, row.line.concept, row.line.debit, row.line.credit)
        for row in rows
    )
    existing = await session.scalar(
        select(PayrollCoiImport)
        .join(PayrollPeriod, PayrollCoiImport.period_id == PayrollPeriod.id)
        .where(
            PayrollCoiImport.employer_id == employer_id,
            same_payroll_period(period),
        )
        .order_by(PayrollCoiImport.created_at)
        .limit(1)
    )
    blockers: list[str] = []
    warnings = list(source.warnings)
    if not known_period:
        warnings.append("El encabezado no identifica la quincena de forma inequívoca.")
    has_reclassifications = any(
        row.destination_code != row.line.account_code for row in rows
    )
    if has_reclassifications:
        warnings.append("Hay ajustes de cuenta seleccionados por Contabilidad.")
    if existing is not None:
        action = "replay"
        if (
            existing.content_sha256 != content_hash
            or existing.posted_sha256 != posted_hash
            or existing.policy_date != policy_date
        ):
            blockers.append(
                "Ya existe una póliza distinta para este patrón y quincena."
            )
    else:
        action = "create"
        used_file = await session.scalar(
            select(PayrollCoiImport.id)
            .where(
                PayrollCoiImport.employer_id == employer_id,
                PayrollCoiImport.file_sha256 == file_hash,
            )
            .limit(1)
        )
        if used_file:
            blockers.append("Este Excel ya está registrado en otra quincena.")
        if period.status not in OPEN_PAYROLL_STATUSES:
            blockers.append("La quincena está cerrada o contabilizada.")
        closing_query = select(AccountingClosePeriod.status).where(
            AccountingClosePeriod.fiscal_year == policy_date.year,
            AccountingClosePeriod.fiscal_month == policy_date.month,
        )
        if confirming:
            closing_query = closing_query.with_for_update(read=True)
        if await session.scalar(closing_query) != "open":
            blockers.append(
                "La fecha necesita un periodo contable configurado y abierto."
            )
        try:
            await ensure_no_parallel_journal(
                session,
                period=period,
                employer_id=employer_id,
                source_description=source.description,
                source_folio=source.source_folio,
                content_digests=(content_hash, posted_hash),
                file_sha256=file_hash,
                movement_count=len(source.lines),
            )
        except PayrollCoiConflict as exc:
            blockers.append(str(exc))
        missing = sorted(
            {
                row.destination_code or "(vacío)"
                for row in rows
                if not row.destination_id
            }
        )
        if missing:
            blockers.append("Cuentas activas faltantes: " + ", ".join(missing))
        if warnings and not review_note:
            blockers.append(
                "Documenta la revisión de las observaciones para confirmar."
            )
        elif review_note:
            numbers = set(re.findall(r"\b\d+\b", review_note))
            if (
                source.declared_count != len(source.lines)
                and str(len(source.lines)) not in numbers
            ):
                blockers.append("Documenta el conteo real de partidas en el motivo.")
            for warning in source.warnings:
                mismatch = re.match(r"Renglón (\d+):", warning)
                corrected = mismatch and any(
                    row.line.row_number == int(mismatch[1])
                    and row.destination_code != row.line.account_code
                    for row in rows
                )
                if mismatch and not corrected and mismatch[1] not in numbers:
                    blockers.append(
                        f"Documenta la cuenta revisada del renglón {mismatch[1]}."
                    )
    debit = sum((row.line.debit for row in rows), Decimal("0.00"))
    credit = sum((row.line.credit for row in rows), Decimal("0.00"))
    result_total = sum(
        (row.line.debit - row.line.credit for row in rows if row.is_result),
        Decimal("0.00"),
    )
    digest = sha256_json(
        {
            "version": 1,
            "actor": str(actor.id),
            "employer": str(employer_id),
            "period": str(period_id),
            "date": policy_date.isoformat(),
            "file": file_hash,
            "source": content_hash,
            "posted": posted_hash,
            "review": review_note,
            "sources": [
                (row.line.row_number, str(row.destination_id), row.destination_name)
                for row in rows
            ],
            "warnings": warnings,
            "blockers": blockers,
            "status": period.status if not existing else "confirmed",
            "existing": str(existing.id) if existing else None,
        }
    )
    return AccountingPreview(
        digest=digest,
        rows=rows,
        warnings=tuple(warnings),
        blockers=tuple(blockers),
        action="blocked" if blockers else action,
        debit=debit,
        credit=credit,
        result_total=result_total,
        source=source,
        period=period,
        employer=employer,
        file_sha256=file_hash,
        content_sha256=content_hash,
        posted_sha256=posted_hash,
        existing_id=cast(UUID, existing.id) if existing else None,
    )


async def preview_accounting(
    session: AsyncSession,
    *,
    actor: Empleado,
    employer_id: UUID,
    period_id: UUID,
    policy_date: date,
    contents: bytes,
    corrections: dict[int, str],
    review_note: str,
) -> AccountingPreview:
    return await _build_preview(
        session,
        actor=actor,
        employer_id=employer_id,
        period_id=period_id,
        policy_date=policy_date,
        contents=contents,
        corrections=corrections,
        review_note=review_note,
        confirming=False,
    )


async def confirm_accounting(
    session: AsyncSession,
    *,
    actor: Empleado,
    employer_id: UUID,
    period_id: UUID,
    policy_date: date,
    contents: bytes,
    corrections: dict[int, str],
    review_note: str,
    expected_digest: str,
) -> BatchView:
    try:
        await payroll_identity_lock(session)
        plan = await _build_preview(
            session,
            actor=actor,
            employer_id=employer_id,
            period_id=period_id,
            policy_date=policy_date,
            contents=contents,
            corrections=corrections,
            review_note=review_note,
            confirming=True,
        )
        if plan.blockers:
            raise PayrollCoiConflict(" ".join(plan.blockers))
        if plan.existing_id:
            view = await get_batch(session, actor=actor, batch_id=plan.existing_id)
            if view is None:
                raise PayrollCoiConflict("La póliza registrada requiere conciliación.")
            await session.rollback()
            return view
        if not hmac.compare_digest(plan.digest, expected_digest):
            raise PayrollCoiConflict("Cambió la revisión. Genera otra vista previa.")
        batch_id = await _record_policy(
            session,
            actor=actor,
            plan=plan,
            policy_date=policy_date,
            review_note=_review_note(review_note),
        )
        view = await get_batch(session, actor=actor, batch_id=batch_id)
        if view is None:
            raise PayrollCoiConflict(
                "La póliza requiere conciliación antes de confirmarse."
            )
        await session.commit()
        return view
    except Exception:
        await session.rollback()
        raise


async def _record_policy(
    session: AsyncSession,
    *,
    actor: Empleado,
    plan: AccountingPreview,
    policy_date: date,
    review_note: str,
) -> UUID:
    batch_id, run_id, poliza_id = uuid4(), uuid4(), uuid4()
    reference = f"NOMCOI-{batch_id.hex}"
    source = plan.source
    source_file = f"nomina_coi:{batch_id}"
    session.add(
        AccountingImportRun(
            id=run_id,
            source_type=ORIGIN,
            filename=source_file,
            source_sha256=plan.file_sha256,
            mode="apply",
            status="completed",
            started_by_empleado_id=actor.id,
            finished_at=datetime.now(UTC).replace(tzinfo=None),
            summary_json={
                "employer_id": str(plan.employer.id),
                "period_id": str(plan.period.id),
                "batch_id": str(batch_id),
                "line_count": len(source.lines),
            },
        )
    )
    await session.flush()
    session.add(
        AccountingPoliza(
            id=poliza_id,
            import_run_id=run_id,
            source_file=source_file,
            source_sheet=source.source_sheet,
            source_row_start=source.header_row_number,
            tipo_poliza=source.policy_type,
            numero_poliza=reference,
            fecha_poliza=datetime.combine(policy_date, time.min),
            concepto=source.description,
            concepto_resumen=source.description,
            line_count_declared=source.declared_count,
            line_count_actual=len(source.lines),
            origen=ORIGIN,
        )
    )
    await session.flush()
    session.add_all(
        AccountingPolizaLine(
            id=uuid4(),
            poliza_id=poliza_id,
            line_no=index,
            cuenta_codigo=row.destination_code,
            cuenta_contable_id=row.destination_id,
            concepto=row.line.concept,
            movimiento_no=row.line.movement_no,
            debe=float(row.line.debit),
            haber=float(row.line.credit),
            raw_row_json={
                "source_row": row.line.row_number,
                "source_account": row.line.account_code,
                "debit": str(row.line.debit),
                "credit": str(row.line.credit),
                "reviewed_reclassification": row.destination_code
                != row.line.account_code,
            },
        )
        for index, row in enumerate(plan.rows, 1)
    )
    session.add(
        PayrollCoiImport(
            id=batch_id,
            employer_id=plan.employer.id,
            period_id=plan.period.id,
            poliza_id=poliza_id,
            policy_date=policy_date,
            confirmed_by_employee_id=actor.id,
            file_sha256=plan.file_sha256,
            content_sha256=plan.content_sha256,
            posted_sha256=plan.posted_sha256,
            reference=reference,
            source_folio=source.source_folio,
            confirmed_description=source.description,
            review_note=review_note,
            debit=plan.debit,
            credit=plan.credit,
            result_total=plan.result_total,
        )
    )
    session.add(
        AccountingAuditLog(
            empleado_id=actor.id,
            poliza_id=poliza_id,
            entity_type="poliza",
            action="payroll_coi_confirmed",
            after_state={"reference": reference, "batch_id": str(batch_id)},
            details={
                "warnings": list(plan.warnings),
                "review": review_note,
                "file_sha256": plan.file_sha256,
                "posted_sha256": plan.posted_sha256,
            },
        )
    )
    await session.flush()
    return batch_id


async def list_recent_batches(
    session: AsyncSession, *, actor: Empleado
) -> tuple[BatchSummary, ...]:
    employer = await require_payroll_coi_actor(session, actor=actor, action="read")
    rows = (
        await session.execute(
            select(
                PayrollCoiImport.id,
                PayrollCoiImport.reference,
                PayrollCoiImport.policy_date,
            )
            .where(PayrollCoiImport.employer_id == employer.id)
            .order_by(
                PayrollCoiImport.policy_date.desc(), PayrollCoiImport.created_at.desc()
            )
            .limit(30)
        )
    ).all()
    return tuple(BatchSummary(*row) for row in rows)


async def get_batch(
    session: AsyncSession, *, actor: Empleado, batch_id: UUID
) -> BatchView | None:
    employer = await require_payroll_coi_actor(session, actor=actor, action="read")
    row = (
        await session.execute(
            select(PayrollCoiImport, PayrollPeriod, AccountingPoliza)
            .join(PayrollPeriod, PayrollCoiImport.period_id == PayrollPeriod.id)
            .join(AccountingPoliza, PayrollCoiImport.poliza_id == AccountingPoliza.id)
            .where(
                PayrollCoiImport.id == batch_id,
                PayrollCoiImport.employer_id == employer.id,
                AccountingPoliza.origen == ORIGIN,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    batch, period, poliza = row
    entries = (
        await session.execute(
            select(
                AccountingPolizaLine.id,
                AccountingPolizaLine.raw_row_json,
                AccountingPolizaLine.cuenta_codigo,
                AccountingPolizaLine.concepto,
                AccountingPolizaLine.movimiento_no,
                AccountingPolizaLine.debe,
                AccountingPolizaLine.haber,
            )
            .where(AccountingPolizaLine.poliza_id == poliza.id)
            .order_by(AccountingPolizaLine.line_no)
        )
    ).all()
    booked_digest = movement_digest(
        (entry.cuenta_codigo, entry.concepto or "", entry.debe, entry.haber)
        for entry in entries
    )
    if (
        booked_digest != batch.posted_sha256
        or poliza.line_count_actual != len(entries)
        or poliza.fecha_poliza is None
        or poliza.fecha_poliza.date() != batch.policy_date
        or poliza.numero_poliza != batch.reference
        or poliza.concepto != batch.confirmed_description
    ):
        raise PayrollCoiConflict(
            "La póliza registrada cambió. Contabilidad debe conciliarla."
        )
    lines = tuple(
        BatchLine(
            id=entry.id,
            row_number=entry.raw_row_json["source_row"],
            source_code=entry.raw_row_json["source_account"],
            destination_code=entry.cuenta_codigo,
            concept=entry.concepto or "",
            movement_no=entry.movimiento_no,
            debit=money(Decimal(entry.raw_row_json["debit"])),
            credit=money(Decimal(entry.raw_row_json["credit"])),
            is_result=bool(RESULT_ACCOUNT.match(entry.cuenta_codigo)),
        )
        for entry in entries
    )
    return BatchView(
        id=batch.id,
        reference=batch.reference,
        company_name=str(employer.legal_name),
        policy_date=batch.policy_date,
        period_label=f"{period.start_date:%d/%m/%Y} – {period.end_date:%d/%m/%Y}",
        debit=batch.debit,
        credit=batch.credit,
        result_total=batch.result_total,
        lines=lines,
        description=batch.confirmed_description,
        source_folio=batch.source_folio,
        review_note=batch.review_note,
    )


async def export_batch(
    session: AsyncSession, *, actor: Empleado, batch_id: UUID
) -> bytes | None:
    batch = await get_batch(session, actor=actor, batch_id=batch_id)
    if batch is None:
        return None
    if await explicit_tool_decision(
        session, actor, "admin.nomina", "exportar"
    ) is False or not await can_access_tool(session, actor, "admin.nomina", "exportar"):
        raise PayrollCoiAccessError(
            "Tu sesión no tiene permiso de exportación en Nómina."
        )
    return render_payroll_coi_workbook(
        policy_type="Eg",
        folio=batch.source_folio or "",
        description=batch.description,
        lines=(
            PayrollCoiWorkbookLine(
                row_number=line.row_number,
                account_code=line.destination_code,
                concept=line.concept,
                movement_no=line.movement_no,
                debit=line.debit,
                credit=line.credit,
            )
            for line in batch.lines
        ),
    )
