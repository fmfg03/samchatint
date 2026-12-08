"""Browser acceptance for the Sports-to-1218 handoff using isolated owner SQL."""

import asyncio
import importlib.util
import io
import json
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest
import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from openpyxl import load_workbook
from playwright.async_api import async_playwright, expect
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from devnous.gastos import models
from devnous.gastos.routes import admin_amex_direct_routes as routes
from devnous.gastos.routes import dependencies
from devnous.gastos.routes.user_routes import render_top_navigation
from devnous.gastos.schema_guard import SCHEMA_PATCHES
from devnous.gastos.services import amex_direct_creditor_1218_service as service
from devnous.gastos.services.amex_direct_schema_service import (
    inspect_amex_direct_schema,
)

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
async def _serve(pg, reviewer, supervisor=None):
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
    async def sign_in(role: Literal["sports", "p1218", "finance"], request: Request):
        employee = {"sports": pg.actor, "p1218": reviewer, "finance": supervisor}[role]
        assert employee is not None
        request.session["empleado_id"] = str(employee.id)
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


async def _submit_correction(page, label, reason):
    await page.locator("summary").get_by_text(label, exact=True).click()
    form = page.locator('details[open] form[action$="/corregir"]')
    await form.get_by_label("Motivo", exact=True).fill(reason)
    await form.get_by_role("checkbox").check()
    async with page.expect_response(
        lambda response: response.url.endswith("/corregir")
        and response.request.method == "POST"
    ) as submitted:
        await form.get_by_role("button", name=label, exact=True).click()
    response = await submitted.value
    assert response.status == 303, f"{response.status}: {await response.text()}"


@pytest.mark.asyncio
async def test_sports_withdraws_resends_and_receives_authorized_return(direct_pg):
    pg = direct_pg
    view, reviewer, invoice, _accounts, _run = await creditor_fixture.configure(pg)
    migration = (
        _TESTS.parent / "database/migrations/20261208_amex_direct_1218_corrections.sql"
    )
    await pg.conn.execute(migration.read_text())
    async with pg.factory() as session:
        contract = await inspect_amex_direct_schema(session)
    assert contract["ready"], contract
    supervisor = models.Empleado(
        id=uuid4(), nombre="Supervisor sintético", rol="finanzas", activo=True
    )
    async with pg.factory.begin() as session:
        session.add(supervisor)
    await pg.conn.executemany(
        "INSERT INTO amex_direct_1218_correction_authority (actor_id, actor_role) "
        "VALUES ($1, $2)",
        [(pg.actor.id, "sports"), (reviewer.id, "p1218"), (supervisor.id, "finance")],
    )
    policy = json.loads(os.environ[service.POLICY_ENV])
    policy.update(
        corrections_enabled=True,
        correction_finance_actor_ids=[str(supervisor.id)],
    )
    pg.monkeypatch.setenv(service.POLICY_ENV, json.dumps(policy))
    pg.monkeypatch.setattr(
        service, "SATCFDIStatusService", creditor_fixture.fixtures.owner.ObservedSAT
    )
    item = view.items[0]
    async with _serve(
        pg, reviewer, supervisor
    ) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True,
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
        )
        try:
            pages = {}
            for role in ("sports", "p1218", "finance"):
                context = await browser.new_context()
                assert (await context.request.post(f"{base}/fixture/session/{role}")).ok
                pages[role] = await context.new_page()
                pages[role].set_default_timeout(8000)
            sports, reviewer_page, finance = (
                pages[k] for k in ("sports", "p1218", "finance")
            )
            statement = f"{base}{routes.BASE}/{view.statement.id}/directo"
            detail = f"{base}{routes.CREDITOR_1218_INBOX}/{item.id}"
            history = (
                base
                + routes.CREDITOR_1218_SPORTS_ITEM.format(
                    import_id=view.statement.id, item_id=item.id
                )
                + "/historial"
            )

            async def reserved():
                return await pg.conn.fetchval(
                    "SELECT amex_direct_1218_reserves_cfdi($1)", invoice.cfdi_uuid
                )

            async def send():
                response = await sports.goto(statement)
                assert response.ok, f"{response.status}: {await response.text()}"
                await sports.locator("#direct-select-all").check()
                await sports.get_by_role("button", name="Elegir tratamiento").click()
                dialog = sports.locator("dialog[open]")
                await dialog.locator("summary").get_by_text(
                    "Enviar a Acreedores de 1218", exact=True
                ).click()
                form = dialog.locator('form[action$="/acreedores-1218/enviar"]')
                await form.get_by_label("Motivo del envío").fill("Compra de 1218")
                await form.get_by_role("checkbox").check()
                async with sports.expect_response(
                    lambda response: response.url.endswith("/acreedores-1218/enviar")
                    and response.request.method == "POST"
                ) as sent:
                    await form.get_by_role(
                        "button", name="Enviar a Acreedores de 1218"
                    ).click()
                sent_response = await sent.value
                assert (
                    sent_response.status == 303
                ), f"{sent_response.status}: {await sent_response.text()}"
                await expect(
                    sports.locator(f'tr[data-item-id="{item.id}"]')
                ).to_contain_text("Pendiente de revisión en 1218")

            await send()
            await sports.get_by_role(
                "link", name="Consultar historial y acciones de 1218"
            ).click()
            await expect(
                sports.locator("dialog[open] summary").get_by_text(
                    "Retirar envío", exact=True
                )
            ).to_be_visible()
            await _submit_correction(
                sports, "Retirar envío", "Retiro de envío en revisión"
            )
            await expect(sports.locator("dialog[open]")).to_have_count(0)
            await expect(
                sports.locator(f'tr[data-item-id="{item.id}"]')
            ).to_contain_text("Devuelto a Sports")
            await send()

            assert (await reviewer_page.goto(detail)).ok
            await reviewer_page.get_by_label("UUID fiscal").fill(invoice.cfdi_uuid)
            await reviewer_page.get_by_label("Estado contable del CFDI").select_option(
                "unposted"
            )
            await reviewer_page.get_by_label("Fecha contable de 1218").fill(
                "2026-10-31"
            )
            await reviewer_page.get_by_label("Motivo de la aplicación").fill(
                "Registro previsto"
            )
            await reviewer_page.get_by_label("Autorizo consultar").check()
            await reviewer_page.get_by_role(
                "button", name="Revisar aplicación", exact=True
            ).click()
            confirmation = reviewer_page.locator('form[action$="/confirmar"]')
            old_preview = await confirmation.evaluate(
                "(form) => Object.fromEntries(new FormData(form))"
            )
            assert not await reserved()
            await reviewer_page.locator("summary").get_by_text(
                "Sustituir evidencia", exact=True
            ).click()
            amend = reviewer_page.locator(
                'details[open] form[action$="/previsualizar"]'
            )
            await amend.get_by_label("Fecha contable de 1218").fill("2026-10-30")
            await amend.get_by_role(
                "button", name="Revisar aplicación", exact=True
            ).click()
            stale = await reviewer_page.request.post(
                detail + "/confirmar", form={**old_preview, "confirmed": "true"}
            )
            assert stale.status == 409
            await reviewer_page.get_by_label("Confirmo el CFDI").check()
            await reviewer_page.get_by_role(
                "button", name="Confirmar aplicación en 1218"
            ).click()
            await reviewer_page.wait_for_url(detail)
            assert await reserved()

            await reviewer_page.locator("summary").get_by_text(
                "Sustituir evidencia", exact=True
            ).click()
            replace = reviewer_page.locator(
                'details[open] form[action$="/previsualizar"]'
            )
            await replace.get_by_label("UUID fiscal").fill(invoice.cfdi_uuid)
            await replace.get_by_label("Estado contable del CFDI").select_option(
                "unposted"
            )
            await replace.get_by_label("Fecha contable de 1218").fill("2026-10-31")
            await replace.get_by_label("Motivo de la aplicación").fill(
                "Actualizar fecha contable"
            )
            await replace.get_by_role(
                "button", name="Previsualizar sustitución"
            ).click()
            request_form = reviewer_page.locator('form[action$="/corregir"]')
            await request_form.get_by_role("checkbox").check()
            await request_form.get_by_role(
                "button", name="Solicitar sustitución"
            ).click()
            await expect(
                reviewer_page.get_by_text(
                    "Sustitución solicitada · corte AMEX bloqueado"
                )
            ).to_be_visible()
            original_decision = await pg.conn.fetchval(
                "SELECT id FROM amex_direct_1218_effective_decisions"
            )
            assert (await finance.goto(detail)).ok
            await expect(
                finance.get_by_role("heading", name="Evidencia propuesta")
            ).to_be_visible()
            await _submit_correction(
                finance, "Aprobar corrección", "Sustitución revisada"
            )
            assert await reserved()
            assert original_decision == await pg.conn.fetchval(
                "SELECT id FROM amex_direct_1218_effective_decisions"
            )
            assert (await reviewer_page.goto(detail)).ok
            await _submit_correction(
                reviewer_page, "Ejecutar resolución", "Aplicar sustitución"
            )
            await expect(
                reviewer_page.get_by_text(
                    "Confirmado en 1218 · pendiente de corte AMEX"
                )
            ).to_be_visible()
            assert original_decision != await pg.conn.fetchval(
                "SELECT id FROM amex_direct_1218_effective_decisions"
            )
            assert await reserved()
            assert (await sports.goto(history)).ok
            assert invoice.cfdi_uuid not in await sports.locator("body").inner_text()
            await _submit_correction(
                sports, "Solicitar devolución", "Reasignar el tratamiento"
            )
            await expect(
                sports.locator(f'tr[data-item-id="{item.id}"]')
            ).to_contain_text("Devolución solicitada · corte AMEX bloqueado")
            assert (await finance.goto(detail)).ok
            await _submit_correction(
                finance, "Aprobar corrección", "Devolución revisada"
            )
            await expect(
                finance.get_by_text("Corrección autorizada · pendiente de ejecución")
            ).to_be_visible()
            assert await reserved()
            assert (await reviewer_page.goto(detail)).ok
            await _submit_correction(
                reviewer_page, "Ejecutar resolución", "Aplicar devolución"
            )
            await expect(
                reviewer_page.get_by_text("Devuelto a Sports", exact=True)
            ).to_be_visible()
            assert not await reserved()
            assert (
                await pg.conn.fetchval("SELECT count(*) FROM amex_direct_1218_handoffs")
                == 2
            )
            assert (
                await pg.conn.fetchval(
                    "SELECT count(*) FROM amex_direct_1218_decisions"
                )
                == 2
            )
            assert (
                await pg.conn.fetchval(
                    "SELECT count(*) FROM amex_direct_1218_effective_decisions"
                )
                == 0
            )
        finally:
            await browser.close()
