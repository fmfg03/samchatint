"""Browser acceptance for removing selected expense evidence."""

from inspect import getsource
from pathlib import Path

from playwright.sync_api import Page, expect

from devnous.gastos.routes import user_routes
from devnous.gastos.routes.solicitud_transferencia_ui import (
    render_cfdi_quick_expense_autofill_script,
)

STATIC = Path(__file__).resolve().parents[2] / "static" / "js"
PDF = {
    "name": "recibo.pdf",
    "mimeType": "application/pdf",
    "buffer": b"%PDF-prueba-recibo",
}
XML = {"name": "factura.xml", "mimeType": "text/xml", "buffer": b"<cfdi/>"}


def _mock_cfdi_autofill(page: Page) -> None:
    page.route(
        "**/static/js/removable_file_input.js",
        lambda route: route.fulfill(path=STATIC / "removable_file_input.js"),
    )
    page.add_init_script("""(() => {
            window.autofillRequests = [];
            const originalFetch = window.fetch;
            window.fetch = (url, options) => {
                if (!String(url).endsWith('/cfdi-autofill')) {
                    return originalFetch(url, options);
                }
                return new Promise(resolve => {
                    window.autofillRequests.push({
                        name: [...options.body.keys()][0],
                        signal: options.signal,
                        reply: data => resolve(new Response(JSON.stringify({ok:true, data})))
                    });
                });
            };
        })();""")


def test_terceros_restores_pdf_after_removing_xml_and_ignores_late_reply(
    page: Page, browser_server: str
) -> None:
    _mock_cfdi_autofill(page)
    page.goto(f"{browser_server}/documentos/nueva-solicitud-terceros")
    invoice = page.locator("#numero_factura")
    amount = page.locator("#monto_solicitado_display")
    invoice.fill("Folio capturado")
    currency = page.locator('select[name="currency"]')
    initial_currency = currency.input_value()
    initial_amount = amount.input_value()
    page.locator("#archivo_pdf").set_input_files(PDF)
    expect(page.locator("#archivo_pdf_preview")).to_be_visible()
    page.wait_for_function("autofillRequests.length === 1")
    page.evaluate(
        "autofillRequests[0].reply({monto:'150.00', numero_factura:'PDF', currency:'USD'})"
    )
    expect(amount).to_have_value("150.00")
    expect(invoice).to_have_value("Folio capturado")

    page.locator("#archivo_xml").set_input_files(XML)
    page.wait_for_function("autofillRequests.length === 2")
    shared = page.locator("#cfdi_compartido_confirmado")
    reference = page.locator("#referencia_factura_compartida")
    shared.check()
    reference.fill("S-00001")
    page.get_by_role("button", name="Quitar factura.xml").click()
    expect(shared).not_to_be_checked()
    expect(reference).to_have_value("")
    page.wait_for_function("autofillRequests.length === 3")
    assert page.evaluate("autofillRequests[1].signal.aborted")
    assert page.evaluate("autofillRequests[2].name") == "archivo_pdf"
    page.evaluate("""() => {
            autofillRequests[2].reply({monto:'150.00', currency:'USD'});
            autofillRequests[1].reply({monto:'999.00', numero_factura:'XML obsoleto'});
        }""")
    expect(amount).to_have_value("150.00")
    expect(invoice).to_have_value("Folio capturado")
    page.get_by_role("button", name="Quitar recibo.pdf").click()
    expect(page.locator("#archivo_pdf_preview")).to_be_hidden()
    expect(amount).to_have_value(initial_amount)
    expect(currency).to_have_value(initial_currency)
    expect(invoice).to_have_value("Folio capturado")
    assert page.locator("#solicitud-terceros-form").evaluate(
        """form => ['archivo_pdf', 'archivo_xml'].every(
            key => !new FormData(form).get(key).size
        )"""
    )


def test_selecting_advance_clears_xml_and_its_removal_control(
    page: Page, browser_server: str
) -> None:
    _mock_cfdi_autofill(page)
    page.goto(f"{browser_server}/documentos/nueva-solicitud-terceros")
    page.locator("#archivo_xml").set_input_files(XML)
    remove = page.get_by_role("button", name="Quitar factura.xml")
    expect(remove).to_be_visible()
    advance = page.locator("#is_supplier_advance")
    advance.check()
    advance.uncheck()
    expect(remove).to_have_count(0)
    assert page.locator("#archivo_xml").evaluate("input => input.files.length") == 0
    assert page.locator("#cfdi_compartido_confirmado").get_attribute("value") == "1"


def test_removing_materialidad_keeps_only_the_remaining_file(
    page: Page, browser_server: str
) -> None:
    _mock_cfdi_autofill(page)
    page.goto(f"{browser_server}/documentos/nueva-solicitud-terceros")
    picker = page.locator("#archivos_generales_picker")
    picker.set_input_files(PDF)
    picker.set_input_files(XML)
    page.get_by_role("button", name="Quitar recibo.pdf").click()
    expect(page.get_by_role("button", name="Quitar factura.xml")).to_be_focused()
    assert page.locator("#solicitud-terceros-form").evaluate("""async form => {
            const files = new FormData(form).getAll('archivos_generales');
            return Promise.all(files.map(async file => [file.name, await file.text()]));
        }""") == [["factura.xml", "<cfdi/>"]]


def test_generic_multiple_control_omits_removed_bytes_at_submit(
    page: Page, browser_server: str
) -> None:
    _mock_cfdi_autofill(page)
    page.route(
        "**/test-removable-form",
        lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body="""
            <form method="post" enctype="multipart/form-data" action="/test-receive">
              <input name="nota" value="conservar" required>
              <input type="file" name="archivos" multiple required data-removable-file>
              <button>Guardar</button>
            </form>
            <script src="/static/js/removable_file_input.js" defer></script>
            """,
        ),
    )
    page.route("**/test-receive", lambda route: route.fulfill(body="Listo"))
    page.goto(f"{browser_server}/test-removable-form")
    page.locator('input[name="archivos"]').set_input_files([PDF, XML])
    page.get_by_role("button", name="Quitar recibo.pdf").press("Enter")
    with page.expect_request("**/test-receive") as request:
        page.get_by_role("button", name="Guardar").click()
    payload = request.value.post_data_buffer
    assert payload is not None
    assert b"conservar" in payload
    assert b"<cfdi/>" in payload
    assert b"%PDF-prueba-recibo" not in payload
    assert b"recibo.pdf" not in payload


def test_quick_expense_restores_fields_and_recomputes_total_after_removal(
    page: Page, browser_server: str
) -> None:
    _mock_cfdi_autofill(page)
    detail = getsource(user_routes.cuenta_de_gastos_detail)
    preview = detail.index("const noDeduciblePreview =")
    script_start = detail.rindex("<script>", 0, preview)
    script_end = detail.index("</script>", preview) + len("</script>")
    proof_script = detail[script_start:script_end].replace("{{", "{").replace("}}", "}")
    page.route(
        "**/test-quick-cfdi",
        lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body="""
            <input id="quick-cfdi-xml" name="cfdi_xml" type="file" data-removable-file>
            <input id="quick-cfdi-pdf" name="cfdi_pdf" type="file" data-removable-file>
            <input id="quick-subtotal" value="10">
            <input id="quick-descuento" value="1">
            <input id="quick-impuestos-y-retenciones" value="0">
            <input id="quick-numero-factura" name="numero_factura">
            <input id="quick-total" readonly>
            <button type="button" id="quick-no-deducible">No deducible</button>
            <input id="quick-es-no-deducible" name="es_no_deducible" value="0" type="hidden">
            <input id="quick-comprobante-no-deducible" type="file" data-removable-file>
            <div id="quick_no_deducible_preview" hidden></div>
            <div id="quick_cfdi_autofill_notice" hidden></div>
            <script src="/static/js/removable_file_input.js" defer></script>
            """ + proof_script + render_cfdi_quick_expense_autofill_script(),
        ),
    )
    page.goto(f"{browser_server}/test-quick-cfdi")
    page.locator("#quick-cfdi-xml").set_input_files(XML)
    page.wait_for_function("autofillRequests.length === 1")
    page.evaluate("""autofillRequests[0].reply({
            subtotal:'100', descuento:'0', impuestos_y_retenciones:'16',
            total:'116.00', numero_factura:'XML'
        })""")
    expect(page.locator("#quick-total")).to_have_value("116.00")
    page.locator("#quick-subtotal").fill("60")
    page.get_by_role("button", name="Quitar factura.xml").click()
    expect(page.locator("#quick-subtotal")).to_have_value("60")
    expect(page.locator("#quick-descuento")).to_have_value("1")
    expect(page.locator("#quick-numero-factura")).to_have_value("")
    expect(page.locator("#quick-total")).to_have_value("59.00")

    page.locator("#quick-comprobante-no-deducible").set_input_files(PDF)
    expect(page.locator("#quick-es-no-deducible")).to_have_value("1")
    page.locator("#quick-numero-factura").fill("Folio manual de gasto")
    page.get_by_role("button", name="Quitar recibo.pdf").click()
    expect(page.locator("#quick_no_deducible_preview")).to_be_hidden()
    expect(page.locator("#quick-es-no-deducible")).to_have_value("0")
    expect(page.locator("#quick-numero-factura")).to_have_value("Folio manual de gasto")
