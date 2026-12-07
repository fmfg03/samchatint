"""AMEX charges paid by Sports on behalf of Plataforma 1218."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, column, func, or_, select, table, text
from sqlalchemy.dialects.postgresql import JSONB

from devnous.sat.cfdi_status_service import SATCFDIStatusService

from ..models import (
    AccountingClosePeriod,
    AccountingImportRun,
    AccountingPoliza,
    AmexCFDIStatusReceipt,
    AmexDirectCutItem,
    AmexDirectItem,
    AmexStatementImport,
    CFDIReport,
    CuentaContable,
    Documento,
    ExpenseReport,
)
from .amex_accounting_posting_service import _credit_line, _debit_line
from .amex_direct_account_treatment_service import (
    active_account_treatment,
    load_account_treatment_heads,
)
from .amex_direct_common import (
    DirectAccessError,
    DirectConflict,
    DirectSchemaUnavailable,
    authorize,
    digest,
    load_items,
    load_statement,
    money,
    normalize_rfc,
    require_unfrozen,
)
from .amex_direct_effective_source_service import load_effective_sources
from .amex_direct_matching_service import cfdi_identity, status_receipt_for_identity
from .amex_direct_no_cfdi_service import (
    _validate_source,
    active_decision,
    economic_source_hash,
    load_decision_heads,
)
from .amex_direct_schema_service import require_amex_direct_schema
from .amex_direct_status_service import (
    EXTERNAL_BUDGET_SECONDS,
    _observed_request_matches,
)
from .amex_recognition_service import lock_recognition
from .cfdi_ingestion_service import find_blocking_cfdi_evidence, lock_cfdi_identity
from .cfdi_parser import parse_cfdi_xml
from .coi_poliza_exporter import ExpenseCFDI, generate_coi_poliza_xlsx

POLICY_ENV = "AMEX_DIRECT_CREDITOR_1218_CONFIG"
MODES = frozenset({"unposted", "supplier_payable", "already_payable"})

# These tables are provisioned by owner SQL, outside ORM startup DDL.
HANDOFFS = table(
    "amex_direct_1218_handoffs",
    *(
        column(name)
        for name in (
            "id",
            "direct_item_id",
            "import_id",
            "actor_id",
            "reason",
            "source_hash",
            "amount",
            "created_at",
        )
    ),
)
DECISIONS = table(
    "amex_direct_1218_decisions",
    *(
        column(name)
        for name in (
            "id",
            "handoff_id",
            "cfdi_id",
            "fiscal_uuid",
            "actor_id",
            "reason",
            "sports_receivable_account_id",
            "p1218_payable_account_id",
            "created_at",
        )
    ),
    column("proof", JSONB),
)


@dataclass(frozen=True)
class Policy:
    sports_actors: frozenset[UUID]
    p1218_actors: frozenset[UUID]
    sports_rfc: str
    p1218_rfc: str
    receivable: UUID
    payable: UUID
    expense: UUID | None
    supplier_accounts: frozenset[UUID]
    tax_accounts: dict[str, UUID]
    import_runs: frozenset[UUID]
    accept_new: bool


@dataclass(frozen=True)
class Decision:
    id: UUID
    cfdi_id: UUID
    fiscal_uuid: str
    sports_receivable_account_id: UUID
    p1218_payable_account_id: UUID
    proof: dict[str, Any]


@dataclass(frozen=True)
class Handoff:
    id: UUID
    direct_item_id: UUID
    import_id: UUID
    actor_id: UUID
    reason: str
    source_hash: str
    amount: Decimal
    decision: Decision | None


def _ids(values: Any) -> frozenset[UUID]:
    if not isinstance(values, list):
        raise ValueError
    return frozenset(UUID(value) for value in values)


def _policy() -> Policy:
    try:
        config = json.loads(os.environ[POLICY_ENV])
        policy = Policy(
            sports_actors=_ids(config["sports_actor_ids"]),
            p1218_actors=_ids(config["p1218_actor_ids"]),
            sports_rfc=normalize_rfc(config["sports_rfc"]),
            p1218_rfc=normalize_rfc(config["p1218_rfc"]),
            receivable=UUID(config["sports_receivable_account_id"]),
            payable=UUID(config["p1218_payable_account_id"]),
            expense=(
                UUID(config["p1218_expense_account_id"])
                if config.get("p1218_expense_account_id")
                else None
            ),
            supplier_accounts=_ids(config.get("p1218_supplier_account_ids", [])),
            tax_accounts={
                key: UUID(value)
                for key, value in config.get("p1218_tax_accounts", {}).items()
            },
            import_runs=_ids(config.get("p1218_coi_import_run_ids", [])),
            accept_new=config.get("accept_new", True),
        )
        if (
            not isinstance(policy.accept_new, bool)
            or not policy.sports_actors
            or not policy.p1218_actors
            or policy.sports_rfc == policy.p1218_rfc
            or policy.receivable == policy.payable
            or policy.payable in policy.supplier_accounts
            or policy.expense in (policy.payable, policy.receivable)
            or {policy.payable, policy.receivable} & set(policy.tax_accounts.values())
        ):
            raise ValueError
        return policy
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise DirectSchemaUnavailable("creditor_1218_policy_unconfigured") from exc


def can_send(actor_id: UUID, context: Any) -> bool:
    """Cheap UI hint; send also revalidates the live actor and card scope."""
    try:
        policy = _policy()
        return (
            policy.accept_new
            and actor_id in policy.sports_actors
            and getattr(context, "receiver_rfc", None) == policy.sports_rfc
        )
    except DirectSchemaUnavailable:
        return False


def can_review(actor_id: UUID) -> bool:
    """Cheap UI hint for the separately configured 1218 scope."""
    try:
        return actor_id in _policy().p1218_actors
    except DirectSchemaUnavailable:
        return False


async def _has_schema(session: Any) -> bool:
    result = (
        await session.execute(
            text(
                "SELECT to_regclass('amex_direct_1218_handoffs') IS NOT NULL, "
                "to_regclass('amex_direct_1218_decisions') IS NOT NULL"
            )
        )
    ).one()
    if all(result):
        return True
    if any(result) or POLICY_ENV in os.environ:
        raise DirectSchemaUnavailable("creditor_1218_schema_missing")
    return False


async def _review_policy(session: Any, actor_id: UUID, action: str) -> Policy:
    policy = _policy()
    if actor_id not in policy.p1218_actors:
        raise DirectAccessError("creditor_1218_review_scope_required")
    await authorize(session, actor_id, action, finance=True)
    await _has_schema(session)
    await require_amex_direct_schema(session)
    return policy


def _records():
    return select(
        HANDOFFS,
        DECISIONS.c.id.label("decision_id"),
        DECISIONS.c.cfdi_id,
        DECISIONS.c.fiscal_uuid,
        DECISIONS.c.sports_receivable_account_id,
        DECISIONS.c.p1218_payable_account_id,
        DECISIONS.c.proof,
    ).select_from(
        HANDOFFS.outerjoin(DECISIONS, HANDOFFS.c.id == DECISIONS.c.handoff_id)
    )


def _handoff(row: Any) -> Handoff:
    decision = (
        Decision(
            row.decision_id,
            row.cfdi_id,
            row.fiscal_uuid,
            row.sports_receivable_account_id,
            row.p1218_payable_account_id,
            row.proof,
        )
        if row.decision_id
        else None
    )
    return Handoff(
        row.id,
        row.direct_item_id,
        row.import_id,
        row.actor_id,
        row.reason,
        row.source_hash,
        row.amount,
        decision,
    )


async def load_handoffs(session: Any, import_id: UUID) -> dict[UUID, Handoff]:
    """Read persisted handoffs even when the policy has been withdrawn."""
    if not await _has_schema(session):
        return {}
    rows = await session.execute(_records().where(HANDOFFS.c.import_id == import_id))
    return {row.direct_item_id: _handoff(row) for row in rows}


def _reason(reason: str) -> str:
    clean = reason.strip()
    if not clean or len(clean) > 1000:
        raise DirectConflict("creditor_1218_reason_required")
    return clean


async def send(
    session: Any,
    *,
    actor_id: UUID,
    import_id: UUID,
    item_ids: list[UUID],
    expected_versions: dict[str, int],
    expected_source_version: int,
    reason: str,
    confirmed: bool,
) -> list[UUID]:
    """Hand off an entire checked selection, or leave all rows unchanged."""
    statement, state, context, _ = await load_statement(
        session, actor_id, import_id, "clasificar", finance=True, locked=True
    )
    if not can_send(actor_id, context):
        raise DirectAccessError("creditor_1218_send_scope_required")
    await _has_schema(session)
    reason = _reason(reason)
    if not confirmed or not item_ids or len(set(item_ids)) != len(item_ids):
        raise DirectConflict("creditor_1218_selection_required")
    existing = await load_handoffs(session, import_id)
    if any(item_id in existing for item_id in item_ids):
        if all(
            item_id in existing
            and existing[item_id].actor_id == actor_id
            and existing[item_id].reason == reason
            for item_id in item_ids
        ):
            return [existing[item_id].id for item_id in item_ids]
        raise DirectConflict("creditor_1218_handoff_conflict")
    await require_unfrozen(session, import_id)
    if state.source_version != expected_source_version:
        raise DirectConflict("stale_source_version")
    await lock_recognition(session)
    selected = [
        item
        for item in await load_items(session, import_id, locked=True)
        if item.id in item_ids
    ]
    if len(selected) != len(item_ids):
        raise DirectConflict("item_context_mismatch")
    sources = await load_effective_sources(session, import_id)
    heads = await load_decision_heads(session, selected)
    treatment_heads = await load_account_treatment_heads(session, selected)
    from .amex_direct_accounting_service import covered_source_proof
    from .amex_expense_account_settlement_service import selected_origin

    payloads = []
    for item in selected:
        if expected_versions.get(str(item.id)) != item.source_version:
            raise DirectConflict("stale_item_version")
        source = sources[item.id]
        expense = (
            await session.get(
                ExpenseReport,
                source.imported_expense_id,
                populate_existing=True,
                with_for_update=True,
            )
            if source.imported_expense_id
            else None
        )
        _validate_source(statement, context, item, source, expense)
        if (
            item.accounting_status == "recognized"
            or item.budget_status in {"sent", "assigned"}
            or item.budget_assignment_id
            or active_account_treatment(item, treatment_heads)
            or active_decision(item, heads)
            or await selected_origin(session, item)
            or await covered_source_proof(session, expense)
        ):
            raise DirectConflict("creditor_1218_charge_ineligible")
        payloads.append(
            dict(
                id=uuid4(),
                direct_item_id=item.id,
                import_id=import_id,
                actor_id=actor_id,
                reason=reason,
                source_hash=economic_source_hash(statement, item, source),
                amount=abs(money(source.raw_signed_amount)),
            )
        )
    await session.execute(HANDOFFS.insert(), payloads)
    return [payload["id"] for payload in payloads]


async def _inbox_rows(
    session: Any, *, item_id: UUID | None = None, import_id: UUID | None = None
) -> list[dict]:
    query = (
        _records()
        .add_columns(
            AmexDirectItem.source_json,
            AmexDirectCutItem.cut_id,
        )
        .join(AmexDirectItem, AmexDirectItem.id == HANDOFFS.c.direct_item_id)
        .outerjoin(
            AmexDirectCutItem,
            and_(
                AmexDirectCutItem.direct_item_id == AmexDirectItem.id,
                AmexDirectCutItem.coverage_kind == "creditor_1218",
            ),
        )
        .order_by(HANDOFFS.c.created_at.desc(), HANDOFFS.c.id)
    )
    if item_id is not None:
        query = query.where(HANDOFFS.c.direct_item_id == item_id)
    if import_id is not None:
        query = query.where(HANDOFFS.c.import_id == import_id)
    result = []
    for row in await session.execute(query):
        proof = row.proof or {}
        src = row.source_json or {}
        state = "pending_1218"
        if row.cut_id:
            state = "posted"
        elif row.decision_id:
            state = "confirmed_1218"
        result.append(
            dict(
                item_id=row.direct_item_id,
                import_id=row.import_id,
                amount=row.amount,
                description=src.get("description"),
                charge_date=src.get("date"),
                reason=row.reason,
                state=state,
                decision_id=row.decision_id,
                fiscal_uuid=row.fiscal_uuid,
                mode=proof.get("mode"),
                coi_reference=proof.get("coi_reference"),
            )
        )
    return result


async def list_for_statement(
    session: Any,
    *,
    actor_id: UUID,
    import_id: UUID,
) -> dict[UUID, dict]:
    """Sports sees workflow status and never receives 1218 fiscal evidence."""
    await load_statement(session, actor_id, import_id, "ver")
    if not await _has_schema(session):
        return {}
    rows = await _inbox_rows(session, import_id=import_id)
    for row in rows:
        for key in ("fiscal_uuid", "mode", "coi_reference"):
            row.pop(key, None)
    return {row["item_id"]: row for row in rows}


async def inbox(
    session: Any,
    *,
    actor_id: UUID,
    item_id: UUID | None = None,
) -> list[dict]:
    """The 1218 company scope does not grant access to Sports source files."""
    await _review_policy(session, actor_id, "ver")
    return await _inbox_rows(session, item_id=item_id)


async def _invoice(
    session: Any,
    *,
    policy: Policy,
    handoff: Handoff,
    fiscal_uuid: str,
    locked: bool,
) -> tuple[Any, dict]:
    try:
        uuid = str(UUID(fiscal_uuid.strip())).upper()
    except (AttributeError, ValueError) as exc:
        raise DirectConflict("creditor_1218_invalid_uuid") from exc
    if locked:
        await lock_cfdi_identity(session, uuid)
    query = select(CFDIReport).where(
        func.upper(CFDIReport.cfdi_uuid) == uuid,
        func.upper(CFDIReport.receptor_rfc) == policy.p1218_rfc,
    )
    if locked:
        query = query.with_for_update()
    cfdi = (await session.execute(query)).scalar_one_or_none()
    if cfdi is None:
        raise DirectConflict("creditor_1218_invoice_not_found")
    if cfdi.origen == "user_upload" and cfdi.xml_parsed:
        from .amex_expense_account_settlement_service import historical_cfdi_identity

        identity = historical_cfdi_identity(cfdi)
    else:
        identity = cfdi_identity(cfdi)
    if identity["rfc_receptor"] != policy.p1218_rfc:
        raise DirectConflict("creditor_1218_invoice_not_found")
    if money(identity["total"]) != handoff.amount:
        raise DirectConflict("creditor_1218_amount_mismatch")
    return cfdi, identity


async def _load_one(session: Any, item_id: UUID) -> Handoff:
    row = (
        await session.execute(_records().where(HANDOFFS.c.direct_item_id == item_id))
    ).one_or_none()
    if row is None:
        raise DirectConflict("creditor_1218_handoff_missing")
    return _handoff(row)


async def consult_status(
    factory: Any,
    *,
    actor_id: UUID,
    item_id: UUID,
    fiscal_uuid: str,
    status_service: Any = None,
) -> None:
    """Obtain an exact SAT receipt under the 1218 scope, with no locks over I/O."""
    async with factory.begin() as session:
        policy = await _review_policy(session, actor_id, "vigencia")
        handoff = await _load_one(session, item_id)
        cfdi, identity = await _invoice(
            session,
            policy=policy,
            handoff=handoff,
            fiscal_uuid=fiscal_uuid,
            locked=False,
        )
        if handoff.decision and handoff.decision.cfdi_id != cfdi.id:
            raise DirectConflict("creditor_1218_decision_conflict")
        if await status_receipt_for_identity(session, cfdi.id, identity):
            return
    service = status_service or SATCFDIStatusService()
    try:
        response = await asyncio.wait_for(
            service.consult_status(
                uuid=identity["uuid"],
                rfc_emisor=identity["rfc_emisor"],
                rfc_receptor=identity["rfc_receptor"],
                total=identity["total"],
            ),
            timeout=EXTERNAL_BUDGET_SECONDS,
        )
    except (TimeoutError, OSError, ValueError) as exc:
        raise DirectConflict("creditor_1218_sat_status_required") from exc
    if not isinstance(response, dict) or not _observed_request_matches(
        response, identity
    ):
        raise DirectConflict("creditor_1218_sat_status_required")
    async with factory.begin() as session:
        policy = await _review_policy(session, actor_id, "vigencia")
        handoff = await _load_one(session, item_id)
        # Confirmation uses the same statement lock. Refresh after waiting for it.
        await session.execute(
            select(AmexStatementImport.id)
            .where(AmexStatementImport.id == handoff.import_id)
            .with_for_update()
        )
        handoff = await _load_one(session, item_id)
        cfdi, checked = await _invoice(
            session,
            policy=policy,
            handoff=handoff,
            fiscal_uuid=fiscal_uuid,
            locked=True,
        )
        if checked != identity or (
            handoff.decision and handoff.decision.cfdi_id != cfdi.id
        ):
            raise DirectConflict("creditor_1218_decision_conflict")
        if not await status_receipt_for_identity(session, cfdi.id, identity):
            session.add(
                AmexCFDIStatusReceipt(
                    cfdi_id=cfdi.id,
                    fiscal_uuid=identity["uuid"],
                    issuer_rfc=identity["rfc_emisor"],
                    receiver_rfc=identity["rfc_receptor"],
                    amount=money(identity["total"]),
                    xml_hash=identity["xml_hash"],
                    request_hash=digest(identity),
                    observed_status=str(response.get("status") or "unknown").lower(),
                    response_json=response,
                    response_hash=digest(response),
                    actor_id=actor_id,
                    observed_at=datetime.now(timezone.utc),
                )
            )


async def _account(session: Any, account_id: UUID | None, *, locked: bool) -> Any:
    account = (
        await session.get(
            CuentaContable, account_id, populate_existing=True, with_for_update=locked
        )
        if account_id
        else None
    )
    if account is None or not account.activo or not account.codigo:
        raise DirectConflict("creditor_1218_account_required")
    return account


async def _open_period(session: Any, day: date, *, locked: bool) -> None:
    query = select(AccountingClosePeriod.status).where(
        AccountingClosePeriod.fiscal_year == day.year,
        AccountingClosePeriod.fiscal_month == day.month,
    )
    if locked:
        query = query.with_for_update()
    if await session.scalar(query) != "open":
        raise DirectConflict("creditor_1218_open_period_required")


def _line(
    account: Any, *, debit: Decimal = Decimal(0), credit: Decimal = Decimal(0)
) -> dict:
    return {
        "account": account.codigo,
        "account_id": str(account.id),
        "debit": str(debit),
        "credit": str(credit),
    }


async def _invoice_lines(
    session: Any, cfdi: Any, policy: Policy, payable: Any, *, locked: bool
) -> list[dict]:
    parsed = parse_cfdi_xml(cfdi.xml_raw)
    details = parsed.get("impuestos_detalle") or {}
    expense = await _account(session, policy.expense, locked=locked)
    base = money(parsed["subtotal"]) - money(parsed.get("descuento") or 0)
    if base < 0:
        raise DirectConflict("creditor_1218_invoice_accounting_mismatch")
    lines = [_line(expense, debit=base)] if base else []
    for group, direction in (
        ("traslados", "transfer"),
        ("retenciones", "retention"),
        ("locales", "local"),
    ):
        for tax in details.get(group) or ():
            amount = money(tax.get("importe") or 0)
            if not amount:
                continue
            if amount < 0:
                raise DirectConflict("creditor_1218_invoice_accounting_mismatch")
            credit = direction == "retention"
            if direction == "local":
                kind = str(tax.get("tipo") or "").lower()
                code = f"local:{kind}:{str(tax.get('impuesto') or '').strip().lower()}"
                credit = kind == "retencion"
            else:
                code = f"{direction}:{tax.get('impuesto')}"
                if code == "transfer:002":
                    code += f":{str(parsed.get('metodo_pago') or '').upper()}"
            account = await _account(
                session, policy.tax_accounts.get(code), locked=locked
            )
            lines.append(
                _line(account, **({"credit": amount} if credit else {"debit": amount}))
            )
    lines.append(_line(payable, credit=money(cfdi.total)))
    if sum(money(line["debit"]) - money(line["credit"]) for line in lines):
        raise DirectConflict("creditor_1218_invoice_accounting_mismatch")
    return lines


async def _coi_plan(
    session: Any,
    *,
    handoff: Handoff,
    cfdi: Any,
    identity: dict,
    policy: Policy,
    mode: str,
    coi_reference: str,
    payable: Any,
    locked: bool,
) -> tuple[list[dict], dict | None]:
    matches = or_(
        AccountingPoliza.cfdi_report_id == cfdi.id,
        func.upper(AccountingPoliza.cfdi_uuid) == identity["uuid"],
    )
    if mode == "unposted":
        if coi_reference or await session.scalar(
            select(AccountingPoliza.id).where(matches).limit(1)
        ):
            raise DirectConflict("creditor_1218_existing_coi_required")
        fiscal = identity["uuid"]
        if await find_blocking_cfdi_evidence(session, fiscal):
            raise DirectConflict("creditor_1218_existing_coi_required")
        for owner, active in (
            (ExpenseReport, ExpenseReport.estado_gasto == "activo"),
            (Documento, Documento.estado.not_in(("cancelado", "rechazado"))),
        ):
            if await session.scalar(
                select(owner.id)
                .where(
                    active,
                    or_(
                        owner.cfdi_report_id == cfdi.id,
                        func.amex_direct_1218_canonical_uuid(owner.cfdi_uuid_manual)
                        == fiscal,
                    ),
                )
                .limit(1)
            ):
                raise DirectConflict("creditor_1218_existing_coi_required")
        return await _invoice_lines(session, cfdi, policy, payable, locked=locked), None
    try:
        journal_id = UUID(coi_reference)
    except ValueError as exc:
        raise DirectConflict("creditor_1218_existing_coi_required") from exc
    query = (
        select(AccountingPoliza)
        .join(AccountingImportRun)
        .where(
            matches,
            AccountingPoliza.import_run_id.in_(policy.import_runs),
            AccountingImportRun.source_type == "coi",
            AccountingImportRun.mode == "apply",
            AccountingImportRun.status == "completed",
        )
        .order_by(AccountingPoliza.id)
    )
    if locked:
        query = query.with_for_update(of=AccountingPoliza)
    journals = (await session.execute(query)).scalars().all()
    journal = next((entry for entry in journals if entry.id == journal_id), None)
    if (
        journal is None
        or not journal.fecha_poliza
        or journal.cfdi_report_id not in (None, cfdi.id)
        or str(journal.cfdi_uuid or identity["uuid"]).upper() != identity["uuid"]
    ):
        raise DirectConflict("creditor_1218_existing_coi_required")
    allowed = {payable.id} if mode == "already_payable" else policy.supplier_accounts
    rows = [
        line
        for line in journal.lines
        if line.cuenta_contable_id in allowed and money(line.haber or 0) > 0
    ]
    if (
        len(rows) != 1
        or money(rows[0].haber) != handoff.amount
        or money(rows[0].debe or 0)
    ):
        raise DirectConflict("creditor_1218_coi_balance_mismatch")
    original_line = rows[0]
    if any(
        (
            line.id != original_line.id
            and line.cuenta_contable_id == original_line.cuenta_contable_id
            and (money(line.debe or 0) or money(line.haber or 0))
        )
        or (
            mode == "supplier_payable"
            and line.cuenta_contable_id == payable.id
            and money(line.haber or 0)
        )
        for entry in journals
        for line in entry.lines
    ):
        raise DirectConflict("creditor_1218_coi_balance_mismatch")
    original = await _account(session, rows[0].cuenta_contable_id, locked=locked)
    if original.codigo != rows[0].cuenta_codigo:
        raise DirectConflict("creditor_1218_coi_balance_mismatch")
    evidence = dict(
        id=str(journal.id),
        date=journal.fecha_poliza.date().isoformat(),
        type=journal.tipo_poliza,
        number=journal.numero_poliza,
        line=rows[0].line_no,
        account=original.codigo,
        amount=str(handoff.amount),
    )
    if mode == "already_payable":
        return [], evidence
    return [
        _line(original, debit=handoff.amount),
        _line(payable, credit=handoff.amount),
    ], evidence


async def review(
    session: Any,
    *,
    actor_id: UUID,
    item_id: UUID,
    fiscal_uuid: str,
    accounting_date: date,
    reason: str,
    mode: str,
    coi_reference: str = "",
    confirm_key: str | None = None,
) -> dict:
    """Build a 1218 preview or confirm exactly the displayed accounting proof."""
    locked = confirm_key is not None
    policy = await _review_policy(
        session, actor_id, "contabilizar" if locked else "ver"
    )
    handoff = await _load_one(session, item_id)
    if locked and not handoff.decision:
        # Keep the canonical statement -> recognition -> fiscal/account lock order.
        await session.execute(
            select(AmexStatementImport.id)
            .where(AmexStatementImport.id == handoff.import_id)
            .with_for_update()
        )
        await lock_recognition(session)
        # The statement and recognition locks serialize confirmation. The
        # handoff is append-only and the runtime cannot lock it FOR UPDATE.
        handoff = await _load_one(session, item_id)
        if not handoff.decision:
            await require_unfrozen(session, handoff.import_id)
    reason = _reason(reason)
    if mode not in MODES:
        raise DirectConflict("creditor_1218_invalid_mode")
    cfdi, identity = await _invoice(
        session,
        policy=policy,
        handoff=handoff,
        fiscal_uuid=fiscal_uuid,
        locked=locked,
    )
    input_hash = digest(
        dict(
            actor=str(actor_id),
            identity=identity,
            accounting_date=accounting_date.isoformat(),
            reason=reason,
            mode=mode,
            coi_reference=coi_reference,
        )
    )
    if handoff.decision:
        decision = handoff.decision
        if decision.proof["input_hash"] != input_hash or (
            confirm_key and confirm_key != decision.proof["confirm_key"]
        ):
            raise DirectConflict("creditor_1218_decision_conflict")
        return _preview(handoff, decision.proof, decision.id)
    receipt = await status_receipt_for_identity(session, cfdi.id, identity)
    if receipt is None or receipt.observed_status != "vigente":
        raise DirectConflict("creditor_1218_sat_status_required")
    if await session.scalar(
        select(DECISIONS.c.id).where(
            or_(
                DECISIONS.c.cfdi_id == cfdi.id,
                DECISIONS.c.fiscal_uuid == identity["uuid"],
            )
        )
    ):
        raise DirectConflict("creditor_1218_invoice_already_used")
    payable = await _account(session, policy.payable, locked=locked)
    receivable = await _account(session, policy.receivable, locked=locked)
    lines, coi = await _coi_plan(
        session,
        handoff=handoff,
        cfdi=cfdi,
        identity=identity,
        policy=policy,
        mode=mode,
        coi_reference=coi_reference,
        payable=payable,
        locked=locked,
    )
    if lines:
        await _open_period(session, accounting_date, locked=locked)
    proof = dict(
        mode=mode,
        lines=lines,
        accounting_date=accounting_date.isoformat(),
        coi_reference=coi_reference,
        coi_poliza_id=coi["id"] if coi else None,
        coi=coi,
        p1218_rfc=policy.p1218_rfc,
        identity=identity,
        status_receipt_id=str(receipt.id),
        input_hash=input_hash,
        sports_receivable_code=receivable.codigo,
        p1218_payable_code=payable.codigo,
        invoice_issued=cfdi.fecha.isoformat() if cfdi.fecha else None,
        invoice_supplier=cfdi.emisor_nombre if mode == "unposted" else None,
    )
    proof["confirm_key"] = digest(
        dict(handoff=str(handoff.id), source=handoff.source_hash, proof=proof)
    )
    if not locked:
        return _preview(handoff, proof)
    if confirm_key != proof["confirm_key"]:
        raise DirectConflict("creditor_1218_preview_changed")
    decision_id = uuid4()
    await session.execute(
        DECISIONS.insert().values(
            id=decision_id,
            handoff_id=handoff.id,
            cfdi_id=cfdi.id,
            fiscal_uuid=identity["uuid"],
            actor_id=actor_id,
            reason=reason,
            sports_receivable_account_id=receivable.id,
            p1218_payable_account_id=payable.id,
            proof=proof,
        )
    )
    return _preview(handoff, proof, decision_id)


def _preview(handoff: Handoff, proof: dict, decision_id: UUID | None = None) -> dict:
    return dict(
        confirm_key=proof["confirm_key"],
        mode=proof["mode"],
        amount=handoff.amount,
        fiscal_uuid=proof["identity"]["uuid"],
        lines=proof["lines"],
        coi_reference=proof["coi_reference"],
        decision_id=decision_id,
    )


async def sports_posting(
    session: Any,
    handoff: Handoff,
    item: Any,
    source: Any,
    expense: Any,
    context: Any,
    liability: Any,
    *,
    locked: bool,
) -> tuple[list[dict], dict]:
    """Prepare only the Sports balance movements and a non-fiscal receipt link."""
    decision = handoff.decision
    if decision is None:
        raise DirectConflict("creditor_1218_review_required")
    try:
        policy = _policy()
    except DirectSchemaUnavailable as exc:
        raise DirectConflict("creditor_1218_policy_unconfigured") from exc
    if (
        not context
        or context.receiver_rfc != policy.sports_rfc
        or handoff.import_id != item.import_id
        or handoff.direct_item_id != item.id
        or not expense
        or not liability
        or decision.sports_receivable_account_id != policy.receivable
        or decision.p1218_payable_account_id != policy.payable
        or decision.proof.get("p1218_rfc") != policy.p1218_rfc
        or handoff.amount != abs(money(source.raw_signed_amount))
    ):
        raise DirectConflict("creditor_1218_source_changed")
    source_hash = await session.scalar(
        text("SELECT amex_direct_no_cfdi_source_hash(:id)"), {"id": item.id}
    )
    if source_hash != handoff.source_hash:
        raise DirectConflict("creditor_1218_source_changed")
    cfdi, identity = await _invoice(
        session,
        policy=policy,
        handoff=handoff,
        fiscal_uuid=decision.fiscal_uuid,
        locked=locked,
    )
    if cfdi.id != decision.cfdi_id or identity != decision.proof["identity"]:
        raise DirectConflict("creditor_1218_source_changed")
    receipt = await status_receipt_for_identity(session, cfdi.id, identity)
    if receipt is None or receipt.observed_status != "vigente":
        raise DirectConflict("creditor_1218_sat_status_required")
    receivable = await _account(session, policy.receivable, locked=locked)
    payable = await _account(session, policy.payable, locked=locked)
    if (
        receivable.id == liability.id
        or receivable.codigo != decision.proof["sports_receivable_code"]
        or payable.codigo != decision.proof["p1218_payable_code"]
    ):
        raise DirectConflict("creditor_1218_account_required")
    lines, coi = await _coi_plan(
        session,
        handoff=handoff,
        cfdi=cfdi,
        identity=identity,
        policy=policy,
        mode=decision.proof["mode"],
        coi_reference=decision.proof["coi_reference"],
        payable=payable,
        locked=locked,
    )
    if lines != decision.proof["lines"] or coi != decision.proof["coi"]:
        raise DirectConflict("creditor_1218_source_changed")
    if lines:
        await _open_period(
            session,
            date.fromisoformat(decision.proof["accounting_date"]),
            locked=locked,
        )
    proof = dict(
        creditor_1218_decision_id=str(decision.id),
        handoff_id=str(handoff.id),
        source_hash=handoff.source_hash,
        sports_receivable_account_id=str(receivable.id),
    )
    meta = dict(
        coverage_kind="creditor_1218",
        direct_item_id=str(item.id),
        expense_id=str(expense.id),
        **proof,
    )
    concept = f"Cargo AMEX a recuperar de 1218 / {handoff.id}"
    return [
        _debit_line(
            code=receivable.codigo,
            account_id=receivable.id,
            amount=handoff.amount,
            concept=concept,
            meta=meta,
            movement="debe_cxc_1218_amex",
        ),
        _credit_line(
            code=liability.codigo,
            account_id=liability.id,
            amount=handoff.amount,
            concept=concept,
            meta=meta,
            movement="haber_amex",
        ),
    ], proof


async def export(session: Any, *, actor_id: UUID, item_id: UUID) -> tuple[bytes, str]:
    """Export the frozen 1218 book only after Sports completes its own cut."""
    await _review_policy(session, actor_id, "exportar")
    handoff = await _load_one(session, item_id)
    decision = handoff.decision
    cut = await session.scalar(
        select(AmexDirectCutItem).where(
            AmexDirectCutItem.direct_item_id == item_id,
            AmexDirectCutItem.coverage_kind == "creditor_1218",
        )
    )
    if (
        not decision
        or not cut
        or not decision.proof["lines"]
        or (cut.snapshot_json or {}).get("creditor_1218_decision_id")
        != str(decision.id)
    ):
        raise DirectConflict("creditor_1218_export_unavailable")
    proof = decision.proof
    fiscal = proof["mode"] == "unposted"
    identity = proof["identity"]
    concept = f"Acreedores 1218 – Sports / {handoff.id}"
    entry = ExpenseCFDI(
        fecha=datetime.fromisoformat(proof["accounting_date"]),
        total=float(handoff.amount),
        iva_amount=0,
        subtotal_amount=float(handoff.amount),
        concepto=concept,
        cuenta_contable=proof["lines"][0]["account"],
        cuenta_contrapartida=proof["p1218_payable_code"],
        cfdi_uuid=identity["uuid"] if fiscal else None,
        cfdi_date=(
            datetime.fromisoformat(proof["invoice_issued"])
            if fiscal and proof.get("invoice_issued")
            else None
        ),
        rfc_emisor=identity["rfc_emisor"] if fiscal else None,
        rfc_receptor=identity["rfc_receptor"] if fiscal else None,
        nombre_emisor=proof.get("invoice_supplier") if fiscal else None,
        allows_missing_cfdi=not fiscal,
        poliza_operation_reference=str(decision.id),
        posting_movements=[
            dict(
                kind="acreedores_1218",
                cuenta=line["account"],
                concepto=concept,
                debe=float(line["debit"]),
                haber=float(line["credit"]),
            )
            for line in proof["lines"]
        ],
    )
    output = generate_coi_poliza_xlsx(
        [entry],
        lote_manifest_rows=[
            ["Empresa", "Plataforma 1218"],
            ["Cargo AMEX", str(item_id)],
            ["Confirmación", str(decision.id)],
            ["Fecha contable", proof["accounting_date"]],
            ["Corte AMEX Sports", str(cut.cut_id)],
            ["UUID CFDI", identity["uuid"]],
            ["Póliza de origen", proof["coi_reference"]],
        ],
    )
    return output, f"AMEX-acreedores-1218-{decision.id}.xlsx"
