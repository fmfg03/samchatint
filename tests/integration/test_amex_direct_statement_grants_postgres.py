"""Scoped AMEX statement grants over real routes and disposable owner SQL."""

import asyncio
import importlib.util
import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request
from lxml import html
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware

from devnous.gastos import models
from devnous.gastos.routes import admin_amex_direct_routes as routes
from devnous.gastos.routes import dependencies
from devnous.gastos.services import amex_direct_matching_service as matching
from devnous.gastos.services import amex_direct_no_cfdi_service as no_cfdi
from devnous.gastos.services.amex_direct_common import DirectAccessError, DirectConflict

_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "acceptance/test_amex_sat_budget_direct_postgres.py"
)
_spec = importlib.util.spec_from_file_location(
    "statement_grant_owner_fixture", _FIXTURE
)
owner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(owner)
direct_pg = owner.direct_pg

GRANT_ENV = "AMEX_DIRECT_STATEMENT_GRANTS"
APPROVAL_REF = "TEST-REVIEWED-STMT-2026-10"
CREDIT_EVENT = "credit_exclusion"


@pytest_asyncio.fixture
async def delegated_case(direct_pg):
    pg = direct_pg
    imported = await owner._direct_import(
        pg,
        b"Date,Description,Amount\n"
        b"2026-10-25,<script>SYNTHETIC DEBIT</script>,-80.00\n"
        b"2026-10-25,SYNTHETIC PAYMENT 1,25.00\n"
        b"2026-10-25,OUTSIDE WRITE SCOPE,9.00\n"
        b"2026-10-25,SYNTHETIC PAYMENT 2,42.00\n",
    )
    other = await owner._direct_import(
        pg,
        b"Date,Description,Amount\n2026-10-26,OTHER STATEMENT,5.00\n",
        key="second-statement-same-card",
    )
    assert imported.status in {"created", "imported"}, imported.reason
    assert other.status in {"created", "imported"}, other.reason
    pg.import_id = imported.statement.id
    pg.other_import_id = other.statement.id
    pg.delegate_id = uuid4()
    async with pg.factory.begin() as session:
        session.add(
            models.Empleado(
                id=pg.delegate_id,
                nombre="Synthetic delegate",
                rol="superadmin",
                activo=True,
            )
        )
    current = await owner._direct_current(pg, pg.import_id)
    pg.rows = {item.row_number: item.id for item in current.items}
    originals = await pg.conn.fetch(
        "SELECT import_item_id FROM amex_direct_items WHERE id = ANY($1::uuid[])",
        [pg.rows[3], pg.rows[5]],
    )
    pg.grant = {
        "actor_id": str(pg.delegate_id),
        "import_id": str(pg.import_id),
        "card_account_id": str(pg.card.id),
        "context_id": str(current.context.id),
        "original_item_ids": sorted(str(row["import_item_id"]) for row in originals),
        "approval_ref": APPROVAL_REF,
    }
    pg.path = f"{routes.BASE}/{pg.import_id}/directo"
    return pg


@asynccontextmanager
async def browser(pg, *, actor_id=None, runtime_role=None):
    if actor_id is None:
        actor_id = pg.delegate_id
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-statement-grant")

    async def session_dependency():
        async with pg.factory() as session:
            if runtime_role is not None:
                await session.execute(text(f'SET LOCAL ROLE "{runtime_role}"'))
            yield session

    async def actor_dependency(
        request: Request, session=Depends(dependencies.get_db_session)
    ):
        impersonator_id = getattr(pg, "impersonator_id", None)
        if impersonator_id is None:
            request.session.pop("impersonator_empleado_id", None)
        else:
            request.session["impersonator_empleado_id"] = str(impersonator_id)
        return await session.get(models.Empleado, actor_id)

    app.include_router(routes.router)
    app.dependency_overrides[dependencies.get_db_session] = session_dependency
    app.dependency_overrides[dependencies.get_current_empleado] = actor_dependency
    pg.monkeypatch.setattr(dependencies, "_db_session_maker", pg.factory)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


def credit_forms(response):
    return html.fromstring(response.text).xpath(
        '//form[contains(@action,"/excluir-credito")]'
    )


def form_data(form, item_id):
    return {
        "_csrf_token": form.xpath('.//input[@name="_csrf_token"]/@value')[0],
        "expected_source_version": form.xpath(
            './/input[@name="expected_source_version"]/@value'
        )[0],
        "item_id": str(item_id),
        "reason": "Pago AMEX identificado en el estado sintético",
        "confirmed": "true",
    }


async def recorded_credits(pg):
    return await pg.conn.fetch(
        "SELECT item_id, actor_id, payload_json::text FROM amex_direct_events "
        "WHERE action = $1 AND item_id = ANY($2::uuid[])",
        CREDIT_EVENT,
        list(pg.rows.values()),
    )


@pytest.mark.asyncio
async def test_exact_grant_reuses_http_and_preserves_audited_data(delegated_case):
    pg = delegated_case
    initial = await owner._direct_current(pg, pg.import_id)
    debit = next(item for item in initial.items if item.id == pg.rows[2])
    async with pg.factory.begin() as session:
        declared = await no_cfdi.declare_no_cfdi_items(
            session,
            actor_id=pg.actor.id,
            import_id=pg.import_id,
            item_ids=[pg.rows[2]],
            expected_versions={str(debit.id): debit.source_version},
            expected_source_version=initial.source_version,
            reason="Synthetic no-CFDI evidence recorded by the statement owner",
            request_key="original-owner-declaration",
            confirmed=True,
        )
        assert declared.status == "ready", declared.reason

    async def preserved_rows():
        return await pg.conn.fetch(
            "SELECT to_jsonb(d)::text AS saved FROM amex_direct_items d "
            "WHERE id = ANY($1::uuid[]) ORDER BY id",
            [pg.rows[2], pg.rows[4]],
        )

    saved_rows = await preserved_rows()
    original_scope = (await owner._direct_current(pg, pg.import_id)).context.config_hash
    role = f"amex_grant_rt_{uuid4().hex}"
    await pg.conn.execute(f'CREATE ROLE "{role}"')
    try:
        await pg.conn.execute(f"""
            GRANT USAGE ON SCHEMA "{pg.schema}" TO "{role}";
            GRANT SELECT ON ALL TABLES IN SCHEMA "{pg.schema}" TO "{role}";
            GRANT UPDATE ON empleados, amex_statement_imports,
                amex_statement_direct_state, amex_direct_items TO "{role}";
            GRANT INSERT ON amex_direct_events TO "{role}";
        """)
        async with browser(pg, runtime_role=role) as client:
            assert (await client.get(pg.path)).status_code == 403
            pg.monkeypatch.setenv(GRANT_ENV, json.dumps([pg.grant]))
            response = await client.get(pg.path)
            assert response.status_code == 200
            assert "&lt;script&gt;SYNTHETIC DEBIT&lt;/script&gt;" in response.text
            assert not html.fromstring(response.text).xpath(
                '//form[not(contains(@action,"/excluir-credito"))]'
            )
            forms = credit_forms(response)
            selectable = {
                value
                for form in forms
                for value in form.xpath(
                    './/*[@name="item_id"]/@value | '
                    './/select[@name="item_id"]/option/@value'
                )
                if value
            }
            assert selectable == {str(pg.rows[3]), str(pg.rows[5])}
            assert "OUTSIDE WRITE SCOPE" in response.text
            other_path = f"{routes.BASE}/{pg.other_import_id}/directo"
            assert (await client.get(other_path)).status_code == 403
            assert (await client.get(pg.path + "/original")).status_code == 403
            post = pg.path + "/excluir-credito"
            for unauthorized in (pg.rows[2], pg.rows[4]):
                assert (
                    await client.post(post, data=form_data(forms[0], unauthorized))
                ).status_code == 403
            cut_request = {
                **form_data(forms[0], pg.rows[3]),
                "expected_source_key": "synthetic-posting-source",
                "accounting_date": "2026-10-31",
                "idempotency_key": "outside-the-grant",
            }
            assert (
                await client.post(pg.path + "/confirmar", data=cut_request)
            ).status_code == 403
            assert await recorded_credits(pg) == []

            stale = form_data(forms[0], pg.rows[3])
            assert (await client.post(post, data=stale)).status_code == 303
            assert (await client.post(post, data=stale)).status_code == 303
            response = await client.get(pg.path)
            assert (
                await client.post(
                    post, data=form_data(credit_forms(response)[0], pg.rows[5])
                )
            ).status_code == 303
            assert not credit_forms(await client.get(pg.path))
    finally:
        await pg.conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')

    events = await recorded_credits(pg)
    assert len(events) == 2
    assert {row["item_id"] for row in events} == {pg.rows[3], pg.rows[5]}
    assert {row["actor_id"] for row in events} == {pg.delegate_id}
    for row in events:
        payload = json.loads(row["payload_json"])
        assert payload["statement_grant_approval_ref"] == APPROVAL_REF
        assert payload["reason"] == "Pago AMEX identificado en el estado sintético"
    assert await preserved_rows() == saved_rows
    current = await owner._direct_current(pg, pg.import_id)
    assert current.context.config_hash == original_scope
    assert {item.row_number for item in current.items} == {2, 3, 4, 5}
    assert await pg.conn.fetchval("SELECT count(*) FROM accounting_polizas") == 0


@pytest.mark.asyncio
async def test_context_and_explicit_denials_and_revocation_fail_closed(delegated_case):
    pg = delegated_case
    wrong_context = dict(pg.grant, context_id=str(uuid4()))
    unrelated_rows = await pg.conn.fetch(
        "SELECT id FROM amex_statement_import_items "
        "WHERE import_id = ANY($1::uuid[]) AND row_number = 2",
        [pg.import_id, pg.other_import_id],
    )
    mismatched_rows = [
        json.dumps(
            [
                dict(
                    pg.grant,
                    original_item_ids=[
                        pg.grant["original_item_ids"][0],
                        str(row["id"]),
                    ],
                )
            ]
        )
        for row in unrelated_rows
    ]
    invalid_grants = (
        dict(pg.grant, actor_id=False),
        dict(pg.grant, original_item_ids=pg.grant["original_item_ids"][:1]),
        dict(pg.grant, original_item_ids=pg.grant["original_item_ids"][:1] * 2),
        dict(pg.grant, approval_ref=" "),
        dict(pg.grant, edit_context=True),
    )
    async with browser(pg) as client:
        for config in (
            json.dumps([wrong_context]),
            json.dumps([pg.grant, pg.grant]),
            json.dumps(pg.grant),
            "{",
            *mismatched_rows,
            *(json.dumps([grant]) for grant in invalid_grants),
        ):
            pg.monkeypatch.setenv(GRANT_ENV, config)
            assert (await client.get(pg.path)).status_code == 403
        pg.monkeypatch.setenv(GRANT_ENV, json.dumps([pg.grant]))
        response = await client.get(pg.path)
        assert response.status_code == 200
        data = form_data(credit_forms(response)[0], pg.rows[3])
        pg.impersonator_id = pg.actor.id
        assert (await client.get(pg.path)).status_code == 403
        assert (
            await client.post(pg.path + "/excluir-credito", data=data)
        ).status_code == 403
        pg.impersonator_id = None
        assert (await client.get(pg.path)).status_code == 200
        pg.monkeypatch.delenv(GRANT_ENV)
        assert (await client.get(pg.path)).status_code == 403
        assert (
            await client.post(pg.path + "/excluir-credito", data=data)
        ).status_code == 403
        pg.monkeypatch.setenv(GRANT_ENV, json.dumps([pg.grant]))
        async with pg.factory.begin() as session:
            session.add(
                models.AccessControlRule(
                    tool_key="amex_direct",
                    role_key="superadmin",
                    action_key="excluir_credito",
                    allowed=False,
                )
            )
        assert not credit_forms(await client.get(pg.path))
        assert (
            await client.post(pg.path + "/excluir-credito", data=data)
        ).status_code == 403
        assert await recorded_credits(pg) == []


@pytest.mark.asyncio
async def test_concurrent_retries_and_frozen_statement(delegated_case):
    pg = delegated_case
    pg.monkeypatch.setenv(GRANT_ENV, json.dumps([pg.grant]))

    async def declare(item_id, *, actor_id, version, allow_statement_grant=True):
        async with pg.factory.begin() as session:
            return await matching.exclude_direct_credit(
                session,
                actor_id=actor_id,
                import_id=pg.import_id,
                item_id=item_id,
                expected_source_version=version,
                reason="Synthetic statement credit approved with explicit reason",
                confirmed=True,
                allow_statement_grant=allow_statement_grant,
            )

    current = await owner._direct_current(pg, pg.import_id)
    same_attempt = {"actor_id": pg.delegate_id, "version": current.source_version}
    with pytest.raises(DirectAccessError, match="actor_scope_denied"):
        await declare(pg.rows[3], **same_attempt, allow_statement_grant=False)
    results = await asyncio.gather(
        declare(pg.rows[3], **same_attempt), declare(pg.rows[3], **same_attempt)
    )
    assert {result.status for result in results} == {"ready", "pending"}
    current = await owner._direct_current(pg, pg.import_id)
    assert (
        await declare(
            pg.rows[3], actor_id=pg.delegate_id, version=current.source_version
        )
    ).status == "exists"
    for row in (4, 5):
        current = await owner._direct_current(pg, pg.import_id)
        actor_id = pg.actor.id if row == 4 else pg.delegate_id
        assert (
            await declare(
                pg.rows[row], actor_id=actor_id, version=current.source_version
            )
        ).status == "ready"
    assert len(await recorded_credits(pg)) == 3

    current = await owner._direct_current(pg, pg.import_id)
    debit = next(item for item in current.items if item.id == pg.rows[2])
    async with pg.factory.begin() as session:
        declared = await no_cfdi.declare_no_cfdi_items(
            session,
            actor_id=pg.actor.id,
            import_id=pg.import_id,
            item_ids=[pg.rows[2]],
            expected_versions={str(debit.id): debit.source_version},
            expected_source_version=current.source_version,
            reason="Synthetic no-CFDI debit for the final cut",
            request_key="frozen-statement-preparation",
            confirmed=True,
        )
        assert declared.status == "ready", declared.reason
    current = await owner._assign_all_items(
        pg, await owner._direct_current(pg, pg.import_id)
    )
    closed = await owner._confirm(pg, await owner._cut_args(pg, current))
    assert closed.status == "recognized", closed.reason
    async with browser(pg) as client:
        response = await client.get(pg.path)
        assert response.status_code == 200
        assert not credit_forms(response)
    with pytest.raises(DirectConflict, match="direct_cut_immutable"):
        await declare(
            pg.rows[3], actor_id=pg.delegate_id, version=closed.source_version
        )
    assert len(await recorded_credits(pg)) == 3
