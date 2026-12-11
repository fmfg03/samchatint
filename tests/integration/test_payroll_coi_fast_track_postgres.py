"""Accounting gate tests on an explicitly selected disposable PostgreSQL."""

import asyncio
import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from devnous.gastos.models import (
    AccountingAuditLog,
    AccountingClosePeriod,
    AccountingPoliza,
    AccountingPolizaLine,
    Base,
    CuentaContable,
    Empleado,
    PayrollCoiBudgetApplication,
    PayrollCoiImport,
    PayrollEmployer,
    PayrollPeriod,
)
from devnous.gastos.services import payroll_coi_service as owner
from devnous.gastos.services.import_coi_service import import_coi_workbook
from devnous.gastos.services.payroll_coi_identity import (
    ORIGIN,
    PayrollCoiConflict,
    guard_native_payroll_posting,
)
from devnous.gastos.services.payroll_coi_workbook import (
    PayrollCoiWorkbookLine,
    parse_payroll_coi_workbook,
    render_payroll_coi_workbook,
)

pytestmark = pytest.mark.integration
DAY = date(2026, 11, 30)
DESCRIPTION = "NOMINA 2A. QUINCENA DE NOVIEMBRE 2026"
LOCAL_DSN = (
    "postgresql+asyncpg://postgres@/postgres?"
    "host=/tmp/samchat-nomina-coi-pg/socket&port=57106"
)
CI_DSN = "postgresql+asyncpg://test_user:test_password@127.0.0.1:55471/devnous_test"


@pytest_asyncio.fixture
async def database(monkeypatch):
    if os.getenv("PAYROLL_COI_TEST_DATABASE_URL") == LOCAL_DSN:
        url = LOCAL_DSN
    elif (
        os.getenv("GITHUB_ACTIONS") == "true"
        and os.getenv("TEST_AMEX_DATABASE_URL") == CI_DSN
    ):
        url = CI_DSN
    else:
        pytest.skip("Requires the disposable payroll COI test instance.")
    schema = "payroll_coi_test_" + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync,
                    tables=[
                        table
                        for table in Base.metadata.sorted_tables
                        if table.name
                        not in {
                            PayrollCoiImport.__tablename__,
                            PayrollCoiBudgetApplication.__tablename__,
                        }
                    ],
                )
            )
            for table in ("budget_versions", "budget_concepts", "budget_lines"):
                await conn.execute(
                    text(f"CREATE TABLE IF NOT EXISTS {table} (id uuid PRIMARY KEY)")
                )
        ddl = Path(
            "database/migrations/20261210_payroll_coi_fast_track.sql"
        ).read_text()
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            await raw.driver_connection.execute(ddl)
            await raw.driver_connection.execute(ddl)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        preview, posting, outsider, employer, period, other = (
            uuid4() for _ in range(6)
        )
        monkeypatch.setenv(
            "PAYROLL_COI_SPORTS_SCOPE",
            json.dumps(
                {
                    "employer_id": str(employer),
                    "preview_actor_ids": [str(preview)],
                    "accounting_actor_ids": [str(posting)],
                    "budget_actor_ids": [],
                }
            ),
        )
        async with factory() as session:
            session.add_all(
                Empleado(
                    id=actor, nombre="Usuario de prueba", rol="finanzas", activo=True
                )
                for actor in (preview, posting, outsider)
            )
            session.add_all(
                [
                    PayrollEmployer(
                        id=employer,
                        employer_key="sports",
                        legal_name="Plataforma Sports",
                        active=True,
                    ),
                    PayrollEmployer(
                        id=other, employer_key="other", legal_name="Otra", active=True
                    ),
                    PayrollPeriod(
                        id=period,
                        period_type="biweekly",
                        fiscal_year=2026,
                        period_no=22,
                        start_date=date(2026, 11, 16),
                        end_date=DAY,
                        status="open",
                    ),
                    AccountingClosePeriod(
                        fiscal_year=2026, fiscal_month=11, status="open"
                    ),
                    CuentaContable(
                        codigo="5300-001-002",
                        nombre="Sueldos",
                        tipo="gasto",
                        activo=True,
                    ),
                    CuentaContable(
                        codigo="5300-001-003",
                        nombre="Compensaciones",
                        tipo="gasto",
                        activo=True,
                    ),
                    CuentaContable(
                        codigo="1120-001-001", nombre="Banco", tipo="banco", activo=True
                    ),
                ]
            )
            await session.commit()
        yield factory, (preview, posting, outsider, employer, period, other)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def workbook(amount="100.00", *, description=DESCRIPTION):
    return render_payroll_coi_workbook(
        policy_type="Eg",
        folio="",
        description=description,
        lines=[
            PayrollCoiWorkbookLine(
                4, "5300-001-002", "Sueldo", "1", Decimal(amount), Decimal(0)
            ),
            PayrollCoiWorkbookLine(
                5, "1120-001-001", "Banco", "1", Decimal(0), Decimal(amount)
            ),
        ],
    )


async def inputs(session, actor_id, employer, period, **options):
    return {
        "actor": await session.get(Empleado, actor_id),
        "employer_id": employer,
        "period_id": period,
        "policy_date": DAY,
        "contents": workbook(),
        "corrections": {},
        "review_note": "",
        **options,
    }


@pytest.mark.asyncio
async def test_register_export_replay_and_cross_ingress_protection(database):
    factory, (preview_actor, posting, outsider, employer, period, other) = database
    async with factory() as session:
        staged = await inputs(session, preview_actor, employer, period)
        plan = await owner.preview_accounting(session, **staged)
        assert plan.action == "create"
        assert plan.result_total == Decimal("100.00")
        assert (
            await session.scalar(select(func.count()).select_from(AccountingPoliza))
            == 0
        )
        with pytest.raises(owner.PayrollCoiAccessError):
            await owner.confirm_accounting(
                session, **staged, expected_digest=plan.digest
            )
        foreign = await inputs(session, outsider, employer, period)
        with pytest.raises(owner.PayrollCoiAccessError):
            await owner.preview_accounting(session, **foreign)
        with pytest.raises(owner.PayrollCoiAccessError):
            await owner.preview_accounting(
                session, **await inputs(session, posting, other, period)
            )

    async with factory() as session:
        kwargs = await inputs(
            session,
            posting,
            employer,
            period,
            corrections={4: "5300-001-003"},
            review_note="Clasificación revisada",
        )
        plan = await owner.preview_accounting(session, **kwargs)
        batch = await owner.confirm_accounting(
            session, **kwargs, expected_digest=plan.digest
        )
        assert batch.lines[0].source_code == "5300-001-002"
        assert batch.lines[0].destination_code == "5300-001-003"
        assert batch.result_total == Decimal("100.00")
        assert (await owner.list_recent_batches(session, actor=kwargs["actor"]))[
            0
        ].id == batch.id
        exported = await owner.export_batch(
            session, actor=kwargs["actor"], batch_id=batch.id
        )
        assert (
            parse_payroll_coi_workbook(exported).lines[0].account_code == "5300-001-003"
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(PayrollCoiBudgetApplication)
            )
            == 0
        )
        assert await session.scalar(select(AccountingPoliza.origen)) == ORIGIN
        await session.execute(update(AccountingClosePeriod).values(status="closed"))
        await session.commit()

    async with factory() as session:
        kwargs = await inputs(
            session,
            posting,
            employer,
            period,
            corrections={4: "5300-001-003"},
            review_note="Clasificación revisada",
        )
        replay = await owner.confirm_accounting(
            session, **kwargs, expected_digest=plan.digest
        )
        assert replay.id == batch.id
        changed = await inputs(
            session, posting, employer, period, contents=workbook("107.00")
        )
        with pytest.raises(PayrollCoiConflict, match="póliza distinta"):
            await owner.confirm_accounting(
                session, **changed, expected_digest=plan.digest
            )
        with pytest.raises(PayrollCoiConflict, match="evitar duplicar"):
            await import_coi_workbook(
                session,
                filename="archivo-renombrado.xlsx",
                contents=exported,
                apply_changes=True,
                started_by_empleado_id=posting,
            )
        await session.rollback()
        renamed_title = workbook(description="Plataforma Sports | " + DESCRIPTION)
        with pytest.raises(PayrollCoiConflict, match="evitar duplicar"):
            await import_coi_workbook(
                session,
                filename="otra-descripcion.xlsx",
                contents=renamed_title,
                apply_changes=True,
                started_by_empleado_id=posting,
            )
        await session.rollback()
        with pytest.raises(PayrollCoiConflict, match="ya tiene una póliza"):
            await guard_native_payroll_posting(
                session, period_id=period, employer_ids={employer}, complete=True
            )
        await guard_native_payroll_posting(
            session, period_id=period, employer_ids={other}, complete=True
        )
        assert (
            await session.scalar(select(func.count()).select_from(PayrollCoiImport))
            == 1
        )
        assert (
            await session.scalar(select(func.count()).select_from(AccountingAuditLog))
            == 1
        )
        duplicate_period = uuid4()
        session.add(
            PayrollPeriod(
                id=duplicate_period,
                period_type="biweekly",
                fiscal_year=2026,
                period_no=49,
                start_date=date(2026, 11, 17),
                end_date=DAY,
                status="open",
            )
        )
        await session.commit()
        alias = await inputs(
            session, posting, employer, duplicate_period, contents=workbook("107.00")
        )
        assert (await owner.preview_accounting(session, **alias)).action == "blocked"
        with pytest.raises(PayrollCoiConflict, match="ya tiene una póliza"):
            await guard_native_payroll_posting(
                session,
                period_id=duplicate_period,
                employer_ids={employer},
                complete=True,
            )
        await session.rollback()
        await session.execute(
            update(AccountingPoliza)
            .where(AccountingPoliza.numero_poliza == batch.reference)
            .values(concepto="Concepto distinto del confirmado")
        )
        with pytest.raises(PayrollCoiConflict, match="registrada cambió"):
            await owner.export_batch(
                session, actor=await session.get(Empleado, posting), batch_id=batch.id
            )
        await session.rollback()
        await session.execute(
            update(AccountingPolizaLine)
            .where(AccountingPolizaLine.id == batch.lines[0].id)
            .values(debe=105)
        )
        await session.commit()
        with pytest.raises(PayrollCoiConflict, match="registrada cambió"):
            await owner.get_batch(
                session, actor=await session.get(Empleado, posting), batch_id=batch.id
            )


@pytest.mark.asyncio
async def test_confirm_serializes_competing_dates_and_rolls_back(database, monkeypatch):
    factory, (_, posting, _, employer, period, _) = database

    async def post(*, amount="100.00"):
        async with factory() as session:
            kwargs = await inputs(
                session, posting, employer, period, contents=workbook(amount)
            )
            plan = await owner.preview_accounting(session, **kwargs)
            return await owner.confirm_accounting(
                session, **kwargs, expected_digest=plan.digest
            )

    real_view = owner.get_batch

    async def fail_after_writes(*args, **kwargs):
        raise RuntimeError("injected fixture failure after journal flush")

    monkeypatch.setattr(owner, "get_batch", fail_after_writes)
    with pytest.raises(RuntimeError, match="injected"):
        await post()
    async with factory() as session:
        assert (
            await session.scalar(select(func.count()).select_from(AccountingPoliza))
            == 0
        )
        assert (
            await session.scalar(select(func.count()).select_from(PayrollCoiImport))
            == 0
        )
    monkeypatch.setattr(owner, "get_batch", real_view)

    receipts = await asyncio.gather(post(), post())
    assert receipts[0].id == receipts[1].id
    with pytest.raises(PayrollCoiConflict):
        await post(amount="101.00")
    async with factory() as session:
        assert (
            await session.scalar(select(func.count()).select_from(AccountingPoliza))
            == 1
        )


@pytest.mark.asyncio
async def test_historical_coi_and_changed_account_require_review(database):
    factory, (_, posting, _, employer, period, _) = database
    async with factory() as session:
        kwargs = await inputs(session, posting, employer, period)
        plan = await owner.preview_accounting(session, **kwargs)
        await session.execute(
            update(CuentaContable)
            .where(CuentaContable.codigo == "5300-001-002")
            .values(activo=False)
        )
        await session.commit()
        with pytest.raises(PayrollCoiConflict, match="Cuentas activas faltantes"):
            await owner.confirm_accounting(
                session, **kwargs, expected_digest=plan.digest
            )
        session.add(
            AccountingPoliza(
                id=uuid4(),
                source_file="histórico.xlsx",
                tipo_poliza="Eg",
                numero_poliza="7",
                concepto=DESCRIPTION,
                origen="coi_xlsx",
            )
        )
        await session.commit()
        blocked = await owner.preview_accounting(
            session, **await inputs(session, posting, employer, period)
        )
        assert any("carga general COI" in item for item in blocked.blockers)


@pytest.mark.asyncio
async def test_historical_coi_same_movements_with_different_title(database):
    factory, (_, posting, _, employer, period, _) = database
    async with factory() as session:
        poliza_id = uuid4()
        session.add(
            AccountingPoliza(
                id=poliza_id,
                source_file="histórico.xlsx",
                tipo_poliza="Eg",
                numero_poliza="7",
                concepto="Pago quincenal Sports",
                origen="coi_xlsx",
                line_count_actual=2,
            )
        )
        await session.flush()
        session.add_all(
            AccountingPolizaLine(
                id=uuid4(),
                poliza_id=poliza_id,
                line_no=index,
                cuenta_codigo=line.account_code,
                concepto=line.concept,
                debe=float(line.debit),
                haber=float(line.credit),
            )
            for index, line in enumerate(
                parse_payroll_coi_workbook(workbook()).lines, 1
            )
        )
        await session.commit()
        plan = await owner.preview_accounting(
            session, **await inputs(session, posting, employer, period)
        )
        assert "Los movimientos ya figuran" in " ".join(plan.blockers)


@pytest.mark.asyncio
async def test_prior_native_journal_for_equivalent_master_period_blocks(database):
    factory, (_, posting, _, employer, period, _) = database
    async with factory() as session:
        session.add_all(
            [
                PayrollPeriod(
                    id=uuid4(),
                    period_type="biweekly",
                    fiscal_year=2026,
                    period_no=49,
                    start_date=date(2026, 11, 17),
                    end_date=DAY,
                    status="open",
                ),
                AccountingPoliza(
                    id=uuid4(),
                    source_file="payroll_run:legacy",
                    tipo_poliza="Diario",
                    numero_poliza="NOM-2026-49",
                    concepto="Nómina previa",
                    origen="payroll",
                ),
            ]
        )
        await session.commit()
        plan = await owner.preview_accounting(
            session, **await inputs(session, posting, employer, period)
        )
        assert "ya tiene una póliza de prenómina" in " ".join(plan.blockers)


@pytest.mark.asyncio
async def test_identical_undated_file_cannot_be_registered_twice(database):
    factory, (_, posting, _, employer, period, _) = database
    ambiguous = workbook(description="Nómina")
    async with factory() as session:
        kwargs = await inputs(
            session,
            posting,
            employer,
            period,
            contents=ambiguous,
            review_note="Encabezado documentado con quincena validada.",
        )
        plan = await owner.preview_accounting(session, **kwargs)
        await owner.confirm_accounting(session, **kwargs, expected_digest=plan.digest)
        first_half = uuid4()
        session.add(
            PayrollPeriod(
                id=first_half,
                period_type="biweekly",
                fiscal_year=2026,
                period_no=21,
                start_date=date(2026, 11, 1),
                end_date=date(2026, 11, 15),
                status="open",
            )
        )
        await session.commit()
        first_preview = await owner.preview_accounting(
            session,
            **{**kwargs, "period_id": first_half, "policy_date": date(2026, 11, 15)},
        )
        assert "ya está registrado en otra quincena" in " ".join(first_preview.blockers)
