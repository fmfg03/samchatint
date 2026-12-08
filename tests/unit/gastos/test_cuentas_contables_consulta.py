from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest_asyncio
import test_supplier_catalog_read_only as supplier_fixtures
from sqlalchemy import select, update

from devnous.gastos.models import CuentaContable, Empleado
from devnous.gastos.routes import dependencies
from devnous.gastos.services.access_control_service import (
    ACCOUNT_CATALOG_PATH,
    ACCOUNT_CATALOG_READER_ID,
)

DANIEL = UUID(ACCOUNT_CATALOG_READER_ID)
HOMONYM = uuid4()
ACCOUNT = uuid4()
workspace = supplier_fixtures.workspace


@pytest_asyncio.fixture
async def accounts_catalog(workspace):
    client, engine = workspace
    CuentaContable.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(
            Empleado.__table__.insert(),
            [
                {
                    "id": actor,
                    "nombre": "Daniel Dominguez Sanchez",
                    "rol": "finanzas",
                    "activo": True,
                }
                for actor in (DANIEL, HOMONYM)
            ],
        )
        conn.execute(
            CuentaContable.__table__.insert().values(
                id=ACCOUNT,
                codigo="9999-001-000",
                nombre="Cuenta <sintética>",
                tipo="gasto",
                activo=True,
            )
        )
    return client, engine


async def test_daniel_can_open_read_only_catalog_from_panel(accounts_catalog):
    client, _ = accounts_catalog
    await client.get(f"/_test/session/{DANIEL}")

    panel = await client.get("/panel")
    assert panel.status_code == 200
    assert f'href="{ACCOUNT_CATALOG_PATH}"' in panel.text

    catalog = await client.get(ACCOUNT_CATALOG_PATH)
    assert catalog.status_code == 200
    assert "9999-001-000" in catalog.text
    assert "Cuenta &lt;sintética&gt;" in catalog.text
    assert catalog.headers["cache-control"] == "private, no-store"
    requested_bi = await client.get(
        ACCOUNT_CATALOG_PATH, params={"bi_year": "2026", "bi_scope": "all"}
    )
    assert requested_bi.status_code == 200
    assert requested_bi.text == catalog.text
    for action in ("/create", "/edit/", "/export.csv", "/carga-masiva"):
        assert f"{ACCOUNT_CATALOG_PATH}{action}" not in catalog.text


async def test_direct_management_requests_stay_denied(accounts_catalog):
    client, engine = accounts_catalog
    data = {"codigo": "9999-001-001", "nombre": "Prohibida", "tipo": "gasto"}
    edit_path = f"{ACCOUNT_CATALOG_PATH}/edit/{ACCOUNT}"
    assert (await client.get(edit_path)).status_code == 401
    assert (
        await client.post(f"{ACCOUNT_CATALOG_PATH}/create", data=data)
    ).status_code == 401
    await client.get(f"/_test/session/{DANIEL}")

    for suffix in ("/export.csv", f"/edit/{ACCOUNT}", "/carga-masiva"):
        response = await client.get(f"{ACCOUNT_CATALOG_PATH}{suffix}")
        assert response.status_code == 403, suffix
    for suffix in ("/create", f"/update/{ACCOUNT}"):
        response = await client.post(f"{ACCOUNT_CATALOG_PATH}{suffix}", data=data)
        assert response.status_code == 403
    upload = await client.post(
        f"{ACCOUNT_CATALOG_PATH}/carga-masiva",
        files={"archivo_csv": ("cuentas.csv", b"codigo,nombre,tipo\n", "text/csv")},
    )
    assert upload.status_code == 403
    assert (await client.get("/admin/centros-costo")).status_code == 403
    assert (await client.get("/admin/proveedores-clientes/consulta")).status_code == 403

    with engine.connect() as conn:
        assert conn.execute(select(CuentaContable.codigo)).scalars().all() == [
            "9999-001-000"
        ]


async def test_same_name_and_role_do_not_grant_access(accounts_catalog):
    client, _ = accounts_catalog
    assert (await client.get(ACCOUNT_CATALOG_PATH)).status_code == 401
    await client.get(f"/_test/session/{HOMONYM}")
    assert (await client.get(ACCOUNT_CATALOG_PATH)).status_code == 403
    assert f'href="{ACCOUNT_CATALOG_PATH}"' not in (await client.get("/panel")).text


async def test_catalog_admin_keeps_management_controls(accounts_catalog):
    client, _ = accounts_catalog
    await client.get(f"/_test/session/{supplier_fixtures.SUPERADMIN}")
    catalog = await client.get(ACCOUNT_CATALOG_PATH)
    assert catalog.status_code == 200
    assert f"{ACCOUNT_CATALOG_PATH}/create" in catalog.text
    assert f"{ACCOUNT_CATALOG_PATH}/edit/{ACCOUNT}" in catalog.text
    assert (await client.get(f"{ACCOUNT_CATALOG_PATH}/export.csv")).status_code == 200


async def test_exact_identity_loses_access_when_inactive(accounts_catalog):
    client, engine = accounts_catalog
    await client.get(f"/_test/session/{DANIEL}")
    with engine.begin() as conn:
        conn.execute(update(Empleado).where(Empleado.id == DANIEL).values(activo=False))
    assert (await client.get(ACCOUNT_CATALOG_PATH)).status_code == 401


async def test_catalog_access_does_not_fall_open_when_lookup_fails(
    accounts_catalog, monkeypatch
):
    client, _ = accounts_catalog
    await client.get(f"/_test/session/{DANIEL}")
    monkeypatch.setattr(
        dependencies, "visible_tools_for", AsyncMock(side_effect=RuntimeError)
    )
    assert (await client.get(ACCOUNT_CATALOG_PATH)).status_code == 403
    assert (await client.get(f"{ACCOUNT_CATALOG_PATH}/export.csv")).status_code == 403
