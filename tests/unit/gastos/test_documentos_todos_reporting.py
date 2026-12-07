from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import MissingGreenlet

from devnous.gastos.routes import user_routes
from devnous.gastos.services import documento_service
from devnous.gastos.services.documento_semantics import (
    EMPLOYEE_REIMBURSEMENT_CONCEPT_PREFIX,
    effective_document_beneficiary_name,
)


def _doc(**overrides):
    values = {
        "id": uuid4(),
        "empleado_id": uuid4(),
        "tipo": "SOLICITUD",
        "numero_referencia": "S-26000123",
        "estado": "aprobado",
        "empleado": SimpleNamespace(nombre="Odilon Reportero"),
        "beneficiario_empleado": None,
        "beneficiario_empleado_id": None,
        "beneficiario_proveedor_cliente": None,
        "beneficiario_proveedor_cliente_id": None,
        "proveedor_cliente": None,
        "proveedor_cliente_id": None,
        "cuenta_gastos": None,
        "torneo": None,
        "fase": None,
        "concepto_pago": "Hospedaje regional",
        "referencia_pago": "RP-001",
        "referencia_operaciones": "456",
        "monto_solicitado": Decimal("1000.00"),
        "monto_total": Decimal("1160.00"),
        "currency": "MXN",
        "creado_en": datetime(2026, 7, 31, 12, 0, 0),
        "enviado_en": None,
        "aprobado_en": None,
        "pagado_en": None,
        "cuenta_gastos_id": None,
        "budget_concept_id": uuid4(),
        "cfdi_report_id": None,
        "cfdi_compartido_confirmado": False,
        "gastos": [],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_documentos_todos_reporting_values_for_provider_solicitud():
    documento = _doc(
        proveedor_cliente_id=uuid4(),
        proveedor_cliente=SimpleNamespace(nombre="Federal Express"),
    )

    row = user_routes._documentos_todos_reporting_row_values(
        documento, aprobador_nombre="Finanzas"
    )

    assert row["tipo_documento"] == "SOLICITUD"
    assert row["tipo_solicitud"] == "Terceros"
    assert row["solicitante"] == "Odilon Reportero"
    assert row["beneficiario"] == "Federal Express"
    assert row["proveedor"] == "Federal Express"
    assert row["concepto"] == "Hospedaje regional"
    assert row["referencia_pago"] == "RP-001"
    assert row["referencia_operaciones"] == "456"
    assert row["monto_solicitado"] == "$1,000.00"
    assert row["monto_total"] == "$1,160.00"
    assert row["currency"] == "MXN"
    assert row["situacion"] == "Abierta"
    assert row["aprobador"] == "Finanzas"


def test_budget_impact_uses_cfdi_subtotal_less_discount_when_assigned():
    row = user_routes._documentos_todos_reporting_row_values(
        _doc(
            cfdi_report_id=uuid4(),
            monto_solicitado=Decimal("1014.42"),
            monto_total=Decimal("1014.42"),
        ),
        cfdi_report=SimpleNamespace(
            subtotal=Decimal("1000.00"),
            descuento=Decimal("125.50"),
            total=Decimal("1014.42"),
        ),
    )
    assert row["monto_presupuestal_valor"] == Decimal("874.50")
    assert row["asignacion_presupuestal"] == "Asignado"


def test_cfdi_request_prorates_budget_even_before_shared_flag_is_backfilled():
    row = user_routes._documentos_todos_reporting_row_values(
        _doc(
            cfdi_report_id=uuid4(),
            cfdi_compartido_confirmado=False,
            monto_solicitado=Decimal("580.00"),
            monto_total=Decimal("580.00"),
        ),
        cfdi_report=SimpleNamespace(
            subtotal=Decimal("1000.00"),
            descuento=Decimal("0"),
            total=Decimal("1160.00"),
        ),
    )
    assert row["monto_presupuestal_valor"] == Decimal("500.00")


def test_unassigned_document_does_not_affect_budget():
    row = user_routes._documentos_todos_reporting_row_values(
        _doc(budget_concept_id=None, cfdi_report_id=uuid4()),
        cfdi_report=SimpleNamespace(subtotal=Decimal("1000.00"), descuento=Decimal("125.50"), total=Decimal("1014.42")),
    )
    assert row["monto_presupuestal_valor"] == Decimal("0")
    assert row["asignacion_presupuestal"] == "Sin asignar"


def test_nonimpact_document_states_do_not_affect_budget():
    for state in ("rechazado", "borrador", "control_presupuestal"):
        row = user_routes._documentos_todos_reporting_row_values(_doc(estado=state))
        assert row["monto_presupuestal_valor"] == Decimal("0")


def test_solicitud_request_amount_outranks_linked_expense_fiscal_total():
    linked_expense = SimpleNamespace(
        budget_concept_id=uuid4(),
        gasto_cantidad=Decimal("1160.00"),
        iva=Decimal("160.00"),
        hospedaje_impuesto_monto=0,
        propina_no_deducible=0,
        estado_gasto="activo",
        adjuntos=[],
    )
    row = user_routes._documentos_todos_reporting_row_values(
        _doc(
            tipo="SOLICITUD",
            budget_concept_id=uuid4(),
            monto_solicitado=Decimal("500.00"),
            monto_total=Decimal("1160.00"),
            gastos=[linked_expense],
        )
    )
    assert row["monto_presupuestal_valor"] == Decimal("500.00")
    assert row["asignacion_presupuestal"] == "Asignado"


def test_solicitud_expense_classification_does_not_replace_document_assignment():
    linked_expense = SimpleNamespace(
        budget_concept_id=uuid4(),
        gasto_cantidad=Decimal("1160.00"),
        iva=Decimal("160.00"),
        hospedaje_impuesto_monto=0,
        propina_no_deducible=0,
        estado_gasto="activo",
        adjuntos=[],
    )
    row = user_routes._documentos_todos_reporting_row_values(
        _doc(
            tipo="SOLICITUD",
            budget_concept_id=None,
            monto_solicitado=Decimal("500.00"),
            gastos=[linked_expense],
        )
    )
    assert row["monto_presupuestal_valor"] == Decimal("0")
    assert row["asignacion_presupuestal"] == "Sin asignar"


def test_derived_reimbursement_does_not_double_affect_budget():
    row = user_routes._documentos_todos_reporting_row_values(
        _doc(
            tipo="SOLICITUD",
            estado="aprobado",
            concepto_pago="Reembolso de saldo a favor - Informe IG-26001",
            budget_concept_id=uuid4(),
            monto_solicitado=Decimal("450.00"),
            monto_total=Decimal("450.00"),
        )
    )
    assert row["monto_presupuestal_valor"] == Decimal("0")
    assert row["asignacion_presupuestal"] == "Asignado"


def test_informe_budget_impact_sums_only_assigned_lines():
    assigned = SimpleNamespace(budget_concept_id=uuid4(), gasto_cantidad=Decimal("116"), iva=Decimal("16"), hospedaje_impuesto_monto=0, propina_no_deducible=0, estado_gasto="activo", adjuntos=[])
    unassigned = SimpleNamespace(budget_concept_id=None, gasto_cantidad=Decimal("232"), iva=Decimal("32"), hospedaje_impuesto_monto=0, propina_no_deducible=0, estado_gasto="activo", adjuntos=[])
    row = user_routes._documentos_todos_reporting_row_values(
        _doc(tipo="INFORME", budget_concept_id=None, gastos=[assigned, unassigned])
    )
    assert row["monto_presupuestal_valor"] == Decimal("100.00")
    assert row["asignacion_presupuestal"] == "Parcial"


def test_budget_impact_uses_request_amount_without_cfdi_and_never_negative():
    documento = _doc(monto_total=Decimal("1160.00"), monto_solicitado=Decimal("1000"))

    assert user_routes._document_budget_impact_amount(documento) == Decimal("1000.00")
    assert user_routes._document_budget_impact_amount(
        documento,
        SimpleNamespace(subtotal=Decimal("10"), descuento=Decimal("11")),
    ) == Decimal("0")


def test_budget_impact_applies_partida_lodging_tip_and_no_deductible_rules():
    concepto_id = uuid4()
    documento = _doc(
        tipo="INFORME",
        budget_concept_id=None,
        gastos=[
            SimpleNamespace(budget_concept_id=concepto_id, gasto_cantidad=116, iva=16, hospedaje_impuesto_monto=3,
                            propina_no_deducible=0, estado_gasto="activo", adjuntos=[]),
            SimpleNamespace(budget_concept_id=concepto_id, gasto_cantidad=58, iva=8, hospedaje_impuesto_monto=0,
                            propina_no_deducible=10, estado_gasto="activo", adjuntos=[]),
            SimpleNamespace(budget_concept_id=concepto_id, gasto_cantidad=75, iva=10, hospedaje_impuesto_monto=0,
                            propina_no_deducible=0, estado_gasto="activo",
                            adjuntos=[SimpleNamespace(activo=True, categoria="comprobante_no_deducible")]),
        ],
    )

    assert user_routes._document_budget_impact_amount(documento) == Decimal("228.00")


@pytest.mark.asyncio
async def test_budget_control_queue_renders_expense_with_attachment_without_lazy_load(
    monkeypatch,
):
    class LazyRelationship:
        def __init__(self, **values):
            self.__dict__.update(values)

        @property
        def gastos(self):
            if "_gastos" not in self.__dict__:
                raise MissingGreenlet("documento.gastos was not eagerly loaded")
            return self._gastos

        @property
        def adjuntos(self):
            if "_adjuntos" not in self.__dict__:
                raise MissingGreenlet("expense.adjuntos was not eagerly loaded")
            return self._adjuntos

    expense = LazyRelationship(
        estado_gasto="activo",
        gasto_cantidad=Decimal("116"),
        iva=Decimal("16"),
        hospedaje_impuesto_monto=0,
        propina_no_deducible=0,
    )
    documento = LazyRelationship(
        **vars(
            _doc(
                estado="control_presupuestal",
                monto_total=Decimal("116"),
                budget_concept_id=None,
            )
        )
    )

    class Result:
        def scalars(self):
            return self

        def unique(self):
            return self

        def all(self):
            return [documento]

    class Session:
        async def execute(self, query):
            paths = [str(option.path) for option in query._with_options]
            if any(
                "Documento.gastos" in path and "ExpenseReport.adjuntos" in path
                for path in paths
            ):
                documento._gastos = [expense]
                expense._adjuntos = [
                    SimpleNamespace(activo=True, categoria="comprobante_no_deducible")
                ]
            return Result()

    monkeypatch.setattr(user_routes, "_is_budget_control_user", lambda _actor: True)
    monkeypatch.setattr(
        user_routes, "_budget_concepts_for_document", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(user_routes, "render_top_navigation", lambda *_: "")
    monkeypatch.setattr(user_routes, "_gastos_workspace_nav_html", lambda *_: "")
    monkeypatch.setattr(user_routes, "_gastos_breadcrumb_html", lambda *_: "")
    monkeypatch.setattr(user_routes, "_render_workspace_hero", lambda **_: "")

    html = await user_routes.documentos_control_presupuestal(
        SimpleNamespace(query_params={}), Session(), SimpleNamespace(rol="superadmin")
    )

    assert "S-26000123" in html
    assert "Bandeja de Control Presupuestal" in html


@pytest.mark.asyncio
async def test_pending_approval_queue_renders_expense_with_attachment_without_lazy_load(
    monkeypatch,
):
    class LazyRelationship:
        def __init__(self, **values):
            self.__dict__.update(values)

        @property
        def gastos(self):
            if "_gastos" not in self.__dict__:
                raise MissingGreenlet("documento.gastos was not eagerly loaded")
            return self._gastos

        @property
        def adjuntos(self):
            if "_adjuntos" not in self.__dict__:
                raise MissingGreenlet("expense.adjuntos was not eagerly loaded")
            return self._adjuntos

    expense = LazyRelationship(
        estado_gasto="activo",
        gasto_cantidad=Decimal("116"),
        iva=Decimal("16"),
        hospedaje_impuesto_monto=0,
        propina_no_deducible=0,
    )
    documento = LazyRelationship(
        **vars(
            _doc(
                estado="enviado",
                monto_total=Decimal("116"),
                budget_concept_id=None,
            )
        )
    )

    class Result:
        def scalars(self):
            return self

        def unique(self):
            return self

        def all(self):
            return [documento]

    class Session:
        async def execute(self, query):
            paths = [str(option.path) for option in query._with_options]
            if any(
                "Documento.gastos" in path and "ExpenseReport.adjuntos" in path
                for path in paths
            ):
                documento._gastos = [expense]
                expense._adjuntos = [
                    SimpleNamespace(activo=True, categoria="comprobante_no_deducible")
                ]
            return Result()

    monkeypatch.setattr(
        user_routes, "provisional_policy_is_active", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        user_routes, "fetch_documento_aprobador_display_batch", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        user_routes, "actor_route_approver_document_ids",
        AsyncMock(return_value={documento.id}),
    )
    monkeypatch.setattr(user_routes, "render_top_navigation", lambda *_: "")
    monkeypatch.setattr(user_routes, "_gastos_workspace_nav_html", lambda *_: "")
    monkeypatch.setattr(user_routes, "_gastos_breadcrumb_html", lambda *_: "")
    monkeypatch.setattr(user_routes, "_render_workspace_hero", lambda **_: "")

    html = await user_routes.documentos_pendientes(
        SimpleNamespace(query_params={}),
        Session(),
        SimpleNamespace(id=uuid4(), rol="superadmin"),
    )

    assert "S-26000123" in html
    assert "Documentos Pendientes por Aprobar" in html


def test_consolidated_xlsx_includes_budget_impact_and_assignment_state():
    from openpyxl import load_workbook

    row = user_routes._documentos_todos_reporting_row_values(
        _doc(budget_concept_id=None),
        cfdi_report=SimpleNamespace(subtotal=Decimal("100"), descuento=Decimal("10")),
    )
    response = user_routes._documentos_reporting_xlsx_response(
        title="Todos los documentos", rows=[row], filename_prefix="documentos"
    )
    worksheet = load_workbook(BytesIO(response.body)).active

    assert worksheet["J1"].value == "Monto que afecta presupuesto"
    assert worksheet["J2"].value == 0
    assert worksheet["K2"].value == "Sin asignar"


def test_consolidated_xlsx_escapes_text_and_writes_amounts_as_currency_numbers():
    from openpyxl import load_workbook

    row = user_routes._documentos_todos_reporting_row_values(
        _doc(concepto_pago="=HYPERLINK(\"https://example.test\", \"Abrir\")")
    )
    response = user_routes._documentos_reporting_xlsx_response(
        title="Todos los documentos", rows=[row], filename_prefix="documentos"
    )
    worksheet = load_workbook(BytesIO(response.body)).active

    assert worksheet["G2"].value.startswith("'=")
    assert worksheet["I2"].value == 1160
    assert "MXN" in worksheet["I2"].number_format
    assert "MXN" in worksheet["J2"].number_format


def test_empty_history_xlsx_keeps_history_headers():
    from openpyxl import load_workbook

    response = user_routes._documentos_reporting_xlsx_response(
        title="Historial de aprobaciones",
        rows=[],
        filename_prefix="historial_aprobaciones",
        export_kind="historial_aprobaciones",
    )
    worksheet = load_workbook(BytesIO(response.body)).active

    assert worksheet["A1"].value == "Fecha"
    assert worksheet["B1"].value == "Acción"
    assert worksheet.cell(row=1, column=worksheet.max_column).value == "Comentario"


@pytest.mark.asyncio
async def test_bulk_zip_queries_all_documents_before_applying_export_limit(monkeypatch):
    query_documents = AsyncMock(return_value=[])
    monkeypatch.setattr(user_routes, "_query_documentos_todos_for_export", query_documents)

    await user_routes.documentos_todos_exportar_exceles_zip(
        None,
        object(),
        SimpleNamespace(),
        estado=["aprobado"],
        tipo=["SOLICITUD"],
        torneo=["Nacional"],
        concepto=["Hospedaje"],
        beneficiario=["Alicia"],
        empleado_nombre="Odilón",
        q="operaciones",
        situacion="abiertas",
    )

    assert query_documents.await_args.kwargs["limit"] is None


def test_documentos_todos_reporting_includes_torneo_and_fase():
    documento = _doc(
        torneo=SimpleNamespace(name="Nacional de Béisbol"),
        fase="Regional",
    )

    row = user_routes._documentos_todos_reporting_row_values(documento)

    assert row["torneo"] == "Nacional de Béisbol"
    assert row["fase"] == "Regional"


def test_reporting_routes_keep_filtered_xlsx_and_zip_exports_separate():
    source = open(user_routes.__file__, encoding="utf-8").read()
    todos_start = source.index("async def documentos_todos(")
    todos_end = source.index("async def _query_documentos_todos_for_export", todos_start)
    todos = source[todos_start:todos_end]
    export_start = source.index("async def documentos_todos_exportar_xlsx(")
    export_end = source.index('@router.get("/documentos/todos/exportar-exceles.zip"', export_start)
    export = source[export_start:export_end]

    assert 'name="torneo"' in todos
    assert 'name="concepto"' in todos
    assert 'name="beneficiario"' in todos
    assert 'Monto que afecta presupuesto' in todos
    assert "/documentos/todos/exportar.xlsx" in todos
    assert "urlencode(bulk_params, doseq=True)" in todos
    assert "limit=None" in export
    assert "_operations_reference_document_filter()" in source


def test_history_has_its_own_filtered_xlsx_export_and_budget_column():
    source = open(user_routes.__file__, encoding="utf-8").read()
    start = source.index("async def historial_aprobador(")
    end = source.index("def _documentos_todos_reporting_type", start)
    block = source[start:end]

    assert "/documentos/historial-aprobador/exportar.xlsx" in block
    assert 'Monto que afecta presupuesto' in block
    assert "_operations_reference_document_filter()" in block


def test_documentos_lists_eager_load_deferred_fase_before_rendering():
    with open(user_routes.__file__, encoding="utf-8") as source_file:
        source = source_file.read()
    for marker, next_marker in (
        ("async def documentos_pendientes(", '@router.post("/documentos/pendientes/accion-lote"'),
        ("async def documentos_todos(", '@router.get("/documentos/todos/exportar-exceles.zip"'),
    ):
        start = source.index(marker)
        end = source.index(next_marker, start)
        block = source[start:end]
        assert ".undefer(CuentaDeGastos.fase)" in block
        assert "undefer(Documento.fase)" in block


def test_documentos_todos_reporting_values_for_employee_beneficiary():
    documento = _doc(
        beneficiario_empleado_id=uuid4(),
        beneficiario_empleado=SimpleNamespace(nombre="Alicia Beneficiaria"),
        proveedor_cliente_id=uuid4(),
        proveedor_cliente=SimpleNamespace(nombre="Cuenta bancaria Alicia"),
    )

    row = user_routes._documentos_todos_reporting_row_values(documento)

    assert row["tipo_solicitud"] == "Personal / empleado"
    assert row["beneficiario"] == "Alicia Beneficiaria"
    assert row["proveedor"] == "Cuenta bancaria Alicia"


def test_effective_document_beneficiary_prefers_third_party_over_requester():
    documento = _doc(
        tipo="INFORME",
        beneficiario_proveedor_cliente_id=uuid4(),
        beneficiario_proveedor_cliente=SimpleNamespace(
            nombre="Mauricio Figueroa Moreno"
        ),
    )

    assert effective_document_beneficiary_name(documento) == "Mauricio Figueroa Moreno"
    assert user_routes._documentos_todos_reporting_row_values(documento)[
        "beneficiario"
    ] == "Mauricio Figueroa Moreno"


def test_effective_document_beneficiary_uses_account_third_party_before_requester():
    documento = _doc(
        tipo="INFORME",
        cuenta_gastos=SimpleNamespace(
            beneficiario_empleado=None,
            beneficiario_proveedor_cliente=SimpleNamespace(
                nombre="Mauricio Figueroa Moreno"
            ),
            empleado=SimpleNamespace(nombre="Alicia Edith Zuniga Salazar"),
        ),
    )

    assert effective_document_beneficiary_name(documento) == "Mauricio Figueroa Moreno"


def test_effective_document_beneficiary_prefers_account_party_over_legacy_bank_provider():
    documento = _doc(
        tipo="INFORME",
        proveedor_cliente=SimpleNamespace(nombre="Cuenta bancaria Alicia"),
        cuenta_gastos=SimpleNamespace(
            beneficiario_empleado=SimpleNamespace(nombre="Carlos Lozano"),
            beneficiario_proveedor_cliente=None,
            empleado=SimpleNamespace(nombre="Alicia Edith Zuniga Salazar"),
        ),
    )

    assert effective_document_beneficiary_name(documento) == "Carlos Lozano"


def test_approval_history_uses_effective_third_party_beneficiary():
    documento = _doc(
        tipo="INFORME",
        beneficiario_proveedor_cliente=SimpleNamespace(
            nombre="Mauricio Figueroa Moreno"
        ),
    )

    assert user_routes._approval_history_beneficiario(documento) == (
        "Mauricio Figueroa Moreno"
    )


def test_documentos_todos_reporting_values_for_employee_reimbursement():
    documento = _doc(
        cuenta_gastos_id=uuid4(),
        beneficiario_empleado_id=uuid4(),
        beneficiario_empleado=SimpleNamespace(nombre="Alicia Beneficiaria"),
        concepto_pago=f"{EMPLOYEE_REIMBURSEMENT_CONCEPT_PREFIX} I-26000001",
    )

    assert user_routes._documentos_todos_reporting_type(documento) == (
        "Reembolso empleado"
    )


def test_documentos_todos_reporting_values_for_informe():
    documento = _doc(tipo="INFORME", numero_referencia="I-26000001")

    row = user_routes._documentos_todos_reporting_row_values(documento)

    assert row["tipo_solicitud"] == "Informe de gastos"


def test_documentos_todos_reporting_situation_marks_closed_states():
    assert (
        user_routes._documentos_todos_reporting_situation(_doc(estado="pagado"))
        == "Cerrada"
    )
    assert (
        user_routes._documentos_todos_reporting_situation(_doc(estado="rechazado"))
        == "Cerrada"
    )
    assert (
        user_routes._documentos_todos_reporting_situation(_doc(estado="enviado"))
        == "Abierta"
    )


def test_documentos_todos_filter_form_preserves_q_field():
    source = "src/devnous/gastos/routes/user_routes.py"
    text = open(source, encoding="utf-8").read()

    assert 'name="q"' in text
    assert 'value="{escape(q_value)}"' in text
    assert 'name="situacion"' in text
    assert "Abiertas" in text
    assert "Cerradas" in text
    assert "Proveedor o gasto específico" in text
    assert "Concepto presupuestal" in text


def test_documentos_todos_text_search_includes_active_linked_expenses():
    from sqlalchemy.dialects import postgresql

    expression = user_routes._documento_gasto_concepto_matches("%hospedaje%")
    sql = str(expression.compile(dialect=postgresql.dialect()))
    assert sql.count("expense_reports.concepto ILIKE") == 3
    assert "expense_reports.documento_id" in sql
    assert "expense_reports.solicitud_documento_id" in sql
    assert "documentos.gasto_generado_id" in sql
    assert "expense_reports.estado_gasto !=" in sql


def test_documentos_todos_bulk_zip_href_is_built_from_filters():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def documentos_todos(")
    end = text.index("async def _query_documentos_todos_for_export", start)
    route = text[start:end]

    assert "bulk_params = {" in route
    assert '"estado": estado or []' in route
    assert '"tipo": tipo or []' in route
    assert '"empleado_nombre": (empleado_nombre or "").strip()' in route
    assert '"q": q_value' in route
    assert '"situacion": situacion_value' in route
    assert 'bulk_href = "/documentos/todos/exportar-exceles.zip"' in route
    assert "urlencode(bulk_params, doseq=True)" in route


def test_documentos_todos_has_workspace_navigation_context():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def documentos_todos(")
    end = text.index("async def _query_documentos_todos_for_export", start)
    route = text[start:end]

    assert 'render_top_navigation(current_empleado, "finanzas")' in route
    assert '_gastos_workspace_nav_html(current_empleado, "documentos")' in route
    assert "_gastos_breadcrumb_html([" in route
    assert '("Todos los documentos", None)' in route


def test_documentos_todos_summary_totals_follow_filtered_result_set():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def documentos_todos(")
    end = text.index("async def _query_documentos_todos_for_export", start)
    route = text[start:end]

    assert (
        "documents_amount_totals = _documentos_amount_totals_by_currency(documentos)"
        in route
    )
    assert "active_filter_count = sum(" in route
    assert "Monto filtrado" in route
    assert "_currency_totals_html(documents_amount_totals)" in route
    assert "Suma de los documentos visibles en esta vista." in route
    assert "selected_edition," in route
    assert "report_filters.created_from or report_filters.created_through" in route


def test_documentos_todos_rows_have_explicit_review_action():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def documentos_todos(")
    end = text.index("async def _query_documentos_todos_for_export", start)
    route = text[start:end]

    assert "<th>Acción</th>" in route
    assert "Revisar documento" in route
    assert 'next_url = quote("/documentos/todos")' in route
    assert 'href="/documentos/{documento.id}?next={next_url}"' in route


def test_proceso_contable_exposes_bulk_document_excel_downloads():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()

    assert 'style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px;"' in text
    assert "Descargar informes de gastos" in text
    assert "Descargar solicitudes de transferencia" in text
    assert "Descargar todo" in text
    assert "/documentos/todos/exportar-exceles.zip?tipo=INFORME&situacion=cerradas" in text
    assert "/documentos/todos/exportar-exceles.zip?tipo=SOLICITUD&situacion=cerradas" in text


def test_gastos_workspace_nav_shows_allowed_cross_links_and_active_page():
    empleado = SimpleNamespace(
        rol="empleado",
        visible_tool_keys={"gastos.informes", "gastos.solicitudes"},
    )

    html = user_routes._gastos_workspace_nav_html(empleado, "solicitudes")

    assert 'href="/informes-de-gastos"' in html
    assert "Informes de gastos" in html
    assert 'href="/gastos-terceros"' in html
    assert "Solicitudes de transferencia" in html
    assert 'href="/documentos/todos"' in html
    assert 'href="/beneficiarios/altas"' in html
    assert 'aria-current="page"' in html


def test_gastos_workspace_nav_filters_unauthorized_links():
    empleado = SimpleNamespace(
        rol="empleado",
        visible_tool_keys={"gastos.informes"},
    )

    html = user_routes._gastos_workspace_nav_html(empleado, "informes")

    assert 'href="/informes-de-gastos"' in html
    assert 'href="/gastos-terceros"' not in html
    assert 'href="/documentos/todos"' not in html
    assert 'href="/beneficiarios/altas"' not in html


def test_gastos_breadcrumb_html_escapes_labels_and_optional_links():
    html = user_routes._gastos_breadcrumb_html(
        [
            ("Informes <gastos>", "/informes-de-gastos?x=<bad>"),
            ("I-123", None),
        ]
    )

    assert 'aria-label="Ruta de navegación"' in html
    assert 'href="/informes-de-gastos?x=&lt;bad&gt;"' in html
    assert "Informes &lt;gastos&gt;" in html
    assert "<span>I-123</span>" in html
    assert "&rsaquo;" in html


def test_gastos_workspace_nav_is_rendered_on_primary_and_detail_pages():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()

    terceros = text[
        text.index("async def gastos_terceros(") :
        text.index(
            '@router.get("/gastos-terceros/solicitar-anticipo"',
            text.index("async def gastos_terceros("),
        )
    ]
    informes = text[
        text.index("async def cuentas_de_gastos_list(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/cancelar-borrador"',
            text.index("async def cuentas_de_gastos_list("),
        )
    ]
    informe_crear = text[
        text.index("async def crear_cuenta_de_gastos_form(") :
        text.index(
            '@router.post("/informes-de-gastos/crear")',
            text.index("async def crear_cuenta_de_gastos_form("),
        )
    ]
    gasto_nuevo = text[
        text.index("async def nuevo_gasto_form(") :
        text.index(
            '@router.post("/gastos/nuevo")',
            text.index("async def nuevo_gasto_form("),
        )
    ]
    gasto_detail = text[
        text.index("async def ver_gasto(") :
        text.index(
            '@router.post("/gastos/{gasto_id}/solicitar-cfdi")',
            text.index("async def ver_gasto("),
        )
    ]
    gasto_edit = text[
        text.index("async def editar_gasto_form(") :
        text.index(
            '@router.post("/gastos/{gasto_id}/editar")',
            text.index("async def editar_gasto_form("),
        )
    ]
    informe_detail = text[
        text.index("async def cuenta_de_gastos_detail(") :
        text.index(
            '@router.get("/informes-de-gastos/{cuenta_id}/editar"',
            text.index("async def cuenta_de_gastos_detail("),
        )
    ]
    documento_detail = text[
        text.index("async def ver_documento(") :
        text.index(
            '@router.get("/api/informes-de-gastos/activas"',
            text.index("async def ver_documento("),
        )
    ]
    documentos_todos = text[
        text.index("async def documentos_todos(") :
        text.index(
            "async def _query_documentos_todos_for_export",
            text.index("async def documentos_todos("),
        )
    ]
    mis_documentos = text[
        text.index("async def mis_documentos(") :
        text.index(
            '@router.get("/documentos/control-presupuestal"',
            text.index("async def mis_documentos("),
        )
    ]
    control_presupuestal = text[
        text.index("async def documentos_control_presupuestal(") :
        text.index(
            "async def _apply_control_presupuestal_assignment",
            text.index("async def documentos_control_presupuestal("),
        )
    ]
    solicitar_anticipo = text[
        text.index("async def solicitar_anticipo_form(") :
        text.index(
            '@router.post("/gastos-terceros/solicitar-anticipo")',
            text.index("async def solicitar_anticipo_form("),
        )
    ]
    beneficiarios = text[
        text.index("def _beneficiary_onboarding_page(") :
        text.index(
            '@router.get("/beneficiarios/altas/nueva"',
            text.index("def _beneficiary_onboarding_page("),
        )
    ]
    beneficiario_nuevo = text[
        text.index("async def beneficiary_onboarding_new_form(") :
        text.index(
            '@router.post("/beneficiarios/altas/nueva")',
            text.index("async def beneficiary_onboarding_new_form("),
        )
    ]
    informe_edit = text[
        text.index("async def editar_cuenta_de_gastos_form(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/editar")',
            text.index("async def editar_cuenta_de_gastos_form("),
        )
    ]
    informe_nueva_solicitud = text[
        text.index("async def nueva_solicitud_desde_cuenta_form(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/nueva-solicitud")',
            text.index("async def nueva_solicitud_desde_cuenta_form("),
        )
    ]
    informe_saldar = text[
        text.index("async def saldar_cuenta_form(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/saldar")',
            text.index("async def saldar_cuenta_form("),
        )
    ]
    informe_reembolso = text[
        text.index("async def ver_reembolso_cuenta(") :
        text.index(
            '@router.post(\n    "/informes-de-gastos/{cuenta_id}/reembolsos/{reembolso_id}/cancelar"',
            text.index("async def ver_reembolso_cuenta("),
        )
    ]

    assert '_gastos_workspace_nav_html(current_empleado, "solicitudes")' in terceros
    assert '_gastos_workspace_nav_html(current_empleado, "informes")' in informes
    assert '_gastos_workspace_nav_html(current_empleado, "informes")' in informe_crear
    assert '_gastos_workspace_nav_html(current_empleado, "informes")' in gasto_nuevo
    assert '_gastos_workspace_nav_html(current_empleado, "informes")' in gasto_detail
    assert '_gastos_workspace_nav_html(current_empleado, "informes")' in gasto_edit
    assert '_gastos_workspace_nav_html(current_empleado, "informes")' in informe_detail
    assert '_gastos_workspace_nav_html(current_empleado, "informes")' in informe_edit
    assert (
        '_gastos_workspace_nav_html(current_empleado, "informes")'
        in informe_nueva_solicitud
    )
    assert '_gastos_workspace_nav_html(current_empleado, "informes")' in informe_saldar
    assert (
        '_gastos_workspace_nav_html(current_empleado, "informes")'
        in informe_reembolso
    )
    assert '_gastos_workspace_nav_html(current_empleado, "documentos")' in documento_detail
    assert '_gastos_workspace_nav_html(current_empleado, "documentos")' in documentos_todos
    assert '_gastos_workspace_nav_html(current_empleado, "documentos")' in mis_documentos
    assert (
        '_gastos_workspace_nav_html(current_empleado, "documentos")'
        in control_presupuestal
    )
    assert (
        '_gastos_workspace_nav_html(current_empleado, "solicitudes")'
        in solicitar_anticipo
    )
    assert '_gastos_workspace_nav_html(current_empleado, "beneficiarios")' in beneficiarios
    assert (
        '_gastos_workspace_nav_html(current_empleado, "beneficiarios")'
        in beneficiario_nuevo
    )


def test_gastos_breadcrumbs_are_rendered_on_internal_pages():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()

    documento_detail = text[
        text.index("async def ver_documento(") :
        text.index(
            '@router.get("/api/informes-de-gastos/activas"',
            text.index("async def ver_documento("),
        )
    ]
    informe_detail = text[
        text.index("async def cuenta_de_gastos_detail(") :
        text.index(
            '@router.get("/informes-de-gastos/{cuenta_id}/editar"',
            text.index("async def cuenta_de_gastos_detail("),
        )
    ]
    informes = text[
        text.index("async def cuentas_de_gastos_list(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/cancelar-borrador"',
            text.index("async def cuentas_de_gastos_list("),
        )
    ]
    informe_crear = text[
        text.index("async def crear_cuenta_de_gastos_form(") :
        text.index(
            '@router.post("/informes-de-gastos/crear")',
            text.index("async def crear_cuenta_de_gastos_form("),
        )
    ]
    gasto_nuevo = text[
        text.index("async def nuevo_gasto_form(") :
        text.index(
            '@router.post("/gastos/nuevo")',
            text.index("async def nuevo_gasto_form("),
        )
    ]
    gasto_detail = text[
        text.index("async def ver_gasto(") :
        text.index(
            '@router.post("/gastos/{gasto_id}/solicitar-cfdi")',
            text.index("async def ver_gasto("),
        )
    ]
    gasto_edit = text[
        text.index("async def editar_gasto_form(") :
        text.index(
            '@router.post("/gastos/{gasto_id}/editar")',
            text.index("async def editar_gasto_form("),
        )
    ]
    informe_edit = text[
        text.index("async def editar_cuenta_de_gastos_form(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/editar")',
            text.index("async def editar_cuenta_de_gastos_form("),
        )
    ]
    informe_nueva_solicitud = text[
        text.index("async def nueva_solicitud_desde_cuenta_form(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/nueva-solicitud")',
            text.index("async def nueva_solicitud_desde_cuenta_form("),
        )
    ]
    informe_saldar = text[
        text.index("async def saldar_cuenta_form(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/saldar")',
            text.index("async def saldar_cuenta_form("),
        )
    ]
    informe_reembolso = text[
        text.index("async def ver_reembolso_cuenta(") :
        text.index(
            '@router.post(\n    "/informes-de-gastos/{cuenta_id}/reembolsos/{reembolso_id}/cancelar"',
            text.index("async def ver_reembolso_cuenta("),
        )
    ]
    beneficiario_nuevo = text[
        text.index("async def beneficiary_onboarding_new_form(") :
        text.index(
            '@router.post("/beneficiarios/altas/nueva")',
            text.index("async def beneficiary_onboarding_new_form("),
        )
    ]
    beneficiarios = text[
        text.index("def _beneficiary_onboarding_page(") :
        text.index(
            '@router.get("/beneficiarios/altas/nueva"',
            text.index("def _beneficiary_onboarding_page("),
        )
    ]
    mis_documentos = text[
        text.index("async def mis_documentos(") :
        text.index(
            '@router.get("/documentos/control-presupuestal"',
            text.index("async def mis_documentos("),
        )
    ]
    control_presupuestal = text[
        text.index("async def documentos_control_presupuestal(") :
        text.index(
            "async def _apply_control_presupuestal_assignment",
            text.index("async def documentos_control_presupuestal("),
        )
    ]
    solicitar_anticipo = text[
        text.index("async def solicitar_anticipo_form(") :
        text.index(
            '@router.post("/gastos-terceros/solicitar-anticipo")',
            text.index("async def solicitar_anticipo_form("),
        )
    ]
    terceros = text[
        text.index("async def gastos_terceros(") :
        text.index(
            '@router.get("/gastos-terceros/solicitar-anticipo"',
            text.index("async def gastos_terceros("),
        )
    ]

    assert '_gastos_breadcrumb_html([' in documento_detail
    assert '("Todos los documentos", "/documentos/todos")' in documento_detail
    assert "(documento.numero_referencia, None)" in documento_detail

    assert '_gastos_breadcrumb_html([' in informe_detail
    assert '(f"I-{cuenta.referencia_base}", None)' in informe_detail

    assert '_gastos_breadcrumb_html([' in informes
    assert '("Informes de gastos", None)' in informes

    assert '_gastos_breadcrumb_html([' in informe_crear
    assert '("Informes de gastos", "/informes-de-gastos")' in informe_crear
    assert '("Crear informe de gastos", None)' in informe_crear

    assert '_gastos_breadcrumb_html([' in gasto_nuevo
    assert '("Informes de gastos", "/informes-de-gastos")' in gasto_nuevo
    assert '("Registrar nuevo gasto", None)' in gasto_nuevo

    assert '_gastos_breadcrumb_html([' in gasto_detail
    assert '("Informes de gastos", "/informes-de-gastos")' in gasto_detail
    assert "(expense.numero_referencia, None)" in gasto_detail

    assert '_gastos_breadcrumb_html([' in gasto_edit
    assert '("Informes de gastos", "/informes-de-gastos")' in gasto_edit
    assert '(expense.numero_referencia, f"/gastos/{gasto_id}")' in gasto_edit
    assert '("Editar", None)' in gasto_edit

    assert '_gastos_breadcrumb_html([' in beneficiario_nuevo
    assert '("Alta de beneficiarios", "/beneficiarios/altas")' in beneficiario_nuevo
    assert '("Nueva alta", None)' in beneficiario_nuevo

    assert "_gastos_breadcrumb_html(breadcrumb_items)" in beneficiarios
    assert 'breadcrumb_items = [("Alta de beneficiarios", None)]' in beneficiarios
    assert '("Alta de beneficiarios", "/beneficiarios/altas")' in beneficiarios
    assert '("Autorización área", None)' in beneficiarios
    assert '("Palomita final", None)' in beneficiarios

    assert "_gastos_breadcrumb_html([" in mis_documentos
    assert '("Mis documentos", None)' in mis_documentos
    assert "Volver a informes de gastos" not in mis_documentos

    assert "_gastos_breadcrumb_html([" in control_presupuestal
    assert '("Control Presupuestal", None)' in control_presupuestal

    assert "_gastos_breadcrumb_html([" in solicitar_anticipo
    assert '("Solicitudes de transferencia", "/gastos-terceros")' in solicitar_anticipo
    assert '("Solicitar anticipo", None)' in solicitar_anticipo
    assert "Solicitud vinculada a informe de gastos" in solicitar_anticipo

    assert "_gastos_breadcrumb_html([" in terceros
    assert '("Solicitudes de transferencia", None)' in terceros

    for route_source, leaf in [
        (informe_edit, "Editar"),
        (informe_nueva_solicitud, "Nueva solicitud"),
        (informe_reembolso, "Liquidación"),
    ]:
        assert '_gastos_breadcrumb_html([' in route_source
        assert '("Informes de gastos", "/informes-de-gastos")' in route_source
        assert (
            '(f"I-{cuenta.referencia_base}", f"/informes-de-gastos/{cuenta.id}")'
            in route_source
        )
        assert f'("{leaf}", None)' in route_source

    assert '_gastos_breadcrumb_html([' in informe_saldar
    assert '("Informes de gastos", "/informes-de-gastos")' in informe_saldar
    assert (
        '(f"I-{cuenta.referencia_base}", f"/informes-de-gastos/{cuenta.id}")'
        in informe_saldar
    )
    assert "(direction_title, None)" in informe_saldar


def test_informe_document_visible_copy_has_clean_spanish_encoding():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    blocks = [
        text[
            text.index("async def ver_documento(") :
            text.index(
                '@router.get("/api/informes-de-gastos/activas"',
                text.index("async def ver_documento("),
            )
        ],
        text[
            text.index("async def cuenta_de_gastos_detail(") :
            text.index(
                '@router.get("/informes-de-gastos/{cuenta_id}/editar"',
                text.index("async def cuenta_de_gastos_detail("),
            )
        ],
        text[
            text.index("async def cancelar_informe_vacio_borrador(") :
            text.index(
                "def _can_quick_capture_expense",
                text.index("async def cancelar_informe_vacio_borrador("),
            )
        ],
        text[
            text.index("async def editar_cuenta_de_gastos_form(") :
            text.index(
                '@router.post("/informes-de-gastos/{cuenta_id}/editar")',
                text.index("async def editar_cuenta_de_gastos_form("),
            )
        ],
        text[
            text.index("async def editar_cuenta_de_gastos_submit(") :
            text.index(
                '@router.post("/api/informes-de-gastos/cfdi-autofill"',
                text.index("async def editar_cuenta_de_gastos_submit("),
            )
        ],
        text[
            text.index("async def cerrar_cuenta_de_gastos(") :
            text.index(
                "async def _ensure_reembolso_solicitud_for_approved_informe",
                text.index("async def cerrar_cuenta_de_gastos("),
            )
        ],
    ]
    scoped = "\n".join(blocks)

    for broken_text in [
        "aprobaci?n",
        "â€”",
        "descripcion la captura",
        "Cree una desde",
        "contacte a soporte",
    ]:
        assert broken_text not in scoped

    for corrected_text in [
        "aprobación",
        "descripción la captura",
        "contacta a soporte",
    ]:
        assert corrected_text in scoped


def test_accounting_cleanup_uses_clear_operational_label():
    admin_source = open(
        "src/devnous/gastos/routes/admin_routes.py", encoding="utf-8"
    ).read()
    user_source = open(
        "src/devnous/gastos/routes/user_routes.py", encoding="utf-8"
    ).read()
    nav_start = admin_source.index("def render_admin_navigation")
    nav_end = admin_source.index("def _render_admin_error_page", nav_start)
    coi_start = admin_source.index("async def gastos_sin_cuenta_contable")
    coi_end = admin_source.index(
        '@router.post("/admin/gastos/{gasto_id}/asignar-cuenta-contable"',
        coi_start,
    )
    admin_surface = admin_source[nav_start:nav_end] + admin_source[coi_start:coi_end]

    assert "Limpieza contable" in admin_surface
    assert "Pendientes de clasificación contable" in admin_surface
    assert "Guardar preparación COI" in admin_surface
    assert "Centro de Limpieza Contable" not in admin_surface
    assert "Pólizas COI" in user_source


def test_document_status_helper_uses_human_operational_labels():
    assert user_routes._documento_human_status("borrador") == (
        "Borrador",
        "Te falta enviarlo",
        "muted",
    )
    assert user_routes._documento_human_status("control_presupuestal") == (
        "Control presupuestal",
        "Pendiente de asignación presupuestal",
        "warn",
    )
    assert user_routes._documento_human_status("rechazado") == (
        "Rechazado",
        "Requiere corrección",
        "error",
    )
    assert user_routes._documento_human_status("aprobado") == (
        "Aprobado",
        "Listo para pago o siguiente paso",
        "warn",
    )
    assert user_routes._documento_human_status("pagado") == (
        "Pagado",
        "Pago registrado",
        "success",
    )


def test_action_labels_are_specific_for_reports_and_requests():
    request_doc = SimpleNamespace(id=uuid4(), tipo="SOLICITUD", estado="enviado")
    html = user_routes._solicitud_transferencia_list_actions_html(
        request_doc,
        SimpleNamespace(id=uuid4(), rol="empleado"),
    )
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()

    assert "Revisar solicitud" in html
    assert "Abrir informe" in source
    assert "Abrir gasto" in source
    assert "Abrir reembolso" in source
    assert ">Ver</a>" not in source[
        source.index("async def cuenta_de_gastos_detail(") :
        source.index(
            '@router.get("/informes-de-gastos/{cuenta_id}/editar"',
            source.index("async def cuenta_de_gastos_detail("),
        )
    ]


def test_informe_detail_uses_human_status_and_single_back_action():
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    detail = source[
        source.index("async def cuenta_de_gastos_detail(") :
        source.index(
            '@router.get("/informes-de-gastos/{cuenta_id}/editar"',
            source.index("async def cuenta_de_gastos_detail("),
        )
    ]
    solicitudes_section = detail[
        detail.index('solicitudes_section_rows += (') :
        detail.index(
            'nueva_solicitud_btn_html =',
            detail.index('solicitudes_section_rows += ('),
        )
    ]
    detail_actions = detail[
        detail.index('detail_actions_html = f"""') :
        detail.index(
            'detail_side_html = f"""',
            detail.index('detail_actions_html = f"""'),
        )
    ]

    assert "_documento_human_status_badge(d.estado)" in solicitudes_section
    assert "escape(d.estado or '-')" not in solicitudes_section
    assert "Revisar solicitud" in solicitudes_section
    assert '<th>Acción</th>' in detail
    assert '<th>Referencia Operaciones</th>' in detail
    assert 'colspan="8"' in detail
    assert (
        "Estas solicitudes son salidas de efectivo vinculadas al informe; "
        "afectan el saldo cuando Finanzas registra el pago."
    ) in detail
    assert "Crea una desde el botón anterior" not in detail
    assert "No hay solicitudes de transferencia vinculadas a este informe." in detail
    assert detail_actions.count('href="/informes-de-gastos"') == 1
    assert "Volver a mis informes" in detail_actions
    assert "Abrir informes de gastos" not in detail_actions


def test_devolucion_sobrantes_copy_is_used_for_positive_saldo_ctas():
    route_path = "src/devnous/gastos/routes/user_routes.py"
    source = open(route_path, encoding="utf-8").read()
    document_detail = source[
        source.index("async def ver_documento(") :
        source.index(
            '@router.get("/api/informes-de-gastos/activas"',
            source.index("async def ver_documento("),
        )
    ]
    informe_detail = source[
        source.index("async def cuenta_de_gastos_detail(") :
        source.index(
            '@router.get("/informes-de-gastos/{cuenta_id}/editar"',
            source.index("async def cuenta_de_gastos_detail("),
        )
    ]

    assert "_devolucion_sobrante_action_html(" in document_detail
    assert "_devolucion_sobrante_action_html(" in informe_detail
    assert "{devolver_sobrante_actions_html}" in informe_detail


def test_saldar_form_uses_devolucion_sobrantes_copy():
    route_path = "src/devnous/gastos/routes/user_routes.py"
    source = open(route_path, encoding="utf-8").read()
    saldar_form = source[
        source.index("async def saldar_cuenta_form(") :
        source.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/saldar")',
            source.index("async def saldar_cuenta_form("),
        )
    ]

    assert 'direction_title = "Devolución de Sobrantes"' in saldar_form
    assert "Registra el sobrante que el empleado devuelve a la empresa." in (
        saldar_form
    )
    assert "Comprobante de transferencia o depósito" in saldar_form
    assert "Adjunta el comprobante de transferencia o depósito" in saldar_form
    assert 'submit_label = (' in saldar_form
    assert "Registrar devolución de sobrantes" in saldar_form
    assert 'name="monto"' in saldar_form
    assert 'name="saldo_snapshot"' in saldar_form
    assert "No se permiten pagos parciales" not in saldar_form
    assert "Puedes devolver una parte" in saldar_form
    assert 'name="allow_partial"' in saldar_form
    assert "El reembolso liquida el saldo completo" in saldar_form


def test_saldar_submit_reports_devolucion_sobrantes_success():
    route_path = "src/devnous/gastos/routes/user_routes.py"
    source = open(route_path, encoding="utf-8").read()
    saldar_submit = source[
        source.index("async def saldar_cuenta_submit(") :
        source.index(
            '@router.get(\n    "/informes-de-gastos/{cuenta_id}/reembolsos/{reembolso_id}"',
            source.index("async def saldar_cuenta_submit("),
        )
    ]
    reembolso_detail = source[
        source.index("async def ver_reembolso_cuenta(") :
        source.index(
            '@router.post(\n    "/informes-de-gastos/{cuenta_id}/reembolsos/{reembolso_id}/cancelar"',
            source.index("async def ver_reembolso_cuenta("),
        )
    ]

    assert 'label = (' in saldar_submit
    assert 'if result.tipo == "reembolso"' in saldar_submit
    assert '"Devolución de Sobrantes"' in saldar_submit
    assert "Cuenta saldada" in saldar_submit
    assert "Devolución de Sobrantes" in reembolso_detail


def test_document_detail_expenses_table_exposes_edit_actions():
    source = "src/devnous/gastos/routes/user_routes.py"
    text = open(source, encoding="utf-8").read()
    start = text.index("# Build expenses table rows")
    end = text.index("# Build aprobaciones rows", start)
    expenses_table_flow = text[start:end]

    assert "is_finance_admin_for_expense_actions" in expenses_table_flow
    assert "can_edit_expense_from_document" in expenses_table_flow
    assert 'href="/gastos/{expense.id}/editar"' in expenses_table_flow
    assert "<th>Acciones</th>" in text
    assert 'colspan="9"' in text


def test_budget_control_is_named_operator_only_not_role_or_department():
    allowed = SimpleNamespace(
        id="e3d13040-2360-420f-98a1-516440ef63c3",
        nombre="Juan Pablo López Romero",
        correo="jlopez@plataformasports.com",
        rol="empleado",
        departamento="operaciones",
    )
    luis = SimpleNamespace(
        id=uuid4(),
        nombre="Luis Angel Orozco",
        correo="luis@example.com",
        rol="empleado",
        departamento="direccion",
    )
    denied_finance_role = SimpleNamespace(
        id=uuid4(),
        nombre="Odilon Trujillo Macedo",
        correo="odilon@example.com",
        rol="finanzas",
        departamento="contabilidad",
    )

    assert user_routes._is_budget_control_user(allowed) is True
    assert user_routes._is_budget_control_user(luis) is True
    assert user_routes._is_budget_control_user(denied_finance_role) is False


def test_control_presupuestal_selects_are_not_globally_required():
    source = "src/devnous/gastos/routes/user_routes.py"
    text = open(source, encoding="utf-8").read()
    start = text.index("async def documentos_control_presupuestal")
    end = text.index("async def _apply_control_presupuestal_assignment", start)
    control_view = text[start:end]

    assert "required=False" in control_view
    assert "Todos los documentos" in text[text.index("operaciones_section"):text.index("aprobaciones_section")]
    assert "Descripción" in control_view


def test_solicitudes_transferencia_header_filters_include_solicitante_and_action():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def gastos_terceros(")
    end = text.index('@router.get("/gastos-terceros/solicitar-anticipo"', start)
    route = text[start:end]

    assert 'data-solicitante="{solicitante_attr}"' in route
    assert 'data-accion="{accion_attr}"' in route
    assert 'id="terceros-search-solicitante"' in route
    assert 'id="terceros-search-accion"' in route
    assert 'placeholder="Ej. revisar solicitud, editar, cancelar..."' in route
    assert 'accion_attr_parts = ["revisar solicitud"]' in route
    assert "matchSolicitante" in route
    assert "matchAccion" in route


def test_solicitudes_transferencia_header_does_not_show_anticipo_cta():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def gastos_terceros(")
    end = text.index('@router.get("/gastos-terceros/solicitar-anticipo"', start)
    route = text[start:end]

    assert "Solicitud a terceros" in route
    assert "Solicitar Anticipo" not in route
    assert "/gastos-terceros/solicitar-anticipo" not in route


def test_informes_de_gastos_header_filters_include_solicitante_provider_and_action():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def cuentas_de_gastos_list(")
    end = text.index('@router.post("/informes-de-gastos/{cuenta_id}/cancelar-borrador"', start)
    route = text[start:end]

    assert 'class="informes-filter-bar"' in route
    assert 'data-solicitante="{solicitante_attr}"' in route
    assert 'data-proveedor="{proveedor_attr}"' in route
    assert 'data-accion="{accion_attr}"' in route
    assert 'placeholder="Ej. abrir informe, cerrar, cancelar..."' in route
    assert 'placeholder="Ej. ver, cerrar, cancelar..."' not in route
    assert 'accion_attr_parts = ["abrir informe"]' in route


def test_gastos_list_tables_use_consistent_spanish_copy():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    terceros = text[
        text.index("async def gastos_terceros(") :
        text.index(
            '@router.get("/gastos-terceros/solicitar-anticipo"',
            text.index("async def gastos_terceros("),
        )
    ]
    informes = text[
        text.index("async def cuentas_de_gastos_list(") :
        text.index(
            '@router.post("/informes-de-gastos/{cuenta_id}/cancelar-borrador"',
            text.index("async def cuentas_de_gastos_list("),
        )
    ]
    scoped = terceros + "\n" + informes

    for expected in [
        "Fecha de aprobación",
        "Monto solicitado",
        "Fecha de pago",
        "Por proveedor",
        "Por solicitante",
        "Por acción",
    ]:
        assert expected in scoped

    for legacy in [
        "Fecha de Aprobacion",
        "Monto Solicitado",
        "Fecha Pago",
        "Por Proveedor",
        "Por Solicitante",
        "Por Acción",
    ]:
        assert legacy not in scoped


def test_pendientes_pago_uses_human_status_and_explicit_payment_action():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def documentos_pendientes_pago(")
    end = text.index(
        '@router.get("/documentos/nueva-solicitud-terceros"',
        start,
    )
    route = text[start:end]

    assert "_documento_human_status_badge(documento.estado)" in route
    assert "<th>Acción</th>" in route
    assert "Revisar para pago" in route
    assert 'next_url = quote("/documentos/pendientes-pago")' in route
    assert "<td>{documento.estado}</td>" not in route
    assert "<strong>Detalle</strong>" not in route
    assert '_gastos_workspace_nav_html(current_empleado, "documentos")' in route
    assert "_gastos_breadcrumb_html([" in route
    assert '("Todos los documentos", "/documentos/todos")' in route
    assert '("Pagos pendientes", None)' in route
    assert 'href="/gastos-terceros"' in route
    assert "Solicitudes de transferencia" in route
    assert "Ver todos los documentos" in route


def test_informes_de_gastos_actions_are_spaced_not_inline_overlapped():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def cuentas_de_gastos_list(")
    end = text.index('@router.post("/informes-de-gastos/{cuenta_id}/cancelar-borrador"', start)
    route = text[start:end]

    assert 'style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;min-width:150px;"' in route
    assert 'style="display:inline-flex;margin:0;"' in route
    assert 'white-space:nowrap;' in route
    assert 'id="informes-search-solicitante"' in route
    assert 'id="informes-search-proveedor"' in route
    assert 'id="informes-search-accion"' in route
    assert "matchSolicitante" in route
    assert "matchProveedor" in route
    assert "matchAccion" in route


def test_informe_detail_new_solicitud_button_uses_creation_gate():
    text = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = text.index("async def cuenta_de_gastos_detail(")
    end = text.index(
        '@router.get("/informes-de-gastos/{cuenta_id}/editar"',
        start,
    )
    route = text[start:end]

    assert (
        "_can_create_solicitud_from_cuenta(cuenta, informe_doc, current_empleado)"
        in route
    )
    assert "if _can_manage_cuenta\n        else ''" not in route


def test_can_create_solicitud_from_cuenta_requires_open_draft_and_manager():
    empleado_id = uuid4()
    manager = SimpleNamespace(id=empleado_id, rol="finanzas")
    owner = SimpleNamespace(id=empleado_id, rol="empleado")
    other = SimpleNamespace(id=uuid4(), rol="empleado")
    open_cuenta = SimpleNamespace(
        id=uuid4(), empleado_id=empleado_id, estado="abierta"
    )
    closed_cuenta = SimpleNamespace(
        id=uuid4(), empleado_id=empleado_id, estado="cerrada"
    )
    draft_informe = SimpleNamespace(estado="borrador")
    rejected_informe = SimpleNamespace(estado="rechazado")

    assert user_routes._can_create_solicitud_from_cuenta(
        open_cuenta, draft_informe, owner
    )
    assert user_routes._can_create_solicitud_from_cuenta(
        open_cuenta, draft_informe, manager
    )
    assert not user_routes._can_create_solicitud_from_cuenta(
        open_cuenta, draft_informe, other
    )
    assert not user_routes._can_create_solicitud_from_cuenta(
        closed_cuenta, draft_informe, manager
    )
    assert not user_routes._can_create_solicitud_from_cuenta(
        open_cuenta, rejected_informe, manager
    )
    assert not user_routes._can_create_solicitud_from_cuenta(
        open_cuenta, None, manager
    )


def test_documentos_todos_is_available_to_active_authenticated_users() -> None:
    active_user = SimpleNamespace(id=uuid4(), activo=True, rol="empleado")
    inactive_user = SimpleNamespace(id=uuid4(), activo=False, rol="empleado")
    anonymousish_user = SimpleNamespace(id=None, activo=True, rol="empleado")

    assert user_routes._can_view_documentos_todos(active_user) is True
    assert user_routes._can_view_documentos_todos(inactive_user) is False
    assert user_routes._can_view_documentos_todos(anonymousish_user) is False


def test_alicia_operations_reference_observer_scope_is_applied_to_both_views(
) -> None:
    source = open(
        "src/devnous/gastos/routes/user_routes.py", encoding="utf-8"
    ).read()
    history_start = source.index("async def historial_aprobador")
    history_end = source.index(
        "def _documentos_todos_reporting_type", history_start
    )
    all_docs_start = source.index("async def documentos_todos")
    all_docs_end = source.index(
        "async def _query_documentos_todos_for_export", all_docs_start
    )
    export_start = all_docs_end
    export_end = source.index(
        '@router.get("/documentos/todos/exportar-exceles.zip"', export_start
    )

    for block in (
        source[history_start:history_end],
        source[all_docs_start:all_docs_end],
        source[export_start:export_end],
    ):
        assert "_is_alicia_operations_reference_observer" in block
        assert "_operations_reference_document_filter" in block


class _EmptyResult:
    def scalars(self):
        return self

    def all(self):
        return []


@pytest.mark.asyncio
async def test_alicia_operations_reference_observer_executes_read_only_queries(
    monkeypatch,
) -> None:
    """Exercise Alicia's runtime-only query branches, including ZIP scope."""
    alicia = SimpleNamespace(
        id="90701d00-5f0b-4b3d-b677-e491e53caf82",
        correo="azuniga@plataformasports.com",
        rol="operaciones",
        nombre="Alicia Zuniga",
        departamento="operaciones",
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=_EmptyResult()))

    monkeypatch.setattr(
        user_routes,
        "fetch_documento_aprobador_display_batch",
        AsyncMock(return_value={}),
    )

    history_html = await user_routes.historial_aprobador(
        None,
        session,
        alicia,
        torneo=None,
        concepto=None,
        beneficiario=None,
        tipo=None,
        estado=None,
    )
    todos_html = await user_routes.documentos_todos(
        None,
        session,
        alicia,
        empleado_nombre=None,
        q=None,
        situacion=None,
    )
    exported = await user_routes._query_documentos_todos_for_export(session, alicia)

    assert "Historial de aprobaciones" in history_html
    assert "Todos los Documentos" in todos_html
    assert exported == []
    assert session.execute.await_count == 3


def test_pending_approval_summary_shows_accumulated_amount() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def documentos_pendientes")
    end = source.index('@router.post("/documentos/pendientes/accion-lote")', start)
    block = source[start:end]

    assert "pending_amount_by_currency" in block
    assert "Monto acumulado" in block
    assert "pending_amount_display" in block


def test_pending_approval_excludes_only_actions_after_latest_send() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("already_actioned_by_current_user = exists().where(")
    end = source.index("filters = [Documento.estado == 'enviado'", start)
    block = source[start:end]

    assert 'Aprobacion.accion.in_(["aprobar", "rechazar"])' in block
    assert (
        "Aprobacion.fecha\n"
        "            >= func.coalesce(Documento.enviado_en, Documento.creado_en)"
        in block
    )


def test_pending_approval_page_has_workspace_navigation_context() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def documentos_pendientes")
    end = source.index('@router.post("/documentos/pendientes/accion-lote")', start)
    block = source[start:end]

    assert '_gastos_workspace_nav_html(current_empleado, "documentos")' in block
    assert "_gastos_breadcrumb_html([" in block
    assert '("Todos los documentos", "/documentos/todos")' in block
    assert '("Pendientes por aprobar", None)' in block


def test_historial_and_bulk_pending_actions_use_approver_visibility_gate() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    bulk_start = source.index("async def documentos_pendientes_accion_lote")
    bulk_end = source.index('@router.get("/documentos/historial-aprobador"', bulk_start)
    history_start = bulk_end
    history_end = source.index("# Build query based on role", history_start)

    assert "await _can_review_pending_approvals" in source[bulk_start:bulk_end]
    assert "await _can_review_pending_approvals" in source[history_start:history_end]


def test_approval_history_page_has_workspace_navigation_context() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def historial_aprobador")
    end = source.index("@router.get(\"/documentos/todos\"", start)
    block = source[start:end]

    assert '_gastos_workspace_nav_html(current_empleado, "documentos")' in block
    assert "_gastos_breadcrumb_html([" in block
    assert '("Todos los documentos", "/documentos/todos")' in block
    assert '("Pendientes por aprobar", "/documentos/pendientes")' in block
    assert '("Historial de aprobaciones", None)' in block


def test_sortable_table_helper_orders_clickable_columns() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("def _sortable_table_assets")
    end = source.index("def _approval_history_display_value", start)
    block = source[start:end]

    assert "table[data-sortable-table]" in block
    assert "th[data-sort-key]" in block
    assert "data-default-sort-index" in block
    assert "data-default-sort-dir" in block
    assert "header.cellIndex" in block
    assert "header.getAttribute('data-sort-dir') === 'asc' ? 'desc' : 'asc'" in block
    assert "row.hasAttribute('data-sort-ignore')" in block
    assert "type === 'number' || type === 'money' || type === 'date'" in block


def test_operational_reference_default_sort_key_is_numeric_descending() -> None:
    newer = SimpleNamespace(referencia_operaciones="100", creado_en=datetime(2026, 8, 2))
    older = SimpleNamespace(referencia_operaciones="99", creado_en=datetime(2026, 8, 3))
    missing = SimpleNamespace(referencia_operaciones=None, creado_en=datetime(2026, 8, 4))

    ordered = sorted(
        [missing, older, newer],
        key=lambda doc: user_routes._referencia_operaciones_default_sort_key(
            doc.referencia_operaciones,
            doc.creado_en,
        ),
    )

    assert [item.referencia_operaciones for item in ordered] == ["100", "99", None]


def test_operational_reference_views_are_sortable_by_default() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    pending = source[
        source.index("async def documentos_pendientes"):
        source.index('@router.post("/documentos/pendientes/accion-lote")')
    ]
    history = source[
        source.index("async def historial_aprobador"):
        source.index("@router.get(\"/documentos/todos\"")
    ]
    all_docs = source[
        source.index("async def documentos_todos"):
        source.index("async def _query_documentos_todos_for_export")
    ]
    informes = source[
        source.index("async def cuentas_de_gastos_list"):
        source.index('@router.post("/informes-de-gastos/{cuenta_id}/cancelar-borrador")')
    ]

    for block in (pending, history, all_docs, informes):
        assert "data-sortable-table" in block
        assert 'data-default-sort-dir="desc"' in block
        assert 'data-sort-key="referencia_operaciones"' in block
        assert 'data-sort-type="number"' in block
        assert "_sortable_table_assets()" in block


def test_approval_history_supports_multi_option_filters_after_visibility_scope() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def historial_aprobador")
    end = source.index("@router.get(\"/documentos/todos\"", start)
    block = source[start:end]
    gate_index = block.index("await _can_review_pending_approvals")
    filter_options_index = block.index("filter_options = {")

    assert "torneo: Optional[List[str]] = Query(None)" in block
    assert "concepto: Optional[List[str]] = Query(None)" in block
    assert "beneficiario: Optional[List[str]] = Query(None)" in block
    assert "tipo: Optional[List[str]] = Query(None)" in block
    assert "estado: Optional[List[str]] = Query(None)" in block
    assert gate_index < filter_options_index
    assert "selected_torneo = _approval_history_filter_values(torneo)" in block
    assert "selected_concepto = _approval_history_filter_values(concepto)" in block
    assert "selected_beneficiario = _approval_history_filter_values(beneficiario)" in block
    assert "selected_tipo = _approval_history_filter_values(tipo)" in block
    assert "selected_estado = _approval_history_filter_values(estado)" in block
    assert 'name="torneo" multiple' in block
    assert 'name="concepto" multiple' in block
    assert 'name="beneficiario" multiple' in block
    assert 'name="tipo" multiple' in block
    assert 'name="estado" multiple' in block
    assert "Aplicar filtros" in block
    assert "Limpiar filtros" in block
    assert "No hay aprobaciones con esos filtros." in block


def test_approval_history_loads_context_relations_for_filter_options() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def historial_aprobador")
    end = source.index("@router.get(\"/documentos/todos\"", start)
    block = source[start:end]

    assert "selectinload(Documento.beneficiario_empleado)" in block
    assert "selectinload(Documento.proveedor_cliente)" in block
    assert "selectinload(Documento.budget_concept)" in block
    assert "selectinload(Documento.torneo)" in block
    assert "selectinload(Documento.cuenta_gastos).undefer(CuentaDeGastos.fase)" in block
    assert "selectinload(Documento.cuenta_gastos).selectinload(CuentaDeGastos.torneo)" in block
    assert (
        "selectinload(Documento.cuenta_gastos).selectinload(CuentaDeGastos.beneficiario_empleado)"
        in block
    )
    assert (
        "selectinload(Documento.cuenta_gastos).selectinload(CuentaDeGastos.beneficiario_proveedor_cliente)"
        in block
    )
    assert "undefer(Documento.fase)" in block


def test_solicitud_terceros_creation_does_not_render_budget_concept_selector() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def _render_solicitud_terceros_form")
    end = source.index('@router.post("/documentos/nueva-solicitud-terceros")', start)
    block = source[start:end]

    assert "budget_concept_row_terceros = """ in block
    assert "CONCEPTO:" not in block
    assert "budget_concept_id_terceros" not in block


def test_solicitud_terceros_form_has_workspace_navigation_context() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def _render_solicitud_terceros_form")
    end = source.index('@router.post("/documentos/nueva-solicitud-terceros")', start)
    block = source[start:end]

    assert '_gastos_workspace_nav_html(current_empleado, "solicitudes")' in block
    assert "_gastos_breadcrumb_html([" in block
    assert '("Solicitudes de transferencia", "/gastos-terceros")' in block
    assert "(page_heading, None)" in block


def test_solicitud_terceros_create_and_edit_force_budget_control_assignment() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    create_start = source.index("async def crear_nueva_solicitud_terceros")
    edit_start = source.index("async def editar_solicitud_terceros_post")
    create_block = source[create_start:edit_start]
    edit_end = source.index('@router.post("/documentos/{documento_id}/adjuntos")', edit_start)
    edit_block = source[edit_start:edit_end]

    assert "budget_concept_id = None" in create_block
    assert "budget_concept_id = None" in edit_block


def test_operaciones_gasto_form_hides_budget_concept_selector() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def nuevo_gasto_form")
    end = source.index('@router.post("/gastos/nuevo")', start)
    block = source[start:end]

    assert "can_manage_budget_classification = False" in block
    assert 'style="display:none;" aria-hidden="true"' in block
    assert 'name="budget_concept_id_ignored"' in block
    assert 'name="budget_concept_id"' not in block


def test_operaciones_gasto_create_ignores_budget_concept_payload() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def crear_gasto(")
    end = source.index('@router.get("/gastos/carga-masiva-amex"', start)
    block = source[start:end]

    assert "budget_concept_id = None" in block
    assert "cuenta_contable_id = None" in block
    assert "resolve_budget_concept" not in block


def test_carga_masiva_amex_has_finance_breadcrumb_context() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    start = source.index("async def carga_masiva_amex_get")
    end = source.index('@router.post("/gastos/carga-masiva-amex")', start)
    block = source[start:end]

    assert 'render_top_navigation(current_empleado, "finanzas")' in block
    assert "_gastos_breadcrumb_html([" in block
    assert '("Finanzas", "/admin/gastos")' in block
    assert '("Carga AMEX", None)' in block


def test_operaciones_gasto_edit_hides_and_ignores_budget_concept() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    form_start = source.index("async def editar_gasto_form")
    post_start = source.index('@router.post("/gastos/{gasto_id}/editar")', form_start)
    form_block = source[form_start:post_start]
    post_end = source.index("@router.get(\"/informes-de-gastos", post_start)
    post_block = source[post_start:post_end]

    assert "can_manage_budget_classification = False" in form_block
    assert 'name="budget_concept_id_ignored"' in form_block
    assert 'name="budget_concept_id"' not in form_block
    assert "can_manage_budget_classification = False" in post_block


def test_informe_quick_capture_hides_and_ignores_budget_concept() -> None:
    source = open("src/devnous/gastos/routes/user_routes.py", encoding="utf-8").read()
    detail_start = source.index("async def cuenta_de_gastos_detail")
    detail_end = source.index('@router.get("/informes-de-gastos/{cuenta_id}/editar"', detail_start)
    detail_block = source[detail_start:detail_end]
    quick_start = source.index("async def crear_gasto_rapido_en_informe")
    quick_end = source.index('@router.post("/informes-de-gastos/{cuenta_id}/gastos/amex")', quick_start)
    quick_block = source[quick_start:quick_end]

    assert "can_manage_budget_classification = False" in detail_block
    assert 'quick_budget_name = "budget_concept_id_ignored"' in detail_block
    assert '"required" if quick_budget_concepts_filtered and can_manage_budget_classification else ""' in detail_block
    assert "resolve_budget_concept" not in quick_block
    assert "budget_concept = None" in quick_block


class _LazyAprobadorBomb:
    @property
    def aprobador(self):  # pragma: no cover - only exercised on regression
        raise AssertionError("aprobador relation must be resolved in batch")


class _FakeScalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def scalars(self):
        return _FakeScalars(self._rows)


class _SequenceSession:
    def __init__(self, *result_rows):
        self._result_rows = iter(result_rows)

    async def execute(self, _statement):
        return _FakeResult(next(self._result_rows))


def _alicia_operations_observer():
    return SimpleNamespace(
        id="90701d00-5f0b-4b3d-b677-e491e53caf82",
        correo="azuniga@plataformasports.com",
        rol="operaciones",
        nombre="Alicia Zuniga",
        departamento="operaciones",
    )


def _reporting_document():
    return _doc(
        cfdi_report_id=uuid4(),
        budget_concept_id=None,
        torneo=SimpleNamespace(name="Nacional"),
    )


@pytest.mark.asyncio
async def test_history_page_and_xlsx_export_cover_same_filtered_event(monkeypatch):
    documento = _reporting_document()
    aprobacion = SimpleNamespace(
        entidad_id=documento.id,
        fecha=datetime(2026, 9, 24, 10, 0, 0),
        accion="aprobar",
        comentario="Conforme",
        aprobador=SimpleNamespace(nombre="Odilón"),
    )
    cfdi = SimpleNamespace(
        id=documento.cfdi_report_id,
        subtotal=Decimal("100.00"),
        descuento=Decimal("10.00"),
    )
    filters = {"torneo": ["Nacional"], "concepto": None, "beneficiario": None,
               "tipo": None, "estado": None}

    page = await user_routes.historial_aprobador(
        None, _SequenceSession([aprobacion], [documento], [cfdi]),
        _alicia_operations_observer(), **filters
    )
    assert "Descargar Excel filtrado" in page
    assert "Monto que afecta presupuesto" in page
    assert "torneo=Nacional" in page

    response = await user_routes.historial_aprobador_exportar_xlsx(
        None, _SequenceSession([aprobacion], [documento], [cfdi]),
        _alicia_operations_observer(), **filters
    )
    from openpyxl import load_workbook

    worksheet = load_workbook(BytesIO(response.body)).active
    assert worksheet["A1"].value == "Fecha"
    assert worksheet["B2"].value == "Aprobado"
    assert worksheet["L2"].value == 0
    assert worksheet["M2"].value == "Sin asignar"


@pytest.mark.asyncio
async def test_todos_page_and_xlsx_export_share_authorized_filter_values(monkeypatch):
    documento = _reporting_document()
    cfdi = SimpleNamespace(
        id=documento.cfdi_report_id,
        subtotal=Decimal("100.00"),
        descuento=Decimal("10.00"),
    )
    monkeypatch.setattr(
        user_routes,
        "fetch_documento_aprobador_display_batch",
        AsyncMock(return_value={}),
    )
    filters = {
        "estado": ["aprobado"], "tipo": ["SOLICITUD"],
        "torneo": ["Nacional"], "concepto": None, "beneficiario": None,
        "empleado_nombre": None, "q": None, "situacion": None,
    }
    page = await user_routes.documentos_todos(
        None, _SequenceSession([documento], [cfdi]),
        _alicia_operations_observer(), **filters
    )
    assert "Descargar Excel filtrado" in page
    assert "estado=aprobado" in page
    assert "torneo=Nacional" in page

    response = await user_routes.documentos_todos_exportar_xlsx(
        None, _SequenceSession([documento], [cfdi]),
        _alicia_operations_observer(), **filters
    )
    from openpyxl import load_workbook

    worksheet = load_workbook(BytesIO(response.body)).active
    assert worksheet["J2"].value == 0
    assert worksheet["K2"].value == "Sin asignar"


class _FakeAprobadorSession:
    def __init__(self, employee):
        self._employee = employee
        self.calls = 0

    async def execute(self, _statement):
        self.calls += 1
        if self.calls == 1:
            return _FakeResult([])
        return _FakeResult([self._employee])


async def test_fetch_documento_aprobador_display_batch_does_not_lazy_load_subject_approver(
    monkeypatch,
):
    monkeypatch.setattr(
        "devnous.gastos.services.project_authorization_service.provisional_policy_is_active",
        AsyncMock(return_value=False),
    )
    empleado_id = uuid4()
    documento = _doc(
        empleado_id=empleado_id,
        empleado=_LazyAprobadorBomb(),
        beneficiario_empleado_id=None,
        beneficiario_empleado=None,
    )
    session = _FakeAprobadorSession(
        SimpleNamespace(
            id=empleado_id,
            aprobador=SimpleNamespace(nombre="Odilon Aprobador"),
        )
    )

    display = await documento_service.fetch_documento_aprobador_display_batch(
        session, [documento]
    )

    assert display[documento.id] == "Odilon Aprobador"
    assert session.calls == 2


def test_panel_exposes_accounting_operations_outside_configuration_gate():
    source = open(
        "src/devnous/gastos/routes/user_routes.py", encoding="utf-8"
    ).read()
    panel_start = source.index("async def panel(")
    panel_end = source.index("async def mis_gastos(", panel_start)
    panel = source[panel_start:panel_end]
    accounting_start = panel.index("operacion_contable_cards =")
    configuration_start = panel.index("configuracion_cards =")
    accounting = panel[accounting_start:configuration_start]

    assert "_is_configuration_panel_user" not in accounting
    assert "<h2>Operación contable</h2>" in accounting
    assert "Vista contable" in accounting
    assert '("admin.contabilidad", "/admin/contabilidad/coi", "Vista contable"' in accounting
    assert '"/admin/contabilidad/coi"' in accounting
    assert "Revisa pólizas COI y el detalle de sus cuentas." in accounting
    assert "Emparejar CFDIs y gastos" in accounting
    assert "empleado y proyecto operativo" in accounting
    assert "Carga masiva CFDI" in accounting
    assert "CSV por UUID para alimentar la revisión de matching" in accounting
    assert '"admin.gastos.amex", amex_entry_destination, "AMEX"' in accounting
    assert "Carga el estado, revisa CFDI y prepara la póliza de la tarjeta." in accounting
    assert "Limpieza contable" in accounting
    assert '"configuracion.control_accesos"' not in accounting
    assert "{operacion_contable_section}" in panel


def test_accounting_operations_keep_finance_role_access_without_configuration_access():
    from devnous.gastos.services.access_control_service import ACCESS_TOOLS

    tools = {tool.key: tool for tool in ACCESS_TOOLS}
    for key in (
        "admin.gastos.dashboard",
        "admin.gastos.cfdi_matching",
        "admin.gastos.cfdi_carga",
        "admin.gastos.amex",
        "admin.gastos.limpieza",
        "admin.contabilidad",
    ):
        assert "finanzas" in tools[key].default_roles

    assert "finanzas" not in tools["configuracion.control_accesos"].default_roles
    assert "finanzas" not in tools["configuracion.estrategias_autorizacion"].default_roles


def test_accounting_operations_matching_and_coi_render_contracts_are_explicit():
    admin_source = open(
        "src/devnous/gastos/routes/admin_routes.py", encoding="utf-8"
    ).read()
    matching_start = admin_source.index("async def cfdi_matching_control_room")
    matching_end = admin_source.index(
        "@router.get(\"/admin/gastos/sin-cuenta-contable\"", matching_start
    )
    matching = admin_source[matching_start:matching_end]
    cleanup_start = admin_source.index("async def gastos_sin_cuenta_contable")
    cleanup_end = admin_source.index(
        "@router.post(\"/admin/gastos/{gasto_id}/cleanup-contable\")"
    )
    cleanup = admin_source[cleanup_start:cleanup_end]

    assert "<th>Proyecto / origen</th>" in matching
    assert "resolve_project_name(expense.proyecto or \"\", tournament_map)" in matching
    assert "tournament_map = {" in matching
    assert "for tournament in matching_tournaments" in matching
    assert "no crea pólizas ni asigna proyectos automáticamente" in matching
    assert "Importar CFDIs CSV" in matching
    assert "safe_build_cleanup_preview(session, gasto)" in cleanup
    assert "cleanup_states[gasto.id] = await build_cleanup_preview(" not in cleanup


def _report_line(documento, **overrides):
    values = {
        "id": uuid4(),
        "documento_id": None,
        "informe_documento_id": documento.id,
        "cuenta_gastos_id": documento.cuenta_gastos_id,
        "budget_concept_id": uuid4(),
        "gasto_cantidad": Decimal("116"),
        "iva": Decimal("16"),
        "hospedaje_impuesto_monto": 0,
        "propina_no_deducible": 0,
        "estado_gasto": "activo",
        "adjuntos": [],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_report_lines_batch_preserves_explicit_ownership_and_legacy_accounts():
    informe = _doc(tipo="INFORME", cuenta_gastos_id=uuid4(), gastos=[])
    other = _doc(tipo="INFORME", cuenta_gastos_id=informe.cuenta_gastos_id)
    explicit = _report_line(informe)
    direct = _report_line(informe, documento_id=informe.id, informe_documento_id=None)
    legacy = _report_line(informe, informe_documento_id=None)
    conflict = _report_line(other, documento_id=informe.id)
    cancelled = _report_line(informe, estado_gasto="cancelado")
    unrelated = _report_line(_doc(tipo="INFORME", cuenta_gastos_id=uuid4()))
    session = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                _FakeResult(
                    [
                        explicit,
                        direct,
                        direct,
                        legacy,
                        conflict,
                        cancelled,
                        unrelated,
                    ]
                ),
                _FakeResult([(legacy.id, informe.id), (unrelated.id, None)]),
            ]
        )
    )

    loaded = await user_routes._document_informe_expenses_by_id(
        session, [informe, other, _doc()]
    )

    assert [e.id for e in loaded[informe.id]] == [explicit.id, direct.id, legacy.id]
    assert [e.id for e in loaded[other.id]] == [conflict.id]
    assert informe.gastos == []
    assert session.execute.await_count == 2
    statement = session.execute.call_args_list[0].args[0]
    assert any("ExpenseReport.adjuntos" in str(o.path) for o in statement._with_options)
    assert any(
        "ExpenseReport.cfdi_report" in str(o.path) for o in statement._with_options
    )
    assert "informe_documento_id IS NULL" in str(statement)
    assert "estado_gasto !=" in str(statement)


@pytest.mark.asyncio
async def test_report_lines_batch_skips_query_without_informes():
    session = SimpleNamespace(execute=AsyncMock())
    assert await user_routes._document_informe_expenses_by_id(session, [_doc()]) == {}
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_linked_informe_lines_drive_todos_and_history_html_and_xlsx(monkeypatch):
    informe = _doc(tipo="INFORME", budget_concept_id=None, gastos=[])
    assigned = _report_line(
        informe,
        iva=None,
        gasto_cantidad=126,
        propina_no_deducible=10,
        cfdi_report=SimpleNamespace(subtotal=100, descuento=0, total=116),
    )
    unassigned = _report_line(
        informe, budget_concept_id=None, gasto_cantidad=232, iva=32
    )
    approval = SimpleNamespace(
        entidad_id=informe.id,
        fecha=datetime(2026, 9, 24),
        accion="aprobar",
        comentario="Conforme",
        aprobador=SimpleNamespace(nombre="Odilón"),
    )
    monkeypatch.setattr(
        user_routes,
        "fetch_documento_aprobador_display_batch",
        AsyncMock(return_value={}),
    )
    actor = _alicia_operations_observer()
    filters = {
        "torneo": None,
        "concepto": None,
        "beneficiario": None,
        "tipo": None,
        "estado": None,
    }
    all_filters = dict(filters, empleado_nombre=None, q=None, situacion=None)
    lines = [assigned, unassigned]

    page = await user_routes.documentos_todos(
        None, _SequenceSession([informe], lines), actor, **all_filters
    )
    history = await user_routes.historial_aprobador(
        None, _SequenceSession([approval], [informe], lines), actor, **filters
    )
    assert "$110.00" in page
    assert "Parcial" in page
    assert "$110.00" in history
    assert "Parcial" in history

    from openpyxl import load_workbook

    todos_response = await user_routes.documentos_todos_exportar_xlsx(
        None, _SequenceSession([informe], lines), actor, **all_filters
    )
    history_response = await user_routes.historial_aprobador_exportar_xlsx(
        None, _SequenceSession([approval], [informe], lines), actor, **filters
    )
    todos_sheet = load_workbook(BytesIO(todos_response.body)).active
    history_sheet = load_workbook(BytesIO(history_response.body)).active
    assert todos_sheet["J2"].value == 110
    assert todos_sheet["K2"].value == "Parcial"
    assert history_sheet["L2"].value == 110
    assert history_sheet["M2"].value == "Parcial"
    assert informe.gastos == []


@pytest.mark.parametrize(
    "categories, expected",
    [
        (None, "—"),
        ([], "—"),
        ("Libre", "—"),
        ([" Libre ", "Femenil", "Libre", "", None], "Libre, Femenil"),
    ],
)
def test_reporting_category_uses_recorded_values_only(categories, expected):
    documento = _doc(
        categorias=categories, torneo=SimpleNamespace(categorias=["No asignada"])
    )
    assert user_routes._document_reporting_categories(documento) == expected


def test_reporting_partidas_follow_canonical_assignment_owner():
    doc_concept = SimpleNamespace(concept_name="Partida documento", concept_key="doc")
    line_concept = SimpleNamespace(concept_name="Hospedaje", concept_key="hotel")
    line_id = uuid4()
    line = SimpleNamespace(
        budget_concept_id=line_id, budget_concept=line_concept, estado_gasto="activo"
    )
    cancelled = SimpleNamespace(
        budget_concept_id=uuid4(),
        estado_gasto="cancelado",
        budget_concept=SimpleNamespace(concept_name="Cancelada"),
    )
    unassigned = SimpleNamespace(budget_concept_id=None, estado_gasto="activo")
    documento = _doc(budget_concept=doc_concept, gastos=[line, cancelled])
    assert (
        user_routes._document_reporting_budget_items(documento) == "Partida documento"
    )
    documento.tipo = "INFORME"
    assert user_routes._document_reporting_budget_items(documento) == "Hospedaje"
    assert (
        user_routes._document_reporting_budget_items(
            documento, expenses=[line, line, cancelled, unassigned]
        )
        == "Hospedaje"
    )
    assert (
        user_routes._document_reporting_budget_items(documento, expenses=[])
        == "Sin partida"
    )
    assert (
        user_routes._document_reporting_budget_items(documento, expenses=[cancelled])
        == "Sin partida"
    )


def test_reporting_partidas_preserve_identity_when_label_is_unavailable():
    concept_id = uuid4()
    documento = _doc(budget_concept_id=concept_id, budget_concept=None)
    assert user_routes._document_reporting_budget_items(documento) == str(concept_id)
    documento.budget_concept = SimpleNamespace(concept_name=None, concept_key="hotel")
    assert user_routes._document_reporting_budget_items(documento) == "hotel"


@pytest.mark.asyncio
@pytest.mark.parametrize("report", [False, True])
async def test_reporting_fields_match_html_and_xlsx_without_duplicate_rows(
    monkeypatch, report
):
    from html.parser import HTMLParser
    from openpyxl import load_workbook

    class TableParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows = []
            self.cell = None
            self.row = None

        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self.row = []
            if tag in ("th", "td"):
                self.cell = ""

        def handle_data(self, data):
            if self.cell is not None:
                self.cell += data

        def handle_endtag(self, tag):
            if tag in ("th", "td") and self.cell is not None:
                self.row.append(self.cell.strip())
                self.cell = None
            if tag == "tr" and self.row is not None:
                self.rows.append(self.row)
                self.row = None

    documento = _doc(
        tipo="INFORME" if report else "SOLICITUD",
        categorias=["Libre", "<Juvenil>"],
        budget_concept=SimpleNamespace(concept_name="Partida documento"),
        torneo=SimpleNamespace(name="Nacional"),
    )
    hotel = _report_line(
        documento, budget_concept=SimpleNamespace(concept_name="Hospedaje")
    )
    transport = _report_line(
        documento, budget_concept=SimpleNamespace(concept_name="Transporte")
    )
    duplicate = _report_line(
        documento,
        budget_concept_id=hotel.budget_concept_id,
        budget_concept=hotel.budget_concept,
    )
    cancelled = _report_line(
        documento,
        estado_gasto="cancelado",
        budget_concept=SimpleNamespace(concept_name="Oculta"),
    )
    lines = [hotel, transport, duplicate, cancelled]
    expected_partidas = "Hospedaje; Transporte" if report else "Partida documento"
    approval = SimpleNamespace(
        entidad_id=documento.id,
        fecha=datetime(2026, 10, 2),
        accion="aprobar",
        comentario="QA sintético",
        aprobador=SimpleNamespace(nombre="Aprobador QA"),
    )
    monkeypatch.setattr(
        user_routes,
        "fetch_documento_aprobador_display_batch",
        AsyncMock(return_value={}),
    )
    actor = _alicia_operations_observer()
    filters = dict(
        torneo=["Nacional"],
        concepto=None,
        beneficiario=None,
        tipo=[documento.tipo],
        estado=["aprobado"],
    )
    for history in (False, True):
        results = [[approval], [documento]] if history else [[documento]]
        if report:
            results.append(lines)
        kwargs = (
            filters
            if history
            else dict(filters, empleado_nombre=None, q=None, situacion=None)
        )
        page_route = (
            user_routes.historial_aprobador if history else user_routes.documentos_todos
        )
        export_route = (
            user_routes.historial_aprobador_exportar_xlsx
            if history
            else user_routes.documentos_todos_exportar_xlsx
        )
        from starlette.datastructures import QueryParams

        request = SimpleNamespace(
            query_params=QueryParams(
                "torneo=Nacional&estado=aprobado&tipo=" + documento.tipo
            )
        )
        page = await page_route(request, _SequenceSession(*results), actor, **kwargs)
        parsed = TableParser()
        parsed.feed(page)
        assert len(parsed.rows) == 2  # One document/event, however many assignments.
        headers, row = parsed.rows
        assert len(headers) == len(row)
        assert row[headers.index("Categoría")] == "Libre, <Juvenil>"
        assert row[headers.index("Partida Presupuestal")] == (
            "Varias partidas · 2" if report else expected_partidas
        )
        assert "&lt;Juvenil&gt;" in page
        assert 'name="categoria"' not in page
        assert 'name="partida"' not in page
        assert "torneo=Nacional" in page and "estado=aprobado" in page
        response = await export_route(None, _SequenceSession(*results), actor, **kwargs)
        sheet = load_workbook(BytesIO(response.body)).active
        assert sheet.max_row == 2
        exported = dict(zip([c.value for c in sheet[1]], [c.value for c in sheet[2]]))
        assert exported["Categoría"] == "Libre, <Juvenil>"
        assert exported["Partida Presupuestal"] == expected_partidas
        assert exported["Monto total"] == 1160


def test_reporting_fields_are_safe_spreadsheet_text():
    from openpyxl import load_workbook

    row = user_routes._documentos_todos_reporting_row_values(
        _doc(categorias=["=1+1"], budget_concept=SimpleNamespace(concept_name="=2+2"))
    )
    response = user_routes._documentos_reporting_xlsx_response(
        title="QA", rows=[row], filename_prefix="qa"
    )
    sheet = load_workbook(BytesIO(response.body)).active
    values = dict(zip([c.value for c in sheet[1]], [c.value for c in sheet[2]]))
    assert values["Categoría"] == "'=1+1"
    assert values["Partida Presupuestal"] == "'=2+2"


@pytest.mark.parametrize("count", [0, 1, 2, 100])
def test_reporting_budget_item_html_is_compact_and_accessible(count):
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    document = _doc(tipo="INFORME", numero_referencia="QA-<1>")
    lines = [
        _report_line(
            document, budget_concept=SimpleNamespace(concept_name=f"Partida <{i}>")
        )
        for i in range(count)
    ]
    return_url = "/documentos/historial-aprobador?torneo=Proyecto+QA&estado=aprobado"
    html = user_routes._document_reporting_budget_items_html(
        document, expenses=lines, return_url=return_url, can_view_detail=True
    )
    if count == 0:
        assert html == "Sin partida"
    elif count == 1:
        assert html == "Partida &lt;0&gt;"
        assert "<a" not in html
    else:
        assert f"Varias partidas · {count}" in html
        assert "aria-label=" in html and "QA-&lt;1&gt;" in html
        assert "Partida &lt;" not in html
        assert len(html) < 400
        href = unescape(html.split('href="')[1].split('"')[0])
        url = urlsplit(href)
        assert url.path == f"/documentos/{document.id}"
        assert url.fragment == "gastos-asociados"
        assert parse_qs(url.query)["next"] == [return_url]
    exported = user_routes._document_reporting_budget_items(document, expenses=lines)
    if count:
        assert exported.count("Partida <") == count
    else:
        assert exported == "Sin partida"


def test_reporting_partidas_count_identities_not_duplicate_labels():
    document = _doc(tipo="INFORME")
    first = _report_line(
        document, budget_concept=SimpleNamespace(concept_name="Mismo nombre")
    )
    second = _report_line(
        document, budget_concept=SimpleNamespace(concept_name="Mismo nombre")
    )
    html = user_routes._document_reporting_budget_items_html(
        document, expenses=[first, first, second]
    )
    assert "Varias partidas · 2" in html


def test_reporting_detail_uses_same_report_ownership_and_existing_section():
    source = user_routes.__file__
    from pathlib import Path

    detail = Path(source).read_text().split("async def ver_documento(", 1)[1]
    assert 'id="gastos-asociados"' in detail
    assert "await _document_informe_expenses_by_id(session, [documento])" in detail


@pytest.mark.asyncio
async def test_legacy_report_owner_resolution_executes_sql_without_scope_reassignment():
    from sqlalchemy import (
        Column,
        DateTime,
        MetaData,
        String,
        Table,
        Uuid,
        create_engine,
    )

    account = uuid4()
    old = _doc(tipo="INFORME", cuenta_gastos_id=account, creado_en=datetime(2026, 1, 1))
    newer = _doc(
        tipo="INFORME", cuenta_gastos_id=account, creado_en=datetime(2026, 2, 1)
    )
    request = _doc(cuenta_gastos_id=account, creado_en=datetime(2025, 1, 1))
    legacy = _report_line(newer, informe_documento_id=None)
    direct = _report_line(newer, informe_documento_id=None, documento_id=newer.id)
    request_line = _report_line(
        newer, informe_documento_id=None, documento_id=request.id
    )
    explicit = _report_line(newer, documento_id=old.id)
    cancelled = _report_line(newer, estado_gasto="cancelado")
    lines = [legacy, direct, request_line, explicit, cancelled]
    meta = MetaData()
    documents = Table(
        "documentos",
        meta,
        Column("id", Uuid, primary_key=True),
        Column("tipo", String),
        Column("cuenta_gastos_id", Uuid),
        Column("creado_en", DateTime),
    )
    expenses = Table(
        "expense_reports",
        meta,
        Column("id", Uuid, primary_key=True),
        Column("documento_id", Uuid),
        Column("cuenta_gastos_id", Uuid),
    )
    engine = create_engine("sqlite://")
    meta.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            documents.insert(),
            [
                {
                    key: getattr(d, key)
                    for key in ("id", "tipo", "cuenta_gastos_id", "creado_en")
                }
                for d in (old, newer, request)
            ],
        )
        connection.execute(
            expenses.insert(),
            [
                {
                    key: getattr(e, key)
                    for key in ("id", "documento_id", "cuenta_gastos_id")
                }
                for e in lines
            ],
        )

        class OwnerSession:
            def __init__(self):
                self.calls = 0

            async def execute(self, statement):
                self.calls += 1
                if self.calls == 1:
                    return _FakeResult(lines)
                # Execute the actual correlated owner query, not a mocked answer.
                return connection.execute(statement)

        both = await user_routes._document_informe_expenses_by_id(
            OwnerSession(), [old, newer]
        )
        assert {e.id for e in both[old.id]} == {legacy.id, request_line.id}
        assert {e.id for e in both[newer.id]} == {direct.id, explicit.id}
        assert sum(len(values) for values in both.values()) == 4
        newer_only = await user_routes._document_informe_expenses_by_id(
            OwnerSession(), [newer]
        )
        assert {e.id for e in newer_only[newer.id]} == {direct.id, explicit.id}
        old_only = await user_routes._document_informe_expenses_by_id(
            OwnerSession(), [old]
        )
        assert {e.id for e in old_only[old.id]} == {legacy.id, request_line.id}
    engine.dispose()


@pytest.mark.asyncio
async def test_route_approver_history_keeps_compact_text_without_unauthorized_detail_link(
    monkeypatch,
):
    from starlette.datastructures import QueryParams

    actor = SimpleNamespace(
        id=uuid4(), nombre="Approver QA", correo="qa@example.invalid", rol="empleado"
    )
    document = _doc(tipo="INFORME")
    lines = [
        _report_line(document, budget_concept=SimpleNamespace(concept_name=name))
        for name in ("Hospedaje", "Transporte")
    ]
    approval = SimpleNamespace(
        entidad_id=document.id,
        fecha=datetime(2026, 10, 2),
        accion="aprobar",
        comentario="QA",
        aprobador=actor,
    )
    monkeypatch.setattr(
        user_routes, "_can_review_pending_approvals", AsyncMock(return_value=True)
    )
    page = await user_routes.historial_aprobador(
        SimpleNamespace(query_params=QueryParams()),
        _SequenceSession([approval], [document], lines),
        actor,
        torneo=None,
        concepto=None,
        beneficiario=None,
        tipo=None,
        estado=None,
    )
    assert "Varias partidas · 2" in page
    assert "#gastos-asociados" not in page
    assert 'data-sort-value="Hospedaje; Transporte"' in page
    # Ownership is sufficient under the existing detail guard; no new role authority.
    document.empleado_id = actor.id
    assert user_routes._can_access_documento_adjunto(document, actor)
    assert "#gastos-asociados" in user_routes._document_reporting_budget_items_html(
        document,
        expenses=lines,
        can_view_detail=user_routes._can_access_documento_adjunto(document, actor),
    )
