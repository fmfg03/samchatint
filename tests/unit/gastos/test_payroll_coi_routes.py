"""HTTP contracts for downloading and confirming a payroll COI journal."""

import re
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.middleware.sessions import SessionMiddleware

from devnous.gastos.routes import dependencies
from devnous.gastos.routes import payroll_coi_routes as routes

PATH = "/admin/nomina/polizas-coi"
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def harness(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "synthetic-coi-tests-only")
    employer = SimpleNamespace(id=uuid4(), legal_name="Plataforma prueba")
    period = SimpleNamespace(
        id=uuid4(), start_date=date(2026, 11, 16), end_date=date(2026, 11, 30)
    )
    actor = SimpleNamespace(id=uuid4(), rol="finanzas", activo=True)
    state = {"actor": actor}
    batch_id, line_id, budget_line = uuid4(), uuid4(), uuid4()
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [period]))
    )
    line = SimpleNamespace(
        row_number=4,
        account_code="5300-001-002",
        concept="<script>nómina simulada</script>",
        debit=Decimal("100"),
        credit=Decimal(0),
    )
    money = {
        "debit": Decimal("100"),
        "credit": Decimal("100"),
        "result_total": Decimal("100"),
    }
    plan = SimpleNamespace(
        **money,
        digest="a" * 64,
        description="Nómina prueba",
        source_folio=None,
        declared_count=2,
        warnings=("Revisa el conteo",),
        blockers=(),
        action="create",
        existing_id=None,
        employer=employer,
        period=period,
        rows=[
            SimpleNamespace(
                line=line,
                destination_code="5300-001-002",
                destination_name="Sueldos",
                is_result=True,
            )
        ],
    )
    batch = SimpleNamespace(
        **money,
        id=batch_id,
        reference="NOM-TEST",
        company_name=employer.legal_name,
        policy_date=date(2026, 11, 30),
        period_label="2a quincena noviembre",
        description="Nómina prueba",
        source_folio=None,
        review_note="Revisado",
        lines=[
            SimpleNamespace(
                id=line_id,
                row_number=4,
                concept=line.concept,
                source_code=line.account_code,
                destination_code=line.account_code,
                debit=line.debit,
                credit=line.credit,
                is_result=True,
            )
        ],
    )
    services = SimpleNamespace(
        OPEN_PAYROLL_STATUSES=routes.accounting.OPEN_PAYROLL_STATUSES,
        configured_employer=AsyncMock(return_value=employer),
        require_payroll_coi_actor=AsyncMock(return_value=employer),
        list_recent_batches=AsyncMock(return_value=[batch]),
        preview_accounting=AsyncMock(return_value=plan),
        confirm_accounting=AsyncMock(return_value=batch),
        get_batch=AsyncMock(return_value=batch),
        export_batch=AsyncMock(return_value=b"synthetic XLSX"),
    )
    monkeypatch.setattr(routes, "accounting", services)
    budget_plan = {
        "digest": "b" * 64,
        "rows": [
            {
                "accounting_line_id": line_id,
                "budget_line_id": budget_line,
                "label": "Sueldos",
                "project": "Proyecto prueba",
                "phase": "",
                "account_code": "5300-001-002",
                "amount": Decimal("100"),
                "application_id": None,
            }
        ],
        "impact": [
            {
                "budget_line_id": budget_line,
                "project": "Proyecto prueba",
                "label": "Sueldos",
                "current_real": Decimal("300"),
                "addition": Decimal("100"),
                "projected_real": Decimal("400"),
            }
        ],
        "selected_total": Decimal("100"),
        "applied_total": Decimal(0),
        "pending_total": Decimal(0),
    }
    options = {
        "lines": [
            {
                "accounting_line_id": line_id,
                "row_number": 4,
                "account_code": "5300-001-002",
                "concept": line.concept,
                "amount": Decimal("100"),
                "applied_budget_line_id": None,
                "suggested_budget_line_id": budget_line,
                "application_id": None,
            },
        ],
        "options": [
            {
                "id": budget_line,
                "label": "Sueldos",
                "project": "Proyecto prueba",
                "phase": "",
                "account_code": "5300-001-002",
            },
            {
                "id": uuid4(),
                "label": "Cuenta distinta",
                "project": "Proyecto prueba",
                "phase": "",
                "account_code": "5200-001-002",
            },
        ],
    }
    applied_row = {**budget_plan["rows"][0], "application_id": uuid4()}
    budget = SimpleNamespace(
        get_budget_options=AsyncMock(return_value=options),
        preview_budget=AsyncMock(return_value=budget_plan),
        confirm_budget=AsyncMock(
            return_value={
                **budget_plan,
                "rows": [applied_row],
                "applied_total": Decimal("100"),
            }
        ),
    )
    monkeypatch.setattr(routes, "budgeting", budget)
    read_modes = []

    async def budget_transaction(session, operation, *, read_only, **kwargs):
        read_modes.append(read_only)
        return await operation(session, **kwargs)

    monkeypatch.setattr(routes, "_budget_transaction", budget_transaction)

    async def identity():
        if state["actor"] is None:
            raise HTTPException(401)
        return state["actor"]

    async def db():
        yield session

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-coi-session-only")
    app.dependency_overrides[dependencies.get_current_empleado] = identity
    routes.register_payroll_coi_routes(
        app.router,
        get_session=db,
        render_navigation=lambda _: "",
        render_subnavigation=lambda _: "",
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield SimpleNamespace(
            client=client,
            actor=actor,
            employer_id=employer.id,
            period_id=period.id,
            batch_id=batch_id,
            line_id=line_id,
            budget_line=budget_line,
            state=state,
            account=services,
            plan=plan,
            budget=budget,
            read_modes=read_modes,
        )


def _field(response, key):
    return re.search(rf'name="{key}" value="([^"]+)"', response.text).group(1)


async def _values(h):
    home = await h.client.get(PATH)
    assert home.status_code == 200
    assert "private, no-store" == home.headers["Cache-Control"]
    assert f"{PATH}/{h.batch_id}" in home.text
    return {
        "csrf_token": _field(home, "csrf_token"),
        "employer_id": str(h.employer_id),
        "period_id": str(h.period_id),
        "policy_date": "2026-11-30",
    }


async def _preview(h, data):
    return await h.client.post(
        f"{PATH}/preview", data=data, files={"file": ("sample.xlsx", b"sample")}
    )


async def test_preview_is_escaped_read_only_and_exposes_corrections(harness):
    h = harness
    data = {**await _values(h), "cuenta_4": "5300-001-002", "review_note": "Revisado"}
    response = await _preview(h, data)
    assert response.status_code == 200
    assert "private, no-store" == response.headers["Cache-Control"]
    assert "&lt;script&gt;nómina simulada&lt;/script&gt;" in response.text
    assert "<script>nómina simulada</script>" not in response.text
    assert "Revisa el conteo" in response.text
    assert 'name="cuenta_4"' in response.text
    assert "100.00 MXN" in response.text
    assert _field(response, "preview_token")
    assert h.account.preview_accounting.call_args.kwargs["corrections"] == {
        4: "5300-001-002"
    }
    h.account.confirm_accounting.assert_not_awaited()


async def test_preview_blockers_require_another_review(harness):
    h = harness
    h.plan.blockers = ("Falta resolver una cuenta.",)
    response = await _preview(h, await _values(h))
    assert response.status_code == 422
    assert "Falta resolver una cuenta." in response.text
    assert 'name="preview_token"' not in response.text


async def test_confirm_preserves_selected_decisions_and_redirects_to_receipt(harness):
    h = harness
    data = {
        **await _values(h),
        "cuenta_4": "5300-001-003",
        "review_note": "Cuenta revisada",
    }
    token = _field(await _preview(h, data), "preview_token")
    response = await h.client.post(
        f"{PATH}/confirmar",
        data={**data, "preview_token": token, "confirmed": "true"},
        files={"file": ("renamed.xlsx", b"sample")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["Location"] == f"{PATH}/{h.batch_id}"
    passed = h.account.confirm_accounting.call_args.kwargs
    assert passed["expected_digest"] == h.plan.digest
    assert passed["corrections"] == {4: "5300-001-003"}
    assert passed["review_note"] == "Cuenta revisada"


@pytest.mark.parametrize(
    "changed", ["csrf", "file", "company", "note", "actor", "correction"]
)
async def test_accounting_confirmation_rejects_tampering(harness, changed):
    h = harness
    data = await _values(h)
    token = _field(await _preview(h, data), "preview_token")
    data.update(preview_token=token, confirmed="true")
    contents = b"sample"
    if changed == "csrf":
        data["csrf_token"] = "alterado"
    elif changed == "file":
        contents = b"changed"
    elif changed == "company":
        data["employer_id"] = str(uuid4())
    elif changed == "note":
        data["review_note"] = "Sin aprobar"
    elif changed == "correction":
        data["cuenta_4"] = "5200-001-002"
    else:
        h.state["actor"] = SimpleNamespace(id=uuid4(), rol="finanzas", activo=True)
    response = await h.client.post(
        f"{PATH}/confirmar", data=data, files={"file": ("sample.xlsx", contents)}
    )
    assert response.status_code == (403 if changed == "csrf" else 409)
    h.account.confirm_accounting.assert_not_awaited()


async def test_preview_and_download_require_finance_and_scoped_permissions(harness):
    h = harness
    data = await _values(h)
    h.account.preview_accounting.side_effect = PermissionError()
    assert (await _preview(h, data)).status_code == 403
    h.account.export_batch.side_effect = PermissionError()
    assert (await h.client.get(f"{PATH}/{h.batch_id}/coi.xlsx")).status_code == 403
    h.state["actor"] = SimpleNamespace(id=uuid4(), rol="usuario")
    assert (await h.client.get(PATH)).status_code == 403
    h.state["actor"] = None
    assert (await h.client.get(PATH)).status_code == 401


async def test_detail_preserves_receipt_and_distinguishes_budget_authority(harness):
    h = harness
    h.budget.get_budget_options.side_effect = PermissionError()
    response = await h.client.get(f"{PATH}/{h.batch_id}")
    assert response.status_code == 200
    assert "NOM-TEST" in response.text
    assert "Descargar Excel COI" in response.text
    assert "Se requiere acceso presupuestal" in response.text
    assert "Revisar impacto presupuestal" not in response.text


async def test_export_is_private_and_contains_only_backend_workbook(harness):
    h = harness
    response = await h.client.get(f"{PATH}/{h.batch_id}/coi.xlsx")
    assert response.status_code == 200
    assert "spreadsheetml.sheet" in response.headers["content-type"]
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.content == b"synthetic XLSX"


async def test_budget_uses_approved_choices_and_separate_confirmation(harness):
    h = harness
    detail = await h.client.get(f"{PATH}/{h.batch_id}")
    csrf = _field(detail, "csrf_token")
    assert f'value="{h.budget_line}" selected' in detail.text
    assert "Cuenta distinta" not in detail.text
    path = f"{PATH}/{h.batch_id}/presupuesto"
    data = {"csrf_token": csrf, f"partida_{h.line_id}": str(h.budget_line)}
    preview = await h.client.post(f"{path}/preview", data=data)
    assert preview.status_code == 200
    assert "Vista previa presupuestal" in preview.text
    assert "400.00 MXN" in preview.text
    h.budget.confirm_budget.assert_not_awaited()
    data.update(preview_token=_field(preview, "preview_token"), confirmed="true")
    confirmed = await h.client.post(f"{path}/confirmar", data=data)
    assert confirmed.status_code == 200
    assert "Recibo presupuestal" in confirmed.text
    assert "Importe aplicado 100.00 MXN" in confirmed.text
    assert h.read_modes == [True, False]
    assert h.budget.confirm_budget.call_args.kwargs["targets"] == {
        h.line_id: h.budget_line
    }


async def test_tampered_budget_target_cannot_reuse_preview(harness):
    h = harness
    detail = await h.client.get(f"{PATH}/{h.batch_id}")
    path = f"{PATH}/{h.batch_id}/presupuesto"
    key = f"partida_{h.line_id}"
    data = {"csrf_token": _field(detail, "csrf_token"), key: str(h.budget_line)}
    preview = await h.client.post(f"{path}/preview", data=data)
    data.update(preview_token=_field(preview, "preview_token"), confirmed="true")
    data[key] = str(uuid4())
    assert (await h.client.post(f"{path}/confirmar", data=data)).status_code == 409
    h.budget.confirm_budget.assert_not_awaited()


async def test_routes_are_registered_in_the_existing_payroll_router():
    from devnous.gastos.routes import user_routes

    methods = {
        (route.path, method)
        for route in user_routes.router.routes
        if getattr(route, "path", "").startswith(PATH)
        for method in route.methods
    }
    assert methods == {
        (PATH, "GET"),
        (f"{PATH}/preview", "POST"),
        (f"{PATH}/confirmar", "POST"),
        (f"{PATH}/{{batch_id}}", "GET"),
        (f"{PATH}/{{batch_id}}/coi.xlsx", "GET"),
        (f"{PATH}/{{batch_id}}/presupuesto/preview", "POST"),
        (f"{PATH}/{{batch_id}}/presupuesto/confirmar", "POST"),
    }
    assert "Pólizas COI" in user_routes._payroll_subnav("polizas-coi")


async def test_expired_preview_needs_another_review(harness, monkeypatch):
    h = harness
    data = await _values(h)
    signer = routes._signer()
    clock = [10]

    class PreviewSigner(signer.signer):
        def get_timestamp(self):
            return clock[0]

    signer.signer = PreviewSigner
    monkeypatch.setattr(routes, "_signer", lambda: signer)
    token = _field(await _preview(h, data), "preview_token")
    clock[0] += 1801
    response = await h.client.post(
        f"{PATH}/confirmar",
        data={**data, "preview_token": token, "confirmed": "true"},
        files={"file": ("sample.xlsx", b"sample")},
    )
    assert response.status_code == 409
    assert "vencida" in response.text
    h.account.confirm_accounting.assert_not_awaited()


async def test_budget_confirmation_requires_authority_after_preview(harness):
    h = harness
    detail = await h.client.get(f"{PATH}/{h.batch_id}")
    path = f"{PATH}/{h.batch_id}/presupuesto"
    data = {
        "csrf_token": _field(detail, "csrf_token"),
        f"partida_{h.line_id}": str(h.budget_line),
    }
    preview = await h.client.post(f"{path}/preview", data=data)
    h.budget.confirm_budget.side_effect = PermissionError()
    data.update(preview_token=_field(preview, "preview_token"), confirmed="true")
    confirmed = await h.client.post(f"{path}/confirmar", data=data)
    assert confirmed.status_code == 403
    h.budget.confirm_budget.assert_awaited_once()


async def test_generic_line_editor_refuses_fast_track_journals():
    from devnous.gastos.routes import user_routes

    line = SimpleNamespace(poliza=SimpleNamespace(origen="payroll_coi_fast_track"))
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(scalar_one_or_none=lambda: line)
        ),
        commit=AsyncMock(),
    )
    with pytest.raises(HTTPException) as error:
        await user_routes.contabilidad_coi_line_set_account(
            line_id=uuid4(),
            cuenta_contable_id=uuid4(),
            apply_same_code="1",
            redirect_to="/admin/contabilidad/coi",
            session=session,
            current_empleado=SimpleNamespace(id=uuid4()),
        )
    assert error.value.status_code == 409
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("operation", ["same_code", "month"])
async def test_generic_account_propagation_filters_confirmed_payroll(
    monkeypatch, operation
):
    from devnous.gastos.routes import user_routes

    line = SimpleNamespace(
        id=uuid4(),
        poliza_id=uuid4(),
        poliza=SimpleNamespace(origen=None, fecha_poliza=None),
        cuenta_codigo="5300-001-002",
        cuenta_contable_id=None,
    )
    account = SimpleNamespace(id=uuid4(), codigo="5300-001-003", nombre="Prueba")
    selected = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [line]))
    results = [selected]
    if operation == "same_code":
        results.insert(0, SimpleNamespace(scalar_one_or_none=lambda: line))
        results.append(SimpleNamespace(scalars=lambda: SimpleNamespace(all=list)))
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=results),
        scalar=AsyncMock(return_value=account),
        commit=AsyncMock(),
    )
    monkeypatch.setattr(user_routes, "_accounting_poliza_line_snapshot", lambda _: {})
    monkeypatch.setattr(
        user_routes, "_ensure_accounting_role_capability", lambda *a, **k: None
    )
    monkeypatch.setattr(user_routes, "_can_manage_accounting_structure", lambda _: True)
    monkeypatch.setattr(
        user_routes, "_ensure_accounting_period_open", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(user_routes, "_record_accounting_audit", AsyncMock())
    actor = SimpleNamespace(id=uuid4())
    if operation == "same_code":
        result = await user_routes.contabilidad_coi_line_set_account(
            line_id=line.id,
            cuenta_contable_id=account.id,
            apply_same_code="1",
            redirect_to="/admin/contabilidad/coi",
            session=session,
            current_empleado=actor,
        )
        statement = session.execute.call_args_list[1].args[0]
    else:
        result = await user_routes.contabilidad_reclasificacion_apply(
            year=2026,
            month=11,
            cuenta_codigo=line.cuenta_codigo,
            target_account_id=account.id,
            include_aux="0",
            session=session,
            current_empleado=actor,
        )
        statement = session.execute.call_args_list[0].args[0]
    compiled = statement.compile()
    assert "accounting_polizas.origen IS DISTINCT FROM" in str(compiled)
    assert "payroll_coi_fast_track" in compiled.params.values()
    assert line.cuenta_contable_id == account.id
    assert result.status_code == 303
    session.commit.assert_awaited_once()


async def test_off_pilot_hides_the_upload(harness):
    h = harness
    h.account.configured_employer.return_value = None
    response = await h.client.get(PATH)
    assert response.status_code == 200
    assert "no está habilitado" in response.text
    assert 'name="file"' not in response.text
    h.account.list_recent_batches.assert_not_awaited()


async def test_non_workbook_never_calls_preview_service(harness):
    h = harness
    response = await h.client.post(
        f"{PATH}/preview",
        data=await _values(h),
        files={"file": ("sample.csv", b"sample")},
    )
    assert response.status_code == 422
    assert "archivo de póliza .xlsx" in response.text
    h.account.preview_accounting.assert_not_awaited()


@pytest.mark.parametrize("read_only", [True, False])
async def test_budget_opens_fresh_serializable_transaction(monkeypatch, read_only):
    auth_session = SimpleNamespace(bind=MagicMock(spec=AsyncEngine))
    work = AsyncMock()
    transaction = MagicMock()
    work.begin = MagicMock(return_value=transaction)
    session_factory = MagicMock()
    session_factory.return_value.__aenter__.return_value = work
    monkeypatch.setattr(routes, "AsyncSession", session_factory)

    async def budget_action(session, *, batch_id):
        assert session is work
        calls = [str(call.args[0]) for call in work.execute.call_args_list]
        expected = "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"
        if read_only:
            expected += " READ ONLY"
        assert calls[0] == expected
        return batch_id

    receipt = await routes._budget_transaction(
        auth_session, budget_action, read_only=read_only, batch_id="synthetic receipt"
    )
    assert receipt == "synthetic receipt"
    session_factory.assert_called_once_with(
        bind=auth_session.bind, expire_on_commit=False
    )
    transaction.__aexit__.assert_awaited_once_with(None, None, None)


async def test_preview_operator_cannot_confirm_without_accounting_permission(harness):
    h = harness
    data = await _values(h)
    h.account.require_payroll_coi_actor.side_effect = PermissionError()
    response = await _preview(h, data)
    assert response.status_code == 200
    assert "Contabilidad puede revisar y confirmar" in response.text
    assert 'name="preview_token"' not in response.text
    h.account.confirm_accounting.assert_not_awaited()


async def test_recognized_reupload_links_existing_receipt(harness):
    h = harness
    h.plan.action = "replay"
    h.plan.existing_id = h.batch_id
    response = await _preview(h, await _values(h))
    assert response.status_code == 200
    assert "Ya existe una póliza" in response.text
    assert f"{PATH}/{h.batch_id}" in response.text
    assert 'name="preview_token"' not in response.text
    h.account.confirm_accounting.assert_not_awaited()


async def test_generic_coi_editor_rejects_confirmed_payroll_header(monkeypatch):
    from devnous.gastos.routes import user_routes

    poliza = SimpleNamespace(
        id=uuid4(), origen="payroll_coi_fast_track", concepto="Concepto confirmado"
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=poliza), commit=AsyncMock())
    monkeypatch.setattr(
        user_routes, "_ensure_accounting_role_capability", lambda *a, **k: None
    )
    monkeypatch.setattr(user_routes, "_can_edit_accounting_headers", lambda _: True)
    with pytest.raises(HTTPException) as rejection:
        await user_routes.contabilidad_coi_poliza_edit(
            poliza_id=poliza.id,
            concepto="Concepto distinto",
            concepto_resumen=None,
            beneficiario_nombre=None,
            session=session,
            current_empleado=SimpleNamespace(id=uuid4()),
        )
    assert rejection.value.status_code == 409
    assert poliza.concepto == "Concepto confirmado"
    session.commit.assert_not_awaited()
