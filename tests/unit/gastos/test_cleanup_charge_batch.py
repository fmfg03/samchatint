"""Acceptance tests for manual charge-account assignment in Limpieza Contable."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from devnous.gastos.routes import admin_routes as routes
from devnous.gastos.services import cleanup_charge_batch_service as service


def request():
    return Request({"type": "http", "session": {"cleanup_review_csrf": "csrf"}})


def expense(ref, account=None, *, report=None):
    report = report or SimpleNamespace(
        id=uuid4(), numero_referencia=ref, tipo="INFORME"
    )
    return SimpleNamespace(
        id=uuid4(),
        numero_referencia=f"G-{ref}",
        cuenta_contable=account,
        cuenta_contable_id=account.id if account else None,
        cuenta_contable_budget_concept_id=None,
        budget_concept=None,
        documento=None,
        informe_documento=report,
        informe_documento_id=report.id,
        solicitud_documento=None,
        coi_estado="pendiente",
        cfdi_report_id=uuid4(),
        iva=7,
        contra_cuenta_contable_id=uuid4(),
    )


@pytest.fixture
def batch(monkeypatch):
    account = SimpleNamespace(id=uuid4(), codigo="600-01", nombre="Servicios")
    previous = SimpleNamespace(id=uuid4(), codigo="600-02", nombre="Anterior")
    rows = [expense("I-01"), expense("I-02"), expense("I-03", account)]
    actor = uuid4()
    receipt_store = {}
    session = AsyncMock()
    session.scalar.return_value = account
    session.execute.return_value = Mock()
    session.execute.return_value.scalars.return_value.all.return_value = rows

    async def get(model, key):
        if model is service.AccountingAuditLog:
            return receipt_store.get(key)
        return next(
            (row.informe_documento for row in rows if row.informe_documento.id == key),
            None,
        )

    session.get.side_effect = get
    session.add = Mock(
        side_effect=lambda audit: receipt_store.update({audit.id: audit})
    )

    async def eligible(session, ids):
        return {row.id: row for row in rows if row.id in ids}

    monkeypatch.setattr(service, "_eligible_expenses", eligible)
    return SimpleNamespace(
        account=account, previous=previous, rows=rows, actor=actor, session=session
    )


async def prepare(batch, ids=None):
    return await service.preview_charge_batch(
        batch.session,
        actor_id=batch.actor,
        account_id=batch.account.id,
        expense_ids=ids or [row.id for row in batch.rows],
    )


async def test_multiple_reports_stale_row_audit_and_replay(batch):
    first, changed, same = batch.rows
    original_fiscal = (first.cfdi_report_id, first.iva, first.contra_cuenta_contable_id)
    plan = await prepare(batch, [first.id, changed.id, same.id, first.id])
    assert [row["report"] for row in plan["rows"]] == ["I-01", "I-02", "I-03"]
    assert plan["account"] == "600-01 · Servicios"
    assert first.cuenta_contable_id is None
    batch.session.commit.assert_not_awaited()

    changed.cuenta_contable_id = batch.previous.id
    receipt = await service.apply_charge_batch(
        batch.session, actor_id=batch.actor, plan=plan
    )
    assert [row["status"] for row in receipt["rows"]] == [
        "updated",
        "pending",
        "unchanged",
    ]
    assert "cambió" in receipt["rows"][1]["reason"]
    assert first.cuenta_contable_id == batch.account.id
    assert changed.cuenta_contable_id == batch.previous.id
    assert (
        first.cfdi_report_id,
        first.iva,
        first.contra_cuenta_contable_id,
    ) == original_fiscal
    audit = batch.session.add.call_args.args[0]
    assert audit.empleado_id == batch.actor
    assert audit.before_state == {str(first.id): None}
    assert audit.after_state == {str(first.id): str(batch.account.id)}
    assert audit.details == receipt

    batch.session.scalar.return_value = None
    replay = await service.apply_charge_batch(
        batch.session, actor_id=batch.actor, plan=plan
    )
    assert replay == receipt
    batch.session.commit.assert_awaited_once()
    batch.session.add.assert_called_once()


async def test_inactive_account_cannot_be_previewed_or_confirmed(batch):
    plan = await prepare(batch)
    batch.session.scalar.return_value = None
    with pytest.raises(service.ChargeBatchConflict, match="catálogo"):
        await prepare(batch)
    with pytest.raises(service.ChargeBatchConflict, match="catálogo"):
        await service.apply_charge_batch(batch.session, actor_id=batch.actor, plan=plan)
    batch.session.commit.assert_not_awaited()


async def test_current_mapped_account_must_match_preview(batch):
    first = batch.rows[0]
    mapped = SimpleNamespace(
        id=batch.previous.id, cuenta_contable=batch.previous, concept_name="Partida"
    )
    first.budget_concept = mapped
    plan = await prepare(batch, [first.id])
    assert plan["rows"][0]["previous"] == "600-02 · Anterior (partida)"
    mapped.cuenta_contable = batch.account
    receipt = await service.apply_charge_batch(
        batch.session, actor_id=batch.actor, plan=plan
    )
    assert receipt["rows"][0]["status"] == "pending"
    assert first.cuenta_contable_id is None


async def test_moved_or_posted_rows_are_excluded(batch):
    first, moved, posted = batch.rows
    plan = await prepare(batch)
    moved.informe_documento = SimpleNamespace(
        id=uuid4(), numero_referencia="I-99", tipo="INFORME"
    )
    posted.coi_estado = "contabilizado"
    receipt = await service.apply_charge_batch(
        batch.session, actor_id=batch.actor, plan=plan
    )
    assert [row["status"] for row in receipt["rows"]] == [
        "updated",
        "pending",
        "pending",
    ]
    assert "vinculado" in receipt["rows"][1]["reason"]
    assert "estado contable" in receipt["rows"][2]["reason"]


async def test_plan_cannot_be_used_by_another_actor(batch):
    plan = await prepare(batch)
    with pytest.raises(service.ChargeBatchConflict, match="otra sesión"):
        await service.apply_charge_batch(batch.session, actor_id=uuid4(), plan=plan)
    batch.session.execute.assert_not_awaited()


async def test_routes_preserve_denials_expire_tokens_and_use_confirmed_rows(
    batch, monkeypatch
):
    monkeypatch.setenv("SESSION_SECRET_KEY", "synthetic-test-secret")
    monkeypatch.setattr(
        routes, "explicit_tool_decision", AsyncMock(side_effect=[None, False])
    )
    actor = SimpleNamespace(id=batch.actor)
    payload = routes.ChargeBatchPreviewRequest(
        account_id=batch.account.id, expense_ids=[batch.rows[0].id]
    )
    with pytest.raises(HTTPException) as exc:
        await routes.cleanup_charge_batch_preview(
            payload, request(), "csrf", batch.session, actor
        )
    assert exc.value.status_code == 403
    batch.session.scalar.assert_not_awaited()

    monkeypatch.setattr(routes, "explicit_tool_decision", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as exc:
        await routes.cleanup_charge_batch_preview(
            payload, request(), "wrong", batch.session, actor
        )
    assert exc.value.status_code == 403

    preview = await routes.cleanup_charge_batch_preview(
        payload, request(), "csrf", batch.session, actor
    )
    confirmed = routes.ChargeBatchApplyRequest(
        preview_token=json.loads(preview.body)["preview_token"]
    )
    with pytest.raises(HTTPException) as exc:
        await routes.cleanup_charge_batch_apply(
            routes.ChargeBatchApplyRequest(preview_token="invalid"),
            request(),
            "csrf",
            batch.session,
            actor,
        )
    assert exc.value.status_code == 409
    batch.session.commit.assert_not_awaited()

    result = await routes.cleanup_charge_batch_apply(
        confirmed, request(), "csrf", batch.session, actor
    )
    assert [row["expense_id"] for row in json.loads(result.body)["rows"]] == [
        str(batch.rows[0].id)
    ]
    assert batch.rows[1].cuenta_contable_id is None
    assert result.headers["cache-control"] == "no-store"


async def test_manual_selection_of_same_account_clears_automatic_provenance(batch):
    row = batch.rows[2]
    former_mapping = uuid4()
    row.cuenta_contable_budget_concept_id = former_mapping
    plan = await prepare(batch, [row.id])
    assert plan["rows"][0]["previous_mapping_id"] == str(former_mapping)
    receipt = await service.apply_charge_batch(
        batch.session, actor_id=batch.actor, plan=plan
    )
    assert receipt["rows"][0]["status"] == "updated"
    assert row.cuenta_contable_id == batch.account.id
    assert row.cuenta_contable_budget_concept_id is None


async def test_preview_keeps_existing_guard_for_posted_partial_report(batch):
    row = batch.rows[0]
    row.informe_documento.informe_origen_id = uuid4()
    row.informe_documento.estado = "aprobado"
    plan = await prepare(batch, [row.id])
    assert plan["rows"][0]["status"] == "pending"
    assert "reversión" in plan["rows"][0]["reason"]
    with pytest.raises(service.ChargeBatchConflict, match="aplicables"):
        await service.apply_charge_batch(batch.session, actor_id=batch.actor, plan=plan)
    batch.session.commit.assert_not_awaited()


async def test_catalog_change_requires_new_preview(batch):
    plan = await prepare(batch)
    batch.account.codigo = "600-99"
    with pytest.raises(service.ChargeBatchConflict, match="cuenta cambió"):
        await service.apply_charge_batch(batch.session, actor_id=batch.actor, plan=plan)
    batch.session.commit.assert_not_awaited()


async def test_removed_expense_stays_pending_without_writes_to_that_row(batch):
    first, removed = batch.rows[:2]
    plan = await prepare(batch, [first.id, removed.id])
    batch.rows.remove(removed)
    receipt = await service.apply_charge_batch(
        batch.session, actor_id=batch.actor, plan=plan
    )
    assert [row["status"] for row in receipt["rows"]] == ["updated", "pending"]
    assert "no está disponible" in receipt["rows"][1]["reason"]
    assert removed.cuenta_contable_id is None
