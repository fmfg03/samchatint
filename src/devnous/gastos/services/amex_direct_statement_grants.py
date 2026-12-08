"""Owner-configured access to one direct statement and its two original credits."""

import json
import os
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select

from ..models import AmexDirectItem, AmexStatementImportItem
from .amex_direct_common import (
    DirectAccessError,
    DirectConflict,
    _load_statement_source,
    _require_current_context_config,
    authorize,
    configuration_for,
)
from .amex_direct_effective_source_service import EffectiveSource
from .amex_recognition_service import lock_recognition

_GRANT_FIELDS = frozenset(
    {
        "actor_id",
        "import_id",
        "card_account_id",
        "context_id",
        "original_item_ids",
        "approval_ref",
    }
)


@dataclass(frozen=True)
class DirectStatementGrant:
    actor_id: UUID
    import_id: UUID
    card_account_id: UUID
    context_id: UUID
    original_item_ids: frozenset[UUID]
    approval_ref: str

    def allows_credit(self, item: AmexDirectItem, source: EffectiveSource) -> bool:
        """Use the same original and effective identities in the form and write."""
        return bool(
            item.import_item_id in self.original_item_ids
            and item.import_id == source.import_id == self.import_id
            and item.id == source.direct_item_id
            and item.import_item_id == source.import_item_id
            and item.movement_kind == source.movement_kind == "credit"
        )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_statement_grant_field")
        result[key] = value
    return result


def _grant_uuid(value: Any) -> UUID:
    if not isinstance(value, str):
        raise ValueError("invalid_statement_grant_uuid")
    result = UUID(value)
    if result.int == 0:
        raise ValueError("invalid_statement_grant_uuid")
    return result


def _parse_grant(row: Any) -> DirectStatementGrant:
    if not isinstance(row, dict) or set(row) != _GRANT_FIELDS:
        raise ValueError("invalid_statement_grant_fields")
    originals = row["original_item_ids"]
    if not isinstance(originals, list) or len(originals) != 2:
        raise ValueError("invalid_statement_grant_credits")
    original_ids = frozenset(_grant_uuid(value) for value in originals)
    if len(original_ids) != 2:
        raise ValueError("duplicate_statement_grant_credit")
    approval = row["approval_ref"]
    if (
        not isinstance(approval, str)
        or not 1 <= len(approval) <= 200
        or approval != approval.strip()
        or not approval.isprintable()
    ):
        raise ValueError("invalid_statement_grant_approval")
    return DirectStatementGrant(
        actor_id=_grant_uuid(row["actor_id"]),
        import_id=_grant_uuid(row["import_id"]),
        card_account_id=_grant_uuid(row["card_account_id"]),
        context_id=_grant_uuid(row["context_id"]),
        original_item_ids=original_ids,
        approval_ref=approval,
    )


def _statement_grant_for(
    actor_id: UUID, import_id: UUID
) -> DirectStatementGrant | None:
    try:
        rows = json.loads(
            os.getenv("AMEX_DIRECT_STATEMENT_GRANTS", "[]"),
            object_pairs_hook=_unique_object,
        )
        if not isinstance(rows, list):
            return None
        grants = [_parse_grant(row) for row in rows]
    except (ValueError, RecursionError):
        return None
    indexed = {(grant.actor_id, grant.import_id): grant for grant in grants}
    if len(indexed) != len(grants):
        return None
    return indexed.get((actor_id, import_id))


def can_try_statement_grant(exc: Exception, *, actor_id: UUID, import_id: UUID) -> bool:
    """Keep normal authorization and use the exact grant for scope failures only."""
    scope_denied = (
        isinstance(exc, DirectAccessError) and str(exc) == "actor_scope_denied"
    )
    outside_cards = (
        isinstance(exc, DirectConflict) and str(exc) == "direct_statement_required"
    )
    return (scope_denied or outside_cards) and _statement_grant_for(
        actor_id, import_id
    ) is not None


async def load_granted_statement(
    session: Any,
    *,
    actor_id: UUID,
    import_id: UUID,
    action: str = "ver",
    locked: bool = False,
) -> tuple[Any, Any, Any, DirectStatementGrant]:
    """Resolve only the restricted statement view or canonical credit exclusion."""
    if action not in {"ver", "excluir_credito"} or locked != (
        action == "excluir_credito"
    ):
        raise DirectAccessError("actor_scope_denied")
    grant = _statement_grant_for(actor_id, import_id)
    if grant is None:
        raise DirectAccessError("actor_scope_denied")
    await authorize(session, actor_id, action, finance=True, locked=locked)
    statement, state, context = await _load_statement_source(
        session, import_id, [grant.card_account_id], locked=locked
    )
    if (
        state is None
        or context is None
        or context.id != grant.context_id
        or context.import_id != import_id
        or context.version != state.context_version
    ):
        raise DirectAccessError("actor_scope_denied")
    config = configuration_for(
        statement.card_account_id, context.company_code, context.receiver_rfc
    )
    if config is None:
        raise DirectConflict("contexto_fiscal_pendiente")
    await _require_current_context_config(session, import_id, context, config)
    original_ids = (
        (
            await session.execute(
                select(AmexStatementImportItem.id).where(
                    AmexStatementImportItem.id.in_(grant.original_item_ids),
                    AmexStatementImportItem.import_id == import_id,
                    AmexStatementImportItem.workflow_mode == "direct",
                    AmexStatementImportItem.status == "credit",
                )
            )
        )
        .scalars()
        .all()
    )
    if frozenset(original_ids) != grant.original_item_ids:
        raise DirectAccessError("actor_scope_denied")
    if locked:
        await lock_recognition(session)
    return statement, state, context, grant
