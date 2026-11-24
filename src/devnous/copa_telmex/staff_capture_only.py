"""Private preparation, consent and execution for the 2026 operational roster."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from collections import Counter
from pathlib import Path
from uuid import UUID

from .batch_admission import canonical_bytes, sha256_value, validate_manifest
from .staff_batch_authorization import (
    CAPTURE_ONLY_CONSENT_SCHEMA,
    sign_batch_proof,
    verify_batch_proof,
)
from .staff_batch_contracts import canonical, strict_loads
from .staff_batch_store import BatchDenied

EDITION_ID = "47bcc601-929a-4a8a-9005-99f10ee1aa58"
TOURNAMENT_ID = "67c556df-f953-4f99-8cab-87ed4d111b05"
EDITION = {
    "tournament_id": TOURNAMENT_ID,
    "edition_year": 2026,
    "roster_slug": "copa-telmex-2026",
}
MAX_DOCUMENTS = 384
MAX_PDFS = 16
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_SOURCE_BYTES = 256 * 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{64}\Z")


def _deny():
    raise BatchDenied("REVIEW_BLOCKED") from None


def _record(raw):
    record = json.loads(raw) if isinstance(raw, str) else raw
    if type(record) is not dict:
        _deny()
    return record


def _read_input(path: Path, maximum: int) -> bytes:
    if not path.is_absolute() or path.resolve() != path or not path.is_file():
        _deny()
    with path.open("rb") as source:
        data = source.read(maximum + 1)
    if not 0 < len(data) <= maximum:
        _deny()
    return data


def _pdf_pages(source_root, filename, digest):
    import fitz

    content = _read_input(source_root / filename, MAX_SOURCE_BYTES)
    if hashlib.sha256(content).hexdigest() != digest:
        _deny()
    with fitz.open(stream=content, filetype="pdf") as source:
        if not source.is_pdf or source.needs_pass or source.page_count < 1:
            _deny()
        return source.page_count


def prepare_documents(manifests: list[Path], source_root: Path) -> tuple[list, list]:
    """Validate exact manifest bytes and originals before submitting a private plan."""
    if type(manifests) is not list or not 1 <= len(manifests) <= MAX_PDFS:
        _deny()
    if not source_root.is_absolute() or source_root.resolve() != source_root:
        _deny()
    files, seen_pages, identities, manifest_hashes, documents = {}, set(), set(), [], []
    for path in manifests:
        raw = _read_input(path, MAX_MANIFEST_BYTES)
        provided = strict_loads(raw, MAX_MANIFEST_BYTES)
        manifest = validate_manifest(provided)
        if manifest["edition"] != EDITION or canonical_bytes(manifest) != raw:
            _deny()
        manifest_hash = manifest["manifest_sha256"]
        if manifest_hash in manifest_hashes:
            _deny()
        manifest_hashes.append(manifest_hash)
        for document in manifest["documents"]:
            filename, digest = document["pdf"], document["pdf_sha256"]
            pages, identity = document["pages"], document["document_id"]
            expected_identity = sha256_value(
                {"edition_id": EDITION_ID, "pdf_sha256": digest, "pages": pages}
            )
            if identity != expected_identity or identity in identities:
                _deny()
            identities.add(identity)
            source_pages = {(digest, page) for page in pages}
            if source_pages & seen_pages:
                _deny()
            seen_pages.update(source_pages)
            if filename not in files:
                if len(files) >= MAX_PDFS:
                    _deny()
                files[filename] = (digest, _pdf_pages(source_root, filename, digest))
            admitted_digest, page_count = files[filename]
            if digest != admitted_digest or pages[-1] > page_count:
                _deny()
            payload = canonical_bytes(document["extraction"])
            documents.append(
                {
                    "manifest_sha256": manifest_hash,
                    "document_id": identity,
                    "pdf_sha256": digest,
                    "source_pages": pages,
                    "payload_sha256": document["payload_sha256"],
                    "payload_json": payload.decode("utf-8"),
                }
            )
    if not 1 <= len(documents) <= MAX_DOCUMENTS:
        _deny()
    return sorted(manifest_hashes), sorted(
        documents, key=lambda row: row["document_id"]
    )


def document_set_sha256(documents: list) -> str:
    """Bind the owner-approved document set independently of the workflow."""
    rows = []
    for doc in sorted(documents, key=lambda value: value["document_id"]):
        pages = ",".join(str(page) for page in doc["source_pages"])
        rows.append(
            ":".join(
                (
                    doc["document_id"],
                    doc["manifest_sha256"],
                    doc["pdf_sha256"],
                    pages,
                    doc["payload_sha256"],
                )
            )
        )
    return hashlib.sha256(
        ("ctt.capture-only-documents.v1\n" + "\n".join(rows)).encode()
    ).hexdigest()


class CaptureOnlyWorkflow:
    """A private workflow identity can stage a plan and request real operator UV."""

    def __init__(self, pool, issuer=None):
        self._pool, self._issuer = pool, issuer

    async def stage(self, account_id, run_id, manifest_hashes, documents):
        raw = await self._pool.fetchval(
            "SELECT ctt_staff_private.capture_only_stage($1,$2,$3,$4::jsonb)",
            account_id,
            run_id,
            manifest_hashes,
            canonical(documents).decode(),
        )
        return _record(raw)

    async def status(self, account_id, run_id):
        return _record(
            await self._pool.fetchval(
                "SELECT ctt_staff_private.capture_only_status($1,$2)",
                account_id,
                run_id,
            )
        )

    async def challenge(self, account_id, run_id, payload):
        if (
            set(payload) != {"confirmed", "plan_sha256"}
            or payload["confirmed"] is not True
        ):
            _deny()
        state = await self.status(account_id, run_id)
        if state["plan_sha256"] != payload["plan_sha256"]:
            _deny()
        value = _record(
            await self._pool.fetchval(
                "SELECT ctt_staff_private.capture_only_challenge($1,$2)",
                account_id,
                run_id,
            )
        )

        def url(value):
            raw = base64.b64decode(value, validate=True)
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

        return {
            "run_id": str(run_id),
            "challenge_id": value["challenge_id"],
            "options": {
                "publicKey": {
                    "challenge": url(value["challenge"]),
                    "rpId": "sam.chat",
                    "allowCredentials": [
                        {"type": "public-key", "id": url(value["credential_id"])}
                    ],
                    "timeout": 300000,
                    "userVerification": "required",
                }
            },
        }

    async def assertion(self, account_id, run_id, payload):
        if (
            set(payload) != {"challenge_id", "assertion"}
            or type(payload["assertion"]) is not dict
        ):
            _deny()
        challenge_id = UUID(payload["challenge_id"])
        state = await self.status(account_id, run_id)
        if state.get("challenge_id") != str(challenge_id) or self._issuer is None:
            _deny()
        await self._issuer.issue_capture_only(
            run_id, challenge_id, canonical(payload["assertion"])
        )
        return await self.status(account_id, run_id)

    async def revoke(self, account_id, run_id):
        return _record(
            await self._pool.fetchval(
                "SELECT ctt_staff_private.capture_only_revoke($1,$2)",
                account_id,
                run_id,
            )
        )


class CaptureOnlyIssuer:
    """The independent issuer owns the live credential check and atomic counter update."""

    def __init__(self, pool, *, kid, key):
        self._pool, self._kid, self._key = pool, kid, key
        self._public = {kid: key.public_key().public_bytes_raw()}

    async def issue(self, run_id: UUID, challenge_id: UUID, assertion: bytes) -> bytes:
        from staff_review_issuer_v2 import _check_connection, _response
        from staff_review_webauthn_v2 import ReviewChallenge, _validate_review_assertion

        response = _response(assertion)
        async with self._pool.acquire() as conn, conn.transaction():
            await _check_connection(conn)
            state = _record(
                await conn.fetchval(
                    "SELECT ctt_staff_private.capture_only_load_consent_context($1)",
                    challenge_id,
                )
            )
            if state.get("run_id") != str(run_id):
                _deny()
            now = int(time.time())
            root_hash = state["root_hash"]
            if state.get("retained") is True:
                proof = base64.b64decode(state["proof_bytes"], validate=True)
                claims = verify_batch_proof(
                    proof,
                    schema=CAPTURE_ONLY_CONSENT_SCHEMA,
                    public_keys=self._public,
                    now=now,
                )
                if (
                    claims["challenge_id"] != str(challenge_id)
                    or claims["run_id"] != str(run_id)
                    or claims["root_hash"] != root_hash
                ):
                    _deny()
                return proof

            def decode(label):
                return base64.b64decode(state[label], validate=True)

            if (
                state["issuer_kid"] != self._kid
                or decode("issuer_public_key") != self._public[self._kid]
                or hashlib.sha256(decode("root_bytes")).hexdigest() != root_hash
                or state["challenge_id"] != str(challenge_id)
            ):
                _deny()
            challenge = ReviewChallenge(
                challenge_id=str(challenge_id),
                principal_id=state["principal_id"],
                scope_hash="sha256:" + root_hash,
                challenge=decode("challenge_bytes"),
                issued_at=state["issued_at_seconds"],
                expires_at=state["expires_at_seconds"],
                credential=decode("attested_credential"),
                user_handle=decode("user_handle"),
                counter=state["sign_count"],
                auth_profile=state["auth_profile"],
                backup_eligible=state["backup_eligible"],
            )
            verified = _validate_review_assertion(
                state=challenge,
                expected_principal_id=challenge.principal_id,
                expected_scope_hash=challenge.scope_hash,
                response=response,
                now=now,
            )
            if verified.credential_id != decode("credential_id"):
                _deny()
            claims = {
                "schema": CAPTURE_ONLY_CONSENT_SCHEMA,
                "kid": self._kid,
                "run_id": str(run_id),
                "challenge_id": str(challenge_id),
                "root_hash": root_hash,
                "consent_id": state["consent_id"],
                "principal_id": state["principal_id"],
                "credential_id": state["credential_id"],
                "counter_before": verified.previous_counter,
                "counter_after": verified.new_counter,
                "auth_profile": verified.auth_profile,
                "auth_policy_hash": verified.auth_policy_hash,
                "backup_eligible": verified.backup_eligible,
                "backup_state": verified.backup_state,
                "issued_at": now,
                "expires_at": min(now + 3600, int(state["authority_deadline"])),
                **{
                    field: state[field]
                    for field in (
                        "account_version",
                        "principal_version",
                        "credential_version",
                        "capability_version",
                        "service_version",
                    )
                },
            }
            proof = sign_batch_proof(claims, signing_key=self._key)
            persisted = _record(
                await conn.fetchval(
                    "SELECT ctt_staff_private.capture_only_register_consent($1,$2)",
                    challenge_id,
                    proof,
                )
            )
            if (
                persisted.get("consent_id") != claims["consent_id"]
                or persisted.get("proof_hash") != hashlib.sha256(proof).hexdigest()
            ):
                _deny()
        return proof


async def execute_capture_only(pool, run_id, *, issuer_public_keys):
    """Run the signed plan without accepting any caller-provided row values."""
    plan = _record(
        await pool.fetchval(
            "SELECT ctt_staff_private.capture_only_execution_documents($1)", run_id
        )
    )
    ids = plan.get("document_ids")
    if (
        plan.get("run_id") != str(run_id)
        or type(ids) is not list
        or not 1 <= len(ids) <= MAX_DOCUMENTS
        or any(type(value) is not str or not _SHA.fullmatch(value) for value in ids)
        or len(ids) != len(set(ids))
    ):
        _deny()
    if plan.get("state") == "completed":
        persisted_receipts = plan.get("receipts")
        if type(persisted_receipts) is not list or len(persisted_receipts) != len(ids):
            _deny()
    elif plan.get("state") == "authorized":
        claims = verify_batch_proof(
            base64.b64decode(plan["proof_bytes"], validate=True),
            schema=CAPTURE_ONLY_CONSENT_SCHEMA,
            public_keys=issuer_public_keys,
            now=int(time.time()),
        )
        if claims["run_id"] != str(run_id) or claims["root_hash"] != plan.get(
            "plan_sha256"
        ):
            _deny()
        persisted_receipts = None
    else:
        _deny()
    summaries = Counter()
    for index, document_id in enumerate(ids):
        if persisted_receipts is None:
            result = _record(
                await pool.fetchval(
                    "SELECT ctt_staff_private.capture_only_execute($1,$2)",
                    run_id,
                    document_id,
                )
            )
        else:
            result = _record(persisted_receipts[index])
        status = result.get("status")
        if (
            result.get("run_id") != str(run_id)
            or result.get("document_id") != document_id
            or status not in {"captured", "already_captured", "omitted"}
        ):
            _deny()
        summaries[status] += 1
        for field in (
            "teams",
            "players",
            "staff",
            "omitted_players",
            "omitted_staff",
            "missing_player_dates",
            "missing_staff_dates",
        ):
            count = result.get(field, 0)
            if type(count) is not int or count < 0:
                _deny()
            summaries[field] += count
    return {"run_id": str(run_id), "documents": len(ids), **summaries}
