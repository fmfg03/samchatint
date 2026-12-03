"""Preview and apply one account to selected expense report lines."""

from typing import cast
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AccountingAuditLog, CuentaContable, ExpenseReport
from .budget_concept_account_service import build_cleanup_accounting_display
from .expense_accounting_cleanup_service import (
    _cleanup_related_documents,
    ensure_cleanup_expense_editable,
    load_cleanup_expenses,
)

MAX_CHARGE_BATCH_ROWS = 200
AUDIT_ENTITY = "expense_cleanup_batch"
AUDIT_ACTION = "assign_charge_account"


class ChargeBatchConflict(ValueError):
    """The preview is no longer safe to confirm."""


def _account_label(account: CuentaContable) -> str:
    return f"{account.codigo} · {account.nombre}"


async def _active_account(session, account_id, *, lock=False):
    query = select(CuentaContable).where(
        CuentaContable.id == account_id, CuentaContable.activo.is_(True)
    )
    if lock:
        query = query.with_for_update(read=True)
    account = await session.scalar(query)
    if account is None:
        raise ChargeBatchConflict(
            "La cuenta ya no está disponible. "
            "Verifica su código en el catálogo contable."
        )
    return account


async def _eligible_expenses(session, expense_ids):
    expenses = await load_cleanup_expenses(
        session,
        extra_conditions=[ExpenseReport.id.in_(expense_ids)],
        document_type="informe",
    )
    return {expense.id: expense for expense in expenses}


async def _validate_expense(session, expense):
    if expense is None:
        return "El gasto ya no está disponible en Limpieza Contable."
    if expense.coi_estado in {"contabilizado", "reversar"}:
        return "El gasto ya tiene un estado contable que requiere revisión."
    documents = _cleanup_related_documents(expense)
    if len(documents) != 1 or documents[0].tipo != "INFORME":
        return "No se pudo identificar un informe único para el gasto."
    try:
        await ensure_cleanup_expense_editable(session, expense)
    except ValueError as exc:
        return str(exc)
    return None


def _charge_at_preview(expense: ExpenseReport | None) -> tuple[str, str | None]:
    if expense is not None:
        display = build_cleanup_accounting_display(expense)
        account = display.assigned_cuenta or display.mapped_cuenta
        if account:
            suffix = " (partida)" if not display.assigned_cuenta else ""
            return _account_label(account) + suffix, str(account.id)
    return "Sin cuenta registrada", None


async def preview_charge_batch(
    session: AsyncSession, *, actor_id: UUID, account_id: UUID, expense_ids: list[UUID]
) -> dict:
    """Build the exact account change and identify non-eligible selections."""
    ids = list(dict.fromkeys(expense_ids))
    if not ids or len(ids) > MAX_CHARGE_BATCH_ROWS:
        raise ValueError(f"Selecciona de 1 a {MAX_CHARGE_BATCH_ROWS} gastos.")
    account = await _active_account(session, account_id)
    expenses = await _eligible_expenses(session, ids)
    rows = []
    for expense_id in ids:
        expense = expenses.get(expense_id)
        issue = await _validate_expense(session, expense)
        current_id = expense.cuenta_contable_id if expense else None
        previous, effective_id = _charge_at_preview(expense)
        mapping_id = expense.cuenta_contable_budget_concept_id if expense else None
        documents = _cleanup_related_documents(expense) if expense else []
        report = documents[0] if len(documents) == 1 else None
        rows.append(
            {
                "expense_id": str(expense_id),
                "report": report.numero_referencia if report else None,
                "report_id": str(report.id) if report else None,
                "reference": expense.numero_referencia if expense else None,
                "previous_id": str(current_id) if current_id else None,
                "previous": previous,
                "previous_mapping_id": str(mapping_id) if mapping_id else None,
                "effective_id": effective_id,
                "status": "pending" if issue else "ready",
                "reason": issue,
            }
        )
    return {
        "operation_id": str(uuid4()),
        "actor_id": str(actor_id),
        "account_id": str(account_id),
        "account": _account_label(account),
        "rows": rows,
    }


async def apply_charge_batch(
    session: AsyncSession, *, actor_id: UUID, plan: dict
) -> dict:
    """Validate the confirmed plan, commit its changes and store one receipt."""
    if plan["actor_id"] != str(actor_id):
        raise ChargeBatchConflict("La vista previa pertenece a otra sesión.")
    operation_id = UUID(plan["operation_id"])
    # Serialize retries of the same confirmed operation.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"expense-cleanup-charge-batch:{operation_id}"},
    )
    audit = await session.get(AccountingAuditLog, operation_id)
    if audit is not None:
        if (
            audit.empleado_id != actor_id
            or audit.entity_type != AUDIT_ENTITY
            or audit.action != AUDIT_ACTION
        ):
            raise ChargeBatchConflict("El comprobante no corresponde a esta operación.")
        cached_receipt: object = audit.details
        if not isinstance(cached_receipt, dict):
            raise ChargeBatchConflict("El comprobante no está disponible.")
        return cached_receipt

    account_id = UUID(plan["account_id"])
    account = await _active_account(session, account_id, lock=True)
    if _account_label(account) != plan["account"]:
        raise ChargeBatchConflict("La cuenta cambió. Vuelve a revisar la selección.")
    ready = [row for row in plan["rows"] if row["status"] == "ready"]
    ids = [UUID(row["expense_id"]) for row in ready]
    if not ids:
        raise ChargeBatchConflict("La vista previa no contiene gastos aplicables.")
    # Lock in a stable order before evaluating persisted accounts and eligibility.
    locked = (
        (
            await session.execute(
                select(ExpenseReport)
                .where(ExpenseReport.id.in_(ids))
                .order_by(ExpenseReport.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    eligible = await _eligible_expenses(session, ids)
    locked_by_id = {cast(UUID, expense.id): expense for expense in locked}
    rows = []
    for row in plan["rows"]:
        if row["status"] != "ready":
            rows.append(row)
            continue
        expense_id = UUID(row["expense_id"])
        expense = locked_by_id.get(expense_id)
        if expense is None:
            rows.append(
                {
                    **row,
                    "status": "pending",
                    "reason": "El gasto ya no está disponible.",
                }
            )
            continue
        account_before = expense.cuenta_contable_id
        current_id = str(account_before) if account_before else None
        mapping_id = expense.cuenta_contable_budget_concept_id
        current_mapping_id = str(mapping_id) if mapping_id else None
        if (current_id, current_mapping_id) != (
            row["previous_id"],
            row["previous_mapping_id"],
        ):
            issue = "La cuenta del gasto cambió. Revisa la fila de nuevo."
        else:
            issue = await _validate_expense(session, eligible.get(expense_id))
        if not issue:
            document = _cleanup_related_documents(expense)[0]
            current_label, current_effective_id = _charge_at_preview(expense)
            if str(document.id) != row["report_id"]:
                issue = "El informe vinculado cambió. Revisa la fila de nuevo."
            elif (current_label, current_effective_id) != (
                row["previous"],
                row["effective_id"],
            ):
                issue = "La cuenta mostrada cambió. Revisa la fila de nuevo."
        if issue:
            rows.append({**row, "status": "pending", "reason": issue})
            continue
        if current_id == str(account_id) and current_mapping_id is None:
            rows.append({**row, "status": "unchanged"})
            continue
        # Legacy ORM Column types describe the class, not its scalar instance values.
        expense.cuenta_contable_id = account_id  # type: ignore[assignment]
        # The user selected this account. Its provenance is no longer a budget mapping.
        expense.cuenta_contable_budget_concept_id = None  # type: ignore[assignment]
        rows.append({**row, "status": "updated"})
    receipt = {
        "operation_id": str(operation_id),
        "account": plan["account"],
        "rows": rows,
    }
    updates = [row for row in rows if row["status"] == "updated"]
    session.add(
        AccountingAuditLog(
            id=operation_id,
            empleado_id=actor_id,
            entity_type=AUDIT_ENTITY,
            action=AUDIT_ACTION,
            before_state={row["expense_id"]: row["previous_id"] for row in updates},
            after_state={row["expense_id"]: str(account_id) for row in updates},
            details=receipt,
        )
    )
    await session.commit()
    return receipt
