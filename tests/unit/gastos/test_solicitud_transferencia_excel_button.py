"""Excel button next to the Solicitud de transferencia title.

Francisco asked (2026-12-24) for the "Descargar solicitud de transferencia
(Excel)" button to sit next to the solicitud instead of down in Acciones.
The SOLICITUD detail passes export_href so the button renders in the
section head; the bottom Acciones block keeps the Excel button only for
INFORME documents with gastos.
"""

from pathlib import Path

from devnous.gastos.routes.solicitud_transferencia_ui import (
    render_solicitud_transferencia_detail_view,
)

USER_ROUTES_SOURCE = Path("src/devnous/gastos/routes/user_routes.py").read_text(
    encoding="utf-8"
)

DOC_ID = "d86eef75-a545-41f6-8c89-59de0132eae7"
EXPORT_HREF = f"/documentos/{DOC_ID}/exportar-informe"
BUTTON_LABEL = "Descargar solicitud de transferencia (Excel)"


def test_excel_button_renders_next_to_solicitud_title() -> None:
    html = render_solicitud_transferencia_detail_view(
        beneficiario="Proveedor Ejemplo",
        export_href=EXPORT_HREF,
    )

    assert html.count(BUTTON_LABEL) == 1
    assert f'<a href="{EXPORT_HREF}" class="button primary">' in html
    # Inside the section head: after the title, before the document body.
    title_at = html.index("<h2>Solicitud de transferencia</h2>")
    button_at = html.index(BUTTON_LABEL)
    body_at = html.index("st-page-wrap")
    assert title_at < button_at < body_at


def test_no_excel_button_without_export_href() -> None:
    html = render_solicitud_transferencia_detail_view(
        beneficiario="Proveedor Ejemplo",
    )

    assert BUTTON_LABEL not in html
    assert "exportar-informe" not in html


def test_solicitud_detail_passes_export_href() -> None:
    assert (
        'export_href=f"/documentos/{documento_id}/exportar-informe"'
        in USER_ROUTES_SOURCE
    )


def test_acciones_excel_button_only_for_informe_with_gastos() -> None:
    # No duplicate at the bottom for SOLICITUD; INFORME keeps its button.
    assert "if (expenses and documento.tipo == 'INFORME')" in USER_ROUTES_SOURCE
    assert "expenses or documento.tipo == 'SOLICITUD'" not in USER_ROUTES_SOURCE
