"""Browser acceptance for the Sports-to-1218 handoff using isolated owner SQL."""

import asyncio
import importlib.util
import io
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import pytest
import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from openpyxl import load_workbook
from playwright.async_api import async_playwright, expect
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from devnous.gastos.routes import admin_amex_direct_routes as routes
from devnous.gastos.routes import dependencies
from devnous.gastos.routes.user_routes import render_top_navigation
from devnous.gastos.schema_guard import SCHEMA_PATCHES
from devnous.gastos.services import amex_direct_creditor_1218_service as service

_TESTS = Path(__file__).resolve().parents[1]


def _load_test_support(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


creditor_fixture = _load_test_support(
    _TESTS / "integration" / "test_amex_direct_creditor_1218_postgres.py"
)
direct_pg = creditor_fixture.direct_pg


@asynccontextmanager
async def _serve(pg, reviewer):
    """Inject local sessions while keeping authentication and route guards real."""
    owner_schema = dict(SCHEMA_PATCHES)
    for patch in (
        "create_access_profiles_table",
        "create_empleado_access_profiles_table",
    ):
        await pg.conn.execute(owner_schema[patch])
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=_TESTS.parent / "static"))
    app.add_middleware(SessionMiddleware, secret_key="1218-browser-synthetic")
    pg.monkeypatch.setattr(dependencies, "_db_session_maker", pg.factory)
    app.include_router(routes.router)

    @app.post("/fixture/session/{role}")
    async def sign_in(role: Literal["sports", "p1218"], request: Request):
        request.session["empleado_id"] = str(
            pg.actor.id if role == "sports" else reviewer.id
        )
        return {}

    @app.get("/fixture/panel", response_class=HTMLResponse)
    async def panel(actor=Depends(dependencies.get_current_empleado)):
        return render_top_navigation(actor, "panel")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            for _ in range(200):
                if server.started:
                    break
                if task.done():
                    await task
                    raise RuntimeError("Stopped isolated browser server")
                await asyncio.sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)


@pytest.mark.asyncio
async def test_sports_sends_1218_accepts_and_exports_from_existing_invoice(direct_pg):
    pg = direct_pg
    view, reviewer, invoice, accounts, run = await creditor_fixture.configure(pg)
    item = view.items[0]
    prior_coi = await creditor_fixture.existing_coi(
        pg, invoice, run, accounts["supplier"], accounts["expense"]
    )
    observed = creditor_fixture.fixtures.owner.ObservedSAT()
    pg.monkeypatch.setattr(service, "SATCFDIStatusService", lambda: observed)

    async with _serve(pg, reviewer) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True,
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
        )
        try:
            sports = await browser.new_context()
            p1218 = await browser.new_context()
            assert (await sports.request.post(f"{base}/fixture/session/sports")).ok
            assert (await p1218.request.post(f"{base}/fixture/session/p1218")).ok
            sports_page = await sports.new_page()
            review_page = await p1218.new_page()
            statement_url = f"{base}{routes.BASE}/{view.statement.id}/directo"
            inbox_url = f"{base}{routes.CREDITOR_1218_INBOX}"
            detail_url = f"{inbox_url}/{item.id}"
            assert (await sports.request.get(inbox_url)).status == 403
            assert (await p1218.request.get(statement_url)).status == 403

            assert (await sports_page.goto(statement_url)).ok
            await sports_page.locator("#direct-select-all").check()
            await sports_page.get_by_role("button", name="Elegir tratamiento").click()
            dialog = sports_page.locator("dialog[open]")
            await dialog.locator("summary").get_by_text(
                "Enviar a Acreedores de 1218", exact=True
            ).click()
            send = dialog.locator('form[action$="/acreedores-1218/enviar"]')
            await expect(send.locator('input[name="item_ids"]')).to_have_count(1)
            await send.get_by_label("Motivo del envío").fill(
                "Compra pagada por cuenta de 1218"
            )
            await send.get_by_role("checkbox").check()
            await send.get_by_role("button", name="Enviar a Acreedores de 1218").click()
            await expect(dialog).to_have_count(0)
            await expect(
                sports_page.get_by_text("Pendiente de revisión en 1218", exact=False)
            ).to_be_visible()

            assert (await review_page.goto(f"{base}/fixture/panel")).ok
            await review_page.get_by_role(
                "link", name="Acreedores de 1218", exact=True
            ).click()
            await review_page.wait_for_url(inbox_url)
            await review_page.get_by_role("link", name="Abrir cargo").click()
            await review_page.wait_for_url(detail_url)
            assert (
                await p1218.request.get(detail_url + "/exportar.xlsx")
            ).status == 409
            await review_page.get_by_label("UUID fiscal").fill(invoice.cfdi_uuid)
            await review_page.get_by_label("Estado contable del CFDI").select_option(
                "supplier_payable"
            )
            await review_page.get_by_label("Fecha contable de 1218").fill("2026-10-31")
            await review_page.get_by_label("ID de póliza COI registrada").fill(
                prior_coi
            )
            await review_page.get_by_label("Motivo de la aplicación").fill(
                "Póliza de proveedor verificada"
            )
            await review_page.get_by_label("Autorizo consultar").check()
            await review_page.get_by_role("button", name="Revisar aplicación").click()
            await expect(
                review_page.get_by_role("cell", name=accounts["supplier"].codigo)
            ).to_be_visible()
            await expect(
                review_page.get_by_role("cell", name=accounts["payable"].codigo)
            ).to_be_visible()
            assert observed.requests[0]["rfc_receptor"] == "CCC010101CCC"
            await review_page.get_by_label("Confirmo el CFDI").check()
            await review_page.get_by_role(
                "button", name="Confirmar aplicación en 1218"
            ).click()
            await review_page.wait_for_url(detail_url)
            await expect(
                review_page.get_by_text("Confirmado en 1218", exact=False)
            ).to_be_visible()
            await expect(
                review_page.get_by_role("button", name="Consultar vigencia del CFDI")
            ).to_be_visible()

            await sports_page.reload()
            await sports_page.get_by_role(
                "button", name="Revisar póliza", exact=True
            ).click()
            await expect(
                sports_page.locator("#direct-journal").get_by_role(
                    "cell", name=accounts["receivable"].codigo
                )
            ).to_be_visible()
            assert (
                invoice.cfdi_uuid not in await sports_page.locator("body").inner_text()
            )
            confirm = sports_page.locator('dialog[open] form[action$="/confirmar"]')
            await confirm.get_by_label("Fecha contable declarada", exact=True).fill(
                "2026-10-31"
            )
            await confirm.get_by_label("Motivo").fill("Corte del cargo a 1218")
            await confirm.get_by_role("checkbox").check()
            await confirm.get_by_role(
                "button", name="Generar póliza directa completa"
            ).click()
            await expect(dialog).to_have_count(0)
            await expect(
                sports_page.get_by_text("Incluido en el corte AMEX", exact=False)
            ).to_be_visible()

            await review_page.reload()
            await expect(
                review_page.get_by_text("Incluido en el corte AMEX", exact=True)
            ).to_be_visible()
            async with review_page.expect_download() as downloaded:
                await review_page.get_by_role(
                    "link", name="Descargar COI de 1218"
                ).click()
            content = (await (await downloaded.value).path()).read_bytes()
            book = load_workbook(io.BytesIO(content), data_only=True)
            summary = dict(book["Resumen"].values)
            assert summary["Debe"] == summary["Haber"] == 116
            assert summary["Errores"] == 0
            assert (
                await sports.request.get(detail_url + "/exportar.xlsx")
            ).status == 403
            assert await pg.conn.fetchval("SELECT count(*) FROM cfdi_reports") == 1
            assert (
                await pg.conn.fetchval(
                    "SELECT count(*) FROM amex_direct_1218_decisions"
                )
                == 1
            )
        finally:
            await browser.close()
