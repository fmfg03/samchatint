"""Append-only pre-cut corrections for the Sports-to-1218 handoff."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import column, select, table, text
from sqlalchemy.dialects.postgresql import JSONB

from ..models import CuentaContable
from . import amex_direct_creditor_1218_service as creditor
from .amex_direct_common import (
    DirectAccessError,
    DirectConflict,
    DirectSchemaUnavailable,
    authorize,
    digest,
    load_statement,
)
from .amex_direct_schema_service import require_amex_direct_schema
from .cfdi_ingestion_service import lock_cfdi_identity

corrections_enabled = creditor.corrections_enabled
can_supervise = creditor.can_supervise

EVENTS = table(
    "amex_direct_1218_correction_events",
    *(
        column(name)
        for name in (
            "id",
            "request_id",
            "handoff_id",
            "previous_decision_id",
            "replacement_decision_id",
            "sequence",
            "event_type",
            "actor_id",
            "actor_role",
            "reason_code",
            "reason",
            "created_at",
            "idempotency_key",
            "event_hash",
        )
    ),
    column("proof", JSONB),
)
REPLACEMENTS = table(
    creditor.DECISIONS.name,
    *(column(field.name, field.type) for field in creditor.DECISIONS.c),
    column("replacement_request_id"),
)
AUTHORITY = table(
    "amex_direct_1218_correction_authority", column("actor_id"), column("actor_role")
)
OPEN_TYPES = frozenset({"return_requested", "replacement_requested"})
FINANCE_ACTIONS = frozenset({"approve", "reject"})
ACTIONS = frozenset(
    {
        "withdraw_handoff",
        "return_handoff",
        "request_return",
        "request_replacement",
        "approve",
        "reject",
        "withdraw",
        "execute",
    }
)
SINGLE_EVENTS = {
    "withdraw_handoff": "pending_withdrawn",
    "return_handoff": "pending_returned",
    "request_return": "return_requested",
    "request_replacement": "replacement_requested",
}


async def _append(
    session: Any,
    handoff: creditor.Handoff,
    *,
    actor_id: UUID,
    role: str,
    reason: str,
    event_type: str,
    key: UUID,
    proof: dict,
    request_id: UUID | None = None,
    replacement_decision_id: UUID | None = None,
) -> dict:
    event_id = uuid4()
    await session.execute(
        EVENTS.insert().values(
            id=event_id,
            request_id=request_id or event_id,
            handoff_id=handoff.id,
            previous_decision_id=handoff.decision.id if handoff.decision else None,
            replacement_decision_id=replacement_decision_id,
            sequence=handoff.version + 1,
            event_type=event_type,
            actor_id=actor_id,
            actor_role=role,
            reason_code=event_type,
            reason=creditor._reason(reason),
            idempotency_key=key,
            proof=proof,
        )
    )
    return _receipt(event_id, request_id or event_id, handoff.version + 1, event_type)


def _receipt(event_id: UUID, request_id: UUID, version: int, event_type: str) -> dict:
    return {
        "id": event_id,
        "request_id": request_id,
        "version": version,
        "event_type": event_type,
    }


async def record_preview(
    session: Any,
    handoff: creditor.Handoff,
    actor_id: UUID,
    reason: str,
    confirm_key: str,
) -> None:
    """Invalidate the previous pending preview under the statement lock."""
    await require_role(session, actor_id, "p1218")
    await _append(
        session,
        handoff,
        actor_id=actor_id,
        role="p1218",
        reason=reason,
        event_type="preview_prepared",
        key=uuid4(),
        proof={"confirm_key": confirm_key},
    )


def _public_candidate(values: dict) -> dict:
    proof = values["decision_proof"]
    return {
        "fiscal_uuid": proof["identity"]["uuid"],
        "accounting_date": proof["accounting_date"],
        "mode": proof["mode"],
        "coi_reference": proof["coi_reference"],
        "expense_account_id": proof.get("expense_account_id"),
        "confirm_key": proof["confirm_key"],
        "lines": proof["lines"],
    }


async def _replacement_candidate(
    session: Any,
    *,
    policy: creditor.Policy,
    handoff: creditor.Handoff,
    actor_id: UUID,
    fiscal_uuid: str,
    accounting_date: date,
    reason: str,
    mode: str,
    coi_reference: str,
    expense_account_id: UUID | None,
    locked: bool,
) -> dict:
    previous = handoff.decision
    if not previous:
        raise DirectConflict("creditor_1218_replacement_unavailable")
    if (
        previous.proof["p1218_rfc"] != policy.p1218_rfc
        or previous.p1218_payable_account_id != policy.payable
        or previous.sports_receivable_account_id != policy.receivable
    ):
        raise DirectConflict("creditor_1218_source_changed")
    if locked:
        try:
            new_uuid = str(UUID(fiscal_uuid)).upper()
        except ValueError as exc:
            raise DirectConflict("creditor_1218_invalid_uuid") from exc
        for fiscal in sorted({previous.fiscal_uuid, new_uuid}):
            await lock_cfdi_identity(session, fiscal)
    values = await creditor._candidate(
        session,
        policy=policy,
        handoff=handoff,
        actor_id=actor_id,
        fiscal_uuid=fiscal_uuid,
        accounting_date=accounting_date,
        reason=reason,
        mode=mode,
        coi_reference=coi_reference,
        expense_account_id=expense_account_id,
        locked=locked,
        evolved=True,
        preview_version=handoff.version,
        replaces=previous.id,
    )
    if previous.cfdi_id == values["cfdi_id"] and all(
        previous.proof.get(field) == values["proof"].get(field)
        for field in ("accounting_date", "mode", "coi", "lines")
    ):
        raise DirectConflict("creditor_1218_replacement_unchanged")
    return values


async def preview_replacement(
    session: Any,
    *,
    actor_id: UUID,
    item_id: UUID,
    fiscal_uuid: str,
    accounting_date: date,
    reason: str,
    mode: str,
    coi_reference: str = "",
    expense_account_id: UUID | None = None,
) -> dict:
    """Prepare a private replacement candidate without acquiring a reservation."""
    policy = await creditor._review_policy(session, actor_id, "ver")
    await _require_enabled(session, policy)
    await require_role(session, actor_id, "p1218")
    handoff = await creditor._load_one(session, item_id)
    await creditor._require_open_correction(session, handoff)
    if handoff.correction_request_id:
        raise DirectConflict("creditor_1218_correction_open")
    values = await _replacement_candidate(
        session,
        policy=policy,
        handoff=handoff,
        actor_id=actor_id,
        fiscal_uuid=fiscal_uuid,
        accounting_date=accounting_date,
        reason=reason,
        mode=mode,
        coi_reference=coi_reference,
        expense_account_id=expense_account_id,
        locked=False,
    )
    return {
        **creditor._preview(handoff, values["proof"]),
        "handoff_id": handoff.id,
        "version": handoff.version,
        "candidate": _public_candidate({"decision_proof": values["proof"]}),
    }


async def _require_enabled(session: Any, policy: creditor.Policy) -> None:
    if not policy.corrections_enabled:
        raise DirectAccessError("creditor_1218_correction_disabled")
    if not await creditor._has_correction_schema(session):
        raise DirectSchemaUnavailable("creditor_1218_correction_schema_missing")
    await require_amex_direct_schema(session)


async def _roles(session: Any, actor_id: UUID) -> set[str]:
    rows = await session.scalars(
        select(AUTHORITY.c.actor_role).where(AUTHORITY.c.actor_id == actor_id)
    )
    return set(rows)


async def require_role(session: Any, actor_id: UUID, role: str) -> None:
    """Apply owner-installed authority in addition to the session policy."""
    if role not in await _roles(session, actor_id):
        raise DirectAccessError("creditor_1218_correction_forbidden")


async def _candidate_from_selection(
    session: Any,
    *,
    policy: creditor.Policy,
    handoff: creditor.Handoff,
    actor_id: UUID,
    reason: str,
    selected: dict,
) -> dict:
    try:
        account = selected.get("expense_account_id")
        fiscal_uuid = UUID(selected["fiscal_uuid"])
        accounting_date = date.fromisoformat(selected["accounting_date"])
        expense_account_id = UUID(account) if account else None
        mode = selected["mode"]
        coi_reference = selected["coi_reference"]
        if not isinstance(mode, str) or not isinstance(coi_reference, str):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise DirectConflict("creditor_1218_preview_changed") from exc
    return await _replacement_candidate(
        session,
        policy=policy,
        handoff=handoff,
        actor_id=actor_id,
        fiscal_uuid=str(fiscal_uuid),
        accounting_date=accounting_date,
        reason=reason,
        mode=mode,
        coi_reference=coi_reference,
        expense_account_id=expense_account_id,
        locked=True,
    )


async def _authorize_actor(
    session: Any,
    *,
    policy: creditor.Policy,
    actor_id: UUID,
    import_id: UUID | None,
    action: str,
) -> str:
    if import_id is not None:
        if actor_id not in policy.sports_actors or action not in {
            "history",
            "withdraw_handoff",
            "request_return",
            "withdraw",
        }:
            raise DirectAccessError("creditor_1218_correction_forbidden")
        _, _, context, _ = await load_statement(
            session,
            actor_id,
            import_id,
            "ver" if action == "history" else "clasificar",
            finance=action != "history",
        )
        if context is None or context.receiver_rfc != policy.sports_rfc:
            raise DirectAccessError("creditor_1218_correction_forbidden")
        return "sports"
    if action in FINANCE_ACTIONS:
        if actor_id not in policy.correction_finance_actors:
            raise DirectAccessError("creditor_1218_correction_forbidden")
        await authorize(session, actor_id, "contabilizar", finance=True)
        return "finance"
    if actor_id in policy.p1218_actors:
        await authorize(
            session,
            actor_id,
            "ver" if action == "history" else "contabilizar",
            finance=True,
        )
        return "p1218"
    if action == "history" and actor_id in policy.correction_finance_actors:
        await authorize(session, actor_id, "ver", finance=True)
        return "finance"
    raise DirectAccessError("creditor_1218_correction_forbidden")


async def _external_impacts(
    session: Any,
    decision_ids: list[UUID],
) -> dict[UUID, dict]:
    """Read the same live accounting evidence validated by the SQL write guard."""
    rows = await session.execute(
        text("""
            SELECT d.id, amex_direct_1218_external_journals(d) AS accounting_poliza_ids,
                   amex_direct_1218_external_fingerprint(d) AS fingerprint
            FROM amex_direct_1218_decisions d WHERE d.id = ANY(:ids)
        """),
        {"ids": decision_ids},
    )
    return {
        row.id: {
            "accounting_poliza_ids": row.accounting_poliza_ids,
            "fingerprint": row.fingerprint,
        }
        for row in rows
    }


async def _approved_evidence(
    session: Any,
    handoff: creditor.Handoff,
    external_reference: str | None,
) -> dict:
    decision = handoff.decision
    if decision is None:
        raise DirectConflict("creditor_1218_correction_state_changed")
    await lock_cfdi_identity(session, decision.fiscal_uuid)
    impact = (await _external_impacts(session, [decision.id]))[decision.id]
    if impact["accounting_poliza_ids"] and not external_reference:
        raise DirectConflict("creditor_1218_external_reconciliation_required")
    return {**impact, "reference": external_reference}


async def _approval_for(session: Any, request_id: UUID) -> Any:
    return (
        await session.execute(
            select(EVENTS).where(
                EVENTS.c.request_id == request_id,
                EVENTS.c.event_type.in_(("return_approved", "replacement_approved")),
            )
        )
    ).one_or_none()


async def _transition(
    session: Any,
    *,
    action: str,
    role: str,
    handoff: creditor.Handoff,
    actor_id: UUID,
    request: Any,
    policy: creditor.Policy,
    reason: str,
    selected: dict | None,
    external_reference: str | None,
    expected_external_fingerprint: str | None,
) -> tuple[str, dict, UUID | None]:
    decision = handoff.decision
    if action in {"withdraw_handoff", "return_handoff"}:
        if (
            decision
            or (
                action == "withdraw_handoff"
                and (role != "sports" or handoff.actor_id != actor_id)
            )
            or (action == "return_handoff" and role != "p1218")
        ):
            raise DirectConflict("creditor_1218_correction_state_changed")
        return SINGLE_EVENTS[action], {}, None
    if action in {"request_return", "request_replacement"}:
        if not decision or handoff.correction_request_id:
            raise DirectConflict("creditor_1218_correction_state_changed")
        if action == "request_return":
            return SINGLE_EVENTS[action], {}, None
        if role != "p1218" or not selected:
            raise DirectAccessError("creditor_1218_correction_forbidden")
        values = await _candidate_from_selection(
            session,
            policy=policy,
            handoff=handoff,
            actor_id=actor_id,
            reason=reason,
            selected=selected,
        )
        if selected.get("confirm_key") != values["proof"]["confirm_key"]:
            raise DirectConflict("creditor_1218_preview_changed")
        return (
            SINGLE_EVENTS[action],
            {
                "cfdi_id": str(values["cfdi_id"]),
                "decision_proof": values["proof"],
            },
            None,
        )
    if request is None or decision is None:
        raise DirectConflict("creditor_1218_correction_state_changed")
    if action in FINANCE_ACTIONS and actor_id == request.actor_id:
        raise DirectAccessError("creditor_1218_self_approval")
    if action == "reject":
        return "correction_rejected", {}, None
    if action == "withdraw":
        if request.actor_id != actor_id or request.actor_role != role:
            raise DirectAccessError("creditor_1218_correction_forbidden")
        return "correction_withdrawn", {}, None
    kind = "return" if request.event_type == "return_requested" else "replacement"
    approval = await _approval_for(session, request.id)
    if action == "approve":
        if approval is not None:
            raise DirectConflict("creditor_1218_correction_state_changed")
        evidence = await _approved_evidence(session, handoff, external_reference)
        if expected_external_fingerprint != evidence["fingerprint"]:
            raise DirectConflict("creditor_1218_external_reconciliation_required")
        return f"{kind}_approved", {"external_resolution": evidence}, None
    if (
        role != "p1218"
        or approval is None
        or approval.actor_id not in policy.correction_finance_actors
    ):
        raise DirectAccessError("creditor_1218_correction_forbidden")
    await require_role(session, approval.actor_id, "finance")
    await authorize(session, approval.actor_id, "contabilizar", finance=True)
    new_values = None
    if kind == "replacement":
        new_values = await _candidate_from_selection(
            session,
            policy=policy,
            handoff=handoff,
            actor_id=request.actor_id,
            reason=request.reason,
            selected=_public_candidate(request.proof),
        )
        expected = request.proof["decision_proof"]
        ignored = {"status_receipt_id", "input_hash", "confirm_key"}
        if str(new_values["cfdi_id"]) != request.proof["cfdi_id"] or {
            k: v for k, v in expected.items() if k not in ignored
        } != {k: v for k, v in new_values["proof"].items() if k not in ignored}:
            raise DirectConflict("creditor_1218_preview_changed")
    approved = approval.proof["external_resolution"]
    evidence = await _approved_evidence(session, handoff, approved.get("reference"))
    if approved != evidence:
        raise DirectConflict("creditor_1218_external_reconciliation_required")
    new_id = None
    if new_values:
        new_id = uuid4()
        await session.execute(
            REPLACEMENTS.insert().values(
                **dict(new_values, actor_id=actor_id),
                id=new_id,
                replacement_request_id=request.id,
            )
        )
    return f"{kind}_executed", {"external_resolution": approved}, new_id


async def mutate(
    session: Any,
    *,
    actor_id: UUID,
    item_id: UUID,
    handoff_id: UUID,
    action: str,
    expected_version: int,
    idempotency_key: UUID,
    reason: str,
    request_id: UUID | None = None,
    import_id: UUID | None = None,
    candidate: dict | None = None,
    external_reference: str | None = None,
    expected_external_fingerprint: str | None = None,
) -> dict:
    """Authorize a single versioned event and apply it in the caller's transaction."""
    if action not in ACTIONS or not isinstance(idempotency_key, UUID):
        raise DirectConflict("creditor_1218_idempotency_required")
    if candidate is not None and (
        action != "request_replacement" or not isinstance(candidate, dict)
    ):
        raise DirectConflict("creditor_1218_preview_changed")
    if external_reference is not None:
        external_reference = external_reference.strip() or None
    if external_reference and (action != "approve" or len(external_reference) > 500):
        raise DirectConflict("creditor_1218_external_reconciliation_required")
    reason = creditor._reason(reason)
    policy = creditor._policy()
    role = await _authorize_actor(
        session,
        policy=policy,
        actor_id=actor_id,
        import_id=import_id,
        action=action,
    )
    await _require_enabled(session, policy)
    await require_role(session, actor_id, role)
    target_import = await session.scalar(
        select(creditor.HANDOFFS.c.import_id)
        .where(creditor.HANDOFFS.c.direct_item_id == item_id)
        .order_by(creditor.HANDOFFS.c.created_at.desc())
        .limit(1)
    )
    if target_import is None or (import_id is not None and import_id != target_import):
        raise DirectConflict("creditor_1218_handoff_missing")
    await creditor._lock_statement(session, target_import)
    command_hash = digest(
        {
            "action": action,
            "actor_id": str(actor_id),
            "role": role,
            "item_id": str(item_id),
            "handoff_id": str(handoff_id),
            "version": expected_version,
            "request_id": str(request_id) if request_id else None,
            "reason": reason,
            "candidate": candidate,
            "external_reference": external_reference,
            "expected_external_fingerprint": expected_external_fingerprint,
        }
    )
    existing = (
        await session.execute(
            select(EVENTS).where(
                EVENTS.c.idempotency_key == idempotency_key,
                EVENTS.c.actor_id == actor_id,
            )
        )
    ).one_or_none()
    if existing is not None:
        if existing.proof.get("command_hash") != command_hash:
            raise DirectConflict("creditor_1218_idempotency_conflict")
        return _receipt(
            existing.id, existing.request_id, existing.sequence, existing.event_type
        )
    await creditor._require_open_statement(session, target_import)
    handoff = await creditor._load_one(session, item_id)
    if (
        handoff.id != handoff_id
        or handoff.version != expected_version
        or handoff.correction_request_id != request_id
    ):
        raise DirectConflict("creditor_1218_correction_state_changed")
    request = None
    if request_id:
        request = (
            await session.execute(
                select(EVENTS).where(
                    EVENTS.c.id == request_id,
                    EVENTS.c.handoff_id == handoff.id,
                    EVENTS.c.event_type.in_(OPEN_TYPES),
                )
            )
        ).one_or_none()
    event_type, proof, replacement_id = await _transition(
        session,
        action=action,
        role=role,
        handoff=handoff,
        actor_id=actor_id,
        request=request,
        policy=policy,
        reason=reason,
        selected=candidate,
        external_reference=external_reference,
        expected_external_fingerprint=expected_external_fingerprint,
    )
    return await _append(
        session,
        handoff,
        actor_id=actor_id,
        role=role,
        reason=reason,
        event_type=event_type,
        key=idempotency_key,
        proof={**proof, "command_hash": command_hash},
        request_id=request_id,
        replacement_decision_id=replacement_id,
    )


async def history(
    session: Any,
    *,
    actor_id: UUID,
    item_id: UUID,
    import_id: UUID | None = None,
) -> list[dict]:
    """Read the entire correction history within the actor's company scope."""
    policy = creditor._policy()
    role = await _authorize_actor(
        session,
        policy=policy,
        actor_id=actor_id,
        import_id=import_id,
        action="history",
    )
    if not await creditor._has_correction_schema(session):
        return []
    await require_amex_direct_schema(session)
    handoffs = creditor.HANDOFFS
    scope = [handoffs.c.direct_item_id == item_id]
    if import_id is not None:
        scope.append(handoffs.c.import_id == import_id)
    rows = (await session.execute(select(handoffs).where(*scope))).all()
    result = [
        {
            "request_id": None,
            "handoff_id": row.id,
            "event_type": "handoff_sent",
            "actor_role": "sports",
            "reason": (
                row.reason
                if role != "sports" or row.actor_id == actor_id
                else "handoff_sent"
            ),
            "created_at": row.created_at,
            "version": 0,
            "proof": None,
        }
        for row in rows
    ]
    ids = [row.id for row in rows]
    if not ids:
        return result
    initial = await session.execute(
        select(REPLACEMENTS).where(
            REPLACEMENTS.c.handoff_id.in_(ids),
            REPLACEMENTS.c.replacement_request_id.is_(None),
        )
    )
    result.extend(
        {
            "request_id": None,
            "handoff_id": row.handoff_id,
            "event_type": "decision_confirmed",
            "actor_role": "p1218",
            "reason": row.reason if role != "sports" else "decision_confirmed",
            "created_at": row.created_at,
            "version": 0,
            "proof": row.proof if role != "sports" else None,
        }
        for row in initial
    )
    events = await session.execute(select(EVENTS).where(EVENTS.c.handoff_id.in_(ids)))
    result.extend(
        {
            "request_id": row.request_id,
            "handoff_id": row.handoff_id,
            "event_type": row.event_type,
            "actor_role": row.actor_role,
            "reason": (
                row.reason
                if role != "sports"
                or (row.actor_role == "sports" and row.actor_id == actor_id)
                else row.event_type
            ),
            "created_at": row.created_at,
            "version": row.sequence,
            "proof": row.proof if role != "sports" else None,
        }
        for row in events
    )
    return sorted(result, key=lambda event: (event["created_at"], event["version"]))


async def decorate_rows(
    session: Any, rows: list[dict], *, actor_id: UUID, sports: bool
) -> None:
    """Attach actor-scoped actions and the open case without exposing 1218 evidence to Sports."""
    try:
        policy = creditor._policy()
    except DirectSchemaUnavailable:
        return
    can_view = (
        actor_id in policy.sports_actors
        if sports
        else actor_id in policy.p1218_actors | policy.correction_finance_actors
    )
    if not can_view:
        return
    mutating_roles = (
        await _roles(session, actor_id) if policy.corrections_enabled else set()
    )
    accounts = []
    if not sports and "p1218" in mutating_roles and actor_id in policy.p1218_actors:
        allowed = policy.expense_accounts | (
            {policy.expense} if policy.expense else set()
        )
        if allowed:
            choices = await session.execute(
                select(CuentaContable.id, CuentaContable.codigo, CuentaContable.nombre)
                .where(CuentaContable.id.in_(allowed), CuentaContable.activo.is_(True))
                .order_by(CuentaContable.codigo, CuentaContable.id)
            )
            accounts = [
                {"id": account.id, "code": account.codigo, "name": account.nombre}
                for account in choices
            ]
    request_ids = [
        row["correction_request_id"] for row in rows if row["correction_request_id"]
    ]
    request_events = (
        (
            await session.execute(
                select(EVENTS).where(
                    EVENTS.c.request_id.in_(request_ids),
                )
            )
        ).all()
        if request_ids
        else []
    )
    case_heads = {
        event.id: event for event in request_events if event.event_type in OPEN_TYPES
    }
    approved = {
        event.request_id
        for event in request_events
        if event.event_type in {"return_approved", "replacement_approved"}
    }
    impacts = {}
    if (
        not sports
        and "finance" in mutating_roles
        and actor_id in policy.correction_finance_actors
    ):
        decision_ids = [
            row["decision_id"]
            for row in rows
            if row["correction_request_id"] and row["decision_id"]
        ]
        if decision_ids:
            impacts = await _external_impacts(session, decision_ids)
    for row in rows:
        request = case_heads.get(row["correction_request_id"])
        row["correction_approved"] = bool(request and request.id in approved)
        row["correction_requester_id"] = request.actor_id if request else None
        row["allowed_actions"] = ["history"]
        if accounts:
            row["expense_account_options"] = accounts
        if row["decision_id"] in impacts:
            row["external_impact"] = impacts[row["decision_id"]]
        if request:
            row["correction_request_reason"] = (
                request.reason
                if not sports
                or (request.actor_role == "sports" and request.actor_id == actor_id)
                else request.event_type
            )
            if not sports and request.event_type == "replacement_requested":
                row["correction_candidate"] = _public_candidate(request.proof)
        if not policy.corrections_enabled:
            continue
        row["allowed_actions"].extend(
            _available_actions(row, request, policy, actor_id, sports, mutating_roles)
        )


def _available_actions(
    row: dict,
    request: Any,
    policy: creditor.Policy,
    actor_id: UUID,
    sports: bool,
    mutating_roles: set[str],
) -> list[str]:
    if sports and "sports" not in mutating_roles:
        return []
    accounting = (
        not sports and actor_id in policy.p1218_actors and "p1218" in mutating_roles
    )
    supervisor = (
        not sports
        and actor_id in policy.correction_finance_actors
        and "finance" in mutating_roles
    )
    state = row["state"]
    if state == "pending_1218":
        if sports and row["handoff_actor_id"] == actor_id:
            return ["withdraw_handoff"]
        return ["return_handoff"] if accounting else []
    if state == "confirmed_1218":
        if sports:
            return ["request_return"]
        return ["request_return", "request_replacement"] if accounting else []
    if not request:
        return []
    actions = []
    if (
        (sports or accounting)
        and request.actor_id == actor_id
        and request.actor_role == ("sports" if sports else "p1218")
    ):
        actions.append("withdraw")
    if supervisor and request.actor_id != actor_id:
        if not row["correction_approved"]:
            actions.append("approve")
        actions.append("reject")
    if accounting and row["correction_approved"]:
        actions.append("execute")
    return actions
