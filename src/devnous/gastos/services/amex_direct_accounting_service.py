"""Whole-statement direct recognition and frozen COI exports; never commit."""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import selectinload

from ..models import (
    AccountingClosePeriod,
    AccountingPolizaLine,
    AmexAccountingCut,
    AmexCardAccount,
    AmexDirectAccountingCut,
    AmexDirectCompletionReceipt,
    AmexDirectCutItem,
    AmexDirectPriorCoverage,
    AmexExpenseAccountSettlement,
    AmexExpenseAccountSettlementAllocation,
    AmexRecognitionConsumption,
    AmexRecognitionRepresentation,
    AmexStatementImportItem,
    BudgetConcept,
    CFDIReport,
    CuentaContable,
    ExpenseReport,
)
from .amex_accounting_cut_service import _freeze_cfdi, _freeze_lines
from .amex_accounting_posting_service import (
    ALLOWED_AMEX_LIABILITY_CODES,
    _credit_line,
    _debit_line,
    posting_is_balanced,
)
from .amex_direct_account_treatment_service import (
    account_treatment_snapshot,
    active_account_treatment,
    benefit_line_allowed,
    load_account_treatment_heads,
    treatment_kind,
    validate_account_treatment,
    validate_treatment_accounts,
)
from .amex_direct_common import (
    DirectAccessError,
    DirectConflict,
    DirectResult,
    digest,
    load_items,
    load_statement,
    money,
    record_event,
)
from .amex_direct_creditor_1218_service import load_handoffs, sports_posting
from .amex_direct_effective_source_service import (
    effective_source_for_item,
    load_effective_sources,
)
from .amex_direct_matching_service import (
    _available,
    cfdi_identity,
    current_status_receipt,
    fiscal_source_hash,
)
from .amex_direct_no_cfdi_service import (
    active_decision,
    decision_snapshot,
    load_decision_heads,
    validate_decision,
)
from .amex_expense_account_settlement_service import (
    prepare_settlement,
    prior_source,
    selected_origin,
    settlement_lines,
)
from .amex_recognition_service import (
    activation_reason,
    fiscal_lines,
    load_expenses,
)
from .cfdi_ingestion_service import lock_cfdi_identity
from .employee_debtor_accounting_service import _create_poliza


async def covered_source_proof(session: Any, expense: Any) -> Any:
    """Accept only explicit, posted canonical identity, never amount similarity."""
    if expense is None:
        return None
    consumption = (
        await session.execute(
            select(AmexRecognitionConsumption).where(
                AmexRecognitionConsumption.imported_expense_id == expense.id
            )
        )
    ).scalar_one_or_none()
    if consumption is None:
        consumption = (
            await session.execute(
                select(AmexRecognitionConsumption)
                .join(
                    AmexRecognitionRepresentation,
                    AmexRecognitionRepresentation.consumption_id
                    == AmexRecognitionConsumption.id,
                )
                .where(AmexRecognitionRepresentation.expense_id == expense.id)
            )
        ).scalar_one_or_none()
    if (
        consumption is None
        or consumption.accounting_poliza_id is None
        or consumption.binding_mode == "report_bridge"
    ):
        return None
    if consumption.binding_mode == "direct":
        proof = (
            await session.execute(
                select(AmexDirectCutItem.id).where(
                    AmexDirectCutItem.consumption_id == consumption.id,
                    AmexDirectCutItem.accounting_poliza_id
                    == consumption.accounting_poliza_id,
                )
            )
        ).first()
    else:
        cuts = list(
            (
                await session.execute(
                    select(AmexAccountingCut).where(
                        AmexAccountingCut.accounting_poliza_id
                        == consumption.accounting_poliza_id
                    )
                )
            )
            .scalars()
            .all()
        )
        proof = any(
            str(consumption.id) in (cut.snapshot_json.get("consumption_ids") or [])
            for cut in cuts
        )
    if not proof:
        raise DirectConflict("recognized_source_receipt_incomplete")
    if (
        money(consumption.amount) != money(expense.gasto_cantidad)
        or consumption.currency != expense.currency
    ):
        raise DirectConflict("recognized_source_identity_changed")
    return consumption


async def validate_direct_match(session: Any, item: Any) -> str | None:
    """Revalidate actual fiscal identity and observed status without SOAP."""
    from ..models import AmexStatementDirectContext

    if item.match_status != "matched" or not item.cfdi_id or not item.match_proof:
        return item.match_reason or "fiscal_match_required"
    source = await effective_source_for_item(session, item)
    expense = await session.get(ExpenseReport, source.imported_expense_id)
    context = await session.get(AmexStatementDirectContext, item.context_id)
    cfdi = await session.get(CFDIReport, item.cfdi_id, populate_existing=True)
    if not expense or not context or not cfdi or expense.estado_gasto != "activo":
        return "fiscal_source_missing"
    try:
        identity = cfdi_identity(cfdi)
    except DirectConflict as exc:
        return str(exc)
    if identity["rfc_receptor"] != context.receiver_rfc or digest(
        identity
    ) != item.match_proof.get("cfdi_hash"):
        return "fiscal_identity_changed"
    if (
        item.match_proof.get("source_hash")
        != fiscal_source_hash(item, context, expense, source)
        or expense.cfdi_report_id != item.cfdi_id
    ):
        return "fiscal_source_changed"
    receipt = await current_status_receipt(session, cfdi)
    if (
        not receipt
        or receipt.observed_status != "vigente"
        or receipt.id != item.status_receipt_id
    ):
        return "fresh_vigente_receipt_required"
    if item.merchant_alias_id and not item.match_proof.get("manual"):
        from ..models import AmexMerchantIdentityAlias

        alias = await session.get(
            AmexMerchantIdentityAlias, item.merchant_alias_id, populate_existing=True
        )
        if (
            not alias
            or not alias.active
            or alias.version != item.match_proof.get("alias_version")
            or alias.issuer_rfc != identity["rfc_emisor"]
        ):
            return "merchant_identity_changed"
    if not await _available(
        session, cfdi, expense, shared=bool(expense.cfdi_compartido_confirmado)
    ):
        return "cfdi_global_usage_conflict"
    return None


async def _prepare(
    session: Any, *, actor_id: UUID, import_id: UUID, locked: bool = False
) -> DirectResult:
    statement, state, context, config = await load_statement(
        session,
        actor_id,
        import_id,
        "confirmar" if locked else "ver",
        locked=locked,
        finance=locked,
    )
    cut = (
        await session.execute(
            select(AmexDirectAccountingCut).where(
                AmexDirectAccountingCut.import_id == import_id
            )
        )
    ).scalar_one_or_none()
    items = await load_items(session, import_id, locked=locked)
    sources = await load_effective_sources(session, import_id)
    heads = await load_decision_heads(session, items)
    treatment_heads = await load_account_treatment_heads(session, items)
    card = await session.get(
        AmexCardAccount,
        statement.card_account_id,
        populate_existing=True,
        with_for_update=locked,
    )
    result = DirectResult(
        "ready",
        statement=statement,
        context=context,
        card=card,
        items=items,
        cut=cut,
        source_version=state.source_version,
    )
    completion = (
        await session.execute(
            select(AmexDirectCompletionReceipt).where(
                AmexDirectCompletionReceipt.import_id == import_id
            )
        )
    ).scalar_one_or_none()
    if completion:
        result.status = "completed"
        result.source_key = completion.source_hash
        result.progress["completion_receipt"] = {
            "id": str(completion.id),
            "created_at": str(completion.created_at),
            "source_hash": completion.source_hash,
        }
        result._completion = completion
        return result
    if cut:
        result.status = "existing"
        result.source_key = cut.source_hash
        return result
    creditor_handoffs = await load_handoffs(session, import_id)
    if locked:
        fiscal_ids = {
            handoff.decision.fiscal_uuid
            for handoff in creditor_handoffs.values()
            if handoff.decision is not None
        }
        for fiscal_uuid in sorted(fiscal_ids):
            await lock_cfdi_identity(session, fiscal_uuid)
    expenses = (
        await load_expenses(
            session,
            [
                cast(UUID, sources[item.id].imported_expense_id)
                for item in items
                if sources[item.id].imported_expense_id
            ],
        )
        if locked
        else list(
            (
                await session.execute(
                    select(ExpenseReport)
                    .options(
                        selectinload(ExpenseReport.cfdi_report),
                        selectinload(ExpenseReport.cuenta_contable),
                        selectinload(ExpenseReport.cuenta_iva),
                    )
                    .where(
                        ExpenseReport.id.in_(
                            [
                                sources[item.id].imported_expense_id
                                for item in items
                                if sources[item.id].imported_expense_id
                            ]
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
    )
    by_id: dict[Any, Any] = {expense.id: expense for expense in expenses if expense}
    liability = (
        await session.get(
            CuentaContable,
            card.liability_cuenta_contable_id,
            populate_existing=True,
            with_for_update=locked,
        )
        if card
        else None
    )
    reasons = []
    issues = []
    proofs = {}
    journal = []
    facts = []
    new = []
    settlements = {}
    no_cfdi = {}
    prior_proofs = {}
    account_treatments = {}
    partner_receivables = {}
    creditor_postings = {}
    benefit_budget_scopes = {}
    if not context:
        reasons.append("contexto_fiscal_pendiente")
    if (
        not card
        or not card.active
        or not liability
        or not liability.activo
        or liability.codigo not in ALLOWED_AMEX_LIABILITY_CODES
    ):
        reasons.append("invalid_amex_liability")
    if locked:
        # Statement/global AMEX locks precede all sorted historical ledger locks.
        selected = [await selected_origin(session, item) for item in items]
        line_ids = sorted({UUID(v["origin_line_id"]) for v in selected if v}, key=str)
        if line_ids:
            await session.execute(
                select(AccountingPolizaLine.id)
                .where(AccountingPolizaLine.id.in_(line_ids))
                .order_by(AccountingPolizaLine.id)
                .with_for_update()
            )
    for item in items:
        first_reason = len(reasons)
        expense = by_id.get(sources[item.id].imported_expense_id)
        receipt = await session.get(AmexStatementImportItem, item.import_item_id)
        decision = active_decision(item, heads)
        account_decision = active_account_treatment(item, treatment_heads)
        kind = treatment_kind(item, treatment_heads)
        creditor_handoff = creditor_handoffs.get(item.id)
        fact = {
            "item_id": item.id,
            "no_cfdi_decision": decision_snapshot(decision) if decision else None,
            "source_hash": item.source_hash,
            "source_version": item.source_version,
            "row": receipt.normalized_json if receipt else None,
            "effective_source": sources[item.id].source_json,
            "recovery_revision_id": sources[item.id].recovery_revision_id,
            "recovery_proof_hash": sources[item.id].recovery_proof_hash,
            "effective_period": (
                sources[item.id].period_start,
                sources[item.id].period_end,
            ),
        }
        if account_decision:
            fact["account_treatment"] = account_treatment_snapshot(account_decision)
        if getattr(sources[item.id], "sign_revision_id", None):
            fact["sign_revision_id"] = sources[item.id].sign_revision_id
            fact["sign_row_id"] = sources[item.id].sign_row_id
            fact["sign_proof_hash"] = sources[item.id].sign_proof_hash
        if item.context_id != (
            context.id if context else None
        ) or item.context_version != (context.version if context else None):
            reasons.append("stale_item_context")
        if sources[item.id].movement_kind == "credit":
            if not item.credit_excluded:
                reasons.append("credit_exclusion_required")
        elif sources[item.id].movement_kind != "debit" or not expense:
            reasons.append("statement_row_unresolved")
        elif creditor_handoff:
            fact["creditor_1218_handoff_id"] = creditor_handoff.id
            try:
                if (
                    decision
                    or account_decision
                    or item.accounting_status == "recognized"
                    or await selected_origin(session, item)
                    or await covered_source_proof(session, expense)
                ):
                    raise DirectConflict("creditor_1218_incompatible_source")
                if not creditor_handoff.decision:
                    raise DirectConflict("creditor_1218_review_required")
                reason = await activation_reason(session, [expense])
                if reason:
                    raise DirectConflict(reason)
                lines, proof = await sports_posting(
                    session,
                    creditor_handoff,
                    item,
                    sources[item.id],
                    expense,
                    context,
                    liability,
                    locked=locked,
                )
                journal.extend(lines)
                creditor_posting = {
                    "id": str(creditor_handoff.decision.id),
                    "sports_receivable_account_id": str(
                        creditor_handoff.decision.sports_receivable_account_id
                    ),
                    "proof": proof,
                }
                creditor_postings[str(item.id)] = creditor_posting
                fact["creditor_1218_posting"] = creditor_posting
            except (DirectConflict, DirectAccessError) as exc:
                reasons.append(str(exc))
        else:
            prior = None
            settlement = None
            try:
                prior = await prior_source(
                    session,
                    item=item,
                    source=sources[item.id],
                    context=context,
                    card=card,
                    config=config,
                    actor_id=actor_id,
                )
                if not prior:
                    settlement = await prepare_settlement(
                        session,
                        item=item,
                        context=context,
                        config=config,
                        actor_id=actor_id,
                        source=sources[item.id],
                        locked=locked,
                    )
            except DirectConflict as exc:
                reasons.append(str(exc))
            proof = prior["consumption"] if prior else None
            proofs[item.id] = proof
            if (prior or settlement) and decision:
                reasons.append("no_cfdi_historical_source_conflict")
            if (prior or settlement) and account_decision:
                reasons.append("account_treatment_historical_source_conflict")
            if prior:
                prior_proofs[item.id] = prior
            if settlement:
                settlements[item.id] = settlement
                fact["settlement"] = settlement
                if liability:
                    journal.extend(
                        settlement_lines(
                            settlement,
                            expense_id=expense.id,
                            amount=abs(money(sources[item.id].raw_signed_amount)),
                            liability=liability,
                        )
                    )
            if proof:
                fact["prior"] = {
                    "id": proof.id,
                    "poliza_id": proof.accounting_poliza_id,
                    "amount": proof.amount,
                    "card_id": proof.card_account_id,
                }
                if proof.card_account_id != statement.card_account_id:
                    reasons.append("recognized_source_card_mismatch")
            elif not settlement:
                treatment_accounts = None
                if kind == "unclassified":
                    reasons.append("account_treatment_required")
                if account_decision:
                    try:
                        validate_account_treatment(
                            statement,
                            context,
                            item,
                            sources[item.id],
                            expense,
                            account_decision,
                            config,
                        )
                        treatment_accounts = await validate_treatment_accounts(
                            session,
                            statement,
                            account_decision,
                            config,
                            actor_id=actor_id,
                            locked=locked,
                        )
                        account_treatments[item.id] = account_decision
                    except (DirectConflict, DirectAccessError) as exc:
                        reasons.append(str(exc))
                if decision:
                    try:
                        validate_decision(
                            statement,
                            context,
                            item,
                            sources[item.id],
                            expense,
                            decision,
                            **(
                                {
                                    "expected_treatment": "full_amount_partner_receivable_no_tax"
                                }
                                if kind == "partner_receivable"
                                else {}
                            ),
                        )
                        if await covered_source_proof(session, expense):
                            raise DirectConflict("recognized_source_immutable")
                        no_cfdi[item.id] = decision
                    except DirectConflict as exc:
                        reasons.append(str(exc))
                else:
                    reason = await validate_direct_match(session, item)
                    if reason:
                        reasons.append(reason)
                concept = None
                assignment = None
                if kind != "partner_receivable":
                    if (
                        item.budget_status != "assigned"
                        or not item.budget_assignment_id
                    ):
                        reasons.append("budget_assignment_required")
                    concept = (
                        await session.get(
                            BudgetConcept,
                            item.budget_concept_id,
                            populate_existing=True,
                            with_for_update=locked,
                        )
                        if item.budget_concept_id
                        else None
                    )
                    if (
                        not concept
                        or not concept.active
                        or concept.budget_direction != "expense"
                        or not concept.cuenta_contable_id
                        or concept.cuenta_contable_id != expense.cuenta_contable_id
                        or expense.contra_cuenta_contable_id
                        != (liability.id if liability else None)
                    ):
                        reasons.append("budget_account_mapping_required")
                    assignment = (
                        (
                            await session.execute(
                                text(
                                    """SELECT a.*,l.budget_concept_id,l.tournament_id,
                                    l.tournament_code,v.edition_year,
                                    v.status AS version_status
                                    FROM budget_movement_assignments a
                                    JOIN budget_lines l ON l.id=a.budget_line_id
                                    JOIN budget_versions v
                                    ON v.id=a.budget_version_id WHERE a.id=:id"""
                                    + (" FOR UPDATE OF a,l,v" if locked else "")
                                ),
                                {"id": item.budget_assignment_id},
                            )
                        )
                        .mappings()
                        .first()
                        if item.budget_assignment_id
                        else None
                    )
                    if (
                        not assignment
                        or str(assignment["movement_key"]) != f"expense:{expense.id}"
                        or assignment["budget_line_id"] != item.budget_line_id
                        or assignment["budget_version_id"] != item.budget_version_id
                        or assignment["budget_concept_id"] != item.budget_concept_id
                        or assignment["edition_year"] != item.edition_year
                    ):
                        reasons.append("budget_assignment_changed")
                    elif assignment["version_status"] not in {
                        "approved",
                        "frozen",
                    } and not (
                        config.get("allow_draft_reforecast") is True
                        and assignment["version_status"] in {"draft", "reforecast"}
                    ):
                        reasons.append("budget_version_not_operational")
                    if kind == "benefit_expense" and assignment:
                        try:
                            if not account_decision or not benefit_line_allowed(
                                config,
                                account_decision.actor_id,
                                {
                                    **dict(assignment),
                                    "id": assignment["budget_line_id"],
                                },
                            ):
                                reasons.append("benefit_budget_line_scope_denied")
                            else:
                                benefit_budget_scopes[item.id] = {
                                    key: assignment[key]
                                    for key in (
                                        "budget_line_id",
                                        "budget_version_id",
                                        "budget_concept_id",
                                        "tournament_id",
                                        "tournament_code",
                                        "edition_year",
                                    )
                                }
                                benefit_budget_scopes[item.id][
                                    "budget_assignment_id"
                                ] = assignment["id"]
                                benefit_budget_scopes[item.id] = json.loads(
                                    json.dumps(
                                        benefit_budget_scopes[item.id], default=str
                                    )
                                )
                        except DirectAccessError as exc:
                            reasons.append(str(exc))
                elif treatment_accounts:
                    try:
                        journal.extend(
                            partner_receivable_lines(
                                item,
                                expense,
                                account_decision,
                                treatment_accounts["debtor"],
                                liability,
                                sources[item.id],
                                no_cfdi_decision=decision,
                            )
                        )
                        partner_receivables[item.id] = account_decision
                    except DirectConflict as exc:
                        reasons.append(str(exc))
                cfdi = (
                    await session.get(CFDIReport, item.cfdi_id)
                    if item.cfdi_id
                    else None
                )
                fact.update(
                    expense={
                        c.name: getattr(expense, c.name)
                        for c in expense.__table__.columns
                    },
                    cfdi=cfdi_identity(cfdi) if cfdi else None,
                    assignment=(
                        (dict(assignment) if assignment else None)
                        if kind != "partner_receivable"
                        else None
                    ),
                    concept=(
                        {
                            c.name: getattr(concept, c.name)
                            for c in concept.__table__.columns
                        }
                        if kind != "partner_receivable" and concept
                        else None
                    ),
                )
                if not decision and kind != "partner_receivable":
                    new.append(expense)
        for code in dict.fromkeys(reasons[first_reason:]):
            responsible = "Contabilidad"
            next_action = "Revisar evidencia y resolver el bloqueo del cargo"
            if code.startswith("budget_"):
                responsible = "Control Presupuestal"
                next_action = (
                    "Revisar clasificación y asignación de partida presupuestal"
                )
            elif code == "creditor_1218_review_required":
                responsible = "Contabilidad 1218"
                next_action = "Revisar el cargo en Acreedores de 1218"
            elif code == "creditor_1218_correction_open":
                responsible = "Finanzas y Contabilidad 1218"
                next_action = "Resolver el expediente de corrección antes del corte"
            issues.append(
                {
                    "item_id": str(item.id),
                    "row_number": sources[item.id].source_json.get("row_number"),
                    "reason": code,
                    "responsible": responsible,
                    "next_action": next_action,
                }
            )
        facts.append(fact)
    if no_cfdi:
        reason = await activation_reason(
            session, [by_id[sources[i].imported_expense_id] for i in no_cfdi]
        )
        if reason:
            reasons.append(reason)
        for item in items:
            if (
                item.id not in no_cfdi
                or treatment_kind(item, treatment_heads) == "partner_receivable"
            ):
                continue
            expense = by_id[sources[item.id].imported_expense_id]
            account = (
                await session.get(
                    CuentaContable,
                    expense.cuenta_contable_id,
                    populate_existing=True,
                    with_for_update=locked,
                )
                if expense.cuenta_contable_id
                else None
            )
            if not account or not account.activo or not account.codigo or not liability:
                reasons.append("budget_account_mapping_required")
                continue
            journal.extend(
                no_cfdi_lines(
                    item,
                    expense,
                    no_cfdi[item.id],
                    account,
                    liability,
                    sources[item.id],
                )
            )
    if new:
        reason = await activation_reason(session, new)
        if reason:
            reasons.append(reason)
        if not reasons:
            lines, total, reason = await fiscal_lines(
                session, new, strict_direct=True, lock=locked
            )
            if reason:
                reasons.append(reason)
            else:
                assert liability is not None
                journal = [*journal, *(lines or [])]
                item_by_expense = {
                    str(sources[i.id].imported_expense_id): i
                    for i in items
                    if sources[i.id].imported_expense_id
                }
                for line in journal:
                    if (line.get("raw_row_json") or {}).get("coverage_kind") in {
                        "settlement",
                        "new_no_cfdi",
                        "partner_receivable",
                        "creditor_1218",
                    }:
                        continue
                    metadata = line.get("raw_row_json") or {}
                    item = item_by_expense[metadata["expense_id"]]
                    expense = by_id[sources[item.id].imported_expense_id]
                    line["raw_row_json"] = {
                        **metadata,
                        "source_kind": "amex_direct",
                        "budget_assignment_id": str(item.budget_assignment_id),
                        "budget_concept_id": str(item.budget_concept_id),
                        "tournament_id": (
                            str(item.tournament_id) if item.tournament_id else None
                        ),
                        "project": expense.proyecto,
                        "edicion": item.edition_year,
                    }
                for expense in new:
                    journal.append(
                        _credit_line(
                            code=liability.codigo,
                            account_id=liability.id,
                            amount=money(expense.gasto_cantidad),
                            concept=expense.concepto,
                            meta={
                                "expense_id": str(expense.id),
                                "source_kind": "amex_direct",
                                "budget_concept_id": str(expense.budget_concept_id),
                                "budget_assignment_id": str(
                                    item_by_expense[
                                        str(expense.id)
                                    ].budget_assignment_id
                                ),
                                "project": expense.proyecto,
                            },
                            movement="haber_amex",
                        )
                    )
                if not posting_is_balanced(journal):
                    reasons.append("unbalanced_direct_journal")
    elif (
        not reasons
        and not settlements
        and not prior_proofs
        and not no_cfdi
        and not partner_receivables
        and not creditor_postings
    ):
        reasons.append("statement_has_no_debit_activity")
    if partner_receivables:
        reason = await activation_reason(
            session,
            [by_id[sources[i].imported_expense_id] for i in partner_receivables],
        )
        if reason:
            reasons.append(reason)
    for line in journal:
        expense_key = (line.get("raw_row_json") or {}).get("expense_id")
        for item_id, treatment_decision in account_treatments.items():
            if expense_key == str(sources[item_id].imported_expense_id):
                line["raw_row_json"] = {
                    **(line.get("raw_row_json") or {}),
                    "account_treatment_decision_id": str(treatment_decision.id),
                    # Fiscal no-CFDI treatment is a distinct, already sealed
                    # field. Preserve it while adding the destination proof.
                    "treatment": (line.get("raw_row_json") or {}).get(
                        "treatment", treatment_decision.treatment
                    ),
                    "account_treatment_kind": treatment_decision.treatment,
                    "account_treatment": account_treatment_snapshot(treatment_decision),
                    **(
                        {"budget_scope": benefit_budget_scopes[item_id]}
                        if item_id in benefit_budget_scopes
                        else {}
                    ),
                }
                break
    if journal and not posting_is_balanced(journal):
        reasons.append("unbalanced_direct_journal")
    from .amex_direct_fiscal_evidence_service import (
        read_direct_cfdi_fiscal_evidence_batch,
    )

    evidence_expenses = [
        *new,
        *(by_id[sources[i].imported_expense_id] for i in partner_receivables),
    ]
    fiscal_ids = {
        expense.cfdi_report_id
        for expense in evidence_expenses
        if expense.cfdi_report_id
    }
    fiscal_cfdis = (
        list(
            (
                await session.execute(
                    select(CFDIReport).where(CFDIReport.id.in_(fiscal_ids))
                )
            )
            .scalars()
            .all()
        )
        if fiscal_ids
        else []
    )
    evidence_by_cfdi = (
        await read_direct_cfdi_fiscal_evidence_batch(
            session,
            fiscal_cfdis,
            receiver_rfc=context.receiver_rfc if context else "",
            company_code=context.company_code if context else None,
        )
        if fiscal_cfdis
        else {}
    )
    fiscal_evidence = {
        str(item.id): evidence_by_cfdi[
            str(by_id[sources[item.id].imported_expense_id].cfdi_report_id)
        ]
        for item in items
        if sources[item.id].imported_expense_id in by_id
        and str(by_id[sources[item.id].imported_expense_id].cfdi_report_id)
        in evidence_by_cfdi
    }
    result.source_key = digest(
        {
            "fiscal_evidence": fiscal_evidence,
            "context": context.payload_hash if context else None,
            "version": state.source_version,
            "facts": facts,
            "card": (
                {c.name: getattr(card, c.name) for c in card.__table__.columns}
                if card
                else None
            ),
            "liability": (
                {
                    c.name: getattr(liability, c.name)
                    for c in liability.__table__.columns
                }
                if liability
                else None
            ),
            "lines": journal,
        }
    )
    result.status = "pending" if reasons else "ready"
    result.reason = reasons[0] if reasons else None
    result.progress = {
        "exceptions": list(dict.fromkeys(reasons)),
        "issues": issues,
        "global_issues": [
            {
                "reason": code,
                "responsible": "Contabilidad",
                "next_action": "Revisar configuración y evidencia del estado",
            }
            for code in dict.fromkeys(reasons)
            if code not in {issue["reason"] for issue in issues}
        ],
        "original_period_start": statement.period_start,
        "original_period_end": statement.period_end,
        "effective_period_start": (
            min(v.period_start for v in sources.values())
            if sources
            else statement.period_start
        ),
        "effective_period_end": (
            max(v.period_end for v in sources.values())
            if sources
            else statement.period_end
        ),
        "fiscal_evidence": fiscal_evidence,
        "no_cfdi_count": len(no_cfdi),
        "new_count": len(new)
        + len(no_cfdi)
        + sum(i not in no_cfdi for i in partner_receivables)
        + len(creditor_postings),
        "partner_receivable_count": len(partner_receivables),
        "settlement_count": len(settlements),
        "completion_only": bool(prior_proofs)
        and not new
        and not settlements
        and not no_cfdi
        and not partner_receivables
        and not creditor_postings,
        "prior_count": sum(bool(v) for v in proofs.values()),
        "lines": _freeze_lines(journal),
    }
    result.progress["no_cfdi_decisions"] = {
        str(k): decision_snapshot(v) for k, v in no_cfdi.items()
    }
    if account_treatments:
        result.progress["account_treatments"] = {
            str(k): account_treatment_snapshot(v) for k, v in account_treatments.items()
        }
    if partner_receivables:
        result.progress["partner_receivable_items"] = [
            str(k) for k in partner_receivables
        ]
    if creditor_handoffs:
        states = {
            "confirmed_1218": "confirmed",
            "pending_1218": "pending",
        }
        result.progress["creditor_1218_items"] = {
            str(item_id): states.get(handoff.effective_state, handoff.effective_state)
            for item_id, handoff in creditor_handoffs.items()
        }
    result._creditor_1218_postings = creditor_postings
    result._settlements = settlements
    result._prior_proofs = prior_proofs
    result._sources = sources
    result._expenses = by_id
    result._proofs = proofs
    result._lines = journal
    result._liability = liability
    return result


async def preview_direct_accounting(
    session: Any, *, actor_id: UUID, import_id: UUID
) -> DirectResult:
    """Pure local preview; no status query, mutation or implicit autoflush."""
    with session.no_autoflush:
        return await _prepare(session, actor_id=actor_id, import_id=import_id)


async def confirm_direct_accounting(
    session: Any,
    *,
    actor_id: UUID,
    import_id: UUID,
    expected_source_key: str,
    expected_source_version: int,
    accounting_date: date,
    confirmed: bool,
    reason: str = "",
    idempotency_key: str,
) -> DirectResult:
    payload = {
        "source_key": expected_source_key,
        "source_version": expected_source_version,
        "accounting_date": str(accounting_date),
        "reason": reason.strip(),
        "idempotency_key": idempotency_key,
    }
    result = await _prepare(
        session, actor_id=actor_id, import_id=import_id, locked=True
    )
    sources = result._sources
    if result.status == "completed":
        if result._completion.payload_hash == digest(payload):
            return result
        return DirectResult(
            "pending", "direct_completion_request_conflict", progress=result.progress
        )
    if result.cut:
        if result.cut.payload_hash == digest(payload):
            return result
        return DirectResult("pending", "direct_cut_request_conflict", cut=result.cut)
    if result.status != "ready":
        return result
    if not confirmed or not idempotency_key:
        return DirectResult("pending", "direct_confirmation_required")
    if (
        result.source_key != expected_source_key
        or result.source_version != expected_source_version
    ):
        return DirectResult("pending", "stale_direct_source")
    if (
        not min(source.period_start for source in sources.values())
        <= accounting_date
        <= max(source.period_end for source in sources.values())
    ):
        return DirectResult("pending", "accounting_date_outside_statement")
    from samchat.budgets.service import _date_in_edition_year

    creditor_postings = result._creditor_1218_postings
    if any(
        not _date_in_edition_year(accounting_date, item.edition_year)
        for item in result.items
        if sources[item.id].movement_kind == "debit"
        and not result._proofs.get(item.id)
        and item.id not in result._settlements
        and str(item.id) not in result.progress.get("partner_receivable_items", [])
        and str(item.id) not in creditor_postings
    ):
        return DirectResult("pending", "accounting_date_outside_budget_edition")
    if result.progress.get("completion_only"):
        return await _complete_prior_statement(
            session, result=result, actor_id=actor_id, payload=payload
        )
    periods = list(
        (
            await session.execute(
                select(AccountingClosePeriod)
                .where(
                    AccountingClosePeriod.fiscal_year == accounting_date.year,
                    AccountingClosePeriod.fiscal_month == accounting_date.month,
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not periods:
        return DirectResult("pending", "explicit_open_accounting_period_required")
    if any(period.status != "open" for period in periods):
        return DirectResult("pending", "closed_amex_accounting_period")
    async with session.begin_nested():
        poliza = await _create_poliza(
            session,
            origen="amex_direct",
            numero_poliza=f"AMEX-DIRECT-{str(import_id)[:8]}",
            fecha=datetime.combine(accounting_date, datetime.min.time()),
            beneficiario_nombre=result.card.cardholder_name,
            concepto=f"Estado AMEX {import_id}",
            lines=result._lines,
        )
        await session.flush()
        memberships = []
        partidas = []
        for item in result.items:
            expense = result._expenses.get(sources[item.id].imported_expense_id)
            prior = result._proofs.get(item.id)
            item_key = str(item.id)
            creditor_posting = creditor_postings.get(item_key)
            if sources[item.id].movement_kind == "credit":
                coverage = "credit_exclusion"
            elif prior:
                coverage = "prior"
            elif item.id in result._settlements:
                coverage = "settlement"
            elif creditor_posting:
                coverage = "creditor_1218"
            elif item_key in result.progress.get("partner_receivable_items", []):
                coverage = "partner_receivable"
            elif item_key in result.progress.get("no_cfdi_decisions", {}):
                coverage = "new_no_cfdi"
            else:
                coverage = "new"
            consumption = prior
            if coverage in {
                "new",
                "new_no_cfdi",
                "partner_receivable",
                "creditor_1218",
            }:
                assert expense is not None
                if creditor_posting:
                    classification = {
                        "treatment": "creditor_1218",
                        "creditor_1218_decision_id": creditor_posting["id"],
                        "sports_receivable_account_id": creditor_posting[
                            "sports_receivable_account_id"
                        ],
                    }
                elif coverage == "partner_receivable":
                    classification = {
                        "treatment": "partner_receivable",
                        "debtor_account_id": result.progress["account_treatments"][
                            item_key
                        ]["debtor_account_id"],
                    }
                else:
                    classification = {
                        "budget_concept_id": str(item.budget_concept_id),
                        "budget_assignment_id": str(item.budget_assignment_id),
                    }
                consumption = AmexRecognitionConsumption(
                    id=uuid4(),
                    source_kind="statement",
                    binding_mode="direct",
                    imported_expense_id=expense.id,
                    card_account_id=result.card.id,
                    amount=money(expense.gasto_cantidad),
                    currency="MXN",
                    economic_date=expense.fecha.date(),
                    liability_account_id=result._liability.id,
                    liability_code=result._liability.codigo,
                    classification_json={
                        **classification,
                        "context_id": str(result.context.id),
                        **(
                            {"no_cfdi_decision_id": str(item.no_cfdi_decision_id)}
                            if str(item.id)
                            in result.progress.get("no_cfdi_decisions", {})
                            else {}
                        ),
                        **(
                            {
                                "account_treatment_decision_id": str(
                                    item.account_treatment_decision_id
                                )
                            }
                            if str(item.id)
                            in result.progress.get("account_treatments", {})
                            else {}
                        ),
                    },
                    accounting_poliza_id=poliza.id,
                    actor_id=actor_id,
                )
                session.add(consumption)
                await session.flush()
                session.add(
                    AmexRecognitionRepresentation(
                        consumption_id=consumption.id,
                        expense_id=expense.id,
                        role="statement",
                    )
                )
            item.accounting_status = (
                "recognized" if coverage != "credit_exclusion" else "excluded"
            )
            lines = [
                line
                for line in result._lines
                if (line.get("raw_row_json") or {}).get("expense_id")
                == str(sources[item.id].imported_expense_id)
            ]
            retention_proof = []
            if expense and coverage == "new":
                from .expense_accounting_service import build_expense_accounting_preview

                preview = await build_expense_accounting_preview(
                    session, expense, strict_direct=True
                )
                retention_proof = [
                    {
                        "impuesto": tax["impuesto"],
                        "importe": str(money(tax["importe"])),
                        "cuenta_contable_id": tax["account"]["cuenta_contable_id"],
                        "cuenta_codigo": tax["account"]["codigo"],
                    }
                    for tax in (preview.get("taxes") or {}).get("retenciones", [])
                    if money(tax["importe"]) > 0
                ]
                if retention_proof:
                    from ..models import AmexStatementDirectState

                    before_mapping = dict(expense.retencion_cuentas_json or {})
                    mapping = dict(before_mapping)
                    for tax in retention_proof:
                        existing = str(mapping.get(tax["impuesto"]) or "").strip()
                        if existing and existing != tax["cuenta_contable_id"]:
                            raise DirectConflict("retention_account_mapping_conflict")
                        mapping[tax["impuesto"]] = tax["cuenta_contable_id"]
                    if mapping != before_mapping:
                        expense.retencion_cuentas_json = mapping
                        state = await session.get(AmexStatementDirectState, import_id)
                        await record_event(
                            session,
                            item,
                            state,
                            actor_id,
                            "canonical_retention_mapping",
                            {
                                "source": "canonical_fiscal_preview",
                                "before": before_mapping,
                                "resolved": retention_proof,
                            },
                            bump=False,
                        )
            fact = {
                "no_cfdi_decision_id": (
                    str(item.no_cfdi_decision_id)
                    if str(item.id) in result.progress.get("no_cfdi_decisions", {})
                    else None
                ),
                "taxes": None,
                "no_cfdi_decision": result.progress.get("no_cfdi_decisions", {}).get(
                    str(item.id)
                ),
                "context_version": result.context.version,
                "source_version": item.source_version,
                "source_hash": item.source_hash,
                "settlement_proof": json.loads(
                    json.dumps(result._settlements.get(item.id), default=str)
                ),
                "fiscal_retention_proof": retention_proof,
                "accounting_poliza_id": (
                    str(consumption.accounting_poliza_id)
                    if consumption
                    else str(poliza.id) if coverage == "settlement" else None
                ),
                "direct_item_id": str(item.id),
                "expense_id": (
                    str(sources[item.id].imported_expense_id) if expense else None
                ),
                "amount": str(money(expense.gasto_cantidad)) if expense else None,
                "bank_signed_amount": (
                    str(sources[item.id].raw_signed_amount)
                    if sources[item.id].raw_signed_amount is not None
                    else None
                ),
                "concepto": (
                    expense.concepto
                    if expense
                    else sources[item.id].source_json.get("description")
                ),
                "coverage_kind": coverage,
                "consumption_id": str(consumption.id) if consumption else None,
                "cfdi": (
                    _freeze_cfdi(expense.cfdi_report)
                    if expense
                    and (
                        coverage == "new"
                        or (coverage == "partner_receivable" and expense.cfdi_report_id)
                    )
                    else (
                        result._settlements[item.id]["origin_cfdi_json"]
                        if coverage == "settlement"
                        else None
                    )
                ),
                "journal_lines": _freeze_lines(lines),
                "source": sources[item.id].source_json,
                "recovery_revision_id": (
                    str(sources[item.id].recovery_revision_id)
                    if sources[item.id].recovery_revision_id
                    else None
                ),
                "recovery_proof_hash": sources[item.id].recovery_proof_hash,
                "context_id": str(result.context.id),
                "budget_assignment_id": (
                    str(item.budget_assignment_id)
                    if item.budget_assignment_id
                    else None
                ),
            }
            if creditor_posting:
                fact["creditor_1218_decision_id"] = creditor_posting["id"]
                fact["creditor_1218_proof"] = creditor_posting["proof"]
            if str(item.id) in result.progress.get("account_treatments", {}):
                fact["account_treatment_decision_id"] = str(
                    item.account_treatment_decision_id
                )
                fact["cfdi_id"] = str(item.cfdi_id) if item.cfdi_id else None
                fact["account_treatment"] = result.progress["account_treatments"][
                    str(item.id)
                ]
            if getattr(sources[item.id], "sign_revision_id", None):
                fact.update(
                    sign_revision_id=str(sources[item.id].sign_revision_id),
                    sign_row_id=str(sources[item.id].sign_row_id),
                    sign_proof_hash=sources[item.id].sign_proof_hash,
                )
            partidas.append(fact)
            memberships.append((item, consumption, coverage, fact))
        await session.flush()
        cut = AmexDirectAccountingCut(
            id=uuid4(),
            import_id=import_id,
            context_id=result.context.id,
            context_version=result.context.version,
            source_version=result.source_version,
            source_hash=result.source_key,
            payload_hash=digest(payload),
            accounting_poliza_id=poliza.id,
            accounting_date=accounting_date,
            actor_id=actor_id,
            snapshot_json={
                "version": 1,
                "kind": "direct",
                "partidas": partidas,
                "lines": _freeze_lines(result._lines),
                "request": payload,
                "original_period": {
                    "start": str(result.statement.period_start),
                    "end": str(result.statement.period_end),
                },
                "effective_period": {
                    "start": str(
                        min(source.period_start for source in sources.values())
                    ),
                    "end": str(max(source.period_end for source in sources.values())),
                },
                "recovery_revision_ids": sorted(
                    {
                        str(source.recovery_revision_id)
                        for source in sources.values()
                        if source.recovery_revision_id
                    }
                ),
                "fiscal_evidence_version": "amex_direct_fiscal_evidence_v1",
                "fiscal_evidence": result.progress.get("fiscal_evidence", {}),
                "context": {
                    c.name: str(getattr(result.context, c.name))
                    for c in result.context.__table__.columns
                },
            },
        )
        session.add(cut)
        await session.flush()
        for item, consumption, coverage, fact in memberships:
            session.add(
                AmexDirectCutItem(
                    cut_id=cut.id,
                    direct_item_id=item.id,
                    import_item_id=item.import_item_id,
                    imported_expense_id=sources[item.id].imported_expense_id,
                    consumption_id=consumption.id if consumption else None,
                    accounting_poliza_id=(
                        consumption.accounting_poliza_id
                        if consumption
                        else poliza.id if coverage == "settlement" else None
                    ),
                    coverage_kind=coverage,
                    no_cfdi_decision_id=(
                        item.no_cfdi_decision_id
                        if str(item.id) in result.progress.get("no_cfdi_decisions", {})
                        else None
                    ),
                    account_treatment_decision_id=(
                        item.account_treatment_decision_id
                        if str(item.id) in result.progress.get("account_treatments", {})
                        else None
                    ),
                    source_hash=item.source_hash,
                    snapshot_json=fact,
                )
            )
        await session.flush()
        await _persist_coverage(
            session,
            result=result,
            cut=cut,
            poliza=poliza,
            actor_id=actor_id,
            payload=payload,
        )
        # Force deferred owner guards inside this savepoint, not caller commit.
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        await session.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    return DirectResult(
        "recognized",
        statement=result.statement,
        context=result.context,
        card=result.card,
        items=result.items,
        cut=cut,
        poliza=poliza,
        source_key=result.source_key,
        source_version=result.source_version,
    )


async def _persist_prior(
    session: Any,
    *,
    result: DirectResult,
    item: Any,
    actor_id: UUID,
    cut: Any = None,
    completion: Any = None,
) -> None:
    prior = result._prior_proofs[item.id]
    consumption = prior["consumption"]
    session.add(
        AmexDirectPriorCoverage(
            import_id=result.statement.id,
            direct_item_id=item.id,
            imported_expense_id=result._sources[item.id].imported_expense_id,
            consumption_id=consumption.id,
            representation_id=prior["representation"].id,
            original_cut_id=prior["cut"].id if prior["cut"] else None,
            original_direct_cut_id=(
                prior["direct_cut"].id if prior["direct_cut"] else None
            ),
            accounting_poliza_id=consumption.accounting_poliza_id,
            card_account_id=result.card.id,
            context_id=result.context.id,
            amount=money(consumption.amount),
            currency=consumption.currency,
            cut_id=cut.id if cut else None,
            completion_receipt_id=completion.id if completion else None,
            source_hash=item.source_hash,
            proof_json={
                "selection": prior.get("selection"),
                "consumption_id": str(consumption.id),
            },
            actor_id=actor_id,
        )
    )


async def _persist_coverage(
    session: Any,
    *,
    result: DirectResult,
    cut: Any,
    poliza: Any,
    actor_id: UUID,
    payload: dict,
) -> None:
    ledger = (
        (
            await session.execute(
                select(AccountingPolizaLine).where(
                    AccountingPolizaLine.poliza_id == poliza.id
                )
            )
        )
        .scalars()
        .all()
    )
    for item in result.items:
        if item.id in result._prior_proofs:
            await _persist_prior(
                session, result=result, item=item, actor_id=actor_id, cut=cut
            )
        proof = result._settlements.get(item.id)
        if not proof:
            continue
        source = result._sources[item.id]
        settlement = AmexExpenseAccountSettlement(
            import_id=result.statement.id,
            direct_item_id=item.id,
            imported_expense_id=source.imported_expense_id,
            context_id=result.context.id,
            card_account_id=result.card.id,
            cut_id=cut.id,
            accounting_poliza_id=poliza.id,
            amount=abs(source.raw_signed_amount),
            currency="MXN",
            source_hash=item.source_hash,
            payload_hash=digest(payload),
            actor_id=actor_id,
            reason=proof["selection"]["reason"],
            proof_json=json.loads(json.dumps(proof, default=str)),
        )
        session.add(settlement)
        await session.flush()
        own = [
            entry
            for entry in ledger
            if (entry.raw_row_json or {}).get("expense_id")
            == str(source.imported_expense_id)
        ]
        debit = next(entry for entry in own if money(entry.debe or 0) > 0)
        credit = next(entry for entry in own if money(entry.haber or 0) > 0)
        session.add(
            AmexExpenseAccountSettlementAllocation(
                settlement_id=settlement.id,
                **{
                    k: proof[k]
                    for k in (
                        "origin_poliza_id",
                        "origin_line_id",
                        "origin_expense_id",
                        "origin_document_id",
                        "origin_cuenta_gastos_id",
                        "origin_account_id",
                        "origin_account_code",
                    )
                },
                destination_debit_line_id=debit.id,
                destination_credit_line_id=credit.id,
                amount=abs(source.raw_signed_amount),
                proof_json=settlement.proof_json,
            )
        )
    await session.flush()


async def _complete_prior_statement(
    session: Any, *, result: DirectResult, actor_id: UUID, payload: dict
) -> DirectResult:
    import json

    with session.no_autoflush:
        facts = []
        for item in result.items:
            source = result._sources[item.id]
            prior = result._prior_proofs.get(item.id)
            facts.append(
                {
                    "direct_item_id": str(item.id),
                    "source_hash": item.source_hash,
                    "source": source.source_json,
                    "effective_source": source.source_json,
                    "coverage_kind": "prior" if prior else "credit_exclusion",
                    "consumption_id": str(prior["consumption"].id) if prior else None,
                    "accounting_poliza_id": (
                        str(prior["consumption"].accounting_poliza_id)
                        if prior
                        else None
                    ),
                }
            )
    async with session.begin_nested():
        receipt = AmexDirectCompletionReceipt(
            import_id=result.statement.id,
            context_id=result.context.id,
            context_version=result.context.version,
            source_version=result.source_version,
            source_hash=result.source_key,
            payload_hash=digest(payload),
            actor_id=actor_id,
            snapshot_json=json.loads(
                json.dumps(
                    {
                        "version": 1,
                        "kind": "prior_only",
                        "partidas": facts,
                        "request": payload,
                    },
                    default=str,
                )
            ),
        )
        # Freeze projection state before inserting the receipt.
        for item in result.items:
            item.accounting_status = (
                "recognized" if item.id in result._prior_proofs else "excluded"
            )
        await session.flush()
        session.add(receipt)
        await session.flush()
        for item in result.items:
            if item.id in result._prior_proofs:
                await _persist_prior(
                    session,
                    result=result,
                    item=item,
                    actor_id=actor_id,
                    completion=receipt,
                )
        await session.flush()
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        await session.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    result.status = "completed"
    result.progress["completion_receipt"] = {
        "id": str(receipt.id),
        "created_at": str(receipt.created_at),
        "source_hash": receipt.source_hash,
    }
    return result


async def export_direct_cut(
    session: Any, *, actor_id: UUID, import_id: UUID, format: str
) -> tuple[bytes, str, str]:
    """Export frozen evidence after current scope validation, without XML reads."""
    from .amex_cut_export_service import cut_expense_cfdis
    from .coi_poliza_exporter import (
        generate_coi_poliza_csv,
        generate_coi_poliza_xlsx,
        generate_coi_poliza_zip,
    )

    with session.no_autoflush:
        statement, state, context, config = await load_statement(
            session, actor_id, import_id, "exportar", finance=True
        )
        cut = (
            await session.execute(
                select(AmexDirectAccountingCut).where(
                    AmexDirectAccountingCut.import_id == import_id
                )
            )
        ).scalar_one_or_none()
        if not cut:
            raise DirectConflict("direct_cut_required")
        rows = cut_expense_cfdis(cut)
        generators = {
            "csv": (generate_coi_poliza_csv, "text/csv"),
            "xlsx": (
                generate_coi_poliza_xlsx,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
            "zip": (generate_coi_poliza_zip, "application/zip"),
        }
        if format not in generators:
            raise DirectConflict("unsupported_export_format")
        generate, mime = generators[format]
        return cast(Any, generate)(rows), f"AMEX_directo_{cut.id}.{format}", mime


def no_cfdi_lines(
    item: Any, expense: Any, decision: Any, account: Any, liability: Any, source: Any
) -> list[dict[str, Any]]:
    """Post full bank amount; no tax base, withholding, tip or fiscal identity."""
    metadata = {
        "expense_id": str(expense.id),
        "direct_item_id": str(item.id),
        "source_kind": "amex_direct",
        "coverage_kind": "new_no_cfdi",
        "budget_concept_id": str(item.budget_concept_id),
        "budget_assignment_id": str(item.budget_assignment_id),
        "no_cfdi_decision_id": str(decision.id),
        "treatment": decision.treatment,
        "project": expense.proyecto,
        "edicion": item.edition_year,
    }
    amount = abs(money(source.raw_signed_amount))
    return [
        _debit_line(
            code=account.codigo,
            account_id=account.id,
            amount=amount,
            concept=expense.concepto,
            meta=metadata,
            movement="debe_gasto_sin_cfdi",
        ),
        _credit_line(
            code=liability.codigo,
            account_id=liability.id,
            amount=amount,
            concept=expense.concepto,
            meta=metadata,
            movement="haber_amex",
        ),
    ]


def partner_receivable_lines(
    item: Any,
    expense: Any,
    treatment_decision: Any,
    account: Any,
    liability: Any,
    source: Any,
    *,
    no_cfdi_decision: Any = None,
) -> list[dict[str, Any]]:
    """Recognize the exact bank debit as a partner asset, never as an expense."""
    import re

    if (
        not treatment_decision
        or treatment_decision.action != "set"
        or treatment_decision.treatment != "partner_receivable"
        or treatment_decision.id != item.account_treatment_decision_id
        or not account
        or not account.activo
        or not re.fullmatch(r"1170-002-\d{3}", account.codigo or "")
        or treatment_decision.debtor_account_id != account.id
    ):
        raise DirectConflict("invalid_amex_partner_decision")
    if (
        any(
            getattr(item, key, None) is not None
            for key in (
                "tournament_id",
                "project_code",
                "budget_concept_id",
                "budget_line_id",
                "budget_version_id",
                "budget_assignment_id",
                "edition_year",
            )
        )
        or getattr(expense, "proyecto", None) not in (None, "")
        or getattr(expense, "budget_concept_id", None) is not None
        or item.budget_status != "not_applicable"
    ):
        raise DirectConflict("partner_budget_conflict")
    amount = abs(money(source.raw_signed_amount))
    if (
        source.movement_kind != "debit"
        or source.imported_expense_id != expense.id
        or amount <= 0
        or amount != money(expense.gasto_cantidad)
    ):
        raise DirectConflict("partner_economic_source_changed")
    if (
        not liability
        or not liability.activo
        or liability.codigo not in ALLOWED_AMEX_LIABILITY_CODES
        or expense.cuenta_contable_id != account.id
        or expense.contra_cuenta_contable_id != liability.id
    ):
        raise DirectConflict("partner_account_mapping_changed")
    if not item.cfdi_id:
        if (
            no_cfdi_decision is None
            or no_cfdi_decision.action != "declare"
            or no_cfdi_decision.treatment != "full_amount_partner_receivable_no_tax"
        ):
            raise DirectConflict("partner_fiscal_resolution_required")
    elif no_cfdi_decision is not None:
        raise DirectConflict("partner_fiscal_resolution_required")
    metadata = {
        "expense_id": str(expense.id),
        "direct_item_id": str(item.id),
        "source_kind": "amex_direct",
        "coverage_kind": "partner_receivable",
        "account_treatment_decision_id": str(treatment_decision.id),
        "treatment": "partner_receivable",
        "debtor_account_id": str(account.id),
        "no_cfdi_decision_id": (str(no_cfdi_decision.id) if no_cfdi_decision else None),
    }
    return [
        _debit_line(
            code=account.codigo,
            account_id=account.id,
            amount=amount,
            concept=expense.concepto,
            meta=metadata,
            movement="debe_deudor_socio_amex",
        ),
        _credit_line(
            code=liability.codigo,
            account_id=liability.id,
            amount=amount,
            concept=expense.concepto,
            meta=metadata,
            movement="haber_amex",
        ),
    ]
