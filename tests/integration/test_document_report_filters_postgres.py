"""Verify the document report and export scope on disposable PostgreSQL."""

from datetime import datetime
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Response
from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_telegram_finance_recovery_postgres import isolated_postgres_url  # noqa: F401

from devnous.gastos.models import Base, Documento, Empleado
from devnous.gastos.routes import user_routes

REPORT = "/documentos/todos"
XLSX = f"{REPORT}/exportar.xlsx"
ZIP = f"{REPORT}/exportar-exceles.zip"


@pytest_asyncio.fixture
async def report_client(isolated_postgres_url, monkeypatch):  # noqa: F811
    schema = f"document_report_{uuid4().hex}"
    engine = create_async_engine(
        isolated_postgres_url,
        hide_parameters=True,
        connect_args={"server_settings": {"search_path": schema}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)

        actor = Empleado(
            nombre="Responsable de Operaciones",
            departamento="Operaciones",
            rol="admin",
            activo=True,
        )
        different_department = Empleado(
            nombre="Responsable de Mercadotecnia",
            departamento="Mercadotecnia",
            rol="empleado",
            activo=True,
        )
        async with factory.begin() as session:
            session.add_all((actor, different_department))
            await session.flush()
            rows = (
                ("MATCH-START", 2027, "2026-12-07T06:00:00+00:00", 25, actor),
                ("MATCH-END", 2027, "2026-12-08T05:59:59.999999+00:00", 75, actor),
                ("EARLIER", 2027, "2026-12-07T05:59:59+00:00", 700, actor),
                ("LATER", 2027, "2026-12-08T06:00:00+00:00", 800, actor),
                ("OTHER-EDITION", 2026, "2026-12-07T12:00:00+00:00", 900, actor),
                ("MISSING-EDITION", None, "2026-12-07T12:00:00+00:00", 950, actor),
                ("LEGACY-EDITION", 0, "2026-12-07T12:00:00+00:00", 960, actor),
                (
                    "OUTSIDE-SCOPE",
                    2027,
                    "2026-12-07T12:00:00+00:00",
                    990,
                    different_department,
                ),
                (
                    "HIDDEN-YEAR",
                    2035,
                    "2026-12-07T12:00:00+00:00",
                    999,
                    different_department,
                ),
            )
            references = {}
            for ref, edition, created, amount, owner in rows:
                document = Documento(
                    numero_referencia=ref,
                    edicion=edition,
                    creado_en=datetime.fromisoformat(created),
                    empleado_id=owner.id,
                    monto_solicitado=amount,
                    monto_total=amount,
                    tipo="SOLICITUD",
                    estado="aprobado",
                )
                session.add(document)
                await session.flush()
                references[document.id] = ref

        async def open_session():
            async with factory() as session:
                yield session

        async def current_actor():
            return actor

        async def render_workbook(documento_id, *, session, current_empleado):
            # Keep the existing per-document XLSX renderer separate from this selection test.
            if references[documento_id] == "MATCH-START":
                return Response(b"synthetic workbook")
            return None

        monkeypatch.setattr(user_routes, "exportar_informe_gastos", render_workbook)
        app = FastAPI()
        app.include_router(user_routes.router)
        app.dependency_overrides[user_routes.get_db_session] = open_session
        app.dependency_overrides[user_routes.get_current_empleado] = current_actor
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield client
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_edition_and_local_day_filter_page_totals_and_exports(report_client):
    params = {
        "edicion": "2027",
        "fecha_desde": "2026-12-07",
        "fecha_hasta": "2026-12-07",
        "tipo": "SOLICITUD",
    }
    page = await report_client.get(REPORT, params=params)
    assert page.status_code == 200
    assert "MATCH-START" in page.text
    assert "MATCH-END" in page.text
    assert "MXN: $100.00" in page.text
    assert "<strong>2</strong>" in page.text
    assert 'value="2027" selected' in page.text
    assert 'value="2026"' in page.text
    assert 'value="0"' in page.text
    assert 'value="2035"' not in page.text
    for path in (XLSX, ZIP):
        assert (
            f"{path}?tipo=SOLICITUD&edicion=2027&fecha_desde=2026-12-07&fecha_hasta=2026-12-07"
            in page.text
        )
    for excluded in (
        "EARLIER",
        "LATER",
        "MISSING-EDITION",
        "OTHER-EDITION",
        "LEGACY-EDITION",
        "OUTSIDE-SCOPE",
        "HIDDEN-YEAR",
    ):
        assert excluded not in page.text

    xlsx = await report_client.get(XLSX, params=params)
    assert xlsx.status_code == 200
    worksheet = load_workbook(BytesIO(xlsx.content)).active
    headers, *rows = list(worksheet.values)
    assert {row[0] for row in rows} == {"MATCH-START", "MATCH-END"}
    assert {row[headers.index("Edición")] for row in rows} == {2027}
    assert {row[headers.index("Fecha de creación")] for row in rows} == {
        datetime(2026, 12, 7)
    }

    exported = await report_client.get(ZIP, params=params)
    assert exported.status_code == 200
    with ZipFile(BytesIO(exported.content)) as archive:
        assert set(archive.namelist()) == {"SOLICITUD_MATCH-START.xlsx", "MANIFEST.txt"}
        manifest = archive.read("MANIFEST.txt").decode()
        assert "Documentos consultados: 2" in manifest
        assert "Omitidos: 1" in manifest
        assert manifest.rstrip().endswith("MATCH-END")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params,references",
    [
        ({"edicion": "sin_edicion"}, {"MISSING-EDITION"}),
        ({"edicion": "0"}, {"LEGACY-EDITION"}),
        ({"edicion": "2027", "fecha_desde": "2026-12-08"}, {"LATER"}),
        ({"edicion": "2027", "fecha_hasta": "2026-12-06"}, {"EARLIER"}),
        (
            {},
            {
                "MATCH-START",
                "MATCH-END",
                "EARLIER",
                "LATER",
                "OTHER-EDITION",
                "MISSING-EDITION",
                "LEGACY-EDITION",
            },
        ),
        ({"edicion": "2035"}, set()),
    ],
)
async def test_missing_edition_optional_bounds_and_visibility(
    report_client, params, references
):
    response = await report_client.get(XLSX, params=params)
    assert response.status_code == 200
    headers, *rows = list(load_workbook(BytesIO(response.content)).active.values)
    assert {row[0] for row in rows} == references
    missing = next((row for row in rows if row[0] == "MISSING-EDITION"), None)
    if missing is not None:
        assert missing[headers.index("Edición")] == "Sin edición"


@pytest.mark.asyncio
async def test_empty_range_preserves_other_selected_filters(report_client):
    params = {
        "edicion": "2027",
        "fecha_desde": "2028-01-01",
        "tipo": "SOLICITUD",
        "estado": "aprobado",
    }
    page = await report_client.get(REPORT, params=params)
    assert page.status_code == 200
    assert 'value="2027" selected' in page.text
    assert 'value="SOLICITUD" selected' in page.text
    assert 'value="aprobado" selected' in page.text
    assert "No se encontraron documentos" in page.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params,message",
    [
        (
            {"fecha_desde": "2026-12-08", "fecha_hasta": "2026-12-07"},
            "anterior o igual",
        ),
        ({"fecha_desde": "2026-02-29"}, "fecha válida"),
        ({"fecha_hasta": "9999-12-31"}, "anterior al 31"),
        ({"edicion": "incorrecta"}, "edición válida"),
        ({"edicion": "2147483648"}, "edición válida"),
    ],
)
async def test_invalid_filters_rejected_on_every_surface(
    report_client, params, message
):
    for path in (REPORT, XLSX, ZIP):
        response = await report_client.get(path, params=params)
        assert response.status_code == 422
        assert message in response.text
