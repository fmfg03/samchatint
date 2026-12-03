"""Browser coverage for removing or replacing source files before confirmation."""

from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from playwright.sync_api import expect
from starlette.staticfiles import StaticFiles

from devnous.gastos.routes.admin_budget_upload_routes import _page
from tests.browser.test_amex_statement_workflow import live_app
from tests.unit.gastos.test_amex_direct_routes import (
    direct_workspace as _direct_workspace,
)
from tests.unit.gastos.test_amex_statement_routes import workspace as _workspace
from tests.unit.gastos.test_payroll_amount_import_routes import (
    harness as _payroll_harness,
)
from tests.unit.gastos.test_payroll_amount_import_routes import mock_preview

direct_workspace = _direct_workspace
workspace = _workspace
payroll_harness = _payroll_harness


def test_budget_preview_requires_same_bytes_and_discard_preserves_form(page):
    original = b"original workbook"
    reviewed_plan = {
        "filename": "budget.xlsx",
        "source_sha256": sha256(original).hexdigest(),
        "plan_sha256": "reviewed-plan",
        "currency": "MXN",
        "tax_basis": "includes_vat",
        "confirmed_rounding": True,
    }
    app = FastAPI()
    static = Path(__file__).resolve().parents[2] / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")
    submitted = []

    @app.get("/", response_class=HTMLResponse)
    async def initial_page():
        return _page("tournament", "version", 2026, reviewed_plan)

    @app.post("/", response_class=HTMLResponse)
    async def preview(request: Request):
        async with request.form() as form:
            uploaded = form["archivo_presupuesto"]
            payload = await uploaded.read()
            submitted.append((form["action"], form["approved_plan_sha256"], payload))
            return _page(
                "tournament",
                "version",
                2026,
                {
                    **reviewed_plan,
                    "filename": uploaded.filename,
                    "source_sha256": sha256(payload).hexdigest(),
                },
            )

    with live_app(app) as base:
        page.goto(base)
        file_input = page.locator('input[name="archivo_presupuesto"]')
        apply_button = page.get_by_role("button", name="Aplicar presupuesto")
        expect(apply_button).to_be_disabled()
        file_input.set_input_files(
            {"name": "budget.xlsx", "mimeType": "application/xlsx", "buffer": original}
        )
        expect(apply_button).to_be_enabled()
        page.get_by_role("button", name="Quitar budget.xlsx").click()
        expect(
            page.get_by_role("heading", name="Vista previa: budget.xlsx")
        ).to_be_hidden()
        expect(page.locator('[name="currency"]')).to_have_value("MXN")
        expect(page.locator('[name="tax_basis"]')).to_have_value("includes_vat")
        expect(page.locator('[name="confirmed_rounding"]')).not_to_be_checked()
        expect(file_input).to_have_value("")
        expect(page.locator('[name="approved_plan_sha256"]')).to_have_value("")

        replacement = b"other workbook"
        file_input.set_input_files(
            {
                "name": "budget.xlsx",
                "mimeType": "application/xlsx",
                "buffer": replacement,
            }
        )
        expect(apply_button).to_be_hidden()
        page.get_by_role("button", name="Revisar archivo").click()
        expect(
            page.get_by_role("heading", name="Vista previa: budget.xlsx")
        ).to_be_visible()
        expect(apply_button).to_be_disabled()
        file_input.set_input_files(
            {"name": "budget.xlsx", "mimeType": "application/xlsx", "buffer": original}
        )
        expect(page.locator("[data-import-preview-status]")).to_contain_text(
            "Vista previa descartada"
        )
        expect(apply_button).to_be_hidden()

    assert submitted == [("preview", "", replacement)]


def test_removing_amex_csv_ignores_late_preview_and_keeps_context(
    page, direct_workspace, monkeypatch
):
    from devnous.gastos.routes import admin_amex_direct_routes as direct

    import_statement = AsyncMock()
    monkeypatch.setattr(direct.intake, "import_direct_statement", import_statement)
    page.add_init_script("""
        const serverFetch = window.fetch;
        window.fetch = (url, options) => {
          if (!String(url).endsWith('/previsualizar') || window.finishStalePreview)
            return serverFetch(url, options);
          return new Promise(resolve => {
            window.finishStalePreview = () => resolve(new Response(JSON.stringify({
              rows: [], profile: 'obsolete', outside_count: 0
            })));
          });
        };
        """)
    with live_app(direct_workspace.app) as base:
        page.goto(base + direct.BASE + "/directo/nuevo")
        form = page.locator("#amex-direct-intake")
        file_input = form.locator('[name="file"]')
        upload = {
            "name": "estado.csv",
            "mimeType": "text/csv",
            "buffer": b"date,description,amount\n2026-09-03,COMERCIO,-116.00",
        }
        form.locator('[name="card_account_id"]').select_option(
            str(direct_workspace.actor.id)
        )
        form.locator('[name="period_start"]').fill("2026-09-01")
        form.locator('[name="period_end"]').fill("2026-09-30")
        form.locator('[name="currency"]').select_option("MXN")
        form.locator('[name="profile"]').select_option("debit_negative")
        file_input.set_input_files(upload)
        preview = page.get_by_role("button", name="Previsualizar archivo y signo")
        preview.click()
        page.wait_for_function("typeof window.finishStalePreview === 'function'")
        page.get_by_role("button", name="Quitar estado.csv").click()
        page.evaluate("window.finishStalePreview()")
        expect(file_input).to_have_value("")
        expect(form.locator('[name="period_start"]')).to_have_value("2026-09-01")
        expect(form.locator('[name="profile"]')).to_have_value("debit_negative")
        expect(page.locator("#amex-direct-preview-result")).to_have_text("")
        expect(preview).to_be_disabled()
        expect(page.locator("#amex-direct-import")).to_be_disabled()

        file_input.set_input_files(upload)
        expect(page.locator("#amex-direct-import")).to_be_disabled()
        preview.click()
        expect(page.locator("#amex-direct-preview-result")).to_contain_text("-116.00")
        expect(page.locator("#amex-direct-import")).to_be_enabled()

    import_statement.assert_not_awaited()


def test_payroll_discard_keeps_employer_and_period(page, payroll_harness, monkeypatch):
    from uuid import uuid4

    client, session, _ = payroll_harness
    app = client.app
    static = Path(__file__).resolve().parents[2] / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")
    preview = mock_preview(monkeypatch)
    employee_scope = {"employer_id": str(uuid4()), "period_id": str(uuid4())}
    upload = {
        "name": "nomina.xlsx",
        "mimeType": "application/xlsx",
        "buffer": b"test workbook",
    }

    with live_app(app) as base:
        page.goto(base + "/admin/nomina/carga-importes")
        for field, value in employee_scope.items():
            select = page.locator(f'select[name="{field}"]')
            select.evaluate(
                "(select, value) => select.add(new Option('Prueba', value))", value
            )
            select.select_option(value)
        input_file = page.locator('input[name="file"]')
        input_file.set_input_files(upload)
        page.get_by_role("button", name="Revisar carga").click()
        confirm = page.get_by_role("button", name="Confirmar carga de importes")
        expect(confirm).to_be_disabled()
        input_file.set_input_files(upload)
        expect(confirm).to_be_enabled()
        page.get_by_role("button", name="Descartar vista previa").click()
        expect(confirm).to_be_hidden()
        expect(input_file).to_have_value("")
        expect(page.locator('[name="preview_token"]')).to_have_value("")
        for field, value in employee_scope.items():
            expect(page.locator(f'input[name="{field}"]')).to_have_value(value)
        input_file.set_input_files(upload)
        page.get_by_role("button", name="Revisar carga").click()
        expect(confirm).to_be_disabled()
        input_file.set_input_files(upload)
        expect(confirm).to_be_enabled()

    assert preview.await_count == 2
    session.commit.assert_not_awaited()


def test_coi_1218_discard_keeps_captured_evidence_details(
    page, direct_workspace, monkeypatch
):
    from datetime import date
    from decimal import Decimal
    from types import SimpleNamespace
    from uuid import uuid4

    from devnous.gastos.routes import admin_amex_direct_routes as direct

    state = (
        SimpleNamespace(concept="Cargo 1218", date=date(2026, 9, 1)),
        SimpleNamespace(
            total=Decimal("100"),
            debtor=Decimal("100"),
            withheld=Decimal("0"),
            intercompany=Decimal("0"),
            transferred=Decimal("0"),
        ),
        [],
        {},
    )
    monkeypatch.setattr(direct.partner_payroll, "state", AsyncMock(return_value=state))

    async def preview(*args, request, confirm_hash, **kwargs):
        assert confirm_hash is None
        return {
            "coi_facts": {
                "period": request.coi.period,
                "policy_type": request.coi.policy_type,
                "folio": request.coi.folio,
                "line": request.coi.line,
                "credit_account": request.coi.credit_account,
                "source_amount": request.coi.source_amount,
            },
            "document_sha256": sha256(request.coi.document).hexdigest(),
            "hash": "coi-review",
            "books": {},
        }

    prepare = AsyncMock(side_effect=preview)
    monkeypatch.setattr(direct.partner_payroll, "prepare", prepare)
    path = direct.PARTNER_PAYROLL_PATH.format(
        import_id=direct_workspace.statement.id, item_id=uuid4()
    )
    with live_app(direct_workspace.app) as base:
        page.goto(base + path)
        form = page.locator("form").filter(has=page.locator('[name="coi_document"]'))
        values = {
            "amount": "10",
            "company_rfc": "AAA010101AAA",
            "coi_period": "2026-09",
            "coi_folio": "ABC",
            "coi_line": "7",
            "applied_on": "2026-09-11",
            "source_amount": "10",
            "credit_account": "1000",
        }
        for name, value in values.items():
            form.locator(f'[name="{name}"]').fill(value)
        file_input = form.locator('input[name="coi_document"]')
        original = {
            "name": "poliza.pdf",
            "mimeType": "application/pdf",
            "buffer": b"source A",
        }
        file_input.set_input_files(original)
        form.get_by_role("button", name="Revisar operación").click()
        confirm = form.get_by_role("button", name="Confirmar", exact=True)
        expect(confirm).to_be_disabled()
        file_input.set_input_files(original)
        expect(confirm).to_be_enabled()
        page.get_by_role("button", name="Quitar poliza.pdf").click()
        expect(confirm).to_be_hidden()
        expect(form.locator('[name="coi_folio"]')).to_have_value("ABC")
        expect(form.locator('[name="preview_hash"]')).to_have_value("")
        replacement = {**original, "buffer": b"source B"}
        file_input.set_input_files(replacement)
        form.get_by_role("button", name="Revisar operación").click()
        expect(confirm).to_be_disabled()
        file_input.set_input_files(replacement)
        expect(confirm).to_be_enabled()

    assert prepare.await_count == 2
    assert prepare.await_args.kwargs["request"].coi.document == b"source B"
    direct_workspace.session.commit.assert_not_awaited()
