"""Owner SQL for 1218 corrections, exercised with synthetic financial evidence."""

import asyncio
import importlib.util
import json
from datetime import date
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy import text

from devnous.gastos.services import amex_direct_creditor_1218_service as service

SOURCE = Path(__file__).with_name("test_amex_direct_creditor_1218_postgres.py")
SPEC = importlib.util.spec_from_file_location(
    "creditor_1218_correction_fixture", SOURCE
)
fixtures = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixtures)
direct_pg = fixtures.direct_pg
MIGRATION = (
    fixtures.ROOT / "database/migrations/20261208_amex_direct_1218_corrections.sql"
)
ROLLBACK = MIGRATION.with_stem(MIGRATION.stem + "_rollback")
EMPTY_IMPACT = {
    "external_resolution": {
        "accounting_poliza_ids": [],
        "fingerprint": "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
        "reference": "",
    }
}


async def append(
    pg,
    handoff,
    *,
    kind,
    actor,
    role,
    sequence,
    previous=None,
    request=None,
    replacement=None,
    proof=None,
):
    event = uuid4()
    await pg.conn.execute(
        """
        INSERT INTO amex_direct_1218_correction_events
            (id, request_id, handoff_id, previous_decision_id, replacement_decision_id,
             sequence, event_type, actor_id, actor_role, reason_code, reason, proof,
             idempotency_key)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'synthetic', 'Test 1218',
                $10::jsonb, $11)
        """,
        event,
        request or event,
        handoff,
        previous,
        replacement,
        sequence,
        kind,
        actor,
        role,
        json.dumps(proof or {}),
        uuid4(),
    )
    return event


async def setup_confirmed(pg):
    invoice, competitor, params = await fixtures.unposted_case(pg)
    params = await fixtures.unposted_confirmation(pg, params)
    async with pg.factory.begin() as session:
        outcome = await service.review(session, **params)
    decision = outcome["decision_id"]
    row = await pg.conn.fetchrow(
        "SELECT * FROM amex_direct_1218_decisions WHERE id = $1", decision
    )
    return invoice, competitor, params, row


async def reserved(pg, invoice):
    return await pg.conn.fetchval(
        "SELECT amex_direct_1218_reserves_cfdi($1)", invoice.cfdi_uuid
    )


@pytest.mark.asyncio
async def test_migration_rollback_preserves_1218_receipts_and_prior_guard(direct_pg):
    pg = direct_pg
    invoice, _, _, decision = await setup_confirmed(pg)
    await pg.conn.execute(MIGRATION.read_text())
    assert await reserved(pg, invoice)
    assert (
        await pg.conn.fetchval(
            "SELECT count(*) FROM amex_direct_1218_effective_decisions WHERE id = $1",
            decision["id"],
        )
        == 1
    )
    await pg.conn.execute(ROLLBACK.read_text())
    assert (
        await pg.conn.fetchrow(
            "SELECT * FROM amex_direct_1218_decisions WHERE id = $1", decision["id"]
        )
        == decision
    )
    await pg.conn.execute(MIGRATION.read_text())
    assert await reserved(pg, invoice)


@pytest.mark.asyncio
async def test_pending_return_keeps_history_and_opens_new_handoff_generation(direct_pg):
    pg = direct_pg
    view, reviewer, invoice, _, _ = await fixtures.configure(pg)
    item = await fixtures.hand_off(pg, view)
    original_handoff = await pg.conn.fetchval(
        "SELECT id FROM amex_direct_1218_handoffs WHERE direct_item_id = $1", item
    )
    await pg.conn.execute(MIGRATION.read_text())

    with pytest.raises(asyncpg.CheckViolationError, match="no correction authority"):
        await append(
            pg,
            original_handoff,
            kind="pending_returned",
            actor=reviewer.id,
            role="p1218",
            sequence=1,
        )
    await fixtures.grant_correction_roles(
        pg, (pg.actor.id, "sports"), (reviewer.id, "p1218")
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await append(
            pg,
            original_handoff,
            kind="pending_withdrawn",
            actor=reviewer.id,
            role="sports",
            sequence=1,
        )
    await append(
        pg,
        original_handoff,
        kind="pending_returned",
        actor=reviewer.id,
        role="p1218",
        sequence=1,
    )
    assert not await reserved(pg, invoice)
    assert (
        await pg.conn.fetchval(
            "SELECT effective_state FROM amex_direct_1218_effective_state WHERE handoff_id = $1",
            original_handoff,
        )
        == "returned"
    )
    await pg.conn.execute(
        """
        INSERT INTO amex_direct_1218_handoffs
           (id, direct_item_id, import_id, actor_id, reason, source_hash, amount,
            idempotency_key, request_hash)
        SELECT $1, direct_item_id, import_id, actor_id, reason, source_hash, amount,
               $3, repeat('a', 64)
        FROM amex_direct_1218_handoffs WHERE id = $2
        """,
        uuid4(),
        original_handoff,
        uuid4(),
    )
    assert (
        await pg.conn.fetchval(
            "SELECT count(*) FROM amex_direct_1218_handoffs WHERE direct_item_id = $1",
            item,
        )
        == 2
    )
    assert (
        await pg.conn.fetchval(
            "SELECT count(*) FROM amex_direct_1218_active_handoffs WHERE direct_item_id = $1",
            item,
        )
        == 1
    )
    with pytest.raises(asyncpg.RaiseError, match="evidence prevents rollback"):
        await pg.conn.execute(ROLLBACK.read_text())
    await pg.conn.execute("ROLLBACK")


@pytest.mark.asyncio
async def test_confirmed_return_conserves_reservation_until_separate_execution(
    direct_pg,
):
    pg = direct_pg
    invoice, competitor, params, decision = await setup_confirmed(pg)
    await pg.conn.execute(MIGRATION.read_text())
    handoff = decision["handoff_id"]
    decision_id = decision["id"]
    reviewer = params["actor_id"]
    await fixtures.grant_correction_roles(
        pg, (reviewer, "p1218"), (reviewer, "finance"), (pg.actor.id, "finance")
    )
    request = await append(
        pg,
        handoff,
        kind="return_requested",
        actor=reviewer,
        role="p1218",
        sequence=1,
        previous=decision_id,
    )
    assert await reserved(pg, invoice)
    with pytest.raises(asyncpg.CheckViolationError, match="independent Finance"):
        await append(
            pg,
            handoff,
            kind="return_approved",
            actor=reviewer,
            role="finance",
            sequence=2,
            previous=decision_id,
            request=request,
            proof=EMPTY_IMPACT,
        )
    await append(
        pg,
        handoff,
        kind="return_approved",
        actor=pg.actor.id,
        role="finance",
        sequence=2,
        previous=decision_id,
        request=request,
        proof=EMPTY_IMPACT,
    )
    assert await reserved(pg, invoice)
    with pytest.raises(asyncpg.CheckViolationError, match="reserved"):
        await pg.conn.execute(
            "UPDATE expense_reports SET cfdi_uuid_manual = $1 WHERE id = $2",
            invoice.cfdi_uuid,
            competitor,
        )
    await append(
        pg,
        handoff,
        kind="return_executed",
        actor=reviewer,
        role="p1218",
        sequence=3,
        previous=decision_id,
        request=request,
        proof=EMPTY_IMPACT,
    )
    assert not await reserved(pg, invoice)
    assert (
        await pg.conn.fetchval(
            "SELECT decision_state FROM amex_direct_1218_decision_state WHERE decision_id = $1",
            decision_id,
        )
        == "returned"
    )
    await pg.conn.execute(
        "UPDATE expense_reports SET cfdi_uuid_manual = $1 WHERE id = $2",
        invoice.cfdi_uuid,
        competitor,
    )


async def stage_replacement(pg, original, request_id, proof, replacement_id):
    await pg.conn.execute(
        """
        INSERT INTO amex_direct_1218_decisions
            (id, handoff_id, cfdi_id, fiscal_uuid, actor_id, reason,
             sports_receivable_account_id, p1218_payable_account_id, proof,
             replacement_request_id)
        SELECT $1, handoff_id, cfdi_id, fiscal_uuid, actor_id, 'Test 1218',
               sports_receivable_account_id, p1218_payable_account_id, $2::jsonb, $3
        FROM amex_direct_1218_decisions WHERE id = $4
        """,
        replacement_id,
        json.dumps(proof),
        request_id,
        original,
    )


@pytest.mark.asyncio
async def test_same_invoice_replacement_requires_atomic_execution_and_preserves_history(
    direct_pg,
):
    pg = direct_pg
    invoice, _, _, decision = await setup_confirmed(pg)
    await pg.conn.execute(MIGRATION.read_text())
    handoff = decision["handoff_id"]
    original = decision["id"]
    reviewer = decision["actor_id"]
    await fixtures.grant_correction_roles(
        pg, (reviewer, "p1218"), (pg.actor.id, "finance")
    )
    candidate = json.loads(decision["proof"]) | {"accounting_date": "2026-10-30"}
    request = await append(
        pg,
        handoff,
        kind="replacement_requested",
        actor=reviewer,
        role="p1218",
        sequence=1,
        previous=original,
        proof={"cfdi_id": str(invoice.id), "decision_proof": candidate},
    )
    await append(
        pg,
        handoff,
        kind="replacement_approved",
        actor=pg.actor.id,
        role="finance",
        sequence=2,
        previous=original,
        request=request,
        proof=EMPTY_IMPACT,
    )
    with pytest.raises(asyncpg.CheckViolationError, match="authorized evidence"):
        await stage_replacement(
            pg,
            original,
            request,
            candidate | {"accounting_date": "2026-10-29"},
            uuid4(),
        )
    with pytest.raises(asyncpg.CheckViolationError, match="execution receipt"):
        await stage_replacement(pg, original, request, candidate, uuid4())
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions") == 1
    )
    assert await reserved(pg, invoice)

    replacement = uuid4()
    async with pg.conn.transaction():
        await stage_replacement(pg, original, request, candidate, replacement)
        assert (
            await pg.conn.fetchval(
                "SELECT id FROM amex_direct_1218_effective_decisions WHERE handoff_id = $1",
                handoff,
            )
            == original
        )
        await append(
            pg,
            handoff,
            kind="replacement_executed",
            actor=reviewer,
            role="p1218",
            sequence=3,
            previous=original,
            replacement=replacement,
            request=request,
            proof=EMPTY_IMPACT,
        )
    assert (
        await pg.conn.fetchval(
            "SELECT id FROM amex_direct_1218_effective_decisions WHERE handoff_id = $1",
            handoff,
        )
        == replacement
    )
    assert (
        await pg.conn.fetchval(
            "SELECT decision_state FROM amex_direct_1218_decision_state WHERE decision_id = $1",
            original,
        )
        == "superseded"
    )
    assert await reserved(pg, invoice)
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions") == 2
    )


@pytest.mark.asyncio
async def test_concurrent_coi_evidence_invalidates_approved_return(direct_pg):
    pg = direct_pg
    invoice, _, _, decision = await setup_confirmed(pg)
    await pg.conn.execute(MIGRATION.read_text())
    handoff = decision["handoff_id"]
    decision_id = decision["id"]
    reviewer = decision["actor_id"]
    await fixtures.grant_correction_roles(
        pg, (reviewer, "p1218"), (pg.actor.id, "finance")
    )
    request = await append(
        pg,
        handoff,
        kind="return_requested",
        actor=reviewer,
        role="p1218",
        sequence=1,
        previous=decision_id,
    )
    await append(
        pg,
        handoff,
        kind="return_approved",
        actor=pg.actor.id,
        role="finance",
        sequence=2,
        previous=decision_id,
        request=request,
        proof=EMPTY_IMPACT,
    )
    journal = uuid4()
    execution = None
    try:
        async with pg.factory.begin() as writer:
            await writer.execute(
                text("""
                    INSERT INTO accounting_polizas
                        (id, source_file, tipo_poliza, numero_poliza, concepto,
                         cfdi_report_id, cfdi_uuid, created_at, updated_at)
                    VALUES (:journal, 'synthetic.xlsx', 'Eg', '1218', 'Synthetic',
                            :invoice, :fiscal, now(), now())
                    """),
                {
                    "journal": journal,
                    "invoice": invoice.id,
                    "fiscal": invoice.cfdi_uuid,
                },
            )
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            execution = asyncio.create_task(
                append(
                    pg,
                    handoff,
                    kind="return_executed",
                    actor=reviewer,
                    role="p1218",
                    sequence=3,
                    previous=decision_id,
                    request=request,
                    proof=EMPTY_IMPACT,
                )
            )
            for _ in range(100):
                blockers = await writer.scalar(
                    text("SELECT pg_blocking_pids(:executor)"),
                    {"executor": pg.conn.get_server_pid()},
                )
                if writer_pid in blockers:
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("The return did not wait for the COI fiscal identity lock")
        with pytest.raises(asyncpg.CheckViolationError, match="reconciled external"):
            await asyncio.wait_for(execution, 5)
    finally:
        if execution and not execution.done():
            execution.cancel()
    assert await reserved(pg, invoice)
    assert (
        await pg.conn.fetchval(
            "SELECT correction_state FROM amex_direct_1218_effective_state WHERE handoff_id = $1",
            handoff,
        )
        == "approved"
    )


@pytest.mark.asyncio
async def test_sql_rejects_reserved_uuid_rewrite_and_late_draft_activation(direct_pg):
    pg = direct_pg
    invoice, _, params = await fixtures.unposted_case(pg)
    async with pg.factory.begin() as session:
        document = fixtures.models.Documento(
            id=uuid4(),
            empleado_id=pg.actor.id,
            tipo="SOLICITUD",
            estado="borrador",
            numero_referencia="1218-SYNTHETIC-DRAFT",
        )
        session.add(document)
        await session.flush()
        session.add(
            fixtures.models.Aprobacion(
                tipo_entidad="documento",
                entidad_id=document.id,
                aprobador_id=pg.actor.id,
                accion="adjuntar_factura",
                comentario=invoice.cfdi_uuid,
            )
        )
    confirm = await fixtures.unposted_confirmation(pg, params)
    async with pg.factory.begin() as session:
        await service.review(session, **confirm)
    await pg.conn.execute(MIGRATION.read_text())
    with pytest.raises(asyncpg.CheckViolationError, match="protects the CFDI identity"):
        await pg.conn.execute(
            "UPDATE cfdi_reports SET cfdi_uuid = $1 WHERE id = $2",
            str(uuid4()).upper(),
            invoice.id,
        )
    with pytest.raises(asyncpg.CheckViolationError, match="reserved"):
        await pg.conn.execute(
            "UPDATE documentos SET estado = 'enviado' WHERE id = $1",
            document.id,
        )


@pytest.mark.asyncio
async def test_sql_blocks_confirmed_supplier_plan_after_coi_balance_changes(direct_pg):
    pg = direct_pg
    view, reviewer, invoice, accounts, run = await fixtures.configure(pg)
    item_id = await fixtures.hand_off(pg, view)
    original_coi = await fixtures.existing_coi(
        pg, invoice, run, accounts["supplier"], accounts["expense"]
    )
    params = dict(
        actor_id=reviewer.id,
        item_id=item_id,
        fiscal_uuid=invoice.cfdi_uuid,
        accounting_date=date(2026, 10, 31),
        reason="Proveedor sintético",
        mode="supplier_payable",
        coi_reference=original_coi,
    )
    confirmation = await fixtures.unposted_confirmation(pg, params)
    async with pg.factory.begin() as session:
        decision = await service.review(session, **confirmation)
    await pg.conn.execute(MIGRATION.read_text())
    later_coi = await fixtures.existing_coi(
        pg, invoice, run, accounts["supplier"], accounts["expense"]
    )
    await pg.conn.execute(
        """
        UPDATE accounting_polizas SET cfdi_report_id = NULL, cfdi_uuid = $1
        WHERE id::text = $2
        """,
        "{" + invoice.cfdi_uuid.lower().replace("-", "") + "}",
        later_coi,
    )
    with pytest.raises(asyncpg.CheckViolationError, match="exact current fiscal"):
        await pg.conn.execute(
            """
            SELECT amex_direct_1218_assert_fiscal(h, d)
            FROM amex_direct_1218_decisions d
            JOIN amex_direct_1218_handoffs h ON h.id = d.handoff_id
            WHERE d.id = $1
            """,
            decision["decision_id"],
        )


@pytest.mark.asyncio
async def test_runtime_history_permissions_are_append_only(direct_pg):
    pg = direct_pg
    if not await pg.conn.fetchval(
        "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
    ):
        pytest.skip("Disposable PostgreSQL superuser required for role fixture")
    invoice, _, _, decision = await setup_confirmed(pg)
    await pg.conn.execute(MIGRATION.read_text())
    await fixtures.grant_correction_roles(pg, (decision["actor_id"], "p1218"))
    schema = await pg.conn.fetchval("SELECT current_schema()")
    role = "amex_1218_corrections_" + uuid4().hex
    await pg.conn.execute(f'CREATE ROLE "{role}"')
    try:
        await pg.conn.execute(f"""
            GRANT USAGE ON SCHEMA "{schema}" TO "{role}";
            GRANT SELECT ON ALL TABLES IN SCHEMA "{schema}" TO "{role}";
            GRANT UPDATE ON amex_statement_imports, amex_direct_items TO "{role}";
            GRANT INSERT ON amex_direct_1218_handoffs, amex_direct_1218_decisions,
                amex_direct_1218_correction_events TO "{role}";
            """)
        async with pg.conn.transaction():
            await pg.conn.execute(f'SET LOCAL ROLE "{role}"')
            assert not await pg.conn.fetchval(
                "SELECT has_table_privilege('amex_direct_1218_correction_authority', "
                "'INSERT,UPDATE,DELETE,TRUNCATE')"
            )
            event = await append(
                pg,
                decision["handoff_id"],
                kind="return_requested",
                actor=decision["actor_id"],
                role="p1218",
                sequence=1,
                previous=decision["id"],
            )
            assert (
                await pg.conn.fetchval(
                    "SELECT length(event_hash) FROM amex_direct_1218_correction_events WHERE id = $1",
                    event,
                )
                == 64
            )
            for relation in (
                "amex_direct_1218_handoffs",
                "amex_direct_1218_decisions",
                "amex_direct_1218_correction_events",
            ):
                assert not await pg.conn.fetchval(
                    "SELECT has_table_privilege($1, 'UPDATE,DELETE,TRUNCATE')",
                    relation,
                )
            assert await reserved(pg, invoice)
    finally:
        await pg.conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
