from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from devnous.gastos.routes import (
    admin_budget_routes,
    admin_routes,
    operations_analytics_routes,
    user_routes,
)
from devnous.gastos.services import access_control_service
from samchat.budgets import service as budget_service


def test_only_superadmin_can_modify_budgets() -> None:
    superadmin = SimpleNamespace(
        rol="superadmin", departamento="Operaciones", correo="super@example.com"
    )
    director = SimpleNamespace(
        rol="admin", departamento="Dirección", correo="director@example.com"
    )

    assert admin_routes._budget_access_map(superadmin)["line_update"] is True
    director_access = admin_routes._budget_access_map(director)
    assert director_access["read"] is True
    assert director_access["line_update"] is False
    assert director_access["version_update"] is False
    assert director_access["approve"] is False
    assert director_access["freeze"] is False


def test_only_directors_alicia_and_superadmins_can_view() -> None:
    alicia = SimpleNamespace(
        rol="coordinador",
        departamento="Operaciones",
        correo="azuniga@plataformasports.com",
    )
    bibiana = SimpleNamespace(
        rol="empleado",
        departamento="Operaciones",
        correo="bibiana@example.com",
        permissions={"budgets.read", "budgets.line.update"},
    )

    assert admin_routes._budget_access_map(alicia)["read"] is True
    assert admin_routes._budget_access_map(alicia)["line_update"] is False
    assert admin_routes._budget_access_map(bibiana)["read"] is False
    assert admin_routes._budget_access_map(bibiana)["line_update"] is False


def test_user_without_budget_permission_is_rejected_server_side() -> None:
    employee = SimpleNamespace(
        rol="empleado", departamento="Operaciones", correo="other@example.com"
    )

    with pytest.raises(HTTPException) as exc_info:
        admin_routes._require_budget_access(employee, "line_update")

    assert exc_info.value.status_code == 403


def test_budget_link_is_hidden_from_unauthorized_user() -> None:
    employee = SimpleNamespace(
        nombre="Usuario sin presupuesto",
        rol="empleado",
        departamento="Operaciones",
        correo="other@example.com",
        visible_tool_keys=set(),
    )

    navigation = admin_routes.render_admin_navigation(employee)

    assert "/admin/presupuestos" not in navigation


def test_catalog_navigation_is_limited_to_named_users_and_superadmins() -> None:
    generic_admin = SimpleNamespace(
        nombre="Admin Generico",
        rol="admin",
        departamento="Finanzas",
        correo="admin@example.com",
        visible_tool_keys={
            "admin.empleados",
            "admin.perfiles",
            "admin.rfc",
            "admin.cuentas_contables",
            "admin.centros_costo",
            "admin.proveedores",
            "admin.torneos",
        },
    )
    juan_pablo = SimpleNamespace(
        nombre="Juan Pablo Lopez Romero",
        rol="finanzas",
        departamento="Finanzas",
        correo="jlopez@plataformasports.com",
        visible_tool_keys={"admin.empleados"},
    )
    luis_angel = SimpleNamespace(
        nombre="Luis Ángel Orozco Colin",
        rol="admin",
        departamento="Finanzas",
        correo="luis@example.com",
        visible_tool_keys={"admin.empleados"},
    )
    superadmin = SimpleNamespace(
        nombre="Super Admin",
        rol="superadmin",
        departamento="Finanzas",
        correo="super@example.com",
        visible_tool_keys=set(),
    )

    assert "Catálogos" not in admin_routes.render_admin_navigation(generic_admin)
    assert "Catálogos" in admin_routes.render_admin_navigation(juan_pablo)
    assert "Catálogos" in admin_routes.render_admin_navigation(luis_angel)
    assert "Catálogos" in admin_routes.render_admin_navigation(superadmin)


def test_configuration_panel_uses_catalog_admin_gate() -> None:
    generic_finance = SimpleNamespace(
        nombre="Finanzas General",
        rol="finanzas",
        correo="finance@example.com",
        activo=True,
    )
    juan_pablo = SimpleNamespace(
        nombre="Juan Pablo",
        rol="empleado",
        correo="jlopez@plataformasports.com",
        activo=True,
    )
    luis_angel = SimpleNamespace(
        nombre="Luis Angel Orozco",
        rol="empleado",
        correo="luis@example.com",
        activo=True,
    )
    superadmin = SimpleNamespace(
        nombre="Super Admin",
        rol="super_admin",
        correo="super@example.com",
        activo=True,
    )

    assert not user_routes._is_configuration_panel_user(generic_finance)
    assert user_routes._is_configuration_panel_user(juan_pablo)
    assert user_routes._is_configuration_panel_user(luis_angel)
    assert user_routes._is_configuration_panel_user(superadmin)


@pytest.mark.asyncio
async def test_catalog_direct_access_is_limited_to_named_users_and_superadmins() -> None:
    session = SimpleNamespace(execute=AsyncMock())
    generic_admin = SimpleNamespace(
        id=uuid4(),
        nombre="Admin Generico",
        rol="admin",
        departamento="Finanzas",
        correo="admin@example.com",
        activo=True,
    )
    juan_pablo = SimpleNamespace(
        id=uuid4(),
        nombre="Juan Pablo Lopez",
        rol="empleado",
        departamento="Operaciones",
        correo="jlopez@plataformasports.com",
        activo=True,
    )
    luis_angel = SimpleNamespace(
        id=uuid4(),
        nombre="Luis Ángel Orozco Colin",
        rol="empleado",
        departamento="Operaciones",
        correo="luis@example.com",
        activo=True,
    )
    superadmin = SimpleNamespace(
        id=uuid4(),
        nombre="Super Admin",
        rol="superadmin",
        departamento="Finanzas",
        correo="super@example.com",
        activo=True,
    )

    assert not await access_control_service.can_access_tool(
        session, generic_admin, "admin.empleados", "ver"
    )
    assert await access_control_service.can_access_tool(
        session, juan_pablo, "admin.empleados", "ver"
    )
    assert await access_control_service.can_access_tool(
        session, luis_angel, "admin.empleados", "ver"
    )
    assert await access_control_service.can_access_tool(
        session, superadmin, "admin.empleados", "ver"
    )
    session.execute.assert_not_awaited()


def test_operations_analytics_budget_api_uses_same_strict_policy() -> None:
    director = SimpleNamespace(
        rol="admin", departamento="Dirección", correo="director@example.com"
    )
    alicia = SimpleNamespace(
        rol="coordinador",
        departamento="Operaciones",
        correo="azuniga@plataformasports.com",
    )
    superadmin = SimpleNamespace(
        rol="superadmin", departamento="Finanzas", correo="super@example.com"
    )

    operations_analytics_routes._require_budget_view(director)
    operations_analytics_routes._require_budget_view(alicia)
    operations_analytics_routes._require_budget_mutation(superadmin)
    with pytest.raises(HTTPException) as exc_info:
        operations_analytics_routes._require_budget_mutation(director)
    assert exc_info.value.status_code == 403


def test_standard_navigation_shows_budget_only_to_allowed_viewers() -> None:
    alicia = SimpleNamespace(
        nombre="Alicia",
        rol="coordinador",
        departamento="Operaciones",
        correo="azuniga@plataformasports.com",
        visible_tool_keys=set(),
    )
    other = SimpleNamespace(
        nombre="Bibiana",
        rol="empleado",
        departamento="Operaciones",
        correo="bibiana@example.com",
        visible_tool_keys=set(),
    )

    assert "/admin/presupuestos" in user_routes.render_top_navigation(alicia)
    assert "/admin/presupuestos" not in user_routes.render_top_navigation(other)


@pytest.mark.asyncio
async def test_monthly_plan_rejects_frozen_version_before_mutation(monkeypatch) -> None:
    async def no_schema(_session):
        return None

    monkeypatch.setattr(budget_service, "ensure_budget_schema", no_schema)

    class MappingResult:
        def mappings(self):
            return self

        def first(self):
            return {
                "budget_version_id": "11111111-1111-1111-1111-111111111111",
                "version_status": "frozen",
            }

    class Session:
        def __init__(self):
            self.calls = 0

        async def execute(self, _statement, _params=None):
            self.calls += 1
            return MappingResult()

    session = Session()
    with pytest.raises(ValueError, match="draft or reforecast"):
        await budget_service.replace_budget_line_monthly_plan(
            session,
            budget_line_id="22222222-2222-2222-2222-222222222222",
            plan={1: {"budget_expense_amount": 100}},
            actor_empleado_id="33333333-3333-3333-3333-333333333333",
        )

    assert session.calls == 1


def test_named_operations_users_cannot_view_or_modify_budgets_even_with_tokens() -> None:
    for nombre, correo in [
        ("Bibiana Raquel Roman Arguelles", "bibiana@example.com"),
        ("Carlos Lozano", "carlos@example.com"),
        ("Roberto Martinez", "roberto@example.com"),
    ]:
        empleado = SimpleNamespace(
            nombre=nombre,
            rol="empleado",
            departamento="Operaciones",
            correo=correo,
            permissions={"budgets.read", "budgets.line.update", "budgets.*"},
        )

        access = admin_routes._budget_access_map(empleado)

        assert access["read"] is False
        assert access["line_update"] is False
        with pytest.raises(HTTPException):
            admin_routes._require_budget_access(empleado, "read")




def test_employee_beneficiary_effective_profile_preview_is_visible() -> None:
    preview = admin_routes._build_effective_profile_preview(
        empleado_role="empleado",
        permission_payloads=[
            {"permissions": ["finance.employee_beneficiary.request"], "scopes": []}
        ],
    )

    assert preview["highlights"]["employee_beneficiary"] is True
    assert "Beneficiarios empleado" in preview["enabled_surfaces"]
    assert preview["highlights"]["budgets"] is False


def test_employee_beneficiary_preset_grants_only_third_party_request_token() -> None:
    preset = admin_routes._PROFILE_PRESETS["solicitudes_beneficiario_empleado"]

    assert preset["base_role"] == "empleado"
    assert preset["permissions"] == ["finance.employee_beneficiary.request"]
    assert not any(token.startswith("budgets") for token in preset["permissions"])
    assert not any(token.startswith("admin") for token in preset["permissions"])


def test_finance_preset_grants_employee_beneficiary_request() -> None:
    preset = admin_routes._PROFILE_PRESETS["finanzas"]

    assert "finance.employee_beneficiary.request" in preset["permissions"]


def test_budget_profile_presets_do_not_grant_mutation_outside_superadmin() -> None:
    assert not any(
        token.startswith("budgets.line.update") or token.startswith("budgets.version.update")
        for token in admin_routes._PROFILE_PRESETS["c_suite"]["permissions"]
    )
    assert not any(
        token.startswith("budgets.")
        for token in admin_routes._PROFILE_PRESETS["finanzas"]["permissions"]
    )
    assert not any(
        token.startswith("budgets.")
        for token in admin_routes._PROFILE_PRESETS["contabilidad"]["permissions"]
    )


def test_employee_beneficiary_access_summary_lists_only_permissioned_users() -> None:
    permitted = {
        "empleado_nombre": "Bibiana Roman",
        "empleado_correo": "bibiana@example.com",
        "empleado_rol": "empleado",
        "profile_names": ["Solicitudes para empleados terceros"],
        "permission_payloads": [
            {"permissions": ["finance.employee_beneficiary.request"], "scopes": []}
        ],
    }
    ordinary = {
        "empleado_nombre": "Usuario Normal",
        "empleado_correo": "normal@example.com",
        "empleado_rol": "empleado",
        "profile_names": ["Lectura"],
        "permission_payloads": [{"permissions": ["finance.solicitudes.read"], "scopes": []}],
    }

    html = admin_routes._render_employee_beneficiary_access_summary(
        {"emp-1": permitted, "emp-2": ordinary}
    )

    assert "Bibiana Roman" in html
    assert "finance.employee_beneficiary.request" in html
    assert "Usuario Normal" not in html


def test_employee_beneficiary_access_summary_explains_empty_state() -> None:
    html = admin_routes._render_employee_beneficiary_access_summary({})

    assert "Ningun perfil activo" in html
    assert "Solicitudes para empleados terceros" in html


@pytest.mark.asyncio
async def test_budget_create_line_post_rejects_non_superadmin_before_mutation(monkeypatch) -> None:
    create_line = AsyncMock()
    monkeypatch.setattr(admin_routes, "create_budget_line", create_line)

    with pytest.raises(HTTPException) as exc_info:
        await admin_routes.admin_presupuestos_create_line(
            version_id=uuid4(),
            concept_name="Hospedaje",
            budget_amount=1000,
            session=SimpleNamespace(),
            current_empleado=SimpleNamespace(
                id=uuid4(),
                rol="admin",
                departamento="Direccion",
                correo="director@example.com",
            ),
        )

    assert exc_info.value.status_code == 403
    create_line.assert_not_awaited()


@pytest.mark.asyncio
async def test_budget_update_line_post_rejects_operations_user_before_reading_form(monkeypatch) -> None:
    update_line = AsyncMock()
    request = SimpleNamespace(form=AsyncMock(side_effect=AssertionError("form should not be read")))
    monkeypatch.setattr(admin_routes, "update_budget_line", update_line)

    with pytest.raises(HTTPException) as exc_info:
        await admin_routes.admin_presupuestos_update_line(
            request=request,
            line_id=uuid4(),
            version_id=str(uuid4()),
            session=SimpleNamespace(),
            current_empleado=SimpleNamespace(
                id=uuid4(),
                rol="empleado",
                departamento="Operaciones",
                correo="bibiana@example.com",
                permissions={"budgets.read", "budgets.line.update", "budgets.*"},
            ),
        )

    assert exc_info.value.status_code == 403
    request.form.assert_not_awaited()
    update_line.assert_not_awaited()


def _budget_update_kwargs(
    *, save_scope: str, budget_amount: float | None, concept_name: str | None = None
):
    return {
        "version_id": str(uuid4()),
        "tournament_key": "liga-telmex",
        "edition_year": 2026,
        "budget_view": "expenses",
        "phase_filter": None,
        "budget_concept_id": None,
        "concept_name": concept_name,
        "account_code_final": None,
        "cuenta_contable_id": None,
        "phase": None,
        "owner_name": None,
        "priority": None,
        "budget_amount": budget_amount,
        "criteria_note": None,
        "observations": None,
        "save_scope": save_scope,
    }


def _canonical_budget_update_endpoint():
    return next(
        route.endpoint
        for route in admin_routes.router.routes
        if getattr(route, "path", None) == "/admin/presupuestos/lineas/{line_id}/update"
        and "POST" in route.methods
    )


@pytest.mark.asyncio
async def test_budget_line_metadata_save_preserves_monthly_plan(monkeypatch) -> None:
    update_line = AsyncMock(
        return_value={"concept_name": "Envío de material", "budget_concept_id": None}
    )
    replace_plan = AsyncMock()
    monkeypatch.setattr(admin_budget_routes, "update_budget_line", update_line)
    monkeypatch.setattr(
        admin_budget_routes, "replace_budget_line_monthly_plan", replace_plan
    )
    session = SimpleNamespace(rollback=AsyncMock(), commit=AsyncMock())

    response = await _canonical_budget_update_endpoint()(
        request=SimpleNamespace(
            form=AsyncMock(return_value={"month_1_expense": "0", "save_scope": "line"})
        ),
        line_id=uuid4(),
        session=session,
        current_empleado=SimpleNamespace(
            id=uuid4(), rol="superadmin", departamento="Finanzas", correo="super@example.com"
        ),
        **_budget_update_kwargs(
            save_scope="line",
            budget_amount=6295.18,
            concept_name="Envío de material",
        ),
    )

    assert response.status_code == 303
    assert update_line.await_args.kwargs["updates"] == {
        "concept_name": "Envío de material"
    }
    assert update_line.await_args.kwargs["commit"] is True
    replace_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_budget_plan_save_rejects_mismatch_before_mutation(monkeypatch) -> None:
    update_line = AsyncMock()
    replace_plan = AsyncMock()
    monkeypatch.setattr(admin_budget_routes, "update_budget_line", update_line)
    monkeypatch.setattr(
        admin_budget_routes, "replace_budget_line_monthly_plan", replace_plan
    )
    session = SimpleNamespace(rollback=AsyncMock(), commit=AsyncMock())

    response = await _canonical_budget_update_endpoint()(
        request=SimpleNamespace(
            form=AsyncMock(return_value={"month_1_expense": "50", "save_scope": "plan"})
        ),
        line_id=uuid4(),
        session=session,
        current_empleado=SimpleNamespace(
            id=uuid4(), rol="superadmin", departamento="Finanzas", correo="super@example.com"
        ),
        **_budget_update_kwargs(save_scope="plan", budget_amount=100),
    )

    assert response.status_code == 303
    assert "calendarizaci" in response.headers["location"]
    update_line.assert_not_awaited()
    replace_plan.assert_not_awaited()
    session.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_budget_plan_save_updates_line_and_plan_in_one_commit(monkeypatch) -> None:
    update_line = AsyncMock(
        return_value={"concept_name": "Envío de material", "budget_concept_id": None}
    )
    replace_plan = AsyncMock()
    monkeypatch.setattr(admin_budget_routes, "update_budget_line", update_line)
    monkeypatch.setattr(
        admin_budget_routes, "replace_budget_line_monthly_plan", replace_plan
    )
    session = SimpleNamespace(rollback=AsyncMock(), commit=AsyncMock())
    line_id = uuid4()

    response = await _canonical_budget_update_endpoint()(
        request=SimpleNamespace(
            form=AsyncMock(return_value={"month_1_expense": "100", "save_scope": "plan"})
        ),
        line_id=line_id,
        session=session,
        current_empleado=SimpleNamespace(
            id=uuid4(), rol="superadmin", departamento="Finanzas", correo="super@example.com"
        ),
        **_budget_update_kwargs(save_scope="plan", budget_amount=100),
    )

    assert response.status_code == 303
    assert update_line.await_args.kwargs["updates"] == {"budget_amount": 100}
    assert update_line.await_args.kwargs["commit"] is False
    assert replace_plan.await_args.kwargs["plan"] == {
        1: {"budget_expense_amount": 100.0}
    }
    session.commit.assert_awaited_once()
