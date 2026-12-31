"""Accessible labels in the administrative forms, using synthetic data only."""

from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from devnous.gastos.routes import user_routes


class FormControls(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = []
        self.labels = set()
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in {"input", "select", "textarea", "button"}:
            self.fields.append(attributes)
        if tag == "label" and "for" in attributes:
            self.labels.add(attributes["for"])


def test_manual_policy_lines_use_visible_column_and_row_number():
    html = user_routes._render_manual_poliza_line_rows(
        [], rows=[{"concepto": "Prueba"}, {}]
    )
    fields = FormControls(html).fields
    assert [field.get("aria-label") for field in fields] == [
        f"{name}, partida {index}"
        for index in (1, 2)
        for name in (
            "Cuenta COI",
            "Cuenta del sistema",
            "Concepto",
            "Movimiento",
            "Debe",
            "Haber",
            "Quitar",
        )
    ]
    assert fields[3]["type"] == "text"


@pytest.mark.asyncio
async def test_new_report_associates_labels_and_defers_errors(monkeypatch):
    employee = SimpleNamespace(
        id=uuid4(), nombre="Prueba", correo="test@example.org", rol="empleado"
    )
    for name, result in (
        ("_resolve_active_beneficiary_empleado", employee),
        ("_active_beneficiary_empleados", [employee]),
        ("_resolve_petty_cash_benjamin_employee", None),
        ("_html_empleado_bank_account_options", '<option value="">Cuenta</option>'),
        ("fetch_active_tournaments_for_empleado", []),
    ):
        monkeypatch.setattr(user_routes, name, AsyncMock(return_value=result))
    html = await user_routes.crear_cuenta_de_gastos_form(
        request=SimpleNamespace(query_params={}),
        session=SimpleNamespace(),
        current_empleado=employee,
    )
    form = FormControls(html.split('id="form-crear-cuenta">')[1].split("</form>")[0])
    fields = {field.get("id"): field for field in form.fields}
    assert fields["tipo_cuenta"]["name"] == "tipo_cuenta"
    assert "tipo_cuenta" in form.labels
    for field in ("proveedor_cliente_id", "edicion_crear", "torneo_id_crear"):
        assert field in form.labels
        assert fields[field]["aria-required"] == "true"
        assert fields[field].get("aria-invalid") != "true"
    assert "required" in fields["proveedor_cliente_id"]
    assert fields["proveedor_cliente_id"]["aria-invalid"] == "false"
