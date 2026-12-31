from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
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


@pytest.mark.asyncio
async def test_payroll_without_payment_date_displays_period_end():
    from devnous.gastos.routes.user_routes import nomina_prenomina_view

    period = SimpleNamespace(
        id=uuid4(),
        fiscal_year=2026,
        period_no=1,
        period_type="monthly",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
        payment_date=None,
    )
    periods, runs = Mock(), Mock()
    periods.scalars.return_value.all.return_value = [period]
    runs.scalars.return_value.first.return_value = None
    html = await nomina_prenomina_view(
        SimpleNamespace(query_params={}),
        SimpleNamespace(execute=AsyncMock(side_effect=[periods, runs])),
        SimpleNamespace(rol="admin", nombre="Prueba", visible_tool_keys=set()),
    )
    assert 'aria-label="Período" name="period_id"' in html
    assert "pago 31/01/2026" in html


def test_payroll_calculation_date():
    from devnous.gastos.routes.admin_display import payroll_calculation_label

    assert (
        payroll_calculation_label("period:2026-1:2026-01-30")
        == "Período 2026-1 · cálculo 30/01/2026"
    )
