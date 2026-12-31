from types import SimpleNamespace

import pytest

from devnous.gastos.routes import admin_routes, user_routes


@pytest.mark.parametrize(
    ("count", "expected"),
    [(0, "0 solicitudes"), (1, "1 solicitud"), (2, "2 solicitudes")],
)
def test_informe_count(count, expected):
    assert user_routes._report_count(count, "solicitud", "solicitudes") == expected


def test_coi_controls_include_only_escaped_visible_reference():
    expense = SimpleNamespace(id="fixture", numero_referencia='G-"4"', coi_estado=None)
    html = user_routes._render_coi_expense_status_form(expense, {})
    assert 'aria-label="Guardar estado COI de G-&quot;4&quot;"' in html
    assert 'aria-label="Estado COI de G-&quot;4&quot;"' in html


@pytest.mark.parametrize(
    "render",
    [user_routes._sortable_table_assets, admin_routes._admin_sortable_table_assets],
)
def test_sortable_header_uses_native_button_and_announces_direction(render):
    html = render()
    assert "document.createElement('button')" in html
    assert "button.type = 'button'" in html
    assert "removeAttribute('aria-sort')" in html
    assert (
        "setAttribute('aria-sort', direction === 'asc' ? 'ascending' : 'descending')"
        in html
    )
