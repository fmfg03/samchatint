"""Acceptance with an isolated PostgreSQL outbox and a simulated Telegram API."""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from test_telegram_finance_recovery_postgres import isolated_postgres_url, pg

from devnous.gastos import models
from devnous.gastos.services import amex_direct_common, amex_direct_schema_service
from devnous.gastos.services import amex_reconciliation_notification_service as amex
from devnous.gastos.services import documento_telegram as documents
from devnous.gastos.services import telegram_informational_copies as copies
from devnous.gastos.services import telegram_notify
from devnous.gastos.services import telegram_outbox_service as outbox
from devnous.gastos.services.telegram_notify import TelegramDeliveryUncertain

__all__ = ["isolated_postgres_url", "pg"]  # Re-export the shared PostgreSQL fixtures.

SOURCE = copies.SOURCE_EMPLOYEE
DANI, JAQUIE = copies.COPY_EMPLOYEES
CHATS = {SOURCE: 900001, DANI: 900002, JAQUIE: 900003}
START = datetime.now(timezone.utc) - timedelta(days=2)
EVENT_AT = START + timedelta(days=1)


@pytest_asyncio.fixture
async def workspace(pg, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SAMCHAT_TELEGRAM_COPIES_START_AT", START.isoformat())
    transport = AsyncMock(return_value=True)
    monkeypatch.setattr(outbox, "send_telegram_message", transport)
    monkeypatch.setattr(outbox, "rebuild_outbox_message_text", pg.real_rebuild)
    # The fixture exposes only the source view used here. Scope decisions still
    # run through the canonical AMEX direct authorization service.
    monkeypatch.setattr(amex_direct_common, "require_amex_direct_schema", AsyncMock())
    monkeypatch.setattr(
        amex_direct_schema_service, "require_amex_direct_schema", AsyncMock()
    )
    monkeypatch.setattr(documents, "build_documento_telegram_context", AsyncMock())
    monkeypatch.setattr(
        documents,
        "format_documento_resumen_es",
        lambda *args, **kwargs: "original total",
    )
    migrations = Path(__file__).resolve().parents[2] / "database/migrations"
    async with pg.factory.begin() as session:
        for name in (
            "20260909_project_authorization_routes.sql",
            "20261208_telegram_informational_copy_context.sql",
        ):
            ddl = "\n".join(
                line
                for line in (migrations / name).read_text().splitlines()
                if not line.lstrip().startswith("--")
            )
            for statement in ddl.split(";"):
                sql = statement.strip()
                if sql and sql not in {"BEGIN", "COMMIT"}:
                    await session.execute(text(sql))
        for employee_id, name in (
            (SOURCE, "Benjamín"),
            (DANI, "Dani"),
            (JAQUIE, "Jaquie"),
        ):
            session.add(
                models.Empleado(
                    id=employee_id,
                    nombre=f"{name} synthetic",
                    rol="finanzas",
                    departamento=name,
                    activo=True,
                    telegram_user_id=CHATS[employee_id],
                )
            )
        owner_id = uuid4()
        session.add(
            models.Empleado(
                id=owner_id,
                nombre="Synthetic owner",
                rol="empleado",
                activo=True,
                aprobador_id=SOURCE,
            )
        )
    return pg.factory, transport, owner_id


def _deny(area, tool="gastos.solicitudes"):
    return models.AccessControlRule(
        tool_key=tool,
        action_key="ver",
        role_key="finanzas",
        area_key=area,
        allowed=False,
    )


async def _document(workspace, *, state="enviado", stamp=EVENT_AT, owner_id=None):
    factory, _, owner = workspace
    document_id = uuid4()
    async with factory.begin() as session:
        session.add(
            models.Documento(
                id=document_id,
                empleado_id=owner_id or owner,
                tipo="SOLICITUD",
                estado=state,
                numero_referencia="SYNTHETIC",
                enviado_en=stamp,
                aprobado_en=stamp if state in {"aprobado", "pagado"} else None,
                pagado_en=stamp if state == "pagado" else None,
            )
        )
    return document_id


async def _send_document(workspace, document_id):
    factory, _, _ = workspace
    async with factory() as session:
        document = await documents.load_documento_for_telegram(session, document_id)
        await documents.notify_assigned_approver_new_request(session, document)


async def _publish(workspace, event, originals=(SOURCE,)):
    factory, _, _ = workspace
    async with factory() as session:
        employees = [await session.get(models.Empleado, actor) for actor in originals]
        await copies.publish_copies(event, employees)


async def _copy_rows(workspace):
    factory, _, _ = workspace
    async with factory() as session:
        return list(
            await session.scalars(
                select(models.TelegramNotificationOutbox).where(
                    models.TelegramNotificationOutbox.notification_type
                    == copies.COPY_TYPE
                )
            )
        )


def _sent_copies(transport):
    return [
        call
        for call in transport.await_args_list
        if call.args[1].startswith(copies.COPY_HEADER)
    ]


@pytest.mark.asyncio
async def test_workflow_access_is_individual_and_original_keeps_buttons(workspace):
    factory, transport, _ = workspace
    async with factory.begin() as session:
        session.add(_deny("jaquie"))
    first = await _document(workspace)
    await _send_document(workspace, first)

    assert [call.args[0] for call in _sent_copies(transport)] == [CHATS[DANI]]
    original = transport.await_args_list[0]
    assert original.args[0] == CHATS[SOURCE]
    assert original.kwargs["reply_markup"]["inline_keyboard"]

    async with factory.begin() as session:
        await session.execute(update(models.AccessControlRule).values(active=False))
    second = await _document(workspace)
    await _send_document(workspace, second)
    await _send_document(workspace, second)

    sent = _sent_copies(transport)
    assert [call.args[0] for call in sent] == [CHATS[DANI], CHATS[DANI], CHATS[JAQUIE]]
    for call in sent:
        assert "original total" not in call.args[1]
        assert "/documentos/" in call.args[1]
        assert "reply_markup" not in call.kwargs
        assert call.kwargs["parse_mode"] is None
    assert all(row.body_preview is None for row in await _copy_rows(workspace))


@pytest.mark.asyncio
async def test_historical_repair_preserves_original_and_new_submission_is_distinct(
    workspace,
):
    factory, transport, _ = workspace
    document_id = await _document(workspace, stamp=START - timedelta(days=10))
    async with factory() as session:
        repaired = await documents.monitor_workflow_telegram_notifications(session)
    assert repaired["repaired"] == 1
    assert transport.await_count == 1
    assert transport.await_args.args[0] == CHATS[SOURCE]
    assert await _copy_rows(workspace) == []

    for stamp in (EVENT_AT, EVENT_AT + timedelta(hours=1)):
        async with factory.begin() as session:
            await session.execute(
                update(models.Documento)
                .where(models.Documento.id == document_id)
                .values(enviado_en=stamp)
            )
        await _send_document(workspace, document_id)
    assert len(_sent_copies(transport)) == 4
    assert len(await _copy_rows(workspace)) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["denial", "unlinked", "new_chat", "inactive", "shared"]
)
async def test_pending_flush_rechecks_access_and_binding(
    workspace, monkeypatch, change
):
    factory, transport, _ = workspace
    document_id = await _document(workspace)
    event = copies.CopyEvent("workflow_send_approver", document_id, EVENT_AT)
    real_send = outbox.send_copy_outbox_entry
    monkeypatch.setattr(outbox, "send_copy_outbox_entry", AsyncMock())
    await _publish(workspace, event)
    monkeypatch.setattr(outbox, "send_copy_outbox_entry", real_send)
    async with factory.begin() as session:
        if change == "denial":
            session.add(_deny("dani"))
        else:
            employee = await session.get(models.Empleado, DANI)
            if change == "inactive":
                employee.activo = False
            elif change == "shared":
                session.add(
                    models.Empleado(
                        nombre="Second identity",
                        telegram_user_id=CHATS[DANI],
                        activo=True,
                    )
                )
            else:
                employee.telegram_user_id = None if change == "unlinked" else 901000
    async with factory() as session:
        stats = await outbox.flush_pending_outbox_notifications(session)
    assert stats["sent"] == stats["skipped"] == 1
    assert [call.args[0] for call in _sent_copies(transport)] == [CHATS[JAQUIE]]


@pytest.mark.asyncio
async def test_retry_uses_the_same_minimal_message_and_honors_revocation(
    workspace, monkeypatch
):
    factory, transport, _ = workspace
    document_id = await _document(workspace)
    event = copies.CopyEvent("workflow_send_approver", document_id, EVENT_AT)
    transport.return_value = False
    await _publish(workspace, event)
    initial = {call.args[0]: call for call in transport.await_args_list}
    assert len(initial) == 2
    async with factory.begin() as session:
        session.add(_deny("dani"))
        await session.execute(
            update(models.TelegramNotificationOutbox).values(next_retry_at=EVENT_AT)
        )
    transport.reset_mock(return_value=True)
    transport.return_value = True
    monkeypatch.setattr(outbox.asyncio, "sleep", AsyncMock())
    await outbox._execute_outbox_retry(event.outbox_id(DANI))
    await outbox._execute_outbox_retry(event.outbox_id(JAQUIE))
    await outbox._execute_outbox_retry(event.outbox_id(JAQUIE))

    assert transport.await_args_list == [initial[CHATS[JAQUIE]]]
    assert {row.status for row in await _copy_rows(workspace)} == {"sent", "skipped"}


@pytest.mark.asyncio
async def test_duplicate_producers_and_uncertain_transport_do_not_replay(workspace):
    factory, transport, _ = workspace
    document_id = await _document(workspace)
    event = copies.CopyEvent("workflow_send_approver", document_id, EVENT_AT)
    transport.side_effect = TelegramDeliveryUncertain
    await asyncio.gather(_publish(workspace, event), _publish(workspace, event))
    transport.assert_awaited()
    assert transport.await_count == 2
    rows = await _copy_rows(workspace)
    assert len(rows) == 2
    assert all(row.status == "failed" and row.next_retry_at is None for row in rows)
    async with factory() as session:
        for employee in (DANI, JAQUIE):
            assert (
                await outbox.send_copy_outbox_entry(session, event.outbox_id(employee))
                == "skipped"
            )
        assert (await outbox.flush_pending_outbox_notifications(session))[
            "attempted"
        ] == 0
    assert transport.await_count == 2


@pytest.mark.asyncio
async def test_finance_broadcasts_and_original_paid_recipient_do_not_get_extra(
    workspace,
):
    factory, transport, _ = workspace
    document_id = await _document(workspace, state="aprobado")
    async with factory() as session:
        document = await documents.load_documento_for_telegram(session, document_id)
        assert (
            await documents.notify_finance_pending_payment_on_solicitud_approve(
                session, document
            )
            == 3
        )
        actor = models.Empleado(nombre="Odilon Trujillo synthetic")
        assert (
            await documents.notify_finance_when_odilon_approves(
                session, document, actor
            )
            == 3
        )
    assert len(transport.await_args_list) == 6
    assert await _copy_rows(workspace) == []

    async with factory.begin() as session:
        employee = await session.get(models.Empleado, DANI)
        employee.aprobador_id = SOURCE
    paid_id = await _document(workspace, state="pagado", owner_id=DANI)
    async with factory() as session:
        document = await documents.load_documento_for_telegram(session, paid_id)
        assert (
            await documents.notify_solicitud_transferencia_paid(session, document) == 2
        )
    assert [call.args[0] for call in _sent_copies(transport)] == [CHATS[JAQUIE]]
    assert "Transferencia pagada" in transport.await_args.args[1]


@pytest.mark.asyncio
async def test_unscoped_family_is_audited_and_never_uses_original_text(
    workspace, caplog
):
    factory, transport, _ = workspace
    async with factory() as session:
        with caplog.at_level("INFO", logger=copies.__name__):
            assert await outbox.deliver_telegram_notification(
                session,
                notification_type="beneficiary_onboarding_final_review",
                header_text="Synthetic original",
                text="Synthetic original confidential field",
                chat_id=CHATS[SOURCE],
                recipient_empleado_id=SOURCE,
            )
    assert (
        "beneficiary_onboarding_final_review reason=no_scoped_copy_policy"
        in caplog.text
    )
    assert "confidential field" not in caplog.text
    assert transport.await_count == 1
    assert await _copy_rows(workspace) == []


async def _amex_card(workspace, suffix, *, mode="direct", linked=True):
    factory, _, _ = workspace
    card_id = uuid4()
    import_id = uuid4()
    expense_id = uuid4()
    async with factory.begin() as session:
        await session.execute(
            text(
                "CREATE OR REPLACE VIEW amex_direct_effective_sources AS "
                "SELECT id, import_id, imported_expense_id "
                "FROM amex_statement_import_items WHERE workflow_mode = 'direct'"
            )
        )
        session.add(
            models.AmexCardAccount(
                id=card_id,
                card_label="Synthetic card",
                cardholder_key="SYN",
                last4=suffix,
                liability_cuenta_contable_id=uuid4(),
                active=True,
            )
        )
        session.add(
            models.AmexStatementImport(
                id=import_id,
                card_account_id=card_id,
                employee_id=SOURCE,
                actor_id=SOURCE,
                period_start=date(2026, 11, 25),
                period_end=date(2026, 12, 20),
                file_sha256="b" * 64,
                filename="synthetic",
                parser_version="test",
                workflow_mode=mode,
                total_rows=1,
                imported_count=1,
                skipped_count=0,
                summary_json={},
            )
        )
        session.add(
            models.ExpenseReport(
                id=expense_id,
                empleado_id=SOURCE,
                origen="amex_batch",
                estado_gasto="activo",
                ultimos_4_digitos=suffix,
                fecha=datetime(2026, 12, 2),
                gasto_cantidad=98765,
                proyecto="Synthetic project",
                concepto="Synthetic AMEX charge",
            )
        )
        if linked:
            session.add(
                models.AmexStatementImportItem(
                    import_id=import_id,
                    imported_expense_id=expense_id,
                    workflow_mode=mode,
                    row_number=2,
                    status="imported",
                    normalized_json={},
                )
            )
    return card_id


@pytest.mark.asyncio
async def test_amex_exact_stable_card_and_period_rechecked_on_flush(
    workspace, monkeypatch
):
    factory, transport, _ = workspace
    first = await _amex_card(workspace, "1234")
    second = await _amex_card(workspace, "4321")

    def scopes(first_actor=DANI):
        return json.dumps(
            [
                {
                    "entity_code": "SYN",
                    "company_code": "SYN",
                    "receiver_rfc": "SYN",
                    "card_account_ids": [str(card_id)],
                    "actor_scopes": [{"actor_id": str(actor)}],
                }
                for card_id, actor in ((first, first_actor), (second, JAQUIE))
            ]
        )

    monkeypatch.setenv("AMEX_DIRECT_AUTHORIZED_CONTEXTS", scopes())
    real_send = outbox.send_copy_outbox_entry
    monkeypatch.setattr(outbox, "send_copy_outbox_entry", AsyncMock())
    async with factory() as session:
        actor = await session.get(models.Empleado, SOURCE)
        for card_id in (first, second):
            card = await session.get(models.AmexCardAccount, card_id)
            await amex.notify_amex_reconciliation_validated(
                session, year=2026, month=12, actor=actor, card_account=card
            )
    await _publish(
        workspace,
        copies.CopyEvent(copies.AMEX_EVENT, first, EVENT_AT, date(2026, 11, 1)),
    )
    async with factory() as session:
        refs = set(
            (
                await session.execute(
                    select(
                        copies.copy_context.c.object_id,
                        copies.copy_context.c.period_start,
                    )
                )
            ).all()
        )
    assert refs == {(first, date(2026, 12, 1)), (second, date(2026, 12, 1))}

    monkeypatch.setenv("AMEX_DIRECT_AUTHORIZED_CONTEXTS", scopes(SOURCE))
    monkeypatch.setattr(outbox, "send_copy_outbox_entry", real_send)
    async with factory() as session:
        stats = await outbox.flush_pending_outbox_notifications(session)
    assert stats["sent"] == stats["skipped"] == 1
    sent = _sent_copies(transport)
    assert len(sent) == 1 and sent[0].args[0] == CHATS[JAQUIE]
    assert "2026-12" in sent[0].args[1] and "4321" in sent[0].args[1]
    assert "98,765" not in sent[0].args[1]
    assert "reply_markup" not in sent[0].kwargs


@pytest.mark.asyncio
async def test_lookup_failure_blocks_copy_delivery(workspace, monkeypatch):
    factory, transport, _ = workspace
    document_id = await _document(workspace)
    event = copies.CopyEvent("workflow_send_approver", document_id, EVENT_AT)
    real_send = outbox.send_copy_outbox_entry
    monkeypatch.setattr(outbox, "send_copy_outbox_entry", AsyncMock())
    await _publish(workspace, event)
    monkeypatch.setattr(outbox, "send_copy_outbox_entry", real_send)
    async with factory.begin() as session:
        await session.execute(
            text("ALTER TABLE access_control_rules RENAME TO inaccessible_rules")
        )
    async with factory() as session:
        outcome = await outbox.send_copy_outbox_entry(session, event.outbox_id(DANI))
    assert outcome == "skipped"
    transport.assert_not_awaited()


@pytest.mark.asyncio
async def test_finance_recipient_with_document_access_is_only_copied_if_missing(
    workspace,
):
    factory, transport, _ = workspace
    async with factory.begin() as session:
        person = await session.get(models.Empleado, DANI)
        person.rol = "coordinador"
    document_id = await _document(workspace, state="aprobado")
    async with factory() as session:
        document = await documents.load_documento_for_telegram(session, document_id)
        assert (
            await documents.notify_finance_pending_payment_on_solicitud_approve(
                session, document
            )
            == 2
        )
        assert (
            await documents.notify_finance_pending_payment_on_solicitud_approve(
                session, document
            )
            == 0
        )
    assert [call.args[0] for call in _sent_copies(transport)] == [CHATS[DANI]]


@pytest.mark.asyncio
async def test_amex_historical_original_can_recover_without_copy(
    workspace, monkeypatch
):
    factory, transport, _ = workspace
    card_id = await _amex_card(workspace, "1234")
    monkeypatch.setenv(
        "AMEX_DIRECT_AUTHORIZED_CONTEXTS",
        json.dumps(
            [
                {
                    "entity_code": "SYN",
                    "company_code": "SYN",
                    "receiver_rfc": "SYN",
                    "card_account_ids": [str(card_id)],
                    "actor_scopes": [{"actor_id": str(DANI)}],
                }
            ]
        ),
    )
    family = amex.amex_reconciliation_notification_type(
        year=2026, month=12, kind="authorization", card_last4="1234"
    )
    async with factory.begin() as session:
        session.add(
            models.TelegramNotificationOutbox(
                notification_type=family,
                recipient_empleado_id=SOURCE,
                telegram_chat_id=CHATS[SOURCE],
                status="pending",
                created_at=START - timedelta(days=1),
                body_preview="Synthetic original",
            )
        )
    async with factory() as session:
        actor = await session.get(models.Empleado, SOURCE)
        card = await session.get(models.AmexCardAccount, card_id)
        result = await amex.notify_amex_reconciliation_validated(
            session, year=2026, month=12, actor=actor, card_account=card
        )
    assert result.delivered == 1
    assert transport.await_count == 1 and transport.await_args.args[0] == CHATS[SOURCE]
    assert await _copy_rows(workspace) == []


@pytest.mark.asyncio
async def test_amex_legacy_requires_stable_link_and_current_module_access(workspace):
    factory, transport, _ = workspace
    linked = await _amex_card(workspace, "1234", mode="legacy")
    unlinked = await _amex_card(workspace, "4321", mode="legacy", linked=False)
    async with factory.begin() as session:
        session.add(_deny("jaquie", "admin.gastos.amex"))
    async with factory() as session:
        actor = await session.get(models.Empleado, SOURCE)
        for card_id in (linked, unlinked):
            card = await session.get(models.AmexCardAccount, card_id)
            await amex.notify_amex_reconciliation_validated(
                session, year=2026, month=12, actor=actor, card_account=card
            )
    assert [call.args[0] for call in _sent_copies(transport)] == [CHATS[DANI]]
    assert "1234" in _sent_copies(transport)[0].args[1]
    assert len(await _copy_rows(workspace)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status, confirmed", [(200, True), (429, False), (503, None)])
async def test_transport_distinguishes_rejection_from_uncertainty(
    monkeypatch, status, confirmed
):
    response = AsyncMock()
    response.__aenter__.return_value = SimpleNamespace(status=status)
    client = AsyncMock()
    post = Mock(return_value=response)
    client.__aenter__.return_value = SimpleNamespace(post=post)
    monkeypatch.setattr(telegram_notify, "get_telegram_bot_token", lambda: "synthetic")
    monkeypatch.setattr(telegram_notify.aiohttp, "ClientSession", lambda: client)
    send = telegram_notify.send_telegram_message(
        900001, "Synthetic copy", parse_mode=None, require_definitive_result=True
    )
    if confirmed is None:
        with pytest.raises(TelegramDeliveryUncertain):
            await send
    else:
        assert await send is confirmed
    post.assert_called_once()
    assert post.call_args.kwargs["allow_redirects"] is False
    assert post.call_args.kwargs["json"] == {
        "chat_id": 900001,
        "text": "Synthetic copy",
    }
