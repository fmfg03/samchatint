from __future__ import annotations

import base64
import hashlib
import json
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from devnous.copa_telmex.batch_admission import (
    SCHEMA_VERSION,
    STAFF_ROLES,
    canonical_bytes,
    sha256_value,
    validate_manifest,
)
from devnous.copa_telmex.staff_batch_authorization import (
    CAPTURE_ONLY_CONSENT_SCHEMA,
    CONSENT_SCHEMA,
    BatchAuthorizationDenied,
    sign_batch_proof,
    verify_batch_proof,
)
from devnous.copa_telmex.staff_batch_contracts import canonical
from devnous.copa_telmex.staff_batch_store import BatchDenied
from devnous.copa_telmex.staff_capture_only import (
    EDITION,
    EDITION_ID,
    CaptureOnlyIssuer,
    execute_capture_only,
    prepare_documents,
)
from devnous.copa_telmex.staff_signed_assertion import PLATFORM_POLICY_HASH


def write_source(tmp_path):
    import fitz

    path = tmp_path / "original.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((25, 25), "Synthetic roster")
        pdf.save(path)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def write_manifest(tmp_path, pdf, digest, *, pages=None, filename="manifest.json"):
    pages = pages or [1]
    staff = []
    for slot, role in enumerate(STAFF_ROLES, 1):
        basis = {"role": role, "slot": slot, "slot_ref": f"p1:{role}", "evidence": {}}
        staff.append(
            {**basis, "staff_entry_id": sha256_value(basis), "presence": "uncertain"}
        )
    doc = {
        "document_id": sha256_value(
            {"edition_id": EDITION_ID, "pdf_sha256": digest, "pages": pages}
        ),
        "pdf": pdf.name,
        "pdf_sha256": digest,
        "pages": pages,
        "extraction": {
            "team": {"name": "Synthetic Team"},
            "players": [
                {"first_name": "Example", "surnames": "Player", "birth_date": None}
            ],
            "staff": staff,
        },
    }
    plan = validate_manifest(
        {"schema_version": SCHEMA_VERSION, "edition": EDITION, "documents": [doc]}
    )
    path = tmp_path / filename
    path.write_bytes(canonical_bytes(plan))
    return path, plan


def test_exact_editional_source_and_null_day_survive_preparation(tmp_path):
    pdf, digest = write_source(tmp_path)
    path, manifest = write_manifest(tmp_path, pdf, digest)
    hashes, documents = prepare_documents([path], tmp_path)
    assert hashes == [manifest["manifest_sha256"]]
    assert documents[0]["source_pages"] == [1]
    assert (
        json.loads(documents[0]["payload_json"])
        == manifest["documents"][0]["extraction"]
    )
    assert (
        hashlib.sha256(documents[0]["payload_json"].encode()).hexdigest()
        == documents[0]["payload_sha256"]
    )
    with pytest.raises(BatchDenied):
        prepare_documents([path, path], tmp_path)
    pdf.write_bytes(pdf.read_bytes() + b"not the same PDF")
    with pytest.raises(BatchDenied):
        prepare_documents([path], tmp_path)


def test_reject_source_page_outside_verified_original(tmp_path):
    pdf, digest = write_source(tmp_path)
    path, _ = write_manifest(tmp_path, pdf, digest, pages=[2])
    with pytest.raises(BatchDenied):
        prepare_documents([path], tmp_path)


@pytest.mark.asyncio
async def test_only_authorized_id_list_flows_to_writer_and_retry_reuses_results():
    run = uuid4()
    identifiers = ["a" * 64, "b" * 64]
    root_hash = "d" * 64
    key = Ed25519PrivateKey.generate()
    pins = {"issuer": key.public_key().public_bytes_raw()}
    now = int(time.time())
    claims = {
        "schema": CAPTURE_ONLY_CONSENT_SCHEMA,
        "kid": "issuer",
        "run_id": str(run),
        "consent_id": str(uuid4()),
        "challenge_id": str(uuid4()),
        "principal_id": str(uuid4()),
        "root_hash": root_hash,
        "credential_id": base64.b64encode(b"fake-credential").decode(),
        "account_version": 1,
        "principal_version": 1,
        "credential_version": 1,
        "capability_version": 1,
        "service_version": 1,
        "counter_before": 0,
        "counter_after": 1,
        "auth_profile": "device-counter-v1",
        "auth_policy_hash": None,
        "backup_eligible": False,
        "backup_state": False,
        "issued_at": now,
        "expires_at": now + 300,
    }
    approval = sign_batch_proof(claims, signing_key=key)
    other_signature = sign_batch_proof(claims, signing_key=Ed25519PrivateKey.generate())
    results = [
        {
            "run_id": str(run),
            "document_id": identifiers[0],
            "status": "captured",
            "teams": 1,
            "players": 2,
            "staff": 1,
        },
        {
            "run_id": str(run),
            "document_id": identifiers[1],
            "status": "already_captured",
        },
    ]

    class Pool:
        def __init__(self):
            self.calls = []
            self.proof = other_signature
            self.completed = False

        async def fetchval(self, statement, *args):
            self.calls.append(args)
            if "execution_documents" in statement:
                plan = {"run_id": str(run), "document_ids": identifiers}
                if self.completed:
                    return {**plan, "state": "completed", "receipts": results}
                return {
                    **plan,
                    "state": "authorized",
                    "plan_sha256": root_hash,
                    "proof_bytes": base64.b64encode(self.proof).decode(),
                }
            assert not self.completed
            return results[identifiers.index(args[1])]

    pool = Pool()
    expected = {
        "run_id": str(run),
        "documents": 2,
        "captured": 1,
        "already_captured": 1,
        "teams": 1,
        "players": 2,
        "staff": 1,
        "omitted_players": 0,
        "omitted_staff": 0,
        "missing_player_dates": 0,
        "missing_staff_dates": 0,
    }
    with pytest.raises(BatchAuthorizationDenied):
        await execute_capture_only(pool, run, issuer_public_keys=pins)
    assert pool.calls == [(run,)]
    pool.proof = approval
    assert await execute_capture_only(pool, run, issuer_public_keys=pins) == expected
    pool.completed = True
    assert await execute_capture_only(pool, run, issuer_public_keys={}) == expected
    assert pool.calls == [
        (run,),
        (run,),
        (run, identifiers[0]),
        (run, identifiers[1]),
        (run,),
    ]


@pytest.mark.asyncio
async def test_genuine_origin_bound_passkey_creates_only_capture_only_proof(
    monkeypatch,
):
    from fido2.cose import ES256
    from fido2.webauthn import (
        AttestedCredentialData,
        AuthenticationResponse,
        AuthenticatorAssertionResponse,
        AuthenticatorData,
        CollectedClientData,
    )
    import staff_review_issuer_v2

    key = Ed25519PrivateKey.generate()
    device = ec.generate_private_key(ec.SECP256R1())
    credential_id = b"synthetic-only"
    credential = AttestedCredentialData.create(
        bytes(16), credential_id, ES256.from_cryptography_key(device.public_key())
    )
    run, challenge_id, actor, consent = [uuid4() for _ in range(4)]
    raw_challenge = b"C" * 32
    now = int(time.time())
    root = canonical({"schema": "synthetic-test-plan", "run_id": str(run)})
    digest = hashlib.sha256(root).hexdigest()

    def b64(value):
        return base64.b64encode(value).decode()

    state = {
        "run_id": str(run),
        "challenge_id": str(challenge_id),
        "consent_id": str(consent),
        "principal_id": str(actor),
        "issuer_kid": "issuer",
        "root_bytes": b64(root),
        "root_hash": digest,
        "issuer_public_key": b64(key.public_key().public_bytes_raw()),
        "credential_id": b64(credential_id),
        "attested_credential": b64(credential),
        "user_handle": b64(b"synthetic-handle"),
        "sign_count": 0,
        "auth_profile": "platform-passkey-v1",
        "backup_eligible": True,
        "challenge_bytes": b64(raw_challenge),
        "issued_at_seconds": now - 1,
        "expires_at_seconds": now + 180,
        "authority_deadline": now + 1800,
        "account_version": 1,
        "principal_version": 1,
        "credential_version": 1,
        "capability_version": 1,
        "service_version": 1,
    }

    class FixturePool:
        proof = None

        @asynccontextmanager
        async def acquire(self):
            yield self

        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetchval(self, statement, challenge, *proof):
            assert challenge == challenge_id
            if "load_consent_context" in statement:
                if self.proof is not None:
                    return {**state, "retained": True, "proof_bytes": b64(self.proof)}
                return state
            self.proof = proof[0]
            return {
                "consent_id": str(consent),
                "proof_hash": hashlib.sha256(self.proof).hexdigest(),
            }

    async def isolated_connection(_):
        return None

    def assertion(origin):
        client = CollectedClientData.create(
            "webauthn.get", raw_challenge, origin, cross_origin=False
        )
        authenticator = AuthenticatorData.create(
            hashlib.sha256(b"sam.chat").digest(),
            AuthenticatorData.FLAG.UP
            | AuthenticatorData.FLAG.UV
            | AuthenticatorData.FLAG.BE
            | AuthenticatorData.FLAG.BS,
            0,
        )
        response = AuthenticationResponse(
            raw_id=credential_id,
            response=AuthenticatorAssertionResponse(
                client_data=client,
                authenticator_data=authenticator,
                signature=device.sign(
                    authenticator + client.hash, ec.ECDSA(hashes.SHA256())
                ),
                user_handle=b"synthetic-handle",
            ),
        )
        return canonical(json.loads(json.dumps(dict(response))))

    monkeypatch.setattr(
        staff_review_issuer_v2, "_check_connection", isolated_connection
    )
    pool = FixturePool()
    issuer = CaptureOnlyIssuer(pool, kid="issuer", key=key)
    genuine = assertion("https://sam.chat")
    with pytest.raises((ValueError, BatchDenied)):
        await issuer.issue(run, challenge_id, assertion("https://wrong.invalid"))
    with pytest.raises(BatchDenied):
        await issuer.issue(uuid4(), challenge_id, genuine)
    assert pool.proof is None
    proof = await issuer.issue(run, challenge_id, genuine)
    assert await issuer.issue(run, challenge_id, genuine) == proof
    public = {"issuer": key.public_key().public_bytes_raw()}
    claims = verify_batch_proof(
        proof, schema=CAPTURE_ONLY_CONSENT_SCHEMA, public_keys=public, now=now + 1
    )
    assert claims["run_id"] == str(run)
    assert claims["auth_policy_hash"] == PLATFORM_POLICY_HASH
    with pytest.raises(BatchAuthorizationDenied):
        verify_batch_proof(
            proof, schema=CONSENT_SCHEMA, public_keys=public, now=now + 1
        )
