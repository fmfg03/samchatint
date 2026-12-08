"""Both companies, the original AMEX statement, owner SQL and COI proof."""

import asyncio
import importlib.util
import io
import json
import os
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from openpyxl import load_workbook
from sqlalchemy import text

from devnous.gastos import models
from devnous.gastos.services import amex_direct_accounting_service as accounting
from devnous.gastos.services import (
    amex_direct_creditor_1218_correction_service as corrections,
)
from devnous.gastos.services import amex_direct_creditor_1218_service as service
from devnous.gastos.services.amex_direct_common import DirectAccessError, DirectConflict
from devnous.gastos.services.amex_direct_schema_service import (
    inspect_amex_direct_schema,
)
from devnous.gastos.services.cfdi_expense_link_service import (
    link_expense_to_cfdi_if_manual_uuid_set,
)
from devnous.gastos.services.cfdi_ingestion_service import (
    CFDIDuplicateLinkError,
    creditor_1218_reserves_cfdi,
    find_blocking_cfdi_usage,
    ingest_cfdi_xml,
)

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
CORRECTIONS = ROOT / "database/migrations/20261208_amex_direct_1218_corrections.sql"


async def grant_correction_roles(pg, *memberships):
    await pg.conn.executemany(
        "INSERT INTO amex_direct_1218_correction_authority (actor_id, actor_role) "
        "VALUES ($1, $2)",
        memberships,
    )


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


async def unposted_case(pg):
    view, reviewer, cfdi, _, _ = await configure(
        pg, rows="2026-10-02,CONSUMO 1218,-116.00\n2026-10-03,OTRO,-116.00\n"
    )
    item_id = await hand_off(pg, view)
    competitor = next(item for item in view.items if item.id != item_id)
    params = dict(
        actor_id=reviewer.id,
        item_id=item_id,
        fiscal_uuid=cfdi.cfdi_uuid,
        accounting_date=date(2026, 10, 31),
        reason="Origen y aplicación cotejados",
        mode="unposted",
    )
    return cfdi, competitor.imported_expense_id, params


async def unposted_confirmation(pg, params, *, status_factory=None):
    await service.consult_status(
        status_factory or pg.factory,
        actor_id=params["actor_id"],
        item_id=params["item_id"],
        fiscal_uuid=params["fiscal_uuid"],
        status_service=fixtures.owner.ObservedSAT(),
    )
    async with pg.factory() as session:
        proposal = await service.review(session, **params)
    return dict(params, confirm_key=proposal["confirm_key"])


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["return", "replacement"])
async def test_correction_service_resolves_only_after_finance_approval(
    direct_pg, resolution
):
    pg = direct_pg
    view, reviewer, invoice, _, _ = await configure(pg)
    item = view.items[0]
    await pg.conn.execute(CORRECTIONS.read_text())
    supervisor = models.Empleado(
        id=uuid4(), nombre="Synthetic supervisor", rol="finanzas", activo=True
    )
    async with pg.factory.begin() as session:
        session.add(supervisor)
    await grant_correction_roles(
        pg,
        (pg.actor.id, "sports"),
        (reviewer.id, "p1218"),
        (supervisor.id, "finance"),
        (reviewer.id, "finance"),
    )
    policy = json.loads(os.environ[service.POLICY_ENV])
    policy.update(
        corrections_enabled=True,
        correction_finance_actor_ids=[str(supervisor.id), str(reviewer.id)],
    )
    pg.monkeypatch.setenv(service.POLICY_ENV, json.dumps(policy))
    send_args = dict(
        actor_id=pg.actor.id,
        import_id=view.statement.id,
        item_ids=[item.id],
        expected_versions={str(item.id): item.source_version},
        expected_source_version=view.source_version,
        reason="Envío sintético",
        confirmed=True,
        idempotency_key=uuid4(),
    )
    async with pg.factory.begin() as session:
        admission = await inspect_amex_direct_schema(session)
        assert admission["ready"], admission
        [old_handoff] = await service.send(session, **send_args)
    withdraw = dict(
        actor_id=pg.actor.id,
        import_id=view.statement.id,
        item_id=item.id,
        handoff_id=old_handoff,
        action="withdraw_handoff",
        expected_version=0,
        idempotency_key=uuid4(),
        reason="Retiro sintético",
    )
    async with pg.factory.begin() as session:
        withdrawn = await corrections.mutate(session, **withdraw)
        [handoff_id] = await service.send(
            session, **(send_args | {"idempotency_key": uuid4()})
        )
        assert handoff_id != old_handoff
        assert await corrections.mutate(session, **withdraw) == withdrawn
        with pytest.raises(DirectConflict, match="correction_state_changed"):
            await corrections.mutate(
                session, **(withdraw | {"idempotency_key": uuid4()})
            )
    selection = dict(
        actor_id=reviewer.id,
        item_id=item.id,
        fiscal_uuid=invoice.cfdi_uuid,
        accounting_date=date(2026, 10, 31),
        reason="Confirmación sintética",
        mode="unposted",
    )
    await service.consult_status(
        pg.factory,
        actor_id=reviewer.id,
        item_id=item.id,
        fiscal_uuid=invoice.cfdi_uuid,
        status_service=fixtures.owner.ObservedSAT(),
    )
    async with pg.factory.begin() as session:
        first = await service.review(session, **selection)
        current = await service.review(session, **selection)
        assert first["confirm_key"] != current["confirm_key"]
        assert not await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
        with pytest.raises(DirectConflict, match="preview_changed"):
            await service.review(session, **selection, confirm_key=first["confirm_key"])
        original = await service.review(
            session, **selection, confirm_key=current["confirm_key"]
        )
    request = dict(
        actor_id=reviewer.id,
        item_id=item.id,
        handoff_id=handoff_id,
        action=f"request_{resolution}",
        expected_version=2,
        reason="Corrección sintética",
        idempotency_key=uuid4(),
    )
    async with pg.factory.begin() as session:
        cut_before_request = await fixtures.owner._cut_args(pg, view)
        if resolution == "replacement":
            proposed = await corrections.preview_replacement(
                session,
                **(
                    selection
                    | {
                        "accounting_date": date(2026, 10, 30),
                        "reason": request["reason"],
                    }
                ),
            )
            request["candidate"] = proposed["candidate"]
        opened = await corrections.mutate(session, **request)
    blocked = await fixtures.owner._confirm(pg, cut_before_request)
    assert blocked.status == "pending"
    assert "creditor_1218_correction_open" in blocked.progress["exceptions"]
    approval = dict(
        item_id=item.id,
        handoff_id=handoff_id,
        action="approve",
        expected_version=opened["version"],
        request_id=opened["request_id"],
        reason="Autorización sintética",
        idempotency_key=uuid4(),
        expected_external_fingerprint=sha256(b"[]").hexdigest(),
    )
    async with pg.factory.begin() as session:
        with pytest.raises(DirectAccessError, match="self_approval"):
            await corrections.mutate(session, actor_id=reviewer.id, **approval)
        authorized = await corrections.mutate(
            session, actor_id=supervisor.id, **approval
        )
        assert await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
    execute = approval | {
        "action": "execute",
        "expected_version": authorized["version"],
        "idempotency_key": uuid4(),
        "expected_external_fingerprint": None,
    }
    async with pg.factory.begin() as session:
        resolved = await corrections.mutate(session, actor_id=reviewer.id, **execute)
        assert await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid) == (
            resolution == "replacement"
        )
    async with pg.factory.begin() as session:
        assert (
            await corrections.mutate(session, actor_id=reviewer.id, **execute)
            == resolved
        )
        history = await corrections.history(
            session, actor_id=pg.actor.id, item_id=item.id, import_id=view.statement.id
        )
        assert all(event["proof"] is None for event in history)
        assert {event["handoff_id"] for event in history} == {old_handoff, handoff_id}
        assert original["decision_id"] is not None
    if resolution == "return":
        after = await fixtures.owner._confirm(pg, cut_before_request)
        assert after.status == "pending"
        async with pg.factory() as session:
            assert not await service.load_handoffs(session, view.statement.id)
        return
    cut = await fixtures.owner._confirm(pg, await fixtures.owner._cut_args(pg, view))
    assert cut.status == "recognized"
    frozen = cut.cut.snapshot_json["partidas"][0]["creditor_1218_decision_id"]
    assert frozen != str(original["decision_id"])
    async with pg.factory.begin() as session:
        _, filename = await service.export(
            session, actor_id=reviewer.id, item_id=item.id
        )
        assert frozen in filename
        assert await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
        with pytest.raises(DirectConflict, match="independent_adjustment_required"):
            await corrections.mutate(
                session, **(request | {"idempotency_key": uuid4()})
            )


@pytest.mark.asyncio
async def test_partial_guard_is_rejected_and_empty_schema_can_be_reversed(direct_pg):
    pg = direct_pg
    await configure(pg)
    await pg.conn.execute("""
        DROP TRIGGER ad_1218_expense_fiscal_owner ON expense_reports;
        CREATE TRIGGER ad_1218_expense_fiscal_owner
        BEFORE INSERT OR UPDATE OF cfdi_report_id ON expense_reports
        FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();
    """)
    async with pg.factory() as session:
        admission = await inspect_amex_direct_schema(session)
    assert not admission["ready"]
    assert (
        "ad_1218_expense_fiscal_owner: incompatible fiscal trigger columns or filter"
        in admission["schema_errors"]
    )
    await pg.conn.execute(ROLLBACK.read_text())
    async with pg.factory() as session:
        assert (await inspect_amex_direct_schema(session))["ready"]
    assert (
        await pg.conn.fetchval("SELECT to_regclass('amex_direct_1218_decisions')")
        is None
    )


@pytest.mark.asyncio
async def test_correction_schema_refuses_a_weakened_execution_seal(direct_pg):
    pg = direct_pg
    await configure(pg)
    await pg.conn.execute(CORRECTIONS.read_text())
    await pg.conn.execute("""
        DROP TRIGGER ad_1218_execution_seal ON amex_direct_1218_correction_events;
        CREATE CONSTRAINT TRIGGER ad_1218_execution_seal
        AFTER INSERT ON amex_direct_1218_correction_events
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (false) EXECUTE FUNCTION amex_direct_1218_execution_seal();
    """)
    async with pg.factory() as session:
        result = await inspect_amex_direct_schema(session)
    assert not result["ready"]
    assert (
        "ad_1218_execution_seal: incompatible execution filter"
        in result["schema_errors"]
    )


@pytest.mark.asyncio
async def test_correction_schema_requires_append_only_runtime_grants(direct_pg):
    pg = direct_pg
    if not await pg.conn.fetchval(
        "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
    ):
        pytest.skip("The runtime-role test needs a disposable role owner")
    await configure(pg)
    await pg.conn.execute(CORRECTIONS.read_text())
    role = f"amex_corrections_runtime_{uuid4().hex}"
    schema = await pg.conn.fetchval("SELECT current_schema()")
    await pg.conn.execute(f"""
        CREATE ROLE "{role}";
        GRANT USAGE ON SCHEMA "{schema}" TO "{role}";
        GRANT SELECT ON ALL TABLES IN SCHEMA "{schema}" TO "{role}";
        GRANT INSERT ON amex_direct_1218_handoffs, amex_direct_1218_decisions,
            amex_direct_1218_correction_events TO "{role}";
    """)
    try:
        async with pg.factory.begin() as session:
            await session.execute(text(f'SET LOCAL ROLE "{role}"'))
            result = await inspect_amex_direct_schema(session)
            assert result["ready"], result
        await pg.conn.execute(f"""
            GRANT UPDATE (reason) ON amex_direct_1218_correction_events TO "{role}"
        """)
        async with pg.factory.begin() as session:
            await session.execute(text(f'SET LOCAL ROLE "{role}"'))
            result = await inspect_amex_direct_schema(session)
            assert not result["ready"]
            assert (
                "amex_direct_1218_correction_events: incompatible correction "
                "runtime privileges"
            ) in result["schema_errors"]
    finally:
        await pg.conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')


@pytest.mark.asyncio
async def test_runtime_role_confirms_with_read_and_append_grants(direct_pg):
    pg = direct_pg
    if not await pg.conn.fetchval(
        "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
    ):
        pytest.skip("The runtime-role test needs a disposable role owner")
    _, _, params = await unposted_case(pg)
    role = "amex_1218_runtime_" + uuid4().hex
    schema = await pg.conn.fetchval("SELECT current_schema()")

    class RuntimeFactory:
        @asynccontextmanager
        async def begin(self):
            async with pg.factory.begin() as session:
                await session.execute(text(f'SET LOCAL ROLE "{role}"'))
                yield session

    await pg.conn.execute(f'CREATE ROLE "{role}"')
    try:
        await pg.conn.execute(f"""
            GRANT USAGE ON SCHEMA "{schema}" TO "{role}";
            GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA "{schema}" TO "{role}";
            REVOKE UPDATE ON amex_direct_1218_handoffs, amex_direct_1218_decisions FROM "{role}";
        """)
        runtime = RuntimeFactory()
        params = await unposted_confirmation(pg, params, status_factory=runtime)
        async with runtime.begin() as session:
            assert not await session.scalar(
                text("SELECT has_table_privilege('amex_direct_1218_handoffs','UPDATE')")
            )
            assert (await service.review(session, **params))["decision_id"]
    finally:
        await pg.conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["creditor", "ordinary"])
async def test_1218_and_ordinary_expense_cannot_both_claim_invoice(direct_pg, first):
    pg = direct_pg
    cfdi, expense_id, params = await unposted_case(pg)
    params = await unposted_confirmation(pg, params)
    manual = "{" + cfdi.cfdi_uuid.lower().replace("-", "") + "}"
    update = "UPDATE expense_reports SET cfdi_uuid_manual=$1 WHERE id=$2"
    rival_pid = asyncio.get_running_loop().create_future()

    async def confirm():
        async with pg.factory.begin() as session:
            rival_pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            return await service.review(session, **params)

    async def update_expense():
        rival_pid.set_result(await pg.conn.fetchval("SELECT pg_backend_pid()"))
        await pg.conn.execute(update, manual, expense_id)

    async def wait_on_owner(blockers):
        pid = await rival_pid
        for _ in range(100):
            if await blockers(pid):
                return
            await asyncio.sleep(0.02)
        pytest.fail("The competing write never waited on the first transaction")

    if first == "creditor":
        async with pg.factory.begin() as session:
            assert (await service.review(session, **params))["decision_id"]
            rival = asyncio.create_task(update_expense())
            await wait_on_owner(
                lambda pid: session.scalar(
                    text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}
                )
            )
        with pytest.raises(
            asyncpg.CheckViolationError, match="reserved in Acreedores 1218"
        ):
            await asyncio.wait_for(rival, 5)
        async with pg.factory.begin() as session:
            usage = await find_blocking_cfdi_usage(session, cfdi.id)
            assert "Acreedores de 1218" in usage.message()
            expense = await session.get(models.ExpenseReport, expense_id)
            with pytest.raises(CFDIDuplicateLinkError, match="Acreedores de 1218"):
                async with session.begin_nested():
                    expense.cfdi_uuid_manual = cfdi.cfdi_uuid
                    await link_expense_to_cfdi_if_manual_uuid_set(
                        session, expense, require_unique=True, allow_shared=True
                    )
            cancelled = models.Documento(
                empleado_id=pg.actor.id,
                tipo="SOLICITUD",
                estado="cancelado",
                numero_referencia="1218-SYNTHETIC",
                cfdi_report_id=cfdi.id,
            )
            session.add(cancelled)
        await pg.conn.execute(
            "UPDATE documentos SET referencia_pago='legacy edit' WHERE id=$1",
            cancelled.id,
        )
        with pytest.raises(
            asyncpg.CheckViolationError, match="reserved in Acreedores 1218"
        ):
            await pg.conn.execute(
                "UPDATE documentos SET estado='borrador' WHERE id=$1", cancelled.id
            )
    else:
        async with pg.conn.transaction():
            await pg.conn.execute(update, manual, expense_id)
            rival = asyncio.create_task(confirm())
            await wait_on_owner(
                lambda pid: pg.conn.fetchval("SELECT pg_blocking_pids($1)", pid)
            )
        with pytest.raises(DirectConflict, match="creditor_1218_existing_coi_required"):
            await asyncio.wait_for(rival, 5)
        assert (
            await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions")
            == 0
        )


@pytest.mark.asyncio
async def test_existing_late_evidence_reserves_invoice_without_a_fiscal_link(direct_pg):
    pg = direct_pg
    cfdi, _, params = await unposted_case(pg)
    params = await unposted_confirmation(pg, params)
    async with pg.factory.begin() as session:
        documento = models.Documento(
            id=uuid4(),
            empleado_id=pg.actor.id,
            tipo="SOLICITUD",
            estado="pagado",
            numero_referencia="1218-SYNTHETIC-EVIDENCE",
        )
        session.add_all(
            [
                documento,
                models.Aprobacion(
                    tipo_entidad="documento",
                    entidad_id=documento.id,
                    aprobador_id=pg.actor.id,
                    accion="adjuntar_factura",
                    comentario=cfdi.cfdi_uuid,
                ),
            ]
        )
    async with pg.factory.begin() as session:
        with pytest.raises(DirectConflict, match="creditor_1218_existing_coi_required"):
            await service.review(session, **params)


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
