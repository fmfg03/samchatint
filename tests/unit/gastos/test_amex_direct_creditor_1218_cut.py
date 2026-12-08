"""Verify handoffs take the canonical cut path without Sports fiscal coverage."""

from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from devnous.gastos import models
from devnous.gastos.services import amex_direct_accounting_service as accounting
from devnous.gastos.services import amex_direct_budget_service as budget
from devnous.gastos.services.amex_cut_export_service import cut_expense_cfdis
from devnous.gastos.services.amex_direct_common import DirectConflict


@pytest.fixture
def posted_source(monkeypatch):
    day = date(2026, 12, 4)
    statement = SimpleNamespace(
        id=uuid4(), period_start=day, period_end=day, card_account_id=uuid4()
    )
    context = SimpleNamespace(
        id=uuid4(),
        version=1,
        payload_hash="fiscal-context",
        receiver_rfc="SPORTS-RFC",
        __table__=SimpleNamespace(columns=()),
    )
    state = SimpleNamespace(source_version=2)
    expense = SimpleNamespace(
        id=uuid4(),
        fecha=datetime.combine(day, datetime.min.time()),
        gasto_cantidad=Decimal("125.50"),
        concepto="Compra por cuenta de 1218",
        cfdi_report_id=None,
    )
    source = SimpleNamespace(
        imported_expense_id=expense.id,
        raw_signed_amount=Decimal("125.50"),
        movement_kind="debit",
        source_json={"row_number": 2},
        recovery_revision_id=None,
        recovery_proof_hash=None,
        period_start=day,
        period_end=day,
    )
    item = SimpleNamespace(
        id=uuid4(),
        import_item_id=uuid4(),
        context_id=context.id,
        context_version=context.version,
        source_hash="current-direct-item",
        source_version=2,
        accounting_status="pending",
        budget_assignment_id=None,
    )
    debtor_id = uuid4()
    liability = SimpleNamespace(
        id=uuid4(),
        activo=True,
        codigo="2120-002-062",
        __table__=SimpleNamespace(columns=()),
    )
    card = SimpleNamespace(
        id=statement.card_account_id,
        active=True,
        cardholder_name="Sports",
        liability_cuenta_contable_id=liability.id,
        __table__=SimpleNamespace(columns=()),
    )
    decision = SimpleNamespace(
        id=uuid4(), sports_receivable_account_id=debtor_id, fiscal_uuid=str(uuid4())
    )
    handoff = SimpleNamespace(
        id=uuid4(), decision=decision, effective_state="confirmed_1218"
    )
    metadata = {
        "coverage_kind": "creditor_1218",
        "direct_item_id": str(item.id),
        "expense_id": str(expense.id),
        "creditor_1218_decision_id": str(decision.id),
    }
    lines = [
        {
            "cuenta_contable_id": debtor_id,
            "cuenta_codigo": "1170-003-018",
            "concepto": "Cargo por cuenta de 1218",
            "debe": source.raw_signed_amount,
            "haber": Decimal("0"),
            "raw_row_json": {**metadata, "movement": "debe_cxc_1218_amex"},
        },
        {
            "cuenta_contable_id": liability.id,
            "cuenta_codigo": liability.codigo,
            "concepto": "Cargo por cuenta de 1218",
            "debe": Decimal("0"),
            "haber": source.raw_signed_amount,
            "raw_row_json": {**metadata, "movement": "haber_amex"},
        },
    ]
    proof = {"handoff_id": str(handoff.id), "decision_id": str(decision.id)}
    for name, result in {
        "load_statement": (statement, state, context, {}),
        "load_items": [item],
        "load_effective_sources": {item.id: source},
        "load_decision_heads": {},
        "load_account_treatment_heads": {},
        "load_handoffs": {item.id: handoff},
        "lock_cfdi_identity": None,
        "load_expenses": [expense],
        "selected_origin": None,
        "covered_source_proof": None,
        "activation_reason": None,
        "sports_posting": (lines, proof),
    }.items():
        monkeypatch.setattr(accounting, name, AsyncMock(return_value=result))
    for name, result in {
        "active_decision": None,
        "active_account_treatment": None,
        "treatment_kind": "unclassified",
    }.items():
        monkeypatch.setattr(accounting, name, Mock(return_value=result))
    stored = {
        models.AmexCardAccount: card,
        models.CuentaContable: liability,
        models.AmexStatementImportItem: SimpleNamespace(normalized_json={}),
    }
    session = SimpleNamespace(
        no_autoflush=nullcontext(),
        execute=AsyncMock(),
        get=AsyncMock(side_effect=lambda model, *args, **kwargs: stored[model]),
    )
    actor_id = uuid4()
    return SimpleNamespace(
        accounting_date=day,
        session=session,
        params={
            "actor_id": actor_id,
            "import_id": statement.id,
        },
        item=item,
        expense=expense,
        decision=decision,
        handoff=handoff,
        lines=lines,
    )


def unrecognized_result(expense=None):
    return Mock(
        scalar_one_or_none=Mock(return_value=None),
        scalars=Mock(return_value=Mock(all=Mock(return_value=[expense]))),
    )


@pytest.mark.asyncio
async def test_cut_waits_for_1218_then_previews_without_budget(posted_source):
    setup = posted_source
    setup.session.execute.return_value = unrecognized_result(setup.expense)
    setup.handoff.decision = None
    setup.handoff.effective_state = "pending_1218"
    pending = await accounting.preview_direct_accounting(setup.session, **setup.params)
    assert pending.status == "pending"
    assert pending.reason == "creditor_1218_review_required"
    assert pending.progress["issues"][0]["responsible"] == "Contabilidad 1218"
    assert pending.progress["creditor_1218_items"] == {str(setup.item.id): "pending"}
    accounting.sports_posting.assert_not_awaited()

    setup.handoff.decision = setup.decision
    setup.handoff.effective_state = "confirmed_1218"
    ready = await accounting.preview_direct_accounting(setup.session, **setup.params)
    assert ready.status == "ready"
    assert ready.source_key != pending.source_key
    assert ready.progress["creditor_1218_items"] == {str(setup.item.id): "confirmed"}
    assert ready.progress["new_count"] == 1
    assert ready.progress["fiscal_evidence"] == {}
    assert ready._lines == setup.lines


@pytest.mark.asyncio
@pytest.mark.parametrize("historical", ["selected", "recognized"])
async def test_cut_cannot_reuse_historical_consumption(posted_source, historical):
    setup = posted_source
    if historical == "selected":
        accounting.selected_origin.return_value = {"origin_line_id": str(uuid4())}
    else:
        setup.item.accounting_status = "recognized"
    setup.session.execute.return_value = unrecognized_result(setup.expense)
    result = await accounting.preview_direct_accounting(setup.session, **setup.params)
    assert result.status == "pending"
    assert result.reason == "creditor_1218_incompatible_source"
    accounting.sports_posting.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_1218_proof_has_no_fiscal_fallback(posted_source, monkeypatch):
    setup = posted_source
    setup.session.execute.return_value = unrecognized_result(setup.expense)
    accounting.sports_posting.side_effect = DirectConflict(
        "creditor_1218_source_changed"
    )
    sports_fiscal_match = AsyncMock()
    monkeypatch.setattr(accounting, "validate_direct_match", sports_fiscal_match)

    pending = await accounting.preview_direct_accounting(setup.session, **setup.params)

    assert pending.status == "pending"
    assert pending.progress["exceptions"] == ["creditor_1218_source_changed"]
    assert pending.progress["lines"] == []
    sports_fiscal_match.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmation_records_sports_consumption_and_frozen_export(
    posted_source, monkeypatch
):
    setup = posted_source
    setup.session.execute.return_value = unrecognized_result(setup.expense)
    preview = await accounting.preview_direct_accounting(setup.session, **setup.params)
    setup.session.execute.side_effect = [
        unrecognized_result(),
        unrecognized_result(),
        unrecognized_result(SimpleNamespace(status="open")),
        None,
        None,
    ]
    setup.session.begin_nested = nullcontext
    setup.session.flush = AsyncMock()
    setup.session.add = Mock()
    poliza = SimpleNamespace(id=uuid4())
    create_poliza = AsyncMock(return_value=poliza)
    monkeypatch.setattr(accounting, "_create_poliza", create_poliza)
    monkeypatch.setattr(accounting, "_persist_coverage", AsyncMock())

    confirm = dict(
        **setup.params,
        expected_source_key=preview.source_key,
        expected_source_version=preview.source_version,
        accounting_date=setup.accounting_date,
        confirmed=True,
        reason="Confirmar estado con cargo de 1218",
        idempotency_key="cut-1218",
    )
    result = await accounting.confirm_direct_accounting(setup.session, **confirm)

    assert result.status == "recognized"
    assert setup.item.accounting_status == "recognized"
    assert create_poliza.await_args.kwargs["lines"] == setup.lines
    assert accounting.sports_posting.await_args.kwargs["locked"] is True
    recorded = {
        type(call.args[0]): call.args[0] for call in setup.session.add.call_args_list
    }
    consumption = recorded[models.AmexRecognitionConsumption]
    member = recorded[models.AmexDirectCutItem]
    assert consumption.classification_json["treatment"] == "creditor_1218"
    assert consumption.classification_json["creditor_1218_decision_id"] == str(
        setup.decision.id
    )
    assert member.consumption_id == consumption.id
    assert member.coverage_kind == "creditor_1218"
    assert member.no_cfdi_decision_id is None
    assert member.snapshot_json["cfdi"] is None
    assert member.snapshot_json["creditor_1218_decision_id"] == str(setup.decision.id)
    (row,) = cut_expense_cfdis(result.cut)
    assert row.cfdi_uuid is None
    assert [(line["debe"], line["haber"]) for line in row.posting_movements] == [
        (125.5, 0),
        (0, 125.5),
    ]
    setup.session.execute.side_effect = [
        Mock(scalar_one_or_none=Mock(return_value=result.cut)),
        unrecognized_result(),
    ]
    replay = await accounting.confirm_direct_accounting(setup.session, **confirm)
    assert replay.status == "existing"
    assert replay.cut.id == result.cut.id
    create_poliza.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff_schema", [None, "v1", "v2"])
async def test_budget_excludes_handoffs_when_schema_is_installed(
    monkeypatch, handoff_schema
):
    monkeypatch.setattr(budget, "configured_scopes", lambda: [{"some_scope": True}])
    monkeypatch.delenv("AMEX_DIRECT_CREDITOR_1218_CONFIG", raising=False)
    executed = Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=[]))))
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[True, handoff_schema]),
        execute=AsyncMock(return_value=executed),
    )

    assert await budget.list_budget_direct_movements(session, 2026, None, None) == []

    query = str(session.execute.await_args.args[0])
    if handoff_schema:
        assert "NOT (EXISTS" in query
        prefix = (
            "amex_direct_1218_active_handoffs"
            if handoff_schema == "v2"
            else "amex_direct_1218_handoffs"
        )
        assert f"{prefix}.direct_item_id = amex_direct_items.id" in query
    else:
        assert "amex_direct_1218_handoffs" not in query
