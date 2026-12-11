"""Assign posted payroll COI result lines to approved Sports budget lines."""

from __future__ import annotations

import hmac
import json
import os
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import raiseload

from devnous.gastos.models import Empleado, PayrollPeriod
from devnous.gastos.services.access_control_service import (
    AccessControlLookupError,
    explicit_tool_decision,
)
from devnous.gastos.services.payroll_coi_identity import (
    ORIGIN,
    RESULT_ACCOUNT,
    movement_digest,
)
from devnous.gastos.services.tournament_authority_service import (
    GovernedGastosProjectError,
    TournamentAuthorityUnavailableError,
)

from . import service
from .reconciliation import plan_digest

EVENT = "payroll_coi_budget_applied"
PROJECTS_ENV = "PAYROLL_COI_SPORTS_BUDGET_PROJECT_IDS"
CENT = Decimal("0.01")
ZERO = Decimal("0.00")


class PayrollCoiBudgetConflict(ValueError):
    """The confirmed review no longer matches an authorized application."""


def _uuid(value: object) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(
            "La póliza, movimiento o partida tiene una clave inválida"
        ) from exc


def _projects() -> list[str]:
    values = os.getenv(PROJECTS_ENV, "").split(",")
    try:
        return sorted({_uuid(value.strip()) for value in values if value.strip()})
    except ValueError as exc:
        raise PermissionError(
            "La configuración de Presupuestos para Sports es inválida"
        ) from exc


def _amount(debit: object, credit: object) -> Decimal:
    amount = Decimal(str(debit or 0)) - Decimal(str(credit or 0))
    if not amount.is_finite() or amount.quantize(CENT) != amount or amount == 0:
        raise PayrollCoiBudgetConflict(
            "El importe contable de origen dejó de ser válido"
        )
    return amount.quantize(CENT)


async def _batch_context(
    session: AsyncSession, *, actor: Empleado, batch_id: object, lock: bool = False
) -> dict:
    from devnous.gastos.routes.admin_routes import _budget_access_map
    from devnous.gastos.services.payroll_coi_service import require_payroll_coi_actor

    statement = (
        select(Empleado)
        .options(raiseload("*"))
        .where(Empleado.id == UUID(_uuid(actor.id)))
        .execution_options(populate_existing=True)
    )
    if lock:
        statement = statement.with_for_update(read=True)
    active_actor = await session.scalar(statement)
    if (
        not active_actor
        or not active_actor.activo
        or not _budget_access_map(active_actor)["line_update"]
    ):
        raise PermissionError("Se requiere permiso de aplicación presupuestal")
    for action in ("ver", "editar"):
        try:
            decision = await explicit_tool_decision(
                session, active_actor, "presupuestos.ingresos", action
            )
        except AccessControlLookupError as exc:
            raise PermissionError(
                "No fue posible verificar tu acceso a Presupuestos"
            ) from exc
        if decision is False:
            raise PermissionError("Se requiere permiso de aplicación presupuestal")
    row = (
        (
            await session.execute(
                text("""
                    SELECT b.id::text, b.employer_id, b.period_id, b.poliza_id::text,
                           b.policy_date, p.fecha_poliza, p.numero_poliza,
                           b.source_folio, b.file_sha256, b.content_sha256,
                           b.posted_sha256, p.line_count_actual,
                           p.concepto AS source_description
                    FROM payroll_coi_imports b
                    JOIN accounting_polizas p ON p.id = b.poliza_id
                    WHERE b.id = CAST(:batch_id AS uuid) AND p.origen = :origin
                    """ + (" FOR UPDATE OF p" if lock else "")),
                {"batch_id": _uuid(batch_id), "origin": ORIGIN},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise ValueError("No se encontró la póliza COI confirmada")
    await require_payroll_coi_actor(
        session,
        actor=active_actor,
        action="budget",
        employer_id=row["employer_id"],
        lock=lock,
    )
    if row["fecha_poliza"] is None or row["fecha_poliza"].date() != row["policy_date"]:
        raise PayrollCoiBudgetConflict("La fecha contable de la póliza cambió")
    return {**row, "actor_id": str(active_actor.id)}


async def _check_parallel_journal(session: AsyncSession, batch: dict) -> None:
    from devnous.gastos.services.payroll_coi_service import ensure_no_parallel_journal

    period = await session.get(PayrollPeriod, batch["period_id"])
    if period is None or period.fiscal_year != batch["policy_date"].year:
        raise PayrollCoiBudgetConflict("La quincena de origen cambió")
    await ensure_no_parallel_journal(
        session,
        period=period,
        employer_id=batch["employer_id"],
        source_description=batch["source_description"],
        source_folio=batch["source_folio"],
        content_digests=(batch["content_sha256"], batch["posted_sha256"]),
        file_sha256=batch["file_sha256"],
        movement_count=batch["line_count_actual"],
    )


async def _source_lines(session: AsyncSession, batch: dict, *, lock: bool) -> dict:
    if lock:
        await session.execute(
            text(
                "SELECT id FROM accounting_polizas WHERE id=CAST(:id AS uuid) FOR SHARE"
            ),
            {"id": batch["poliza_id"]},
        )
    rows = (
        (
            await session.execute(
                text("""
                    SELECT l.id::text AS accounting_line_id,
                           CASE
                             WHEN l.raw_row_json->>'source_row' ~ '^[1-9][0-9]{0,5}$'
                             THEN (l.raw_row_json->>'source_row')::int
                           END AS row_number,
                           l.raw_row_json->>'debit' AS source_debit,
                           l.raw_row_json->>'credit' AS source_credit,
                           l.cuenta_codigo AS account_code, l.concepto AS concept,
                           l.debe, l.haber, cc.activo AS account_active,
                           cc.codigo AS active_account_code,
                           a.id::text AS application_id,
                           a.budget_line_id::text AS applied_budget_line_id,
                           a.budget_version_id::text AS applied_version_id,
                           a.amount AS applied_amount
                    FROM accounting_poliza_lines l
                    JOIN cuentas_contables cc ON cc.id = l.cuenta_contable_id
                    LEFT JOIN payroll_coi_budget_applications a
                      ON a.accounting_line_id = l.id
                      AND a.batch_id = CAST(:batch_id AS uuid)
                    WHERE l.poliza_id = CAST(:poliza_id AS uuid)
                    ORDER BY l.line_no, l.id
                    """ + (" FOR SHARE OF l,cc" if lock else "")),
                {
                    "batch_id": batch["id"],
                    "poliza_id": batch["poliza_id"],
                },
            )
        )
        .mappings()
        .all()
    )
    posted_hash = movement_digest(
        (row["account_code"], row["concept"], row["debe"], row["haber"]) for row in rows
    )
    if not hmac.compare_digest(posted_hash, batch["posted_sha256"]):
        raise PayrollCoiBudgetConflict(
            "La póliza registrada difiere del recibo contable"
        )
    try:
        invalid_provenance = any(
            row["row_number"] is None
            or Decimal(row["source_debit"]) != Decimal(str(row["debe"] or 0))
            or Decimal(row["source_credit"]) != Decimal(str(row["haber"] or 0))
            for row in rows
        )
    except (InvalidOperation, TypeError) as exc:
        raise PayrollCoiBudgetConflict(
            "La póliza carece de importes de origen verificables"
        ) from exc
    if invalid_provenance:
        raise PayrollCoiBudgetConflict(
            "La póliza carece de importes de origen verificables"
        )
    return {
        row["accounting_line_id"]: {
            **row,
            "amount": _amount(row["debe"], row["haber"]),
        }
        for row in rows
        if RESULT_ACCOUNT.match(row["account_code"])
    }


async def _target_options(session: AsyncSession, batch: dict) -> dict:
    projects = _projects()
    if not projects:
        return {}
    rows = (
        (
            await session.execute(
                text(
                    "SELECT l.id::text, l.budget_version_id::text AS version_id, "
                    "v.version_name, l.budget_concept_id::text AS concept_id, "
                    "l.tournament_id::text AS project_id, t.name AS project, l.phase, "
                    "l.concept_name AS label, l.budget_amount, "
                    "COALESCE(NULLIF(TRIM(l.account_code_final),''), cc.codigo) "
                    "AS account_code FROM budget_lines l "
                    "JOIN budget_versions v ON v.id=l.budget_version_id "
                    "JOIN budget_concepts c ON c.id=l.budget_concept_id "
                    "JOIN tournaments t ON t.id=l.tournament_id "
                    "LEFT JOIN cuentas_contables cc ON cc.id=c.cuenta_contable_id "
                    "WHERE t.active IS TRUE AND c.active IS TRUE "
                    "AND (c.tournament_id IS NULL OR c.tournament_id=l.tournament_id) "
                    "AND c.budget_direction='expense' AND l.line_direction='expense' "
                    "AND v.status='approved' AND v.source <> 'distribution_revision' "
                    "AND v.edition_year=:year AND t.id=ANY(CAST(:projects AS uuid[])) "
                    "ORDER BY t.name,v.version_name,l.phase,l.concept_name,l.id"
                ),
                {"projects": projects, "year": batch["policy_date"].year},
            )
        )
        .mappings()
        .all()
    )
    governed = set()
    for project in sorted({row["project_id"] for row in rows}):
        try:
            await service.require_ungoverned_gastos_project(session, project)
        except GovernedGastosProjectError:
            governed.add(project)
        except TournamentAuthorityUnavailableError as exc:
            raise PermissionError(
                "No fue posible verificar el ámbito de Sports"
            ) from exc
    return {row["id"]: dict(row) for row in rows if row["project_id"] not in governed}


async def get_budget_options(
    session: AsyncSession, *, actor: Empleado, batch_id: object
) -> dict:
    """Return each payroll result line and eligible approved destinations."""
    batch = await _batch_context(session, actor=actor, batch_id=batch_id)
    lines = await _source_lines(session, batch, lock=False)
    options = await _target_options(session, batch)
    for line in lines.values():
        exact = [
            option["id"]
            for option in options.values()
            if option["account_code"] == line["account_code"]
        ]
        line["suggested_budget_line_id"] = (
            exact[0] if len(exact) == 1 and line["account_active"] else None
        )
    return {"lines": list(lines.values()), "options": list(options.values())}


def _plan(batch: dict, lines: dict, options: dict, targets: Mapping) -> dict:
    if not targets or len(targets) > len(lines):
        raise ValueError("Selecciona movimientos de resultados y su partida")
    rows = []
    for source_id, target_id in sorted(
        (_uuid(k), _uuid(v)) for k, v in targets.items()
    ):
        line, target = lines.get(source_id), options.get(target_id)
        if line is None or target is None:
            raise ValueError(
                "La partida o el movimiento no corresponde al ámbito de Sports"
            )
        if (
            not line["account_active"]
            or line["active_account_code"] != line["account_code"]
        ):
            raise PayrollCoiBudgetConflict(
                "La cuenta contable dejó de coincidir con el catálogo"
            )
        if target["account_code"] and target["account_code"] != line["account_code"]:
            raise ValueError("La cuenta contable autorizada de la partida es diferente")
        if line["application_id"] and (
            line["applied_budget_line_id"] != target_id
            or line["applied_version_id"] != target["version_id"]
            or line["applied_amount"] != line["amount"]
        ):
            raise PayrollCoiBudgetConflict("El movimiento ya afecta otra partida")
        rows.append(
            {
                **target,
                "accounting_line_id": source_id,
                "budget_line_id": target_id,
                "account_code": line["account_code"],
                "amount": line["amount"],
                "row_number": line["row_number"],
                "concept": line["concept"],
                "already_applied": bool(line["application_id"]),
                "application_id": line["application_id"],
            }
        )
    if len({row["accounting_line_id"] for row in rows}) != len(rows):
        raise ValueError("Cada movimiento admite una sola partida")
    selected = {row["accounting_line_id"] for row in rows}
    return {
        "rows": rows,
        "selected_total": sum((row["amount"] for row in rows), ZERO),
        "applied_total": sum(
            (line["amount"] for line in lines.values() if line["application_id"]), ZERO
        ),
        "pending_total": sum(
            (
                line["amount"]
                for ident, line in lines.items()
                if ident not in selected and not line["application_id"]
            ),
            ZERO,
        ),
        "digest": plan_digest(
            {
                "batch": batch,
                "rows": [
                    {
                        k: v
                        for k, v in row.items()
                        if k not in {"already_applied", "application_id"}
                    }
                    for row in rows
                ],
            }
        ),
    }


async def _snapshots(session: AsyncSession, batch: dict, rows: list[dict]) -> dict:
    snapshots = {}
    for version_id in sorted({row["version_id"] for row in rows}):
        snapshots[version_id] = await service.build_budget_actuals_snapshot(
            session, edition_year=batch["policy_date"].year, version_id=version_id
        )
    return snapshots


def _attach_impact(plan: dict, snapshots: dict) -> None:
    rooms = {}
    already_applied: dict[tuple[str, str], Decimal] = {}
    for row in plan["rows"]:
        key = row["version_id"], row["budget_line_id"]
        if key not in rooms:
            actuals = snapshots[key[0]]["monthly"].get(key[1], {})
            rooms[key] = {
                "budget_version_id": key[0],
                "budget_line_id": key[1],
                "label": row["label"],
                "project": row["project"],
                "current_real": sum(
                    (
                        Decimal(str(period.get("real_expense_cash", 0)))
                        for period in actuals.values()
                    ),
                    ZERO,
                ),
                "addition": ZERO,
            }
        if not row["already_applied"]:
            rooms[key]["addition"] += row["amount"]
        else:
            already_applied[key] = already_applied.get(key, ZERO) + row["amount"]
    plan["impact"] = [
        {**room, "projected_real": room["current_real"] + room["addition"]}
        for room in rooms.values()
    ]
    # Bind the reviewed actuals to the confirmation, excluding the rows already
    # applied in this selection. Completed confirmations also have an audit receipt.
    plan["digest"] = plan_digest(
        {
            "intent": plan["digest"],
            "baseline_actuals": [
                (key, room["current_real"] - already_applied.get(key, ZERO))
                for key, room in sorted(rooms.items())
            ],
        }
    )


async def preview_budget(
    session: AsyncSession, *, actor: Empleado, batch_id: object, targets: Mapping
) -> dict:
    """Review the change by line without creating movements or assignments."""
    batch = await _batch_context(session, actor=actor, batch_id=batch_id)
    lines = await _source_lines(session, batch, lock=False)
    plan = _plan(batch, lines, await _target_options(session, batch), targets)
    _attach_impact(plan, await _snapshots(session, batch, plan["rows"]))
    return plan


async def _lock_destinations(session: AsyncSession, rows: list[dict]) -> None:
    for table, field in (
        ("tournaments", "project_id"),
        ("budget_versions", "version_id"),
        ("budget_lines", "budget_line_id"),
        ("budget_concepts", "concept_id"),
    ):
        identifiers = sorted({row[field] for row in rows})
        await session.execute(
            text(
                f"SELECT id FROM {table} WHERE id=ANY(CAST(:ids AS uuid[])) "
                "ORDER BY id FOR SHARE"
            ),
            {"ids": identifiers},
        )


async def _apply_line(session: AsyncSession, batch: dict, row: dict) -> str:
    params = {
        **row,
        "batch_id": batch["id"],
        "actor_id": batch["actor_id"],
        "receipt_id": str(uuid4()),
        "assignment_id": str(uuid4()),
        "movement_key": f"payroll_coi:{row['accounting_line_id']}",
    }
    constancia = await session.scalar(
        text(
            "INSERT INTO payroll_coi_budget_applications "
            "(id,batch_id,accounting_line_id,budget_version_id,budget_line_id, "
            "budget_concept_id,applied_by_employee_id,amount) VALUES "
            "(CAST(:receipt_id AS uuid),CAST(:batch_id AS uuid), "
            "CAST(:accounting_line_id AS uuid),CAST(:version_id AS uuid), "
            "CAST(:budget_line_id AS uuid),CAST(:concept_id AS uuid), "
            "CAST(:actor_id AS uuid),:amount) "
            "ON CONFLICT (accounting_line_id) DO NOTHING RETURNING id::text"
        ),
        params,
    )
    if constancia is None:
        raise PayrollCoiBudgetConflict(
            "Otro proceso aplicó el movimiento; vuelve a revisarlo"
        )
    assignment = await session.scalar(
        text(
            "INSERT INTO budget_movement_assignments "
            "(id,budget_version_id,budget_concept_id,budget_line_id,movement_key, "
            "assigned_by_empleado_id) VALUES "
            "(CAST(:assignment_id AS uuid),CAST(:version_id AS uuid), "
            "CAST(:concept_id AS uuid),CAST(:budget_line_id AS uuid),:movement_key, "
            "CAST(:actor_id AS uuid)) "
            "ON CONFLICT (budget_version_id,movement_key) DO NOTHING RETURNING id"
        ),
        params,
    )
    if assignment is None:
        raise PayrollCoiBudgetConflict(
            "Existe un vínculo presupuestal previo para el movimiento"
        )
    return str(constancia)


def _receipt_selection(rows: list[dict]) -> list[dict[str, str]]:
    return [
        {
            "application_id": row["application_id"],
            "accounting_line_id": row["accounting_line_id"],
            "budget_line_id": row["budget_line_id"],
            "budget_version_id": row["version_id"],
            "amount": str(row["amount"]),
        }
        for row in rows
    ]


async def _has_application_receipt(
    session: AsyncSession, batch: dict, rows: list[dict], digest: str
) -> bool:
    return bool(
        await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM budget_version_audit_log "
                "WHERE event_type=:event AND actor_empleado_id=CAST(:actor AS uuid) "
                "AND payload->>'batch_id'=:batch_id AND payload->>'digest'=:digest "
                "AND payload->'selection'=CAST(:selection AS jsonb))"
            ),
            {
                "event": EVENT,
                "actor": batch["actor_id"],
                "batch_id": batch["id"],
                "digest": digest,
                "selection": json.dumps(_receipt_selection(rows)),
            },
        )
    )


def _require_projected(movement: dict, row: dict) -> None:
    if (
        movement["budget_line_id"] != row["budget_line_id"]
        or Decimal(str(movement["amount"])) != row["amount"]
        or movement["kind"] != "ledger_expense"
        or movement["payroll_application_id"] != row["application_id"]
    ):
        raise PayrollCoiBudgetConflict("El real por partida difiere de lo confirmado")


def _verify_projection(before: dict, after: dict, rows: list[dict]) -> None:
    for version_id, original in before.items():
        current = after[version_id]
        expected = {
            row["accounting_line_id"]: row
            for row in rows
            if row["version_id"] == version_id
        }
        new_rows, unchanged = {}, []
        for movement in current["movements"]:
            source_id = movement.get("accounting_line_id")
            if source_id in expected and movement.get("source_kind") == ORIGIN:
                if source_id in new_rows:
                    raise PayrollCoiBudgetConflict(
                        "Un movimiento apareció dos veces en el real"
                    )
                new_rows[source_id] = movement
            else:
                unchanged.append(movement)
        if unchanged != original["movements"] or set(new_rows) != set(expected):
            raise PayrollCoiBudgetConflict(
                "El efecto presupuestal cambió otros movimientos"
            )
        deltas: dict[tuple[str, int], Decimal] = {}
        for ident, row in expected.items():
            movement = new_rows[ident]
            _require_projected(movement, row)
            key = row["budget_line_id"], movement["month_number"]
            deltas[key] = deltas.get(key, ZERO) + row["amount"]
        weeks = {
            (line, week)
            for snapshot in (original, current)
            for line, months in snapshot["monthly"].items()
            for week in months
        }
        for line, week in weeks | deltas.keys():
            old_values = original["monthly"].get(line, {}).get(week, {})
            new_values = current["monthly"].get(line, {}).get(week, {})
            for field in old_values.keys() | new_values.keys():
                new_value = Decimal(str(new_values.get(field, 0)))
                old_value = Decimal(str(old_values.get(field, 0)))
                expected_change = (
                    deltas.get((line, week), ZERO)
                    if field == "real_expense_cash"
                    else ZERO
                )
                if new_value - old_value != expected_change:
                    raise PayrollCoiBudgetConflict(
                        "La proyección semanal difiere de la revisión"
                    )


async def confirm_budget(
    session: AsyncSession,
    *,
    actor: Empleado,
    batch_id: object,
    targets: Mapping,
    expected_digest: str,
) -> dict:
    """Apply exact result lines and their receipts in the caller's transaction."""
    if await session.scalar(text("SHOW transaction_isolation")) != "serializable":
        raise ValueError(
            "La aplicación presupuestal requiere una transacción serializable"
        )
    if not expected_digest or not re.fullmatch(r"[a-f0-9]{64}", expected_digest):
        raise ValueError("Primero prepara una vista previa válida")
    batch = await _batch_context(session, actor=actor, batch_id=batch_id, lock=True)
    lines = await _source_lines(session, batch, lock=True)
    plan = _plan(batch, lines, await _target_options(session, batch), targets)
    await _lock_destinations(session, plan["rows"])
    plan = _plan(batch, lines, await _target_options(session, batch), targets)
    pending = [row for row in plan["rows"] if not row["already_applied"]]
    has_receipt = not pending and await _has_application_receipt(
        session, batch, plan["rows"], expected_digest
    )
    before = await _snapshots(session, batch, plan["rows"])
    _attach_impact(plan, before)
    if not has_receipt and not hmac.compare_digest(plan["digest"], expected_digest):
        raise PayrollCoiBudgetConflict(
            "La fuente o partida cambió; prepara otra vista previa"
        )
    await _check_parallel_journal(session, batch)
    for row in plan["rows"]:
        if not row["already_applied"]:
            continue
        matches = [
            movement
            for movement in before[row["version_id"]]["movements"]
            if movement.get("source_kind") == ORIGIN
            and movement.get("accounting_line_id") == row["accounting_line_id"]
        ]
        if len(matches) != 1:
            raise PayrollCoiBudgetConflict(
                "La aplicación anterior requiere conciliación"
            )
        _require_projected(matches[0], row)
    if not pending:
        return {**plan, "digest": expected_digest, "status": "replayed"}
    for row in pending:
        row["application_id"] = await _apply_line(session, batch, row)
    _verify_projection(before, await _snapshots(session, batch, plan["rows"]), pending)
    for version_id in sorted({row["version_id"] for row in pending}):
        records = [
            {
                "application_id": row["application_id"],
                "accounting_line_id": row["accounting_line_id"],
                "budget_line_id": row["budget_line_id"],
                "amount": str(row["amount"]),
            }
            for row in pending
            if row["version_id"] == version_id
        ]
        await service._audit_budget_event(
            session,
            budget_version_id=version_id,
            event_type=EVENT,
            actor_empleado_id=batch["actor_id"],
            from_status="approved",
            to_status="approved",
            payload={
                "batch_id": batch["id"],
                "digest": expected_digest,
                "applications": records,
                "selection": _receipt_selection(plan["rows"]),
            },
        )
    plan["applied_total"] += sum((row["amount"] for row in pending), ZERO)
    return {**plan, "status": "applied"}


async def load_applied_payroll_movements(
    session: AsyncSession,
    *,
    edition_year: int,
    version_id: str,
    tournament_id: str | None,
    tournament_scope_requested: bool,
    aliases: list[str],
    alias_patterns: list[str],
    phase_filter: str,
) -> list[dict]:
    """Read exact authorized payroll rows for the canonical budget projection."""
    if not await session.scalar(
        text("SELECT to_regclass('payroll_coi_budget_applications')")
    ):
        return []
    rows = (
        (
            await session.execute(
                text("""
                    SELECT l.id::text AS accounting_line_id, p.id::text AS poliza_id,
                           p.numero_poliza, p.origen, p.fecha_poliza, l.cuenta_codigo,
                           l.concepto AS movement_concept, l.debe, l.haber, a.amount,
                           a.budget_concept_id::text AS concept_key,
                           a.budget_line_id::text AS budget_line_id, m.movement_key,
                           m.id::text AS budget_assignment_id,
                           a.id::text AS payroll_application_id,
                           bl.phase AS effective_phase,
                           bc.concept_name AS budget_concept_name,
                           t.name AS tournament_name, bl.tournament_code
                    FROM payroll_coi_budget_applications a
                    JOIN payroll_coi_imports b ON b.id = a.batch_id
                    JOIN accounting_poliza_lines l ON l.id = a.accounting_line_id
                    JOIN accounting_polizas p
                      ON p.id = l.poliza_id AND p.id = b.poliza_id
                    JOIN budget_lines bl
                      ON bl.id = a.budget_line_id
                      AND bl.budget_version_id = a.budget_version_id
                      AND bl.budget_concept_id = a.budget_concept_id
                    JOIN budget_concepts bc ON bc.id = a.budget_concept_id
                    JOIN tournaments t ON t.id = bl.tournament_id
                    JOIN budget_movement_assignments m
                      ON m.budget_version_id = a.budget_version_id
                      AND m.budget_line_id = a.budget_line_id
                      AND m.budget_concept_id = a.budget_concept_id
                      AND m.movement_key = 'payroll_coi:' || l.id::text
                      AND m.assigned_by_empleado_id = a.applied_by_employee_id
                    WHERE p.origen = :origin AND l.cuenta_codigo ~ :result_pattern
                      AND p.fecha_poliza::date = b.policy_date
                      AND EXTRACT(YEAR FROM b.policy_date) = :year
                      AND a.budget_version_id = CAST(:version_id AS uuid)
                      AND COALESCE(l.debe,0)::numeric - COALESCE(l.haber,0)::numeric
                        = a.amount
                      AND (
                        (:tournament_id <> '' AND t.id::text = :tournament_id)
                        OR (:tournament_id = '' AND (
                          NOT :tournament_scope_requested
                          OR UPPER(COALESCE(bl.tournament_code,''))
                            = ANY(CAST(:aliases AS text[]))
                          OR LOWER(t.name) LIKE ANY(CAST(:alias_patterns AS text[]))
                        ))
                      )
                      AND (
                        :phase = ''
                        OR (:phase = '__general__'
                            AND NULLIF(TRIM(bl.phase),'') IS NULL)
                        OR (:phase <> '__general__'
                            AND LOWER(COALESCE(bl.phase,'')) LIKE :phase_pattern)
                      )
                    ORDER BY p.fecha_poliza, p.numero_poliza, l.line_no, l.id
                    """),
                {
                    "origin": ORIGIN,
                    "result_pattern": RESULT_ACCOUNT.pattern,
                    "year": edition_year,
                    "version_id": version_id,
                    "tournament_id": tournament_id or "",
                    "tournament_scope_requested": tournament_scope_requested,
                    "aliases": aliases,
                    "alias_patterns": alias_patterns,
                    "phase": phase_filter,
                    "phase_pattern": (
                        f"%{phase_filter.lower().removeprefix('fase ').strip()}%"
                    ),
                },
            )
        )
        .mappings()
        .all()
    )
    return [
        {
            **row,
            "source_kind": ORIGIN,
            "kind": "ledger_expense",
            "amount": float(row["amount"]),
            "month_number": service._budget_week_number(
                row["fecha_poliza"], edition_year
            ),
            "reason": "Póliza de nómina con constancia de aplicación presupuestal",
            "reconciliation_status": "assigned",
        }
        for row in rows
    ]
