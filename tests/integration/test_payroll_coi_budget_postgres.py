"""Payroll COI actuals use the real canonical projection in isolated Postgres."""

import asyncio
import json
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from devnous.gastos.amex_schema_policy import runtime_managed_tables
from devnous.gastos.models import (
    AccountingClosePeriod,
    AccountingPoliza,
    AccountingPolizaLine,
    Base,
    BudgetConcept,
    CuentaContable,
    Empleado,
    PayrollCoiImport,
    PayrollEmployer,
    PayrollPeriod,
    Tournament,
)
from devnous.gastos.services import payroll_coi_service as accounting
from devnous.gastos.services.payroll_coi_identity import movement_digest
from devnous.gastos.services.payroll_coi_workbook import (
    PayrollCoiWorkbookLine,
    render_payroll_coi_workbook,
)
from samchat.budgets import payroll_coi, service

LOCAL_DSN = (
    "postgresql+asyncpg://postgres@/postgres?"
    "host=/tmp/samchat-nomina-coi-pg/socket&port=57106"
)
CI_DSN = "postgresql+asyncpg://test_user:test_password@127.0.0.1:55471/devnous_test"
MIGRATION = Path("database/migrations/20261210_payroll_coi_fast_track.sql")
pytestmark = pytest.mark.integration


def _dsn():
    if os.getenv("PAYROLL_COI_BUDGET_TEST_DSN") == LOCAL_DSN:
        return LOCAL_DSN
    if (
        os.getenv("GITHUB_ACTIONS") == "true"
        and os.getenv("TEST_AMEX_DATABASE_URL") == CI_DSN
    ):
        return CI_DSN
    pytest.skip("Requires an exact disposable payroll COI test instance")


@pytest_asyncio.fixture
async def database(monkeypatch):
    schema = "payroll_coi_budget_test_" + uuid4().hex
    runtime_role = "payroll_coi_role_" + uuid4().hex
    dsn = _dsn()
    admin = create_async_engine(dsn)
    engine = create_async_engine(
        dsn, connect_args={"server_settings": {"search_path": schema}}
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as conn:
            await conn.execute(
                text("CREATE TABLE copa_telmex_teams (id uuid PRIMARY KEY)")
            )
            await conn.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync, tables=runtime_managed_tables(Base.metadata)
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS analyst_case_versions "
                    "(case_id text, version_number int, answer_contract jsonb)"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE amex_recognition_consumptions ("
                    "imported_expense_id uuid, source_kind text, binding_mode text)"
                )
            )
        async with factory() as session:
            await service.ensure_budget_schema(session)
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            await raw.driver_connection.execute(MIGRATION.read_text())
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE ROLE "{runtime_role}" NOLOGIN'))
            await conn.execute(
                text(f'GRANT USAGE ON SCHEMA "{schema}" TO "{runtime_role}"')
            )
            await conn.execute(
                text(
                    f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA "{schema}" '
                    f'TO "{runtime_role}"'
                )
            )
            await conn.execute(
                text(
                    f'REVOKE UPDATE ON TABLE "{schema}".payroll_coi_imports, '
                    f'"{schema}".payroll_coi_budget_applications FROM "{runtime_role}"'
                )
            )
        ids = SimpleNamespace(
            **{
                key: uuid4()
                for key in (
                    "actor",
                    "other_actor",
                    "employer",
                    "period",
                    "account",
                    "balance",
                    "project",
                    "foreign_project",
                    "version",
                    "other_version",
                    "concept",
                    "foreign_concept",
                    "target",
                    "foreign_target",
                    "poliza",
                    "expense_a",
                    "expense_b",
                    "balance_line",
                    "batch",
                    "ordinary_poliza",
                    "ordinary_line",
                    "ordinary_balance",
                )
            }
        )
        ids.runtime_role = runtime_role
        monkeypatch.setenv(
            "PAYROLL_COI_SPORTS_SCOPE",
            json.dumps(
                {
                    "employer_id": str(ids.employer),
                    "preview_actor_ids": [str(ids.actor)],
                    "accounting_actor_ids": [str(ids.actor)],
                    "budget_actor_ids": [str(ids.actor)],
                }
            ),
        )
        monkeypatch.setenv(payroll_coi.PROJECTS_ENV, str(ids.project))
        async with factory.begin() as session:
            for actor in (ids.actor, ids.other_actor):
                await session.execute(
                    Empleado.__table__.insert().values(
                        id=actor, nombre="Operador", rol="superadmin", activo=True
                    )
                )
            await session.execute(
                PayrollEmployer.__table__.insert().values(
                    id=ids.employer,
                    employer_key="sports",
                    legal_name="Plataforma Sports",
                    active=True,
                )
            )
            await session.execute(
                PayrollPeriod.__table__.insert().values(
                    id=ids.period,
                    period_type="biweekly",
                    fiscal_year=2026,
                    period_no=22,
                    start_date=date(2026, 11, 16),
                    end_date=date(2026, 11, 30),
                    status="open",
                )
            )
            for id_, code in (
                (ids.account, "5300-001-002"),
                (ids.balance, "2150-001-004"),
            ):
                await session.execute(
                    CuentaContable.__table__.insert().values(
                        id=id_, codigo=code, nombre=code, tipo="gasto", activo=True
                    )
                )
            for project, name in (
                (ids.project, "Sports"),
                (ids.foreign_project, "Ajeno"),
            ):
                await session.execute(
                    Tournament.__table__.insert().values(
                        id=project, name=name, active=True
                    )
                )
            for version in (ids.version, ids.other_version):
                await session.execute(
                    text(
                        "INSERT INTO budget_versions "
                        "(id,edition_year,version_name,status) "
                        "VALUES (:id,2026,'Aprobado','approved')"
                    ),
                    {"id": version},
                )
            for target, project, concept, name in (
                (ids.target, ids.project, ids.concept, "Sports"),
                (ids.foreign_target, ids.foreign_project, ids.foreign_concept, "Ajeno"),
            ):
                await session.execute(
                    BudgetConcept.__table__.insert().values(
                        id=concept,
                        tournament_name=name,
                        concept_name="Sueldos",
                        concept_key=f"sueldos-{name.lower()}",
                        cuenta_contable_id=ids.account,
                    )
                )
                await session.execute(
                    text(
                        "INSERT INTO budget_lines "
                        "(id,budget_version_id,budget_concept_id,tournament_id,"
                        "tournament_name,phase,concept_name,account_code_final) "
                        "VALUES (:id,:version,:concept,:project,:name,"
                        "'Nacional','Sueldos','5300-001-002')"
                    ),
                    {
                        "id": target,
                        "version": ids.version,
                        "concept": concept,
                        "project": project,
                        "name": name,
                    },
                )
            for policy, origin, number in (
                (ids.poliza, payroll_coi.ORIGIN, "NOM-TEST"),
                (ids.ordinary_poliza, "ordinary", "OTHER-TEST"),
            ):
                await session.execute(
                    AccountingPoliza.__table__.insert().values(
                        id=policy,
                        origen=origin,
                        tipo_poliza="Eg",
                        numero_poliza=number,
                        source_file="fixture.xlsx",
                        fecha_poliza=datetime(2026, 11, 30),
                        concepto=number,
                    )
                )
            source_movements = []
            for idx, (line, policy, account, code, debit, credit, meta) in enumerate(
                (
                    (
                        ids.expense_a,
                        ids.poliza,
                        ids.account,
                        "5300-001-002",
                        100.25,
                        0,
                        {},
                    ),
                    (
                        ids.expense_b,
                        ids.poliza,
                        ids.account,
                        "5300-001-002",
                        25.75,
                        0,
                        {},
                    ),
                    (
                        ids.balance_line,
                        ids.poliza,
                        ids.balance,
                        "2150-001-004",
                        0,
                        126,
                        {},
                    ),
                    (
                        ids.ordinary_line,
                        ids.ordinary_poliza,
                        ids.account,
                        "5300-001-002",
                        30.50,
                        0,
                        {"budget_line_id": str(ids.target)},
                    ),
                    (
                        ids.ordinary_balance,
                        ids.ordinary_poliza,
                        ids.balance,
                        "2150-001-004",
                        0,
                        30.50,
                        {},
                    ),
                ),
                4,
            ):
                if policy == ids.poliza:
                    source_movements.append((code, "Prueba", debit, credit))
                    meta = {
                        "source_row": idx,
                        "source_account": code,
                        "debit": str(debit),
                        "credit": str(credit),
                    }
                await session.execute(
                    AccountingPolizaLine.__table__.insert().values(
                        id=line,
                        poliza_id=policy,
                        cuenta_contable_id=account,
                        cuenta_codigo=code,
                        line_no=1,
                        concepto="Prueba",
                        debe=debit,
                        haber=credit,
                        raw_row_json=meta,
                    )
                )
            await session.execute(
                PayrollCoiImport.__table__.insert().values(
                    id=ids.batch,
                    employer_id=ids.employer,
                    period_id=ids.period,
                    poliza_id=ids.poliza,
                    confirmed_by_employee_id=ids.actor,
                    policy_date=date(2026, 11, 30),
                    file_sha256="a" * 64,
                    content_sha256="b" * 64,
                    posted_sha256=movement_digest(source_movements),
                    reference="NOM-TEST",
                    confirmed_description="NOM-TEST",
                    review_note="Prueba",
                    debit=Decimal("126.00"),
                    credit=Decimal("126.00"),
                    result_total=Decimal("126.00"),
                )
            )
        yield factory, ids
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.execute(text(f'DROP ROLE IF EXISTS "{runtime_role}"'))
        await admin.dispose()


async def _snapshot(factory, ids, *, project=None, version=None, phase=None):
    async with factory() as session:
        return await service.build_budget_actuals_snapshot(
            session,
            edition_year=2026,
            version_id=str(version or ids.version),
            tournament_id=str(project) if project else None,
            phase_filter=phase,
        )


async def _confirm(factory, ids, targets, digest):
    async with factory.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
        return await payroll_coi.confirm_budget(
            session,
            actor=SimpleNamespace(id=ids.actor),
            batch_id=ids.batch,
            targets=targets,
            expected_digest=digest,
        )


@pytest.mark.asyncio
async def test_exact_constancia_changes_only_selected_real_and_replays(database):
    factory, ids = database
    before = await _snapshot(factory, ids)
    assert [row["accounting_line_id"] for row in before["movements"]] == [
        str(ids.ordinary_line)
    ]
    targets = {ids.expense_a: ids.target}
    remaining = {ids.expense_b: ids.target}
    async with factory() as session:
        kwargs = {"actor": SimpleNamespace(id=ids.actor), "batch_id": ids.batch}
        options = await payroll_coi.get_budget_options(session, **kwargs)
        assert [row["id"] for row in options["options"]] == [str(ids.target)]
        assert {row["accounting_line_id"] for row in options["lines"]} == {
            str(ids.expense_a),
            str(ids.expense_b),
        }
        assert all(
            row["suggested_budget_line_id"] == str(ids.target)
            for row in options["lines"]
        )
        plan = await payroll_coi.preview_budget(session, targets=targets, **kwargs)
        assert plan["selected_total"] == Decimal("100.25")
        assert plan["pending_total"] == Decimal("25.75")
        assert plan["impact"][0]["current_real"] == Decimal("30.50")
        assert plan["impact"][0]["projected_real"] == Decimal("130.75")
        stale = await payroll_coi.preview_budget(session, targets=remaining, **kwargs)
    assert await _snapshot(factory, ids) == before
    receipt = await _confirm(factory, ids, targets, plan["digest"])
    assert receipt["status"] == "applied"
    projected = await _snapshot(
        factory, ids, project=ids.project, phase="Fase Nacional"
    )
    assert {row["accounting_line_id"] for row in projected["movements"]} == {
        str(ids.ordinary_line),
        str(ids.expense_a),
    }
    assert (
        sum(
            period["real_expense_cash"]
            for period in projected["monthly"][str(ids.target)].values()
        )
        == 130.75
    )
    for outside in (
        await _snapshot(factory, ids, project=ids.foreign_project),
        await _snapshot(factory, ids, version=ids.other_version),
        await _snapshot(factory, ids, project=ids.project, phase="Estatal"),
    ):
        assert all(
            row.get("source_kind") != payroll_coi.ORIGIN for row in outside["movements"]
        )
    with pytest.raises(payroll_coi.PayrollCoiBudgetConflict, match="cambió"):
        await _confirm(factory, ids, remaining, stale["digest"])
    async with factory() as session:
        updated = await payroll_coi.preview_budget(session, targets=remaining, **kwargs)
    second = await _confirm(factory, ids, remaining, updated["digest"])
    assert second["status"] == "applied"
    after_second = await _snapshot(factory, ids)
    assert (
        sum(
            period["real_expense_cash"]
            for period in after_second["monthly"][str(ids.target)].values()
        )
        == 156.50
    )

    replay = await _confirm(factory, ids, targets, plan["digest"])
    assert replay["status"] == "replayed"
    assert replay["digest"] == plan["digest"]
    assert replay["rows"][0]["application_id"] == receipt["rows"][0]["application_id"]
    with pytest.raises(payroll_coi.PayrollCoiBudgetConflict, match="cambió"):
        await _confirm(factory, ids, remaining, plan["digest"])
    assert await _snapshot(factory, ids) == after_second
    async with factory() as session:
        for table in (
            "payroll_coi_budget_applications",
            "budget_movement_assignments",
            "budget_version_audit_log",
        ):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 2


@pytest.mark.asyncio
async def test_applied_actual_remains_after_account_catalog_rename(database):
    factory, ids = database
    targets = {ids.expense_a: ids.target}
    remaining = {ids.expense_b: ids.target}
    async with factory() as session:
        kwargs = {"actor": SimpleNamespace(id=ids.actor), "batch_id": ids.batch}
        plan = await payroll_coi.preview_budget(session, targets=targets, **kwargs)
        remaining_plan = await payroll_coi.preview_budget(
            session, targets=remaining, **kwargs
        )
    applied = await _confirm(factory, ids, targets, plan["digest"])
    async with factory.begin() as session:
        await session.execute(
            CuentaContable.__table__.update()
            .where(CuentaContable.__table__.c.id == ids.account)
            .values(codigo="5300-009-002")
        )
    projected = await _snapshot(factory, ids, project=ids.project)
    payroll_rows = [
        row
        for row in projected["movements"]
        if row.get("source_kind") == payroll_coi.ORIGIN
    ]
    assert len(payroll_rows) == 1
    assert payroll_rows[0]["cuenta_codigo"] == "5300-001-002"
    assert payroll_rows[0]["amount"] == 100.25
    assert (
        payroll_rows[0]["payroll_application_id"]
        == applied["rows"][0]["application_id"]
    )
    with pytest.raises(payroll_coi.PayrollCoiBudgetConflict, match="catálogo"):
        await _confirm(factory, ids, remaining, remaining_plan["digest"])


@pytest.mark.asyncio
async def test_invalid_scope_balance_and_stale_review_have_no_effect(database):
    factory, ids = database
    async with factory() as session:
        kwargs = {"actor": SimpleNamespace(id=ids.actor), "batch_id": ids.batch}
        with pytest.raises(PermissionError):
            await payroll_coi.get_budget_options(
                session, actor=SimpleNamespace(id=ids.other_actor), batch_id=ids.batch
            )
        for targets in (
            {ids.expense_a: ids.foreign_target},
            {ids.balance_line: ids.target},
        ):
            with pytest.raises(ValueError, match="ámbito"):
                await payroll_coi.preview_budget(session, targets=targets, **kwargs)
        targets = {ids.expense_a: ids.target}
        plan = await payroll_coi.preview_budget(session, targets=targets, **kwargs)
    async with factory.begin() as session:
        await session.execute(
            text("UPDATE budget_lines SET phase='Estatal' WHERE id=:id"),
            {"id": ids.target},
        )
    with pytest.raises(payroll_coi.PayrollCoiBudgetConflict, match="cambió"):
        await _confirm(factory, ids, targets, plan["digest"])
    async with factory() as session:
        assert not await session.scalar(
            text("SELECT count(*) FROM payroll_coi_budget_applications")
        )


@pytest.mark.asyncio
async def test_budget_audit_failure_rolls_back_and_concurrent_apply_stays_unique(
    database, monkeypatch
):
    factory, ids = database
    targets = {ids.expense_a: ids.target, ids.expense_b: ids.target}
    async with factory() as session:
        plan = await payroll_coi.preview_budget(
            session,
            actor=SimpleNamespace(id=ids.actor),
            batch_id=ids.batch,
            targets=targets,
        )

    async def fail_audit(*args, **kwargs):
        raise RuntimeError("fallo simulado al generar el recibo")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_audit_budget_event", fail_audit)
        with pytest.raises(RuntimeError, match="fallo simulado"):
            await _confirm(factory, ids, targets, plan["digest"])
    async with factory() as session:
        for table in ("payroll_coi_budget_applications", "budget_movement_assignments"):
            assert not await session.scalar(text(f"SELECT count(*) FROM {table}"))

    results = await asyncio.gather(
        _confirm(factory, ids, targets, plan["digest"]),
        _confirm(factory, ids, targets, plan["digest"]),
        return_exceptions=True,
    )
    assert (
        sum(
            isinstance(result, dict) and result["status"] == "applied"
            for result in results
        )
        == 1
    )
    for result in results:
        if isinstance(result, dict):
            assert result["status"] in {"applied", "replayed"}
        else:
            assert isinstance(result, DBAPIError)
            assert result.orig.sqlstate == "40001"
    replay = await _confirm(factory, ids, targets, plan["digest"])
    assert replay["status"] == "replayed"
    assert len({row["application_id"] for row in replay["rows"]}) == 2
    async with factory() as session:
        assert (
            await session.scalar(text("SELECT count(*) FROM budget_version_audit_log"))
            == 1
        )


@pytest.mark.asyncio
async def test_accounting_workbook_then_budget_through_both_confirmations(database):
    factory, ids = database
    new_period = uuid4()
    day = date(2026, 11, 15)
    contents = render_payroll_coi_workbook(
        policy_type="Eg",
        folio="",
        description="NÓMINA 1A. QUINCENA DE NOVIEMBRE 2026",
        lines=(
            PayrollCoiWorkbookLine(
                4, "5300-001-002", "Sueldo", "1", Decimal("83.49"), Decimal("0")
            ),
            PayrollCoiWorkbookLine(
                5, "2150-001-004", "Retención", "1", Decimal("0"), Decimal("83.49")
            ),
        ),
    )
    async with factory.begin() as session:
        await session.execute(
            PayrollPeriod.__table__.insert().values(
                id=new_period,
                period_type="biweekly",
                fiscal_year=2026,
                period_no=21,
                start_date=date(2026, 11, 1),
                end_date=day,
                status="open",
            )
        )
        await session.execute(
            AccountingClosePeriod.__table__.insert().values(
                fiscal_year=2026, fiscal_month=11, status="open"
            )
        )
    before = await _snapshot(factory, ids)
    async with factory() as session:
        actor = await session.get(Empleado, ids.actor)
        inputs = {
            "actor": actor,
            "employer_id": ids.employer,
            "period_id": new_period,
            "policy_date": day,
            "contents": contents,
            "corrections": {},
            "review_note": "",
        }
        accounting_review = await accounting.preview_accounting(session, **inputs)
        assert accounting_review.action == "create"
        batch = await accounting.confirm_accounting(
            session, **inputs, expected_digest=accounting_review.digest
        )
    assert await _snapshot(factory, ids) == before
    kwargs = {"actor": SimpleNamespace(id=ids.actor), "batch_id": batch.id}
    async with factory() as session:
        options = await payroll_coi.get_budget_options(session, **kwargs)
        assert len(options["lines"]) == 1
        row = options["lines"][0]
        assert row["row_number"] == batch.lines[0].row_number
        targets = {row["accounting_line_id"]: ids.target}
        plan = await payroll_coi.preview_budget(session, targets=targets, **kwargs)
        assert plan["selected_total"] == Decimal("83.49")
    async with factory.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
        await session.execute(text(f'SET LOCAL ROLE "{ids.runtime_role}"'))
        receipt = await payroll_coi.confirm_budget(
            session, targets=targets, expected_digest=plan["digest"], **kwargs
        )
        assert receipt["status"] == "applied"
    actuals = await _snapshot(factory, ids, project=ids.project)
    total = sum(
        Decimal(str(period["real_expense_cash"]))
        for period in actuals["monthly"][str(ids.target)].values()
    )
    assert total == Decimal("113.99")
