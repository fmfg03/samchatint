import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Boolean, Select, Uuid, bindparam, create_engine, select
from sqlalchemy.orm import Session, lazyload
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.elements import TextClause
from starlette.middleware.sessions import SessionMiddleware

from devnous.gastos.models import Empleado, ProveedorCliente
from devnous.gastos.routes import (
    admin_routes,
    client_executive_routes,
    dependencies,
    user_routes,
)
from devnous.gastos.services import access_control_service

CATALOG = "/admin/proveedores-clientes"
CONSULTA = f"{CATALOG}/consulta"
BENJAMIN = UUID("6380f16d-2b89-491c-8457-c5b80c319a0f")
LUIS_ANGEL = UUID("723ae3e1-4329-4e48-8662-f9d9d0753cca")
DANIEL = UUID("d87a03c1-7023-4b25-9867-2e2e8301e2aa")
JUAN_PABLO = UUID("e3d13040-2360-420f-98a1-516440ef63c3")
SUPERADMIN, FINANCE, OTHER_ADMIN, HOMONYM = (uuid4() for _ in range(4))
SUPPLIER, CUSTOMER, OPERATOR, EMPLOYEE = (uuid4() for _ in range(4))
CLABE = "000000000000000032"


class SQLiteSession:
    """Adapt async route calls and Postgres text binding to local SQLite."""

    def __init__(self, session):
        self.session = session

    async def execute(self, statement, params=None):
        if isinstance(statement, TextClause) and "empleado_id" in (params or {}):
            statement = statement.bindparams(bindparam("empleado_id", type_=Uuid()))
            if "FROM empleados" in statement.text:
                statement = statement.columns(id=Uuid(), activo=Boolean())
        if isinstance(statement, Select):
            statement = statement.options(lazyload("*"))
        return self.session.execute(statement, params)

    async def commit(self):
        self.session.commit()


@pytest_asyncio.fixture
async def workspace(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Empleado.__table__.create(engine)
    ProveedorCliente.__table__.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """CREATE TABLE access_control_rules (
                tool_key TEXT, action_key TEXT, role_key TEXT, area_key TEXT,
                allowed BOOLEAN, active BOOLEAN, updated_at TEXT
            )"""
        )
        conn.exec_driver_sql(
            """INSERT INTO access_control_rules VALUES
               ('admin.proveedores','ver','admin','',TRUE,TRUE,'2026-01-01'),
               ('admin.proveedores','ver','finanzas','',TRUE,TRUE,'2026-01-01')"""
        )
        conn.exec_driver_sql(
            "CREATE TABLE access_profiles (id INT, permissions TEXT, active BOOLEAN)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE empleado_access_profiles (empleado_id UUID, profile_id INT)"
        )
        conn.execute(
            Empleado.__table__.insert(),
            [
                {"id": actor_id, "nombre": name, "rol": role, "activo": True}
                for actor_id, name, role in (
                    (BENJAMIN, "Benjamín Jiménez Vigueras", "finanzas"),
                    (LUIS_ANGEL, "Luis Ángel Orozco Colín", "admin"),
                    (DANIEL, "Daniel de prueba", "finanzas"),
                    (JUAN_PABLO, "Juan Pablo López Romero", "admin"),
                    (SUPERADMIN, "Superadmin de prueba", "superadmin"),
                    (FINANCE, "Finanzas de prueba", "finanzas"),
                    (OTHER_ADMIN, "Admin de otro catálogo", "admin"),
                    (HOMONYM, "Luis Ángel Orozco Colín", "admin"),
                )
            ],
        )
        conn.execute(
            ProveedorCliente.__table__.insert(),
            [
                {
                    "id": entry_id,
                    "nombre": name,
                    "tipo": tipo,
                    "activo": active,
                    "rfc": rfc,
                    "banco": "Banco Sintético",
                    "cuenta_clabe": CLABE,
                    "cuenta_bancaria": "Cuenta Sintética",
                    "empleado_id": BENJAMIN if entry_id == EMPLOYEE else None,
                }
                for entry_id, name, tipo, active, rfc in (
                    (SUPPLIER, "Acme <Norte> 00", "proveedor", True, "XAXX010101000"),
                    (CUSTOMER, "Acme Cliente", "cliente", True, "XEXX010101000"),
                    (OPERATOR, "Acme Operador", "operadores_regionales", True, None),
                    (EMPLOYEE, "Acme Empleado", "empleado", True, None),
                    *(
                        (uuid4(), f"Acme {n:02}", "proveedor", False, None)
                        for n in range(1, 51)
                    ),
                )
            ],
        )

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-catalog-test-secret")
    app.include_router(admin_routes.router)
    app.include_router(user_routes.router)

    async def db_session():
        with Session(engine) as session:
            yield SQLiteSession(session)

    app.dependency_overrides.update(
        {
            dependencies.get_db_session: db_session,
            admin_routes.get_db_session: db_session,
            user_routes.get_db_session: db_session,
        }
    )
    monkeypatch.setattr(
        client_executive_routes,
        "direction_entry_visible",
        AsyncMock(return_value=False),
    )

    @app.get("/_test/session/{employee_id}")
    async def test_session(request: Request, employee_id: UUID):
        request.session["empleado_id"] = str(employee_id)
        return {}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client, engine
    engine.dispose()


@pytest.mark.parametrize(
    "employee_id", [BENJAMIN, LUIS_ANGEL, DANIEL], ids=["benjamin", "luis", "daniel"]
)
async def test_readers_can_search_page_and_open_only_supplier_details(
    workspace, caplog, employee_id
):
    client, _ = workspace
    await client.get(f"/_test/session/{employee_id}")
    panel = await client.get("/panel")
    assert panel.status_code == 200
    assert f'href="{CONSULTA}"' in panel.text
    assert f'href="{CATALOG}"' not in panel.text
    nav = admin_routes.render_admin_navigation(
        SimpleNamespace(
            id=employee_id,
            nombre="Usuario de prueba",
            rol="admin" if employee_id == LUIS_ANGEL else "finanzas",
            activo=True,
        )
    )
    assert f'href="{CONSULTA}"' in nav
    assert f'href="{CATALOG}"' not in nav

    with caplog.at_level(logging.INFO):
        first = await client.get(CONSULTA, params={"search": "acme", "tipo": "cliente"})
        second = await client.get(CONSULTA, params={"search": "acme", "page": 2})
        by_rfc = await client.get(CONSULTA, params={"search": "xaxx010101000"})
        detail = await client.get(f"{CONSULTA}/{SUPPLIER}")

    assert all(r.status_code == 200 for r in (first, second, by_rfc, detail))
    assert "search=acme&amp;page=2" in first.text
    assert "search=acme&amp;page=1" in second.text
    assert "Acme &lt;Norte&gt; 00" not in first.text
    assert "Acme &lt;Norte&gt; 00" in second.text
    assert "XAXX010101000" in by_rfc.text
    assert "XAXX010101000" in detail.text
    assert "Activo" in detail.text
    assert "Inactivo" in first.text
    for response in (first, second, by_rfc, detail):
        assert response.headers["cache-control"] == "private, no-store"
        for forbidden in (
            "Acme Cliente",
            "Acme Operador",
            "Acme Empleado",
            "Banco Sintético",
            CLABE,
            "Cuenta Sintética",
            f"{CATALOG}/edit",
            f"{CATALOG}/plantilla.csv",
        ):
            assert forbidden not in response.text

    assert (
        "No se encontraron proveedores"
        in (await client.get(CONSULTA, params={"search": "%"})).text
    )
    assert (await client.get(CONSULTA, params={"page": 0})).status_code == 422
    for hidden_id in (CUSTOMER, OPERATOR, EMPLOYEE, uuid4()):
        assert (await client.get(f"{CONSULTA}/{hidden_id}")).status_code == 404

    audit = [
        r.getMessage() for r in caplog.records if "supplier_catalog.read " in r.message
    ]
    assert len(audit) == 4
    assert all(f"actor_id={employee_id}" in event for event in audit)
    assert f"supplier_id={SUPPLIER}" in audit[-1]
    assert not any(CLABE in event or "XAXX010101000" in event for event in audit)


@pytest.mark.parametrize(
    "employee_id", [BENJAMIN, LUIS_ANGEL, DANIEL], ids=["benjamin", "luis", "daniel"]
)
async def test_readers_cannot_manage_catalog_over_http(workspace, employee_id):
    client, engine = workspace
    await client.get(f"/_test/session/{employee_id}")
    for path in (
        CATALOG,
        f"{CATALOG}/edit/{SUPPLIER}",
        f"{CATALOG}/plantilla.csv",
        f"{CATALOG}/carga-masiva",
    ):
        assert (await client.get(path)).status_code == 403
    form = {"nombre": "Mutación prohibida", "tipo": "proveedor"}
    for path in (f"{CATALOG}/create", f"{CATALOG}/update/{SUPPLIER}"):
        assert (await client.post(path, data=form)).status_code == 403
    deactivate = await client.post(
        f"{CATALOG}/{SUPPLIER}/estado", data={"activo": "false"}
    )
    assert deactivate.status_code == 403
    upload = await client.post(
        f"{CATALOG}/carga-masiva",
        files={"archivo_csv": ("test.csv", "tipo,nombre\nproveedor,Mutación")},
    )
    assert upload.status_code == 403
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert (
            await client.request(method, f"{CONSULTA}/{SUPPLIER}")
        ).status_code == 405
    with Session(engine) as session:
        supplier = session.get(ProveedorCliente, SUPPLIER, options=[lazyload("*")])
        assert supplier.nombre == "Acme <Norte> 00"
        assert supplier.activo
        assert len(session.scalars(select(ProveedorCliente.id)).all()) == 54


@pytest.mark.parametrize("employee_id", [FINANCE, OTHER_ADMIN, HOMONYM])
async def test_read_permission_ignores_role_matrix_and_names(workspace, employee_id):
    client, _ = workspace
    await client.get(f"/_test/session/{employee_id}")
    assert (await client.get(CONSULTA)).status_code == 403
    assert (await client.get(f"{CONSULTA}/{SUPPLIER}")).status_code == 403
    assert f'href="{CONSULTA}"' not in (await client.get("/panel")).text


@pytest.mark.asyncio
async def test_other_shared_catalog_permissions_still_follow_the_legacy_gate():
    for employee_id, name, role, allowed in (
        (BENJAMIN, "Benjamín Jiménez Vigueras", "finanzas", False),
        (LUIS_ANGEL, "Luis Ángel Orozco Colín", "admin", True),
        (DANIEL, "Daniel Dominguez Sanchez", "finanzas", False),
        (JUAN_PABLO, "Juan Pablo López Romero", "admin", True),
        (SUPERADMIN, "Superadmin de prueba", "superadmin", True),
        (FINANCE, "Finanzas de prueba", "finanzas", False),
        (OTHER_ADMIN, "Admin de otro catálogo", "admin", False),
    ):
        employee = SimpleNamespace(
            id=employee_id, nombre=name, rol=role, activo=True, correo=""
        )
        for key in access_control_service.CATALOG_ADMIN_TOOL_KEYS - {
            "admin.proveedores"
        }:
            for action in ("ver", "editar"):
                result = await access_control_service.can_access_tool(
                    None, employee, key, action
                )
                assert result is allowed, (employee_id, key, action)


async def test_employee_bank_accounts_keep_their_own_permission(workspace):
    client, _ = workspace
    path = f"/api/empleados/{BENJAMIN}/cuentas-bancarias"
    await client.get(f"/_test/session/{OTHER_ADMIN}")
    assert (await client.get(path)).status_code == 403
    for employee_id in (BENJAMIN, FINANCE):
        await client.get(f"/_test/session/{employee_id}")
        result = await client.get(path)
        assert result.status_code == 200
        assert [account["id"] for account in result.json()["cuentas"]] == [
            str(EMPLOYEE)
        ]


def test_onboarding_links_open_only_supplier_details_for_readers():
    requests = [
        SimpleNamespace(
            id=uuid4(),
            target_tipo=kind,
            created_proveedor_cliente_id=entry_id,
            nombre="Ficticio",
            status="aprobado",
            requested_by=None,
            banco=None,
            cuenta_clabe=None,
            cuenta_bancaria=None,
            attachments=[],
        )
        for kind, entry_id in (("proveedor", SUPPLIER), ("cliente", CUSTOMER))
    ]
    html = user_routes._beneficiary_onboarding_rows(
        requests, actions="own", supplier_read_only=True
    )
    assert f'href="{CONSULTA}/{SUPPLIER}"' in html
    assert str(CUSTOMER) not in html
    assert f'href="{CATALOG}?' not in html
    original_html = user_routes._beneficiary_onboarding_rows(requests, actions="own")
    assert original_html.count(f'href="{CATALOG}?search=Ficticio"') == 2


@pytest.mark.parametrize("employee_id", [BENJAMIN, LUIS_ANGEL, DANIEL])
async def test_inactive_readers_and_anonymous_cannot_open_consultation(
    workspace, employee_id
):
    client, engine = workspace
    assert (await client.get(CONSULTA)).status_code == 401
    await client.get(f"/_test/session/{employee_id}")
    with engine.begin() as conn:
        conn.execute(
            Empleado.__table__.update()
            .where(Empleado.id == employee_id)
            .values(activo=False)
        )
    assert (await client.get(f"{CONSULTA}/{SUPPLIER}")).status_code == 401


@pytest.mark.parametrize("employee_id", [JUAN_PABLO, SUPERADMIN])
async def test_catalog_managers_keep_original_read_export_and_write(
    workspace, employee_id
):
    client, engine = workspace
    await client.get(f"/_test/session/{employee_id}")
    assert f'href="{CATALOG}"' in (await client.get("/panel")).text
    assert (await client.get(CONSULTA)).status_code == 403
    assert (await client.get(f"{CATALOG}/plantilla.csv")).status_code == 200
    edit = await client.get(f"{CATALOG}/edit/{SUPPLIER}")
    assert edit.status_code == 200
    assert CLABE in edit.text
    deactivation = await client.post(
        f"{CATALOG}/{SUPPLIER}/estado", data={"activo": "false"}
    )
    assert deactivation.status_code == 303
    assert (await client.get(CATALOG)).status_code == 200
    with Session(engine) as session:
        assert (
            session.scalar(
                select(ProveedorCliente.activo).where(ProveedorCliente.id == SUPPLIER)
            )
            is False
        )


async def test_supplier_gate_fails_closed_when_access_evaluation_fails(
    workspace, monkeypatch
):
    client, _ = workspace
    await client.get(f"/_test/session/{LUIS_ANGEL}")
    monkeypatch.setattr(
        dependencies, "visible_tools_for", AsyncMock(side_effect=RuntimeError)
    )
    assert (await client.get(CONSULTA)).status_code == 403
    assert (await client.get(f"{CATALOG}/edit/{SUPPLIER}")).status_code == 403
