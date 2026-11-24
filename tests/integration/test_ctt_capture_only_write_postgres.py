"""Protected capture-only writer against the real schema on disposable PostgreSQL."""

import asyncio
import hashlib
import json
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest
from test_ctt_batch_state_postgres import batch_pg as _batch_pg
from test_ctt_batch_state_postgres import full_pg as _full_pg

pytest_plugins = ("test_ctt_staff_security_postgres",)
batch_pg = _batch_pg
full_pg = _full_pg
ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "database/migrations"
AUTHORITY = MIGRATIONS / "20261124_ctt_capture_only_authority.sql"
WRITER = MIGRATIONS / "20261124_ctt_capture_only_write.sql"
ROLLBACK = MIGRATIONS / "20261124_ctt_capture_only_write.rollback.sql"
EXECUTE = "SELECT ctt_staff_private.capture_only_execute($1, $2)"
SIGNATURES = [
    "ctt_staff_private.current_exact_capture_row(text,uuid)",
    "ctt_staff_private.guard_legacy_v2_boundary()",
    "ctt_staff_private.deny_staff_write()",
    "ctt_staff_private.batch_lock_capture_source_pages(uuid,jsonb,uuid)",
]


async def connect(spec, role="postgres"):
    host, port, database = spec
    return await asyncpg.connect(host=host, port=port, database=database, user=role)


async def definitions(conn):
    return [
        await conn.fetchval("SELECT pg_get_functiondef(to_regprocedure($1))", name)
        for name in SIGNATURES
    ]


def test_existing_individual_capture_still_works_with_capture_only_installed(
    full_pg, tmp_path, monkeypatch
):
    from test_ctt_batch_acceptance_postgres import (
        test_individual_v2_real_capture_with_batch_migrations_installed as individual,
    )

    original_read = Path.read_text
    applied = []

    def read_with_capture_only(path, *args, **kwargs):
        value = original_read(path, *args, **kwargs)
        if path == MIGRATIONS / "20261109_ctt_batch_consent.sql":
            for migration in (AUTHORITY, WRITER):
                value += "\n" + original_read(migration, *args, **kwargs)
                applied.append(migration)
        return value

    monkeypatch.setattr(Path, "read_text", read_with_capture_only)
    individual(full_pg, tmp_path, monkeypatch)
    assert applied == [AUTHORITY, WRITER]


def test_capture_only_writer_migration_preserves_legacy_acl_and_empty_rollback(
    batch_pg,
):
    async def check():
        connection = await connect(batch_pg)
        try:
            previous = await definitions(connection)
            await connection.execute(AUTHORITY.read_text())
            await connection.execute(WRITER.read_text())
            assert await definitions(connection) != previous
            assert not await connection.fetchval(
                "SELECT has_function_privilege('devnous_user', "
                "'ctt_staff_private.capture_only_execute(uuid,text)', 'EXECUTE')"
            )
            assert not await connection.fetchval(
                "SELECT has_function_privilege('ctt_full_writer', "
                "'ctt_staff_private.capture_only_execute(uuid,text)', 'EXECUTE')"
            )
            assert not await connection.fetchval(
                "SELECT has_table_privilege('devnous_user', "
                "'ctt_staff_private.capture_only_pending_teams', 'SELECT')"
            )
            assert not await connection.fetchval(
                "SELECT public.ctt_capture_only_pending($1)", uuid4()
            )
            await connection.execute(ROLLBACK.read_text())
            assert await definitions(connection) == previous
        finally:
            await connection.close()

    asyncio.run(check())


def extraction(team_name, page):
    return {
        "team": {
            "name": team_name,
            "gender": "varonil",
            "category": "Juvenil",
            "state": "Oaxaca",
            "municipality": "Oaxaca de Juárez",
        },
        "players": [
            {
                "first_name": "Persona",
                "surnames": "Prueba",
                "birth_date": "2010-11-31",
                "slot_ref": f"page:{page}:jugador_1",
                "governance_state": "ACTIVE",
            },
            {
                "first_name": "Fuera",
                "surnames": "Recorte",
                "birth_date": "2010-11-30",
                "slot_ref": f"page:{page + 99}:jugador_2",
            },
        ],
        "staff": [
            {
                "role": "director_tecnico",
                "slot": 1,
                "presence": "present",
                "first_name": "Cuerpo",
                "last_name": "Técnico",
                "slot_ref": f"page:{page}:director_tecnico",
                "evidence": {},
            },
            {
                "role": "auxiliar",
                "slot": 2,
                "presence": "uncertain",
                "slot_ref": f"page:{page}:auxiliar",
                "evidence": {},
            },
        ],
    }


def test_capture_only_writer_requires_consent_and_reuses_exact_result(batch_pg):
    from test_ctt_capture_only_authority_postgres import (
        ISSUER,
        WORKFLOW,
        WRITER as WRITER_ROLE,
        authorize_capture_only,
        capture_only_document,
        seal_capture_only_documents,
        seed_capture_only_authority,
        stage_capture_only,
    )

    async def check():
        admin = await connect(batch_pg)
        workflow = await connect(batch_pg, WORKFLOW)
        issuer = await connect(batch_pg, ISSUER)
        writer = await connect(batch_pg, WRITER_ROLE)
        retry = await connect(batch_pg, WRITER_ROLE)
        try:
            await admin.execute(AUTHORITY.read_text())
            await admin.execute(WRITER.read_text())
            auth = await seed_capture_only_authority(admin)
            await admin.execute(
                "INSERT INTO ctt_staff_private.effect_keys(kid,secret,not_before,not_after) "
                "VALUES('capture-only-test', $1, now() - interval '1 hour', now() + interval '1 hour')",
                b"c" * 32,
            )
            await admin.execute(
                "INSERT INTO ctt_staff_private.effect_writers(writer_role,kid) "
                "VALUES($1,'capture-only-test')",
                WRITER_ROLE,
            )
            await admin.execute(
                "GRANT EXECUTE ON FUNCTION ctt_staff_private.capture_only_execute(uuid,text) "
                f"TO {WRITER_ROLE}"
            )
            auth["manifests"] = [auth["manifest"]]
            original = capture_only_document(
                auth["manifest"],
                hashlib.sha256(b"writer-original").hexdigest(),
                "b" * 64,
                [3, 4],
                extraction("Caso de prueba", 3),
            )
            taken = capture_only_document(
                auth["manifest"],
                hashlib.sha256(b"writer-preexisting").hexdigest(),
                "c" * 64,
                [1, 2],
                extraction("Preexistente", 1),
            )
            reserve = capture_only_document(
                auth["manifest"],
                hashlib.sha256(b"writer-revoked").hexdigest(),
                "d" * 64,
                [1, 2],
                extraction("Autorización revocada", 1),
            )
            documents = [original, taken, reserve]
            await seal_capture_only_documents(admin, auth, documents)
            run = await stage_capture_only(workflow, auth, documents)
            doc_id = original["document_id"]
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await writer.fetchval(EXECUTE, run, doc_id)
            await authorize_capture_only(workflow, issuer, auth, run)

            # Simulate the existing writer winning the same physical-source
            # lock and committing its official result while this call waits.
            preexisting_id = uuid4()
            source_pages = json.dumps(
                [
                    {"pdf_sha256": taken["pdf_sha256"], "pdf_page": page}
                    for page in taken["source_pages"]
                ]
            )
            async with admin.transaction():
                operation_id = uuid4()
                await admin.fetchval(
                    "SELECT ctt_staff_private.batch_lock_capture_source_pages($1,$2::jsonb,$3)",
                    auth["edition"],
                    source_pages,
                    operation_id,
                )
                waiting = asyncio.create_task(
                    writer.fetchval(EXECUTE, run, taken["document_id"])
                )
                for _ in range(100):
                    if await admin.fetchval(
                        "SELECT EXISTS(SELECT FROM pg_locks WHERE pid=$1 AND locktype='advisory' AND NOT granted)",
                        writer.get_server_pid(),
                    ):
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail(
                        "capture-only writer did not wait on the shared source lock"
                    )
                await admin.execute(
                    "INSERT INTO public.copa_telmex_teams (id,name,tournament_slug,created_at) "
                    "VALUES($1,'Preexistente','copa-telmex-2026',now())",
                    preexisting_id,
                )
                await admin.execute(
                    "INSERT INTO ctt_staff_private.review_batch_page_consumptions "
                    "(edition_id,pdf_sha256,pdf_page,operation_id,attempt_id,result_id,team_id) "
                    "SELECT $1,$2,page,$3,$4,$5,$6 FROM unnest($7::integer[]) page",
                    auth["edition"],
                    taken["pdf_sha256"],
                    operation_id,
                    uuid4(),
                    uuid4(),
                    preexisting_id,
                    taken["source_pages"],
                )
            existing_result = json.loads(await waiting)
            assert existing_result["status"] == "already_captured"
            assert existing_result["team_id"] == str(preexisting_id)
            assert existing_result["teams"] == 0
            assert not await admin.fetchval(
                "SELECT public.ctt_capture_only_pending($1)", preexisting_id
            )

            # The official Team insert succeeds before staff. Force a failure
            # in the last insert and verify that the whole team rolls back.
            await admin.execute(
                "CREATE FUNCTION public.ctt_test_staff_abort() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'fixture abort'; END $$; "
                "CREATE TRIGGER ctt_test_staff_abort BEFORE INSERT "
                "ON public.copa_telmex_team_staff FOR EACH ROW "
                "EXECUTE FUNCTION public.ctt_test_staff_abort()"
            )
            with pytest.raises(asyncpg.RaiseError, match="fixture abort"):
                await writer.fetchval(EXECUTE, run, doc_id)
            assert not await admin.fetchval(
                "SELECT EXISTS(SELECT FROM public.copa_telmex_teams WHERE name='Caso de prueba')"
            )
            await admin.execute(
                "DROP TRIGGER ctt_test_staff_abort ON public.copa_telmex_team_staff; "
                "DROP FUNCTION public.ctt_test_staff_abort()"
            )
            first, repeated = await asyncio.gather(
                writer.fetchval(EXECUTE, run, doc_id),
                retry.fetchval(EXECUTE, run, doc_id),
            )
            assert first == repeated
            result = json.loads(first)
            assert {
                key: result[key]
                for key in (
                    "teams",
                    "players",
                    "staff",
                    "omitted_players",
                    "omitted_staff",
                    "missing_player_dates",
                )
            } == {
                "teams": 1,
                "players": 1,
                "staff": 1,
                "omitted_players": 1,
                "omitted_staff": 1,
                "missing_player_dates": 1,
            }
            assert result["status"] == "captured"
            selected_team = UUID(result["team_id"])
            assert await admin.fetchval(
                "SELECT public.ctt_capture_only_pending($1)", selected_team
            )
            assert [
                row["governance_state"]
                for row in await admin.fetch(
                    "SELECT governance_state FROM public.copa_telmex_players WHERE team_id=$1"
                    " UNION ALL "
                    "SELECT governance_state FROM public.copa_telmex_team_staff WHERE team_id=$1",
                    selected_team,
                )
            ] == ["PENDING_ELIGIBILITY", "PENDING_ELIGIBILITY"]
            assert not await admin.fetchval(
                "SELECT EXISTS(SELECT FROM ctt_staff_private.capture_only_writer_rows)"
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await admin.execute(
                    "UPDATE public.copa_telmex_players SET governance_state='ACTIVE' WHERE team_id=$1",
                    selected_team,
                )
            with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                await admin.fetchval(
                    "SELECT ctt_staff_private.batch_lock_capture_source_pages($1,$2::jsonb,$3)",
                    auth["edition"],
                    json.dumps([{"pdf_sha256": original["pdf_sha256"], "pdf_page": 3}]),
                    uuid4(),
                )
            another = {**auth, "manifests": [auth["second_manifest"]]}
            overlapping = capture_only_document(
                another["second_manifest"],
                hashlib.sha256(b"writer-overlap").hexdigest(),
                original["pdf_sha256"],
                [4, 5],
                extraction("Otra ficha", 4),
            )
            ambiguous_name = capture_only_document(
                another["second_manifest"],
                hashlib.sha256(b"writer-similar-name").hexdigest(),
                "e" * 64,
                [1, 2],
                extraction("Caso de prueba", 1),
            )
            await seal_capture_only_documents(
                admin, another, [overlapping, ambiguous_name]
            )
            another_run = await stage_capture_only(
                workflow, another, [overlapping, ambiguous_name]
            )
            await authorize_capture_only(workflow, issuer, another, another_run)
            for document, reason in (
                (overlapping, "SOURCE_OVERLAP"),
                (ambiguous_name, "POSSIBLE_DUPLICATE_TEAM"),
            ):
                omitted = json.loads(
                    await writer.fetchval(EXECUTE, another_run, document["document_id"])
                )
                assert omitted["status"] == "omitted"
                assert omitted["reason"] == reason
                assert "team_id" not in omitted
            # Recover exact provenance against a separately approved run.
            cross_run = await stage_capture_only(workflow, auth, documents)
            await authorize_capture_only(workflow, issuer, auth, cross_run)
            existing_again = json.loads(
                await writer.fetchval(EXECUTE, cross_run, doc_id)
            )
            assert existing_again["status"] == "already_captured"
            assert existing_again["team_id"] == str(selected_team)
            assert existing_again["teams"] == 0

            await workflow.fetchval(
                "SELECT ctt_staff_private.capture_only_revoke($1,$2)",
                auth["account"],
                run,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await writer.fetchval(EXECUTE, run, reserve["document_id"])
            assert await writer.fetchval(EXECUTE, run, doc_id) == first
            with pytest.raises(
                asyncpg.RaiseError, match="deactivate without deleting history"
            ):
                await admin.execute(ROLLBACK.read_text())
        finally:
            for connection in (retry, writer, issuer, workflow, admin):
                await connection.close()

    asyncio.run(check())
