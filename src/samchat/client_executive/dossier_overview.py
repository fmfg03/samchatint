"""Presentation counts and record selections for the authorized Direction dossier."""

from collections import defaultdict
from functools import lru_cache

from devnous.copa_telmex.ctt_municipality_catalog import resolve_ctt_geography


@lru_cache(maxsize=256)
def entity_name(value: str | None) -> str:
    """Use the same official state names as the team roster when recognized."""
    if not value:
        return ""
    geography = resolve_ctt_geography(value, None)
    return geography.state_name if geography.state_code else value


def registration_counts(section: dict, selected: dict) -> tuple[dict, dict]:
    """Count registrations from edition aggregates, independently of roster pages."""
    status = section.get("status")
    if status not in {"available", "partial", "empty"}:
        return {}, {}
    totals = section.get("summary") or {}
    by_entity = defaultdict(list)
    with_teams = set()
    for row in section.get("rows", []):
        # Legacy breakdowns can also contain team contact entries.
        if "teams" not in row and "registrations" not in row:
            continue
        entity = entity_name(row.get("entity"))
        if not entity:
            continue
        if row.get("teams") and resolve_ctt_geography(entity, None).state_code:
            with_teams.add(entity)
        if selected.get("phase"):
            continue  # Registration aggregates have no phase relationship.
        if selected.get("category") and row.get("category") != selected["category"]:
            continue
        if selected.get("division") and row.get("gender") != selected["division"]:
            continue
        by_entity[entity].append(row)

    def counts(group):
        return {
            key: (
                sum(row[key] for row in group)
                if all(row.get(key) is not None for row in group)
                else None
            )
            for key in ("teams", "registrations")
        }

    summary = {
        "entities": len(with_teams) if totals or with_teams else None,
        "teams": totals.get("teams"),
        "registrations": totals.get("registrations"),
    }
    return summary, {name: counts(group) for name, group in by_entity.items()}


def pending_record(row: dict) -> bool:
    """Count only row-level indications reported by an authorized source."""
    return row.get("linked_document_status") == "payment_without_proof" or row.get(
        "status"
    ) in {
        "pending",
        "needs_link",
        "unlinked",
        "payment_without_proof",
        "requires_reconciliation",
    }
