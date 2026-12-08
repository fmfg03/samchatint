"""Focused HTTP checks for the 1218 UI with transaction owners mocked."""

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Request
from lxml import html
from sqlalchemy.exc import IntegrityError

from devnous.gastos.routes import dependencies
from devnous.gastos.routes.user_routes import render_top_navigation
from devnous.gastos.services import access_control_service
from devnous.gastos.services.amex_direct_common import DirectAccessError, DirectConflict
from tests.unit.gastos import test_amex_direct_routes as fixtures

workspace = fixtures.workspace
direct_workspace = fixtures.direct_workspace
complete_direct_workspace = fixtures.complete_direct_workspace


@pytest.fixture
def prepared(complete_direct_workspace, monkeypatch):
    w = complete_direct_workspace
    policy = w.routes.creditor_1218
    for name in ("can_send", "can_review"):
        monkeypatch.setattr(policy, name, lambda *_: True)
    row = {
        "item_id": w.item.id,
        "import_id": w.statement.id,
        "amount": Decimal("116.00"),
        "description": "<img src=x onerror=bad()>",
        "charge_date": date(2026, 9, 3),
        "reason": "<script>unsafe()</script>",
        "state": "pending_1218",
        "decision_id": None,
        "fiscal_uuid": None,
    }
    preview = {
        "fiscal_uuid": str(uuid4()),
        "amount": row["amount"],
        "confirm_key": "reviewed",
        "lines": [
            {"account": "<script>unsafe()</script>", "debit": 116, "credit": 0},
            {"account": "2100-1218", "debit": 0, "credit": 116},
        ],
    }
    for name, result in (
        ("list_for_statement", {}),
        ("send", [uuid4()]),
        ("inbox", [row]),
        ("review", preview),
        ("consult_status", None),
        ("export", (b"example", "1218-coi.xlsx")),
    ):
        monkeypatch.setattr(policy, name, AsyncMock(return_value=result))
    w.policy, w.row, w.preview_creditor = policy, row, preview
    return w


def _form_values(response, form_selector):
    form = html.fromstring(response.text).xpath(form_selector)[0]
    return {
        element.get("name"): element.get("value", "")
        for element in form.xpath('input[@type="hidden"]')
    }


@pytest.mark.asyncio
async def test_send_binds_full_source_versions_and_blocks_post_without_csrf(prepared):
    w = prepared
    source = f"{w.routes.BASE}/{w.statement.id}/directo"
    action = w.routes.CREDITOR_1218_SEND.format(import_id=w.statement.id)
    data = {
        "item_ids": str(w.item.id),
        "reason": "Compra a nombre de 1218",
        "confirmed": "true",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        denied = await client.post(action, data=data)
        assert denied.status_code == 403
        w.policy.send.assert_not_awaited()
        source_page = await client.get(source)
        assert source_page.status_code == 200
        assert "Enviar a Acreedores de 1218" in source_page.text
        fields = _form_values(source_page, f'//form[@action="{action}"]')
        assert json.loads(fields["expected_versions"]) == {
            str(w.item.id): w.item.source_version
        }
        response = await client.post(action, data={**data, **fields})
    assert response.status_code == 303
    w.policy.send.assert_awaited_once_with(
        w.session,
        actor_id=w.actor.id,
        import_id=w.statement.id,
        item_ids=[w.item.id],
        reason=data["reason"],
        expected_versions={str(w.item.id): w.item.source_version},
        expected_source_version=w.view.source_version,
        confirmed=True,
    )
    w.session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_1218_inbox_reviewer_never_needs_sports_scope(prepared, monkeypatch):
    w = prepared
    monkeypatch.setenv(w.policy.POLICY_ENV, "synthetic policy")
    path = w.routes.CREDITOR_1218_INBOX
    assert access_control_service.path_to_tool(path).key == "amex_direct"
    assert dependencies._uses_route_owned_authorization(path)
    assert dependencies._requires_explicit_decision_check(
        f"{path}/{w.item.id}/confirmar"
    )
    # Use the real authentication dependency for this test. Simulate an active
    # reviewer with no broad backoffice entitlement or Sports-card access.
    del w.app.dependency_overrides[dependencies.get_current_empleado]
    monkeypatch.setattr(
        dependencies, "_load_empleado_proxy_by_id", AsyncMock(return_value=w.actor)
    )
    monkeypatch.setattr(
        dependencies, "visible_tools_for", AsyncMock(return_value=set())
    )
    defer = AsyncMock(return_value=True)
    broad = AsyncMock(return_value=False)
    monkeypatch.setattr(
        dependencies, "can_defer_path_authorization_to_route_guard", defer
    )
    monkeypatch.setattr(dependencies, "can_access_path", broad)
    monkeypatch.setattr(w.policy, "can_send", lambda *_: False)

    @w.app.get("/synthetic-1218-login")
    async def login(request: Request):
        request.session["empleado_id"] = str(w.actor.id)
        return {}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        anonymous = await client.get(path)
        assert anonymous.status_code == 401
        await client.get("/synthetic-1218-login")
        response = await client.get(path)
        assert response.status_code == 200
        assert "Abrir cargo" in response.text
        assert "<img src=x" not in response.text
        assert f'href="{path}"' in render_top_navigation(w.actor, "panel")
        broad.assert_not_awaited()
        w.routes.context.list_direct_statement.assert_not_awaited()
        defer.assert_any_await(w.session, w.actor, path, "GET")
        defer.return_value = False
        denied = await client.get(path)
        assert denied.status_code == 403
    w.policy.inbox.assert_awaited_once_with(w.session, actor_id=w.actor.id)


def test_ordinary_navigation_does_not_add_creditor_inbox(complete_direct_workspace):
    w = complete_direct_workspace
    w.actor.creditor_1218_visible = False
    assert w.routes.CREDITOR_1218_INBOX not in render_top_navigation(w.actor, "panel")


@pytest.mark.asyncio
async def test_closed_card_read_shows_workflow_without_1218_fiscal_data(
    complete_direct_workspace,
):
    w = complete_direct_workspace
    private_uuid = str(uuid4())
    w.item.accounting_status = "recognized"
    w.preview.cut = SimpleNamespace(
        accounting_date=date(2026, 9, 10),
        snapshot_json={
            "partidas": [
                {
                    "coverage_kind": "creditor_1218",
                    "direct_item_id": str(w.item.id),
                    "fiscal_uuid": private_uuid,
                }
            ]
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        response = await client.get(f"{w.routes.BASE}/{w.statement.id}/directo")
    assert response.status_code == 200
    assert "Incluido en el corte AMEX" in response.text
    assert private_uuid not in response.text


@pytest.mark.asyncio
async def test_preview_and_confirm_keep_consent_and_books_separate(prepared):
    w = prepared
    base = f"{w.routes.CREDITOR_1218_INBOX}/{w.item.id}"
    preview_url = f"{base}/previsualizar"
    confirm_url = f"{base}/confirmar"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        detail = await client.get(base)
        assert detail.status_code == 200
        fields = _form_values(detail, f'//form[@action="{preview_url}"]')
        preview = await client.post(
            preview_url,
            data={
                **fields,
                "fiscal_uuid": w.preview_creditor["fiscal_uuid"],
                "mode": "unposted",
                "accounting_date": "2026-09-10",
                "reason": "Comprobante de 1218",
            },
        )
        assert preview.status_code == 200
        assert "<script>unsafe()" not in preview.text
        w.policy.consult_status.assert_not_awaited()
        w.session.commit.assert_not_awaited()
        confirm_fields = _form_values(preview, f'//form[@action="{confirm_url}"]')
        assert confirm_fields["confirm_key"] == "reviewed"
        without_confirmation = await client.post(confirm_url, data=confirm_fields)
        assert without_confirmation.status_code == 422
        confirm = await client.post(
            confirm_url, data={**confirm_fields, "confirmed": "true"}
        )
    assert confirm.status_code == 303
    w.session.commit.assert_awaited_once()
    assert w.policy.review.await_args.kwargs["confirm_key"] == "reviewed"


@pytest.mark.asyncio
async def test_refresh_requires_confirmation_and_reuses_the_saved_uuid(
    prepared, monkeypatch
):
    w = prepared
    fiscal_uuid, unused_uuid = str(uuid4()), str(uuid4())
    w.row.update(
        state="confirmed_1218",
        fiscal_uuid=fiscal_uuid,
        decision_id=uuid4(),
        mode="unposted",
    )
    factory = object()
    monkeypatch.setattr(dependencies, "_db_session_maker", factory)
    base = f"{w.routes.CREDITOR_1218_INBOX}/{w.item.id}"
    action = f"{base}/vigencia"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        detail = await client.get(base)
        assert detail.status_code == 200
        fields = _form_values(detail, f'//form[@action="{action}"]')
        denied = await client.post(action, data=fields)
        assert denied.status_code == 422
        w.policy.consult_status.assert_not_awaited()
        refreshed = await client.post(
            action, data={**fields, "confirmed": "true", "fiscal_uuid": unused_uuid}
        )
        assert refreshed.status_code == 303
    w.policy.consult_status.assert_awaited_once_with(
        factory, actor_id=w.actor.id, item_id=w.item.id, fiscal_uuid=fiscal_uuid
    )
    w.policy.review.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_replacement_refresh_reuses_the_proposed_uuid(prepared, monkeypatch):
    w = prepared
    original_uuid, proposed_uuid, supplied_uuid = (str(uuid4()) for _ in range(3))
    w.row.update(
        state="replacement_requested",
        fiscal_uuid=original_uuid,
        decision_id=uuid4(),
        mode="unposted",
        correction_candidate={"fiscal_uuid": proposed_uuid, "mode": "unposted"},
    )
    factory = object()
    monkeypatch.setattr(dependencies, "_db_session_maker", factory)
    monkeypatch.setattr(w.routes.corrections, "corrections_enabled", lambda: True)
    base = f"{w.routes.CREDITOR_1218_INBOX}/{w.item.id}"
    action = f"{base}/vigencia"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        detail = await client.get(base)
        fields = _form_values(
            detail, f'//form[@action="{action}"][input[@name="replacement"]]'
        )
        refreshed = await client.post(
            action, data={**fields, "confirmed": "true", "fiscal_uuid": supplied_uuid}
        )
        assert refreshed.status_code == 303
    w.policy.consult_status.assert_awaited_once_with(
        factory,
        actor_id=w.actor.id,
        item_id=w.item.id,
        fiscal_uuid=proposed_uuid,
        replacement=True,
    )


@pytest.mark.asyncio
async def test_stale_1218_confirmation_preserves_the_pending_charge(prepared):
    """The receiving review must start again after a stale preview."""
    w = prepared
    base = f"{w.routes.CREDITOR_1218_INBOX}/{w.item.id}"
    preview_url = f"{base}/previsualizar"
    confirm_url = f"{base}/confirmar"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        detail = await client.get(base)
        fields = _form_values(detail, f'//form[@action="{preview_url}"]')
        data = {
            **fields,
            "fiscal_uuid": w.preview_creditor["fiscal_uuid"],
            "accounting_date": "2026-09-10",
            "reason": "Verificación de póliza previa",
            "mode": "supplier_payable",
        }
        missing_evidence = await client.post(preview_url, data=data)
        assert missing_evidence.status_code == 422
        w.policy.review.assert_not_awaited()

        data["coi_reference"] = str(uuid4())
        w.preview_creditor["coi_reference"] = data["coi_reference"]
        preview = await client.post(preview_url, data=data)
        assert preview.status_code == 200
        assert data["coi_reference"] in preview.text

        confirmation = _form_values(preview, f'//form[@action="{confirm_url}"]')
        unset = await client.post(confirm_url, data=confirmation)
        assert unset.status_code == 422
        assert w.policy.review.await_count == 1

        w.policy.review.side_effect = DirectConflict("creditor_1218_preview_changed")
        stale = await client.post(
            confirm_url, data={**confirmation, "confirmed": "true"}
        )
        assert stale.status_code == 409
        assert preview_url in stale.text
        assert data["fiscal_uuid"].upper() in stale.text
        assert "Pendiente de revisión" in stale.text
    w.session.commit.assert_not_awaited()
    assert w.session.rollback.await_count == 2


@pytest.mark.asyncio
async def test_sports_withdrawal_binds_action_and_preserves_returned_charge_selection(
    prepared, monkeypatch
):
    w = prepared
    correction = w.routes.corrections
    monkeypatch.setattr(correction, "corrections_enabled", lambda: True)
    private_uuid = str(uuid4())
    history = AsyncMock(
        return_value=[
            {
                "event_type": "replacement_approved",
                "actor_role": "finance",
                "reason": None,
                "proof": {"fiscal_uuid": private_uuid},
            }
        ]
    )
    mutate = AsyncMock()
    monkeypatch.setattr(correction, "history", history)
    monkeypatch.setattr(correction, "mutate", mutate)
    w.row.update(
        handoff_id=uuid4(), version=3, allowed_actions=["history", "withdraw_handoff"]
    )
    w.policy.list_for_statement.return_value = {w.item.id: w.row}
    path = w.routes.CREDITOR_1218_SPORTS_ITEM.format(
        import_id=w.statement.id, item_id=w.item.id
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        page = await client.get(path + "/historial")
        assert page.status_code == 200
        assert "Retirar envío" in page.text
        assert private_uuid not in page.text
        action_url = path + "/corregir"
        data = _form_values(page, f'//form[@action="{action_url}"]')
        denied = await client.post(action_url, data={**data, "_csrf_token": "wrong"})
        assert denied.status_code == 403
        no_consent = await client.post(action_url, data=data)
        assert no_consent.status_code == 422
        mutate.assert_not_awaited()

        payload = {**data, "reason": "Envío equivocado", "confirmed": "true"}
        first = await client.post(action_url, data=payload)
        replay = await client.post(action_url, data=payload)
        assert first.status_code == replay.status_code == 303
        assert first.headers["location"] == f"{w.routes.BASE}/{w.statement.id}/directo"
        assert mutate.await_args_list[0] == mutate.await_args_list[1]
        assert mutate.await_args.kwargs["actor_id"] == w.actor.id
        assert mutate.await_args.kwargs["import_id"] == w.statement.id
        assert mutate.await_args.kwargs["item_id"] == w.item.id
        assert mutate.await_args.kwargs["handoff_id"] == w.row["handoff_id"]
        assert mutate.await_args.kwargs["expected_version"] == 3
        assert (
            str(mutate.await_args.kwargs["idempotency_key"]) == data["idempotency_key"]
        )

        w.row.update(state="returned", is_active=False, allowed_actions=["history"])
        statement = await client.get(f"{w.routes.BASE}/{w.statement.id}/directo")
        assert statement.status_code == 200
        item = html.fromstring(statement.text).xpath(
            f'//tr[@data-item-id="{w.item.id}"]'
        )[0]
        assert item.xpath('.//input[@name="item_ids"]')
        assert "Devuelto a Sports" in item.text_content()
        assert item.xpath(f'.//a[@href="{path}/historial"]')


@pytest.mark.asyncio
async def test_1218_replacement_preview_submits_only_an_explicit_request(
    prepared, monkeypatch
):
    w = prepared
    correction = w.routes.corrections
    monkeypatch.setattr(correction, "corrections_enabled", lambda: True)
    candidate = {
        "fiscal_uuid": w.preview_creditor["fiscal_uuid"],
        "mode": "unposted",
        "accounting_date": "2026-09-10",
        "confirm_key": "preview-proof",
    }
    handoff_id = uuid4()
    preview_replacement = AsyncMock(
        return_value={
            **w.preview_creditor,
            "candidate": candidate,
            "version": 5,
            "handoff_id": handoff_id,
        }
    )
    mutate = AsyncMock()
    monkeypatch.setattr(correction, "preview_replacement", preview_replacement)
    monkeypatch.setattr(correction, "mutate", mutate)
    w.row.update(
        state="confirmed_1218",
        handoff_id=handoff_id,
        decision_id=uuid4(),
        version=5,
        allowed_actions=["history", "request_replacement"],
    )
    base = f"{w.routes.CREDITOR_1218_INBOX}/{w.item.id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        detail = await client.get(base)
        values = _form_values(detail, f'//form[@action="{base}/previsualizar"]')
        assert values["replacement"] == "true"
        approve_input = {
            **values,
            "fiscal_uuid": candidate["fiscal_uuid"],
            "mode": candidate["mode"],
            "accounting_date": candidate["accounting_date"],
            "reason": "Seleccionar evidencia corregida",
        }
        preview = await client.post(base + "/previsualizar", data=approve_input)
        assert preview.status_code == 200
        assert "Solicitar sustitución" in preview.text
        mutate.assert_not_awaited()
        w.policy.review.assert_not_awaited()
        w.session.commit.assert_not_awaited()
        body = _form_values(preview, f'//form[@action="{base}/corregir"]')
        assert body["action"] == "request_replacement"
        assert json.loads(body["candidate"]) == candidate
        result = await client.post(
            base + "/corregir", data={**body, "confirmed": "true"}
        )
    assert result.status_code == 303
    assert mutate.await_args.kwargs["candidate"] == candidate
    assert mutate.await_args.kwargs["handoff_id"] == handoff_id
    assert mutate.await_args.kwargs["expected_version"] == 5
    assert mutate.await_args.kwargs["reason"] == approve_input["reason"]
    w.session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_1218_supervisor_sees_candidate_and_direct_writes_remain_guarded(
    prepared, monkeypatch
):
    w = prepared
    correction = w.routes.corrections
    monkeypatch.setattr(correction, "corrections_enabled", lambda: True)
    monkeypatch.setattr(correction, "can_supervise", lambda *_: True)
    monkeypatch.setattr(w.policy, "can_review", lambda *_: False)
    mutate = AsyncMock(side_effect=DirectAccessError("creditor_1218_self_approval"))
    monkeypatch.setattr(correction, "mutate", mutate)
    candidate = {
        "fiscal_uuid": str(uuid4()),
        "mode": "supplier_payable",
        "accounting_date": "2026-09-10",
        "coi_reference": str(uuid4()),
        "lines": [{"account": "2100-1218", "debit": 0, "credit": 116}],
    }
    external_journal = str(uuid4())
    fingerprint = "a" * 64
    w.row.update(
        state="replacement_requested",
        handoff_id=uuid4(),
        version=8,
        correction_request_id=uuid4(),
        correction_request_reason="<img src=x onerror=unsafe()>",
        correction_candidate=candidate,
        external_impact={
            "accounting_poliza_ids": [external_journal],
            "fingerprint": fingerprint,
        },
        allowed_actions=["history", "approve", "reject"],
    )
    base = f"{w.routes.CREDITOR_1218_INBOX}/{w.item.id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=w.app), base_url="http://test"
    ) as client:
        detail = await client.get(base)
        assert detail.status_code == 200
        assert "Aprobar corrección" in detail.text
        assert candidate["fiscal_uuid"] in detail.text
        assert candidate["coi_reference"] in detail.text
        assert external_journal in detail.text
        assert "<img src=x" not in detail.text
        assert "/confirmar" not in detail.text
        action = base + "/corregir"
        body = _form_values(detail, f'//form[@action="{action}"]')
        assert body["expected_external_fingerprint"] == fingerprint
        posted = {**body, "reason": "Revisión autorizada", "confirmed": "true"}
        invalid = await client.post(
            action, data={**posted, "expected_external_fingerprint": "incompatible"}
        )
        assert invalid.status_code == 422
        mutate.assert_not_awaited()
        denied = await client.post(action, data=posted)
        assert denied.status_code == 403
        assert mutate.await_args.kwargs["expected_external_fingerprint"] == fingerprint
        w.session.commit.assert_not_awaited()

        mutate.side_effect = DirectConflict(
            "creditor_1218_independent_adjustment_required"
        )
        w.row.update(state="posted", allowed_actions=["history"])
        closed = await client.get(base)
        assert "expediente independiente de ajuste contable" in closed.text
        assert "Aprobar corrección" not in closed.text
        stale = await client.post(action, data=posted)
        assert stale.status_code == 409
        assert "expediente independiente de ajuste contable" in stale.json()["detail"]
        mutate.side_effect = None
        w.session.commit.side_effect = IntegrityError(
            None, None, SimpleNamespace(sqlstate="23514")
        )
        deferred = await client.post(action, data=posted)
        assert deferred.status_code == 409
        assert "validación final" in deferred.json()["detail"]
        monkeypatch.setattr(correction, "corrections_enabled", lambda: False)
        disabled = await client.post(action, data=posted)
        assert disabled.status_code == 404
    assert mutate.await_count == 3
    assert w.session.rollback.await_count == 3
