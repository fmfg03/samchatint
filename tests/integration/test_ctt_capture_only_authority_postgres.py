"""Tests with dedicated service roles on a restored, disposable PostgreSQL."""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
import time
from uuid import UUID, uuid4

import asyncpg
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from devnous.copa_telmex.staff_batch_contracts import canonical
from test_ctt_batch_state_postgres import batch_pg as _batch_pg
from test_ctt_full_runtime_postgres import full_pg as _full_pg


pytest_plugins = ("test_ctt_staff_security_postgres",)
full_pg = _full_pg
batch_pg = _batch_pg
ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "database/migrations/20261124_ctt_capture_only_authority.sql"
ROLLBACK = ROOT / "database/migrations/20261124_ctt_capture_only_authority.rollback.sql"
WORKFLOW = "ctt_full_channel"
ISSUER = "ctt_full_issuer"
WRITER = "ctt_full_writer"
EDITION = UUID("47bcc601-929a-4a8a-9005-99f10ee1aa58")
KID = "ctt-capture-only-test"
SCHEMA = "ctt.capture-only-consent.v1"


async def connect_capture_only(database, role="postgres"):
    host, port, name = database
    return await asyncpg.connect(host=host, port=port, database=name, user=role)


async def seed_capture_only_authority(conn, *, passkey=None, manifests=None, project_id=None):
    """Create test-only authority separated by the actual SQL role gates."""
    project, principal, account = project_id or uuid4(), uuid4(), uuid4()
    manifests = manifests or ["a" * 64, "b" * 64]
    if passkey is None:
        credential_id = b"synthetic-capture-only-credential"
        attested_credential = b"synthetic-record"
    else:
        credential_id = passkey.credential_id
        attested_credential = bytes(passkey)
    key = Ed25519PrivateKey.generate()
    await conn.execute(
        "INSERT INTO public.tournaments(id,name) VALUES($1,'Synthetic capture only')",
        project,
    )
    await conn.execute(
        "INSERT INTO public.copa_telmex_tournament_editions"
        "(id,tournament_id,edition_year,roster_slug) VALUES($1,$2,2026,'copa-telmex-2026')",
        EDITION,
        project,
    )
    await conn.execute(
        "INSERT INTO ctt_staff_private.review_principals(principal_id,active) VALUES($1,true)",
        principal,
    )
    await conn.execute(
        "INSERT INTO ctt_staff_private.review_credentials"
        "(credential_id,principal_id,attested_credential,user_handle)"
        " VALUES($1,$2,$3,'synthetic-user'::bytea)",
        credential_id,
        principal,
        attested_credential,
    )
    await conn.execute(
        "INSERT INTO ctt_staff_private.review_account_links"
        "(backend_pin,account_id,tenant_id,edition_id,principal_id,actor_role,active)"
        " VALUES('synthetic',$1,'ctt',$2,$3,'operator',true)",
        account,
        EDITION,
        principal,
    )
    await conn.execute(
        "INSERT INTO ctt_staff_private.review_faculties"
        "(principal_id,tenant_id,edition_id,faculty,valid_from,valid_until)"
        " VALUES($1,'ctt',$2,'capture_staff_v2',now()-interval '1 minute',now()+interval '1 hour')",
        principal,
        EDITION,
    )
    await conn.execute(
        "INSERT INTO ctt_staff_private.review_batch_services"
        "(service_role,kind,backend_pin,signing_kid,public_key,valid_from,valid_until) VALUES"
        " ($1,'workflow','synthetic',null,null,now()-interval '1 minute',now()+interval '1 hour'),"
        " ($2,'issuer','synthetic',$4,$5,now()-interval '1 minute',now()+interval '1 hour'),"
        " ($3,'writer','synthetic',null,null,now()-interval '1 minute',now()+interval '1 hour')",
        WORKFLOW,
        ISSUER,
        WRITER,
        KID,
        key.public_key().public_bytes_raw(),
    )
    for role, signatures in (
        (
            WORKFLOW,
            (
                "capture_only_stage(uuid,uuid,text[],jsonb)",
                "capture_only_status(uuid,uuid)",
                "capture_only_challenge(uuid,uuid)",
                "capture_only_revoke(uuid,uuid)",
            ),
        ),
        (
            ISSUER,
            (
                "capture_only_load_consent_context(uuid)",
                "capture_only_register_consent(uuid,bytea)",
            ),
        ),
        (WRITER, ("capture_only_execution_documents(uuid)",)),
    ):
        await conn.execute(
            "GRANT EXECUTE ON FUNCTION "
            + ", ".join("ctt_staff_private." + signature for signature in signatures)
            + " TO "
            + role
        )
    return {
        "account": account,
        "principal": principal,
        "edition": EDITION,
        "project": project,
        "manifest": manifests[0],
        "second_manifest": manifests[-1],
        "manifests": manifests,
        "credential_id": credential_id,
        "key": key,
    }


def capture_only_document(manifest, digest, pdf_hash, pages, payload):
    raw = canonical(payload)
    return {
        "manifest_sha256": manifest,
        "document_id": digest,
        "pdf_sha256": pdf_hash,
        "source_pages": pages,
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "payload_json": raw.decode(),
    }


async def seal_capture_only_documents(conn, auth, documents):
    lines = ["ctt.capture-only-documents.v1"]
    for doc in sorted(documents, key=lambda item: item["document_id"]):
        lines.append(
            ":".join(
                (
                    doc["document_id"],
                    doc["manifest_sha256"],
                    doc["pdf_sha256"],
                    ",".join(map(str, doc["source_pages"])),
                    doc["payload_sha256"],
                )
            )
        )
    digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    await conn.execute(
        "INSERT INTO ctt_staff_private.capture_only_faculties"
        "(backend_pin,account_id,principal_id,credential_id,tenant_id,edition_id,"
        "manifest_hashes,document_set_sha256,valid_from,valid_until,approval_ref)"
        " VALUES('synthetic',$1,$2,$3,'ctt',$4,$5,$6,"
        "now()-interval '1 minute',now()+interval '1 hour',$7)",
        auth["account"],
        auth["principal"],
        auth["credential_id"],
        EDITION,
        auth["manifests"],
        digest,
        "sha256:" + "c" * 64,
    )


async def stage_capture_only(workflow, auth, documents, *, run_id=None):
    run = run_id or uuid4()
    await workflow.fetchval(
        "SELECT ctt_staff_private.capture_only_stage($1,$2,$3,$4::jsonb)",
        auth["account"],
        run,
        auth["manifests"],
        json.dumps(documents),
    )
    return run


def sign_consent(auth, context, **overrides):
    """A fixture for the trusted SQL caller; WebAuthn is tested above SQL."""
    stamp = int(time.time())
    fields = (
        "consent_id",
        "challenge_id",
        "run_id",
        "principal_id",
        "credential_id",
        "root_hash",
        "capability_version",
        "credential_version",
        "principal_version",
        "account_version",
        "service_version",
        "auth_profile",
        "backup_eligible",
        "backup_state",
        "auth_policy_hash",
    )
    body = {name: context[name] for name in fields}
    body.update(
        schema=SCHEMA,
        kid=KID,
        counter_before=context["sign_count"],
        counter_after=context["sign_count"] + 1,
        issued_at=stamp,
        expires_at=min(stamp + 3600, context["authority_deadline"]),
    )
    body.update(overrides)
    signature = auth["key"].sign(SCHEMA.encode("ascii") + b"\0" + canonical(body))
    return canonical({"body": body, "signature": base64.b64encode(signature).decode()})


async def authorize_capture_only(workflow, issuer, auth, run_id):
    challenge = json.loads(
        await workflow.fetchval(
            "SELECT ctt_staff_private.capture_only_challenge($1,$2)", auth["account"], run_id
        )
    )
    challenge_id = UUID(challenge["challenge_id"])
    async with issuer.transaction():
        context = json.loads(
            await issuer.fetchval(
                "SELECT ctt_staff_private.capture_only_load_consent_context($1)", challenge_id
            )
        )
        proof = sign_consent(auth, context)
        accepted = json.loads(
            await issuer.fetchval(
                "SELECT ctt_staff_private.capture_only_register_consent($1,$2)",
                challenge_id,
                proof,
            )
        )
    assert accepted["status"] == "authorized"
    return challenge_id, proof


def test_capture_only_owner_boundary_and_unused_rollback(batch_pg):
    async def check():
        admin = await connect_capture_only(batch_pg)
        try:
            previous = await admin.fetchval(
                "SELECT attacl::text FROM pg_attribute"
                " WHERE attrelid='public.copa_telmex_tournament_editions'::regclass"
                " AND attname='roster_slug'"
            )
            await admin.execute(MIGRATION.read_text())
            for role in (WORKFLOW, ISSUER, WRITER, "devnous_user"):
                assert not await admin.fetchval(
                    "SELECT has_function_privilege($1,"
                    "'ctt_staff_private.capture_only_challenge(uuid,uuid)','EXECUTE')",
                    role,
                )
                assert not await admin.fetchval(
                    "SELECT has_table_privilege($1,'ctt_staff_private.capture_only_runs','SELECT')",
                    role,
                )
            await admin.execute(ROLLBACK.read_text())
            assert not await admin.fetchval(
                "SELECT to_regclass('ctt_staff_private.capture_only_runs')"
            )
            assert await admin.fetchval(
                "SELECT attacl::text FROM pg_attribute"
                " WHERE attrelid='public.copa_telmex_tournament_editions'::regclass"
                " AND attname='roster_slug'"
            ) == previous
        finally:
            await admin.close()

    asyncio.run(check())


def test_capture_only_plan_signature_replay_expiry_and_revocation(batch_pg):
    async def check():
        admin = await connect_capture_only(batch_pg)
        workflow = await connect_capture_only(batch_pg, WORKFLOW)
        issuer = await connect_capture_only(batch_pg, ISSUER)
        writer = await connect_capture_only(batch_pg, WRITER)
        try:
            await admin.execute(MIGRATION.read_text())
            auth = await seed_capture_only_authority(admin)
            payload = {"team": {}, "players": [], "staff": []}
            documents = [
                capture_only_document(auth["manifest"], "1" * 64, "3" * 64, [1, 2], payload),
                capture_only_document(auth["second_manifest"], "2" * 64, "3" * 64, [3], payload),
            ]
            await seal_capture_only_documents(admin, auth, documents)
            bad_payload = [documents[0], {**documents[1], "payload_json": '{"name":"changed"}'}]
            with pytest.raises(asyncpg.InvalidParameterValueError, match="payload mismatch"):
                await stage_capture_only(workflow, auth, bad_payload)
            oversized_staff = capture_only_document(
                auth["second_manifest"], "2" * 64, "3" * 64, [3], {**payload, "staff": [{}, {}, {}]}
            )
            with pytest.raises(asyncpg.InvalidParameterValueError, match="exceeds limits"):
                await stage_capture_only(workflow, auth, [documents[0], oversized_staff])
            duplicated = [documents[0], {**documents[1], "source_pages": [2]}]
            with pytest.raises(asyncpg.InvalidParameterValueError, match="duplicate physical page"):
                await stage_capture_only(workflow, auth, duplicated)
            assert await admin.fetchval("SELECT count(*) FROM ctt_staff_private.capture_only_runs") == 0
            run_id = await stage_capture_only(workflow, auth, documents)
            await stage_capture_only(workflow, auth, list(reversed(documents)), run_id=run_id)
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="set is not authorized"):
                await stage_capture_only(
                    workflow, auth, [documents[0], {**documents[1], "source_pages": [5]}],
                    run_id=run_id,
                )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await writer.fetchval(
                    "SELECT ctt_staff_private.capture_only_execution_documents($1)", run_id
                )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await workflow.fetchval(
                    "SELECT ctt_staff_private.capture_only_status($1,$2)", uuid4(), run_id
                )
            challenge_id, proof = await authorize_capture_only(workflow, issuer, auth, run_id)
            status_before = json.loads(
                await workflow.fetchval(
                    "SELECT ctt_staff_private.capture_only_status($1,$2)",
                    auth["account"],
                    run_id,
                )
            )
            assert status_before["challenge_id"] == str(challenge_id)
            assert status_before["result_count"] == 0
            await issuer.fetchval(
                "SELECT ctt_staff_private.capture_only_register_consent($1,$2)",
                challenge_id,
                proof,
            )
            assert (
                await admin.fetchval("SELECT sign_count FROM ctt_staff_private.review_credentials")
                == 1
            )
            assert json.loads(
                await writer.fetchval(
                    "SELECT ctt_staff_private.capture_only_execution_documents($1)", run_id
                )
            ) == {
                "run_id": str(run_id),
                "state": "authorized",
                "document_ids": ["1" * 64, "2" * 64],
                "plan_sha256": status_before["plan_sha256"],
                "proof_bytes": base64.b64encode(proof).decode(),
            }
            await admin.execute(
                "UPDATE ctt_staff_private.review_batch_services SET public_key=$1 WHERE service_role=$2",
                Ed25519PrivateKey.generate().public_key().public_bytes_raw(),
                ISSUER,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="authority expired"):
                await writer.fetchval(
                    "SELECT ctt_staff_private.capture_only_execution_documents($1)", run_id
                )
            await admin.execute(
                "UPDATE ctt_staff_private.capture_only_runs SET valid_until=now()-interval '1 minute'"
            )
            assert json.loads(
                await workflow.fetchval(
                    "SELECT ctt_staff_private.capture_only_status($1,$2)",
                    auth["account"],
                    run_id,
                )
            )["state"] == "expired"
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await writer.fetchval(
                    "SELECT ctt_staff_private.capture_only_execution_documents($1)", run_id
                )
            revoked = await workflow.fetchval(
                "SELECT ctt_staff_private.capture_only_revoke($1,$2)", auth["account"], run_id
            )
            assert json.loads(revoked)["state"] == "revoked"
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await issuer.fetchval(
                    "SELECT ctt_staff_private.capture_only_register_consent($1,$2)",
                    challenge_id,
                    proof,
                )
            with pytest.raises(asyncpg.RaiseError, match="in use"):
                async with admin.transaction():
                    await admin.execute(ROLLBACK.read_text())
            writer_migration = ROOT / "database/migrations/20261124_ctt_capture_only_write.sql"
            await admin.execute(writer_migration.read_text())
            receipts = [
                {"status": "omitted", "run_id": str(run_id), "document_id": item["document_id"]}
                for item in documents
            ]
            for receipt in receipts:
                await admin.execute(
                    "INSERT INTO ctt_staff_private.capture_only_results"
                    "(run_id,document_id,receipt_id,writer_xid,result)"
                    " VALUES($1,$2,gen_random_uuid(),pg_current_xact_id(),$3::jsonb)",
                    run_id,
                    receipt["document_id"],
                    json.dumps(receipt),
                )
            assert json.loads(
                await writer.fetchval(
                    "SELECT ctt_staff_private.capture_only_execution_documents($1)", run_id
                )
            ) == {
                "run_id": str(run_id),
                "state": "completed",
                "document_ids": ["1" * 64, "2" * 64],
                "plan_sha256": status_before["plan_sha256"],
                "receipts": receipts,
            }
        finally:
            await writer.close()
            await issuer.close()
            await workflow.close()
            await admin.close()

    asyncio.run(check())
