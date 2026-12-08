"""Transactional 1218 correction journeys with synthetic SAT and COI evidence."""

import hashlib
import importlib.util
import json
import os
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest

from devnous.gastos import models
from devnous.gastos.services import (
    amex_direct_creditor_1218_correction_service as corrections,
)
from devnous.gastos.services import amex_direct_creditor_1218_service as creditor
from devnous.gastos.services.amex_direct_common import DirectAccessError, DirectConflict
from devnous.gastos.services.amex_direct_schema_service import (
    inspect_amex_direct_schema,
)
from devnous.gastos.services.cfdi_ingestion_service import (
    creditor_1218_reserves_cfdi,
    ingest_cfdi_xml,
)

_support = importlib.util.spec_from_file_location(
    "original_1218_integration",
    Path(__file__).with_name("test_amex_direct_creditor_1218_postgres.py"),
)
original = importlib.util.module_from_spec(_support)
_support.loader.exec_module(original)
direct_pg = original.direct_pg

MIGRATION = (
    original.ROOT / "database/migrations/20261208_amex_direct_1218_corrections.sql"
)

EMPTY_IMPACT = hashlib.sha256(b"[]").hexdigest()


async def configured(pg):
    view, reviewer, invoice, accounts, run = await original.configure(pg)
    await pg.conn.execute(MIGRATION.read_text())
    async with pg.factory() as session:
        schema = await inspect_amex_direct_schema(session)
    assert schema["ready"], schema
    supervisor = models.Empleado(
        id=uuid4(),
        nombre="Finance supervisor synthetic",
        rol="finanzas",
        activo=True,
    )
    async with pg.factory.begin() as session:
        session.add(supervisor)
    await pg.conn.executemany(
        "INSERT INTO amex_direct_1218_correction_authority (actor_id, actor_role) VALUES ($1, $2)",
        [
            (pg.actor.id, "sports"),
            (reviewer.id, "p1218"),
            (supervisor.id, "finance"),
            (reviewer.id, "finance"),
        ],
    )
    config = json.loads(os.environ[creditor.POLICY_ENV])
    config.update(
        corrections_enabled=True,
        correction_finance_actor_ids=[str(supervisor.id), str(reviewer.id)],
    )
    pg.monkeypatch.setenv(creditor.POLICY_ENV, json.dumps(config))
    item = view.items[0]
    sending = dict(
        actor_id=pg.actor.id,
        import_id=view.statement.id,
        item_ids=[item.id],
        reason="Envío sintético de prueba",
        expected_versions={str(item.id): item.source_version},
        expected_source_version=view.source_version,
        confirmed=True,
        idempotency_key=uuid4(),
    )
    async with pg.factory.begin() as session:
        (handoff_id,) = await creditor.send(session, **sending)
    params = dict(
        actor_id=reviewer.id,
        item_id=item.id,
        fiscal_uuid=invoice.cfdi_uuid,
        accounting_date=date(2026, 10, 31),
        reason="Prueba de contabilización inicial",
        mode="unposted",
    )
    return supervisor, invoice, accounts, run, sending, handoff_id, params


async def confirmed(pg, params):
    await creditor.consult_status(
        pg.factory,
        actor_id=params["actor_id"],
        item_id=params["item_id"],
        fiscal_uuid=params["fiscal_uuid"],
        status_service=original.fixtures.owner.ObservedSAT(),
    )
    async with pg.factory.begin() as session:
        stale = await creditor.review(session, **params)
    async with pg.factory.begin() as session:
        preview = await creditor.review(session, **params)
    assert stale["confirm_key"] != preview["confirm_key"]
    async with pg.factory() as session:
        with pytest.raises(DirectConflict, match="creditor_1218_preview_changed"):
            await creditor.review(session, **params, confirm_key=stale["confirm_key"])
    async with pg.factory.begin() as session:
        return await creditor.review(
            session, **params, confirm_key=preview["confirm_key"]
        )


def action(handoff_id, params, verb, version, **kwargs):
    return {
        "handoff_id": handoff_id,
        "item_id": params["item_id"],
        "actor_id": params["actor_id"],
        "action": verb,
        "expected_version": version,
        "idempotency_key": uuid4(),
        "reason": "Cambio sintético antes de corte",
        **kwargs,
    }


@pytest.mark.asyncio
async def test_replacement_different_uuid_rolls_back_after_staging_failure(direct_pg):
    pg = direct_pg
    supervisor, previous, _, _, sending, handoff_id, params = await configured(pg)
    decision = await confirmed(pg, params)
    xml = (
        original.fixtures.owner._synthetic_sat_xml(uuid=str(uuid4()))
        .replace("BBB010101BBB", "CCC010101CCC")
        .replace('Moneda="MXN"', 'Moneda="MXN" MetodoPago="PUE"')
    )
    async with pg.factory.begin() as session:
        new_invoice = (await ingest_cfdi_xml(session, xml, source="sat")).cfdi_report
    alternate = models.CuentaContable(
        id=uuid4(),
        codigo="9128-777",
        nombre="Gasto alternativo sintético",
        tipo="resultado",
        activo=True,
    )
    async with pg.factory.begin() as session:
        session.add(alternate)
    policy = json.loads(os.environ[creditor.POLICY_ENV])
    policy["p1218_expense_account_ids"] = [str(alternate.id)]
    pg.monkeypatch.setenv(creditor.POLICY_ENV, json.dumps(policy))
    edits = dict(
        params, fiscal_uuid=new_invoice.cfdi_uuid, expense_account_id=alternate.id
    )
    await creditor.consult_status(
        pg.factory,
        actor_id=params["actor_id"],
        item_id=params["item_id"],
        fiscal_uuid=new_invoice.cfdi_uuid,
        status_service=original.fixtures.owner.ObservedSAT(),
        replacement=True,
    )
    async with pg.factory() as session:
        proposal = await corrections.preview_replacement(session, **edits)
        assert proposal["lines"][0]["account"] == alternate.codigo
        with pytest.raises(DirectConflict, match="creditor_1218_account_required"):
            await corrections.preview_replacement(
                session, **dict(edits, expense_account_id=uuid4())
            )
        assert not await creditor_1218_reserves_cfdi(session, new_invoice.cfdi_uuid)
    async with pg.factory.begin() as session:
        request = await corrections.mutate(
            session,
            **action(
                handoff_id,
                params,
                "request_replacement",
                proposal["version"],
                candidate=proposal["candidate"],
                reason=edits["reason"],
            ),
        )
    approve = action(
        handoff_id,
        params,
        "approve",
        request["version"],
        request_id=request["request_id"],
        actor_id=supervisor.id,
        expected_external_fingerprint=EMPTY_IMPACT,
    )
    async with pg.factory.begin() as session:
        approved = await corrections.mutate(session, **approve)
    execute = action(
        handoff_id,
        params,
        "execute",
        approved["version"],
        request_id=request["request_id"],
    )

    async def fail_at_event(*args, **kwargs):
        raise RuntimeError("Falló la persistencia del evento sintético")

    with pg.monkeypatch.context() as patch:
        patch.setattr(corrections, "_append", fail_at_event)
        with pytest.raises(RuntimeError, match="Falló la persistencia"):
            async with pg.factory.begin() as session:
                await corrections.mutate(session, **execute)
    async with pg.factory.begin() as session:
        data = await creditor.load_handoffs(session, sending["import_id"])
        assert data[params["item_id"]].decision.id == decision["decision_id"]
        assert await creditor_1218_reserves_cfdi(session, previous.cfdi_uuid)
        assert not await creditor_1218_reserves_cfdi(session, new_invoice.cfdi_uuid)
        assert (
            await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions")
            == 1
        )
        await corrections.mutate(session, **execute)
        assert not await creditor_1218_reserves_cfdi(session, previous.cfdi_uuid)
        assert await creditor_1218_reserves_cfdi(session, new_invoice.cfdi_uuid)


@pytest.mark.asyncio
async def test_withdraw_and_reject_restore_confirmed_charge_without_releasing_reservation(
    direct_pg,
):
    pg = direct_pg
    supervisor, invoice, _, _, sending, handoff_id, params = await configured(pg)
    await confirmed(pg, params)
    requester = dict(params, actor_id=pg.actor.id)
    async with pg.factory.begin() as session:
        request = await corrections.mutate(
            session,
            **action(
                handoff_id,
                requester,
                "request_return",
                2,
                import_id=sending["import_id"],
            ),
        )
        withdrawn = await corrections.mutate(
            session,
            **action(
                handoff_id,
                requester,
                "withdraw",
                request["version"],
                request_id=request["request_id"],
                import_id=sending["import_id"],
            ),
        )
        assert await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
        request = await corrections.mutate(
            session,
            **action(handoff_id, params, "request_return", withdrawn["version"]),
        )
        await corrections.mutate(
            session,
            **action(
                handoff_id,
                params,
                "reject",
                request["version"],
                request_id=request["request_id"],
                actor_id=supervisor.id,
            ),
        )
        data = await creditor.load_handoffs(session, sending["import_id"])
        assert data[params["item_id"]].effective_state == "confirmed_1218"
        assert await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)


@pytest.mark.asyncio
async def test_unreconciled_coi_blocks_return_and_sports_history_redacts_1218(
    direct_pg,
):
    pg = direct_pg
    supervisor, invoice, accounts, run, sending, handoff_id, params = await configured(
        pg
    )
    async with pg.factory() as session:
        sports = await creditor.list_for_statement(
            session,
            actor_id=pg.actor.id,
            import_id=sending["import_id"],
        )
        (reviewer,) = await creditor.inbox(session, actor_id=params["actor_id"])
        assert sports[params["item_id"]]["allowed_actions"] == [
            "history",
            "withdraw_handoff",
        ]
        assert reviewer["allowed_actions"] == ["history", "return_handoff"]
        assert reviewer["expense_account_options"][0]["id"] == accounts["expense"].id
    await confirmed(pg, params)
    async with pg.factory() as session:
        (reviewer,) = await creditor.inbox(session, actor_id=params["actor_id"])
        assert reviewer["allowed_actions"] == [
            "history",
            "request_return",
            "request_replacement",
        ]
    await original.existing_coi(
        pg, invoice, run, accounts["payable"], accounts["expense"]
    )
    request_args = action(
        handoff_id, params, "request_return", 2, reason=invoice.cfdi_uuid
    )
    async with pg.factory.begin() as session:
        request = await corrections.mutate(session, **request_args)
    async with pg.factory() as session:
        sports = await creditor.list_for_statement(
            session,
            actor_id=pg.actor.id,
            import_id=sending["import_id"],
        )
        (reviewer,) = await creditor.inbox(session, actor_id=params["actor_id"])
        (approver,) = await creditor.inbox(session, actor_id=supervisor.id)
        assert invoice.cfdi_uuid not in str(sports)
        assert invoice.cfdi_uuid == reviewer["correction_request_reason"]
        assert reviewer["allowed_actions"] == ["history", "withdraw"]
        assert approver["allowed_actions"] == ["history", "approve", "reject"]
    approval = action(
        handoff_id,
        params,
        "approve",
        request["version"],
        actor_id=supervisor.id,
        request_id=request["request_id"],
        expected_external_fingerprint=approver["external_impact"]["fingerprint"],
    )
    async with pg.factory() as session:
        with pytest.raises(
            DirectConflict, match="creditor_1218_external_reconciliation_required"
        ):
            await corrections.mutate(session, **approval)
        with pytest.raises(
            DirectConflict, match="creditor_1218_external_reconciliation_required"
        ):
            await corrections.mutate(
                session,
                **dict(approval, expected_external_fingerprint=EMPTY_IMPACT),
                external_reference="FOLIO-SINTETICO-001",
            )
    async with pg.factory.begin() as session:
        approved = await corrections.mutate(
            session,
            **approval,
            external_reference="FOLIO-SINTETICO-001",
        )
    async with pg.factory() as session:
        (reviewer,) = await creditor.inbox(session, actor_id=params["actor_id"])
        assert "execute" in reviewer["allowed_actions"]
    async with pg.factory.begin() as session:
        await corrections.mutate(
            session,
            **action(
                handoff_id,
                params,
                "execute",
                approved["version"],
                request_id=request["request_id"],
            ),
        )
        assert not await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
        history = await corrections.history(
            session,
            actor_id=pg.actor.id,
            item_id=params["item_id"],
            import_id=sending["import_id"],
        )
        assert history
        assert all(event["proof"] is None for event in history)
        assert invoice.cfdi_uuid not in str(history)
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions") == 1
    )
    assert await pg.conn.fetchval("SELECT count(*) FROM accounting_polizas") == 1


@pytest.mark.asyncio
async def test_same_uuid_can_switch_to_reclassification_without_reversing_coi(
    direct_pg,
):
    pg = direct_pg
    supervisor, invoice, accounts, run, sending, handoff_id, params = await configured(
        pg
    )
    await confirmed(pg, params)
    journal = await original.existing_coi(
        pg, invoice, run, accounts["supplier"], accounts["expense"]
    )
    edits = dict(params, mode="supplier_payable", coi_reference=journal)
    async with pg.factory() as session:
        candidate = await corrections.preview_replacement(session, **edits)
    async with pg.factory.begin() as session:
        request = await corrections.mutate(
            session,
            **action(
                handoff_id,
                params,
                "request_replacement",
                candidate["version"],
                candidate=candidate["candidate"],
                reason=edits["reason"],
            ),
        )
        assert await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
    async with pg.factory() as session:
        (approver,) = await creditor.inbox(session, actor_id=supervisor.id)
        assert approver["correction_candidate"]["mode"] == "supplier_payable"
    async with pg.factory.begin() as session:
        approved = await corrections.mutate(
            session,
            **action(
                handoff_id,
                params,
                "approve",
                request["version"],
                actor_id=supervisor.id,
                request_id=request["request_id"],
                external_reference="FOLIO-RECLASIFICACION-SINTETICA",
                expected_external_fingerprint=approver["external_impact"][
                    "fingerprint"
                ],
            ),
        )
        assert await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
    async with pg.factory.begin() as session:
        await corrections.mutate(
            session,
            **action(
                handoff_id,
                params,
                "execute",
                approved["version"],
                request_id=request["request_id"],
            ),
        )
        assert not await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
        handoff = (await creditor.load_handoffs(session, sending["import_id"]))[
            params["item_id"]
        ]
        assert handoff.decision.proof["mode"] == "supplier_payable"
        assert handoff.decision.proof["coi_poliza_id"] == journal
    assert (
        await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_decisions") == 2
    )
    assert await pg.conn.fetchval("SELECT count(*) FROM accounting_polizas") == 1


@pytest.mark.asyncio
async def test_owner_authority_revocation_separately_blocks_approval_and_execution(
    direct_pg,
):
    pg = direct_pg
    supervisor, invoice, _, _, _, handoff_id, params = await configured(pg)
    await confirmed(pg, params)
    async with pg.factory.begin() as session:
        opened = await corrections.mutate(
            session, **action(handoff_id, params, "request_return", 2)
        )
    approve = action(
        handoff_id,
        params,
        "approve",
        opened["version"],
        actor_id=supervisor.id,
        request_id=opened["request_id"],
        expected_external_fingerprint=EMPTY_IMPACT,
    )

    async def revoke():
        await pg.conn.execute(
            "DELETE FROM amex_direct_1218_correction_authority WHERE actor_id=$1 AND actor_role='finance'",
            supervisor.id,
        )

    await revoke()
    async with pg.factory.begin() as session:
        (row,) = await creditor.inbox(session, actor_id=supervisor.id)
        assert row["allowed_actions"] == ["history"]
        with pytest.raises(
            DirectAccessError, match="creditor_1218_correction_forbidden"
        ):
            await corrections.mutate(session, **approve)
    await pg.conn.execute(
        "INSERT INTO amex_direct_1218_correction_authority VALUES ($1,'finance')",
        supervisor.id,
    )
    async with pg.factory.begin() as session:
        approved = await corrections.mutate(session, **approve)
    await revoke()
    async with pg.factory.begin() as session:
        with pytest.raises(
            DirectAccessError, match="creditor_1218_correction_forbidden"
        ):
            await corrections.mutate(
                session,
                **action(
                    handoff_id,
                    params,
                    "execute",
                    approved["version"],
                    request_id=opened["request_id"],
                ),
            )
        assert await creditor_1218_reserves_cfdi(session, invoice.cfdi_uuid)
