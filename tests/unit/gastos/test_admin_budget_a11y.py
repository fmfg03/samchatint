from devnous.gastos.routes.admin_budget_ui import render_budget_partida_matrix


def test_read_only_weeks_are_text_and_editors_keep_the_form():
    def render(can_edit):
        return render_budget_partida_matrix(
            [{"id": "test", "concept_name": "Viaje", "budget_amount": 150}],
            plan_map={"test": {1: {"budget_expense_amount": 123}}},
            actuals_map={},
            version_id="test-version",
            tournament_key="test-key",
            can_edit=can_edit,
        )

    display = render(False)
    assert "<input" not in display
    assert 'aria-label="Distribución semanal · General · Viaje"' in display
    assert "<form" not in display
    assert "$150.00</output>" in display
    assert "$123.00</td>" in display
    assert "—</td>" in display

    editor = render(True)
    assert 'action="/admin/presupuestos/lineas/test/update"' in editor
    assert 'name="month_1_expense" value="123.00"' in editor
    assert 'name="month_1_income"' in editor
    assert 'name="budget_amount" value="150.00"' in editor
