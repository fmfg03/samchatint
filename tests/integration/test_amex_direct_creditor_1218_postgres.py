"""Both companies, the original AMEX statement, owner SQL and COI proof."""

import asyncio
import importlib.util
import io
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from openpyxl import load_workbook

from devnous.gastos import models
from devnous.gastos.services import amex_direct_accounting_service as accounting
from devnous.gastos.services import amex_direct_creditor_1218_service as service
from devnous.gastos.services.amex_direct_common import DirectAccessError, DirectConflict
from devnous.gastos.services.cfdi_ingestion_service import ingest_cfdi_xml

_SPEC = importlib.util.spec_from_file_location(
    "creditor_1218_direct_fixture",
    Path(__file__).with_name(
        "test_amex_direct_account_treatment_accounting_postgres.py"
    ),
)
fixtures = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fixtures)
direct_pg = fixtures.direct_pg
ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "database/migrations/20261207_amex_direct_creditor_1218.sql"
ROLLBACK = ROOT / "database/migrations/20261207_amex_direct_creditor_1218_rollback.sql"


async def configure(
    pg,
    *,
    receiver="CCC010101CCC",
    invoice_total="116.00",
    invoice_source="sat",
    rows="2026-10-02,CONSUMO 1218,-116.00\n",
):
    view = await fixtures.imported(pg, rows)
    await pg.conn.execute(MIGRATION.read_text())
    reviewer = models.Empleado(
        id=uuid4(),
        nombre="Finance 1218 synthetic",
        rol="finanzas",
        activo=True,
    )
    names = ("receivable", "payable", "expense", "supplier", "vat")
    accounts = {
        name: models.CuentaContable(
            id=uuid4(),
            codigo=f"9128-{number:03}",
            nombre=name,
            tipo="balance",
            activo=True,
        )
        for number, name in enumerate(names, 1)
    }
    run = models.AccountingImportRun(
        id=uuid4(),
        source_type="coi",
        filename="1218-synthetic.xlsx",
    )
    xml = (
        fixtures.owner._synthetic_sat_xml(uuid=str(uuid4()))
        .replace("BBB010101BBB", receiver)
        .replace('Moneda="MXN"', 'Moneda="MXN" MetodoPago="PUE"')
        .replace('Total="116.00"', f'Total="{invoice_total}"')
    )
    async with pg.factory.begin() as session:
        session.add_all([reviewer, run, *accounts.values()])
        invoice = await ingest_cfdi_xml(session, xml, source=invoice_source)
    pg.monkeypatch.setenv(
        service.POLICY_ENV,
        json.dumps(
            dict(
                sports_actor_ids=[str(pg.actor.id)],
                p1218_actor_ids=[str(reviewer.id)],
                sports_rfc=view.context.receiver_rfc,
                p1218_rfc="CCC010101CCC",
                sports_receivable_account_id=str(accounts["receivable"].id),
                p1218_payable_account_id=str(accounts["payable"].id),
                p1218_expense_account_id=str(accounts["expense"].id),
                p1218_supplier_account_ids=[str(accounts["supplier"].id)],
                p1218_tax_accounts={"transfer:002:PUE": str(accounts["vat"].id)},
                p1218_coi_import_run_ids=[str(run.id)],
            )
        ),
    )
    return view, reviewer, invoice.cfdi_report, accounts, run


async def hand_off(pg, view):
    item = view.items[0]
    params = dict(
        actor_id=pg.actor.id,
        import_id=view.statement.id,
        item_ids=[item.id],
        reason="Gasto de 1218 cubierto con AMEX de Sports",
        expected_versions={str(item.id): item.source_version},
        expected_source_version=view.source_version,
        confirmed=True,
    )
    async with pg.factory.begin() as session:
        sent = await service.send(session, **params)
    async with pg.factory.begin() as session:
        assert await service.send(session, **params) == sent
    return item.id


async def existing_coi(pg, cfdi, run, account, expense):
    journal = models.AccountingPoliza(
        id=uuid4(),
        import_run_id=run.id,
        source_file=run.filename,
        tipo_poliza="Eg",
        numero_poliza="177",
        concepto="Proveedor 1218",
        fecha_poliza=datetime(2026, 10, 4),
        cfdi_report_id=cfdi.id,
        cfdi_uuid=cfdi.cfdi_uuid,
        origen="coi",
    )
    async with pg.factory.begin() as session:
        session.add(journal)
        await session.flush()
        for number, gl, debit, credit in ((1, expense, 116, 0), (2, account, 0, 116)):
            session.add(
                models.AccountingPolizaLine(
                    poliza_id=journal.id,
                    line_no=number,
                    cuenta_contable_id=gl.id,
                    cuenta_codigo=gl.codigo,
                    debe=debit,
                    haber=credit,
                )
            )
    return str(journal.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unposted", "supplier_payable", "already_payable"])
async def test_creditor_1218_from_statement_to_separate_coi(direct_pg, mode):
    pg = direct_pg
    view, reviewer, cfdi, accounts, run = await configure(
        pg, invoice_source="user_upload" if mode == "supplier_payable" else "sat"
    )
    item_id = await hand_off(pg, view)

    async with pg.factory() as session:
        pending = await accounting.preview_direct_accounting(
            session,
            actor_id=pg.actor.id,
            import_id=view.statement.id,
        )
        assert pending.status == "pending"
        assert "creditor_1218_review_required" in pending.progress["exceptions"]
        with pytest.raises(
            DirectAccessError, match="creditor_1218_review_scope_required"
        ):
            await service.inbox(session, actor_id=pg.actor.id)
        rows = await service.inbox(session, actor_id=reviewer.id)
        assert [row["state"] for row in rows] == ["pending_1218"]

    coi_reference = ""
    if mode != "unposted":
        account = accounts["supplier" if mode == "supplier_payable" else "payable"]
        coi_reference = await existing_coi(pg, cfdi, run, account, accounts["expense"])
    params = dict(
        actor_id=reviewer.id,
        item_id=item_id,
        fiscal_uuid=cfdi.cfdi_uuid,
        accounting_date=date(2026, 10, 31),
        reason="Origen y aplicación cotejados",
        mode=mode,
        coi_reference=coi_reference,
    )
    with pytest.raises(DirectConflict, match="creditor_1218_sat_status_required"):
        async with pg.factory() as session:
            await service.review(session, **params)
    observed = fixtures.owner.ObservedSAT()
    await service.consult_status(
        pg.factory,
        actor_id=reviewer.id,
        item_id=item_id,
        fiscal_uuid=cfdi.cfdi_uuid,
        status_service=observed,
    )
    assert observed.requests[0]["rfc_receptor"] == "CCC010101CCC"
    async with pg.factory() as session:
        proposal = await service.review(session, **params)
    assert (
        len(proposal["lines"])
        == {"unposted": 3, "supplier_payable": 2, "already_payable": 0}[mode]
    )

    async def confirm():
        async with pg.factory.begin() as session:
            return await service.review(
                session, confirm_key=proposal["confirm_key"], **params
            )

    confirmed, repeated = await asyncio.wait_for(
        asyncio.gather(confirm(), confirm()), 10
    )
    assert confirmed["decision_id"] == repeated["decision_id"]

    async with pg.factory() as session:
        with pytest.raises(DirectConflict, match="creditor_1218_export_unavailable"):
            await service.export(session, actor_id=reviewer.id, item_id=item_id)

    result = await fixtures.owner._confirm(pg, await fixtures.owner._cut_args(pg, view))
    assert result.status == "recognized"
    part = result.cut.snapshot_json["partidas"][0]
    assert part["coverage_kind"] == "creditor_1218"
    assert part["creditor_1218_decision_id"] == str(confirmed["decision_id"])
    assert cfdi.cfdi_uuid not in json.dumps(part)
    assert await pg.conn.fetchval("SELECT count(*) FROM cfdi_reports") == 1
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions") == 1
    )
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM budget_movement_assignments") == 0
    )
    assert (
        await pg.conn.fetchval(
            "SELECT count(*) FROM expense_reports WHERE cfdi_report_id IS NOT NULL"
        )
        == 0
    )
    async with pg.factory() as session:
        states = await service.inbox(session, actor_id=reviewer.id)
        assert [item["state"] for item in states] == ["posted"]
        if mode == "already_payable":
            with pytest.raises(
                DirectConflict, match="creditor_1218_export_unavailable"
            ):
                await service.export(session, actor_id=reviewer.id, item_id=item_id)
        else:
            body, _ = await service.export(
                session, actor_id=reviewer.id, item_id=item_id
            )
            book = load_workbook(io.BytesIO(body), data_only=True)
            summary = dict(book["Resumen"].values)
            assert summary["Debe"] == summary["Haber"] == 116
            assert summary["Errores"] == 0
            manifest = dict(row[:2] for row in book["Manifest"].values)
            assert manifest["Fecha contable"] == "2026-10-31"
            assert manifest["Corte AMEX Sports"] == str(result.cut.id)
    with pytest.raises(asyncpg.PostgresError):
        await pg.conn.execute(ROLLBACK.read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receiver", "total", "code"),
    [
        ("DDD010101DDD", "116.00", "creditor_1218_invoice_not_found"),
        ("CCC010101CCC", "117.00", "creditor_1218_amount_mismatch"),
    ],
)
async def test_pending_when_the_invoice_does_not_match(
    direct_pg, receiver, total, code
):
    pg = direct_pg
    view, reviewer, cfdi, _, _ = await configure(
        pg, receiver=receiver, invoice_total=total
    )
    item_id = await hand_off(pg, view)
    async with pg.factory.begin() as session:
        with pytest.raises(DirectConflict, match=code):
            await service.review(
                session,
                actor_id=reviewer.id,
                item_id=item_id,
                fiscal_uuid=cfdi.cfdi_uuid,
                accounting_date=date(2026, 10, 31),
                reason="No debe registrar",
                mode="unposted",
            )
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions") == 0
    )
    assert await pg.conn.fetchval("SELECT count(*) FROM accounting_polizas") == 0


@pytest.mark.asyncio
async def test_existing_creditor_with_recorded_payment_stays_pending(direct_pg):
    pg = direct_pg
    view, reviewer, cfdi, accounts, run = await configure(pg)
    item_id = await hand_off(pg, view)
    original = await existing_coi(
        pg, cfdi, run, accounts["payable"], accounts["expense"]
    )
    # The same CFDI already has a debit against the Sports creditor account.
    await existing_coi(pg, cfdi, run, accounts["supplier"], accounts["payable"])
    await service.consult_status(
        pg.factory,
        actor_id=reviewer.id,
        item_id=item_id,
        fiscal_uuid=cfdi.cfdi_uuid,
        status_service=fixtures.owner.ObservedSAT(),
    )
    async with pg.factory() as session:
        with pytest.raises(DirectConflict, match="creditor_1218_coi_balance_mismatch"):
            await service.review(
                session,
                actor_id=reviewer.id,
                item_id=item_id,
                fiscal_uuid=cfdi.cfdi_uuid,
                accounting_date=date(2026, 10, 31),
                reason="Verificación de saldo",
                mode="already_payable",
                coi_reference=original,
            )
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions") == 0
    )


@pytest.mark.asyncio
async def test_released_treatment_can_be_sent_without_rewriting_history(direct_pg):
    from devnous.gastos.services import (
        amex_direct_account_treatment_service as treatment,
    )

    pg = direct_pg
    await fixtures.configure(pg)
    view, reviewer, cfdi, _, _ = await configure(pg)
    item_id = view.items[0].id
    view = await fixtures.treatment(pg, view, item_id, "partner_receivable")
    with pytest.raises(DirectConflict, match="creditor_1218_charge_ineligible"):
        await hand_off(pg, view)
    item = view.items[0]
    params = dict(
        actor_id=pg.actor.id,
        import_id=view.statement.id,
        item_ids=[item.id],
        reason="Retiro de tratamiento previo",
        treatment="partner_receivable",
        debtor_account_id=pg.debtor.id,
        expected_versions={str(item.id): item.source_version},
        action="revoke",
    )
    async with pg.factory() as session:
        proposed = await treatment.preview_direct_account_treatment(session, **params)
    async with pg.factory.begin() as session:
        await treatment.confirm_direct_account_treatment(
            session,
            **params,
            expected_preview_hash=proposed.progress["preview_hash"],
            idempotency_key="remove-existing-treatment",
            confirmed=True,
        )
    view = await fixtures.current(pg, view.statement.id)
    assert await hand_off(pg, view) == item_id
    await service.consult_status(
        pg.factory,
        actor_id=reviewer.id,
        item_id=item_id,
        fiscal_uuid=cfdi.cfdi_uuid,
        status_service=fixtures.owner.ObservedSAT(),
    )
    params = dict(
        actor_id=reviewer.id,
        item_id=item_id,
        fiscal_uuid=cfdi.cfdi_uuid,
        accounting_date=date(2026, 10, 31),
        reason="Gasto de 1218",
        mode="unposted",
    )
    async with pg.factory() as session:
        proposed = await service.review(session, **params)
    async with pg.factory.begin() as session:
        await service.review(session, **params, confirm_key=proposed["confirm_key"])
    result = await fixtures.owner._confirm(pg, await fixtures.owner._cut_args(pg, view))
    assert result.status == "recognized"
    assert (
        await pg.conn.fetchval(
            "SELECT count(*) FROM amex_direct_account_treatment_decisions"
        )
        == 2
    )
    assert (
        await pg.conn.fetchval(
            "SELECT account_treatment_decision_id FROM amex_direct_cut_items"
        )
    ) is None


@pytest.mark.asyncio
async def test_handoff_cannot_be_replaced_by_an_ordinary_amex_projection(direct_pg):
    pg = direct_pg
    view, _, cfdi, _, _ = await configure(pg)
    item_id = await hand_off(pg, view)
    with pytest.raises(asyncpg.CheckViolationError):
        await pg.conn.execute(
            "UPDATE amex_direct_items SET cfdi_id=$1 WHERE id=$2",
            cfdi.id,
            item_id,
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await pg.conn.execute(
            "UPDATE amex_direct_1218_handoffs SET amount=1 WHERE direct_item_id=$1",
            item_id,
        )
    assert await pg.conn.fetchval(
        "SELECT amount FROM amex_direct_1218_handoffs WHERE direct_item_id=$1",
        item_id,
    ) == Decimal("116.00")


@pytest.mark.asyncio
async def test_two_handoffs_cannot_consume_the_same_1218_invoice(direct_pg):
    pg = direct_pg
    view, reviewer, cfdi, _, _ = await configure(
        pg,
        rows="2026-10-02,CONSUMO 1218,-116.00\n2026-10-03,OTRO CONSUMO,-116.00\n",
    )
    ids = [item.id for item in view.items]
    async with pg.factory.begin() as session:
        await service.send(
            session,
            actor_id=pg.actor.id,
            import_id=view.statement.id,
            item_ids=ids,
            expected_versions={
                str(item.id): item.source_version for item in view.items
            },
            expected_source_version=view.source_version,
            reason="Operaciones 1218",
            confirmed=True,
        )
    await service.consult_status(
        pg.factory,
        actor_id=reviewer.id,
        item_id=ids[0],
        fiscal_uuid=cfdi.cfdi_uuid,
        status_service=fixtures.owner.ObservedSAT(),
    )

    async def preview(item_id):
        params = dict(
            actor_id=reviewer.id,
            item_id=item_id,
            fiscal_uuid=cfdi.cfdi_uuid,
            accounting_date=date(2026, 10, 31),
            reason="Revisión de factura",
            mode="unposted",
        )
        async with pg.factory() as session:
            proposal = await service.review(session, **params)
        return params, proposal["confirm_key"]

    first, second = [await preview(item_id) for item_id in ids]

    async def confirm(request):
        params, key = request
        async with pg.factory.begin() as session:
            return await service.review(session, confirm_key=key, **params)

    results = await asyncio.wait_for(
        asyncio.gather(confirm(first), confirm(second), return_exceptions=True),
        10,
    )
    errors = [exc for exc in results if isinstance(exc, Exception)]
    assert len(errors) == 1
    assert isinstance(errors[0], DirectConflict)
    assert str(errors[0]) == "creditor_1218_invoice_already_used"
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions") == 1
    )
