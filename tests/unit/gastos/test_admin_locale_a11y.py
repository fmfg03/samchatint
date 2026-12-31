from datetime import date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from devnous.gastos.routes.admin_display import admin_date, admin_label
from devnous.gastos.routes.user_routes import _render_coi_expense_status_form


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime(2026, 8, 1, 4), "31/07/2026 22:00:00"),
        ("2026-08-01T04:00:00+00:00", "31/07/2026 22:00:00"),
        ("2026-07-31T23:00:00-05:00", "31/07/2026 22:00:00"),
        (date(2026, 8, 1), "01/08/2026"),
        ("2026-08", "08/2026"),
        (None, "-"),
        ("invalid", "-"),
    ],
)
def test_mexico_city_timestamp(value, expected):
    assert admin_date(value, timestamp=True) == expected


def test_accounting_calendar_date_keeps_original_day():
    assert admin_date("2026-08-01T00:00:00+00:00") == "01/08/2026"


def test_coi_audit_html_formats_instants_and_keeps_option_values():
    expense = SimpleNamespace(
        id=uuid4(), numero_referencia="O-123", coi_estado="contabilizado"
    )
    html = _render_coi_expense_status_form(
        expense, {"status_changed_at": "2026-08-01 03:00:00+00:00"}
    )
    assert "Clasificación: 31/07/2026 21:00:00" in html
    assert "Exportación: No registrado" in html
    assert "+00:00" not in html
    assert 'value="contabilizado" selected' in html


def test_admin_labels():
    assert admin_label("update_manual_poliza") == "Modificación de póliza manual"
    assert admin_label("dry_run") == "Simulación"
    assert admin_label("over_budget") == "Presupuesto excedido"
    assert admin_label("EN_REVISION") == "En revisión"
