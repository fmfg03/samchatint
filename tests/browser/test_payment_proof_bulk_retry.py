from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from playwright.sync_api import Page, Route, expect

from devnous.gastos.routes import admin_routes


def _render_payment_proof_page(monkeypatch, document_ids: list[str]) -> str:
    proof_rows = [
        {
            "id": document_id,
            "numero_referencia": f"S-RETRY-{index}",
            "solicitante_nombre": "Dani",
            "beneficiario_nombre": "Proveedor Pago",
            "concepto_pago": "Hospedaje",
            "fecha_pago": None,
            "monto": Decimal("900.00"),
            "currency": "MXN",
            "status": "en proceso de pago",
            "can_edit_fecha_pago": False,
            "can_close": False,
            "can_upload_payment_proof": True,
        }
        for index, document_id in enumerate(document_ids, start=1)
    ]
    monkeypatch.setattr(
        admin_routes,
        "list_payment_run_items",
        AsyncMock(side_effect=[[], proof_rows]),
    )
    monkeypatch.setattr(
        admin_routes,
        "list_payment_run_closures",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        admin_routes,
        "list_prestamo_payment_run_items",
        AsyncMock(side_effect=[[], []]),
    )

    coroutine = admin_routes.admin_finance_payment_run(
        request=SimpleNamespace(query_params={"vista": "comprobantes"}),
        session=AsyncMock(),
        current_empleado=SimpleNamespace(
            id=uuid4(),
            rol="usuario",
            departamento="Contabilidad",
            nombre="Dani",
        ),
        status="cerradas",
        date_from=None,
        date_to=None,
        q=None,
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        response = executor.submit(asyncio.run, coroutine).result()
    return response.body.decode("utf-8")


def test_bulk_payment_proof_retry_skips_accepted_rows_and_removes_paid_rows(
    page: Page,
    monkeypatch,
) -> None:
    document_ids = [str(uuid4()), str(uuid4())]
    html = _render_payment_proof_page(monkeypatch, document_ids)
    attempts: list[str] = []

    def handle(route: Route) -> None:
        url = route.request.url
        if url == "http://samchat.test/payment-run":
            route.fulfill(status=200, content_type="text/html", body=html)
            return
        if url.endswith("/comprobante-pago/revision"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "match",
                        "template_id": "browser-test",
                        "evidence_source": "local_pdf_text",
                        "reasons": [],
                    }
                ),
            )
            return
        if url.endswith("/comprobantes-pago/lote"):
            payload = (route.request.post_data_buffer or b"").decode(
                "latin-1", errors="ignore"
            )
            document_id = next(item for item in document_ids if item in payload)
            attempts.append(document_id)
            if document_id == document_ids[1] and attempts.count(document_id) == 1:
                route.fulfill(
                    status=422,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "ok": False,
                            "code": "payment_proof_conflict",
                            "message": "El comprobante requiere corrección.",
                        }
                    ),
                )
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "ok": True,
                        "accepted": [
                            {"document_id": document_id, "reference": document_id}
                        ],
                    }
                ),
            )
            return
        route.abort()

    page.route("**/*", handle)
    page.goto("http://samchat.test/payment-run")
    for checkbox in page.locator("[data-payment-proof-selection]").all():
        checkbox.check()
    page.locator("#payment-proof-files").set_input_files(
        [
            {
                "name": "comprobante-1.pdf",
                "mimeType": "application/pdf",
                "buffer": b"%PDF-1.4 browser retry 1",
            },
            {
                "name": "comprobante-2.pdf",
                "mimeType": "application/pdf",
                "buffer": b"%PDF-1.4 browser retry 2",
            },
        ]
    )
    for index, document_id in enumerate(document_ids):
        page.locator('select[name="proof_document_ids"]').nth(index).select_option(
            document_id
        )
    for effective_date in page.locator(
        'input[name="effective_payment_dates"]'
    ).all():
        effective_date.fill("2026-10-07")
    expect(
        page.locator('[data-payment-proof-review][data-review-status="match"]')
    ).to_have_count(2)

    page.locator("#payment-run-bulk-proof-form").evaluate(
        "form => form.requestSubmit()"
    )
    expect(page.get_by_role("alert")).to_contain_text(
        "El comprobante requiere corrección."
    )
    expect(page.get_by_role("status")).to_contain_text("1 comprobante(s) aceptado(s).")
    expect(page.locator("[data-payment-proof-selection]")).to_have_count(1)

    page.locator("#payment-run-bulk-proof-form").evaluate(
        "form => form.requestSubmit()"
    )
    expect(page.get_by_role("status")).to_contain_text("2 comprobante(s) aceptado(s).")
    expect(page.locator("[data-payment-proof-selection]")).to_have_count(0)

    assert attempts == [document_ids[0], document_ids[1], document_ids[1]]


def test_bulk_payment_proof_apply_one_uploads_shared_file_once(
    page: Page,
    monkeypatch,
) -> None:
    document_ids = [str(uuid4()), str(uuid4())]
    html = _render_payment_proof_page(monkeypatch, document_ids)
    batch_payloads: list[str] = []

    def handle(route: Route) -> None:
        url = route.request.url
        if url == "http://samchat.test/payment-run":
            route.fulfill(status=200, content_type="text/html", body=html)
            return
        if url.endswith("/comprobante-pago/revision"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "match",
                        "template_id": "browser-test",
                        "evidence_source": "local_pdf_text",
                        "reasons": [],
                    }
                ),
            )
            return
        if url.endswith("/comprobantes-pago/lote"):
            payload = (route.request.post_data_buffer or b"").decode(
                "latin-1", errors="ignore"
            )
            batch_payloads.append(payload)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "ok": True,
                        "accepted": [
                            {"document_id": document_id, "reference": document_id}
                            for document_id in document_ids
                        ],
                    }
                ),
            )
            return
        route.abort()

    page.route("**/*", handle)
    page.goto("http://samchat.test/payment-run")
    for checkbox in page.locator("[data-payment-proof-selection]").all():
        checkbox.check()
    page.locator("#payment-proof-apply-one").check()
    page.locator("#payment-proof-files").set_input_files(
        {
            "name": "comprobante-compartido.pdf",
            "mimeType": "application/pdf",
            "buffer": b"%PDF-1.4 shared browser proof",
        }
    )
    for effective_date in page.locator(
        'input[name="effective_payment_dates"]'
    ).all():
        effective_date.fill("2026-10-07")
    expect(
        page.locator('[data-payment-proof-review][data-review-status="match"]')
    ).to_have_count(2)

    page.locator("#payment-run-bulk-proof-form").evaluate(
        "form => form.requestSubmit()"
    )
    expect(page.get_by_role("status")).to_contain_text("2 comprobante(s) aceptado(s).")
    expect(page.locator("[data-payment-proof-selection]")).to_have_count(0)

    assert len(batch_payloads) == 1
    assert all(document_id in batch_payloads[0] for document_id in document_ids)
    assert batch_payloads[0].count('name="comprobantes_pago"') == 1
    assert 'name="apply_one_to_all"' in batch_payloads[0]


def test_bulk_payment_proof_retry_never_resends_uncertain_document(
    page: Page,
    monkeypatch,
) -> None:
    document_ids = [str(uuid4()), str(uuid4())]
    html = _render_payment_proof_page(monkeypatch, document_ids)
    attempts: list[str] = []

    def handle(route: Route) -> None:
        url = route.request.url
        if url == "http://samchat.test/payment-run":
            route.fulfill(status=200, content_type="text/html", body=html)
            return
        if url.endswith("/comprobante-pago/revision"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "match",
                        "template_id": "browser-test",
                        "evidence_source": "local_pdf_text",
                        "reasons": [],
                    }
                ),
            )
            return
        if url.endswith("/comprobantes-pago/lote"):
            payload = (route.request.post_data_buffer or b"").decode(
                "latin-1", errors="ignore"
            )
            document_id = next(item for item in document_ids if item in payload)
            attempts.append(document_id)
            if len(attempts) == 1:
                route.abort("failed")
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "ok": True,
                        "accepted": [
                            {"document_id": document_id, "reference": document_id}
                        ],
                    }
                ),
            )
            return
        route.abort()

    page.route("**/*", handle)
    page.goto("http://samchat.test/payment-run")
    for checkbox in page.locator("[data-payment-proof-selection]").all():
        checkbox.check()
    page.locator("#payment-proof-files").set_input_files(
        [
            {
                "name": "incierto.pdf",
                "mimeType": "application/pdf",
                "buffer": b"%PDF-1.4 uncertain browser proof",
            },
            {
                "name": "pendiente.pdf",
                "mimeType": "application/pdf",
                "buffer": b"%PDF-1.4 pending browser proof",
            },
        ]
    )
    for index, document_id in enumerate(document_ids):
        page.locator('select[name="proof_document_ids"]').nth(index).select_option(
            document_id
        )
    for effective_date in page.locator(
        'input[name="effective_payment_dates"]'
    ).all():
        effective_date.fill("2026-10-07")
    expect(
        page.locator('[data-payment-proof-review][data-review-status="match"]')
    ).to_have_count(2)

    page.locator("#payment-run-bulk-proof-form").evaluate(
        "form => form.requestSubmit()"
    )
    expect(page.get_by_role("alert")).to_contain_text("resultado es incierto")
    expect(
        page.locator(
            f'[data-payment-proof-selection][value="{document_ids[0]}"]'
        )
    ).to_be_disabled()

    page.locator("#payment-run-bulk-proof-form").evaluate(
        "form => form.requestSubmit()"
    )
    expect(page.get_by_role("status")).to_contain_text("1 comprobante(s) aceptado(s).")

    assert attempts == document_ids


def test_bulk_remove_keeps_other_file_and_assignment_with_same_name(
    page: Page, monkeypatch
) -> None:
    document_ids = [str(uuid4()), str(uuid4())]
    html = _render_payment_proof_page(monkeypatch, document_ids)
    payments: list[bytes] = []

    def handle(route: Route) -> None:
        url = route.request.url
        if url == "http://samchat.test/payment-run":
            route.fulfill(status=200, content_type="text/html", body=html)
        elif url.endswith("/comprobante-pago/revision"):
            route.fulfill(json={"status": "match", "reasons": []})
        elif url.endswith("/comprobantes-pago/lote"):
            payments.append(route.request.post_data_buffer or b"")
            route.fulfill(json={"ok": True})
        else:
            route.abort()

    def file(content: bytes) -> dict:
        return {"name": "comprobante.pdf", "mimeType": "application/pdf", "buffer": content}

    page.route("**/*", handle)
    page.goto("http://samchat.test/payment-run")
    upload = page.locator("#payment-proof-files")
    upload.set_input_files([file(b"retirar"), file(b"conservar")])
    expect(page.get_by_role("button", name="Quitar archivo 1: comprobante.pdf")).to_be_visible()

    for checkbox in page.locator("[data-payment-proof-selection]").all():
        checkbox.check()
    mapping = page.locator("#payment-proof-mapping")
    assignments = mapping.locator('select[name="proof_document_ids"]')
    assignments.nth(1).select_option(document_ids[1])
    dates = mapping.locator('input[name="effective_payment_dates"]')
    dates.nth(1).fill("2026-10-08")
    reasons = mapping.locator('[data-payment-proof-resolution-reason]')
    reasons.nth(1).fill("Motivo de la segunda solicitud")

    page.get_by_role("button", name="Quitar archivo 1: comprobante.pdf").click()

    expect(assignments).to_have_count(1)
    expect(assignments.first).to_have_value(document_ids[1])
    expect(dates.first).to_have_value("2026-10-08")
    expect(reasons.first).to_have_value("Motivo de la segunda solicitud")
    expect(page.locator("[data-payment-proof-selection]:checked")).to_have_count(2)
    assert upload.evaluate("(input) => Promise.all(Array.from(input.files, file => file.text()))") == [
        "conservar"
    ]

    upload.set_input_files(file(b"reemplazo"))
    expect(assignments).to_have_count(2)
    expect(assignments.first).to_have_value(document_ids[1])
    assignments.nth(1).select_option(document_ids[0])
    dates.nth(1).fill("2026-10-09")
    expect(mapping.locator('[data-review-status="match"]')).to_have_count(2)
    page.locator("#payment-run-bulk-proof-form").evaluate("form => form.requestSubmit()")
    expect(page.get_by_role("status")).to_contain_text("2 comprobante(s) aceptado(s).")
    assert len(payments) == 2
    assert all(b"retirar" not in payload for payload in payments)
    assert all(
        value in payments[0]
        for value in (b"conservar", document_ids[1].encode(), b"2026-10-08",
                      b"Motivo de la segunda solicitud")
    )
    assert all(value in payments[1] for value in (b"reemplazo", document_ids[0].encode(), b"2026-10-09"))


def test_single_remove_ignores_late_reviews_and_preserves_manual_date(
    page: Page, monkeypatch
) -> None:
    document_id = str(uuid4())
    page.set_content(_render_payment_proof_page(monkeypatch, [document_id]))
    page.evaluate("""() => {
        window.paymentReviews = [];
        window.fetch = () => new Promise(resolve => {
            window.paymentReviews.push((date) => resolve(new Response(JSON.stringify({
                status: 'match', detected_date: date, reasons: [],
            }))));
        });
    }""")
    form = page.locator(f'[data-payment-proof-form][data-documento-id="{document_id}"]')
    upload = form.locator('input[type="file"]')
    date = form.locator('[data-payment-proof-effective-date]')
    review = form.locator('[data-payment-proof-review]')
    evidence = {"name": "testigo.pdf", "mimeType": "application/pdf", "buffer": b"testigo"}
    remove = form.get_by_role("button", name="Quitar testigo.pdf")

    upload.set_input_files(evidence)
    assert form.evaluate("el => el.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}))") is False
    remove.click()
    assert upload.evaluate("input => input.files.length") == 0
    expect(remove).to_have_count(0)
    assert upload.evaluate("input => document.activeElement === input")

    upload.set_input_files(evidence)
    page.evaluate("window.paymentReviews[1]('2026-10-09')")
    expect(date).to_have_value("2026-10-09")
    page.evaluate("window.paymentReviews[0]('2026-10-03')")
    expect(date).to_have_value("2026-10-09")
    expect(review).to_contain_text("Coincide")
    remove.click()
    expect(date).to_have_value("")
    expect(review).to_be_empty()

    upload.set_input_files(evidence)
    date.fill("2026-10-07")
    page.evaluate("window.paymentReviews[2]('2026-10-11')")
    expect(review).to_contain_text("Coincide")
    remove.click()
    expect(date).to_have_value("2026-10-07")
    expect(review).to_be_empty()
