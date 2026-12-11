"""Catalog-only admission of the owner-installed direct AMEX source contract."""

import hashlib
from typing import Any

from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from ..amex_schema_policy import (
    AMEX_DIRECT_OWNER_MIGRATION_TABLES,
    _catalog_check,
    _catalog_type,
)


class DirectSchemaUnavailable(RuntimeError):
    """The source owner has not been installed with its complete integrity guards."""


async def require_amex_direct_schema(
    session: AsyncConnection | AsyncSession,
) -> None:
    """Fail closed without granting the application permission to install DDL."""
    result = await inspect_amex_direct_schema(session)
    if not result["ready"]:
        raise DirectSchemaUnavailable("direct_source_not_enabled")


async def inspect_amex_direct_schema(
    session: AsyncConnection | AsyncSession,
) -> dict[str, Any]:
    """Admit exact source/recovery/sign evidence owners using catalogs only."""
    from ..models import Base
    from .amex_direct_schema_contract import (
        CORRECTION_AUTHORITY_TABLE,
        CORRECTION_CHECK_HASHES,
        CORRECTION_COLUMNS,
        CORRECTION_FUNCTION_HASHES,
        CORRECTION_HELPERS,
        CORRECTION_INDEXES,
        CORRECTION_KEYS,
        CORRECTION_OBSOLETE_KEYS,
        CORRECTION_TABLE,
        CORRECTION_TRIGGER_COLUMNS,
        CORRECTION_TRIGGERS,
        CORRECTION_VIEW_HASHES,
        CREDITOR_1218_COLUMNS,
        CREDITOR_1218_FISCAL_TRIGGER_COLUMNS,
        CREDITOR_1218_FUNCTION_HASHES,
        CREDITOR_1218_HELPERS,
        CREDITOR_1218_KEYS,
        CREDITOR_1218_TABLES,
        CREDITOR_1218_TRIGGERS,
        EXPECTED_CHECKS,
        EXPECTED_EFFECTIVE_VIEW_HASH,
        EXPECTED_FUNCTION_HASHES,
        EXPECTED_INDEXES,
        EXPECTED_KEYS,
        EXPECTED_NO_CFDI_HELPER_HASHES,
        EXPECTED_SETTLEMENT_TEXT_VIEW_HASHES,
        EXPECTED_SETTLEMENT_VIEW_HASHES,
        EXPECTED_TRIGGERS,
    )

    names = sorted(
        AMEX_DIRECT_OWNER_MIGRATION_TABLES
        | {
            "amex_statement_imports",
            "amex_statement_import_items",
            "amex_recognition_consumptions",
        }
    )
    tables = {name: Base.metadata.tables[name] for name in names}
    names = sorted(
        set(names)
        | CREDITOR_1218_TABLES
        | {CORRECTION_TABLE, CORRECTION_AUTHORITY_TABLE}
    )
    rows = (
        await session.execute(
            text(
                "SELECT c.relname,a.attname, "
                "pg_catalog.format_type(a.atttypid,a.atttypmod),a.attnotnull "
                "FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=current_schema() AND c.relname=ANY(:names) "
                "AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped"
            ),
            {"names": names},
        )
    ).all()
    found = {
        (name, column): (type_name, not_null)
        for name, column, type_name, not_null in rows
    }
    creditor_enabled = any(name in CREDITOR_1218_TABLES for name, _ in found)
    corrections_enabled = (
        (CORRECTION_TABLE, "id") in found
        or (CORRECTION_AUTHORITY_TABLE, "actor_id") in found
        or ("amex_direct_1218_decisions", "replacement_request_id") in found
        or ("amex_direct_1218_handoffs", "idempotency_key") in found
    )
    expected_triggers = EXPECTED_TRIGGERS | (
        CREDITOR_1218_TRIGGERS if creditor_enabled else {}
    )
    expected_functions = EXPECTED_FUNCTION_HASHES | (
        CREDITOR_1218_FUNCTION_HASHES if creditor_enabled else {}
    )
    if corrections_enabled:
        expected_triggers |= CORRECTION_TRIGGERS
        expected_functions |= CORRECTION_FUNCTION_HASHES
    missing: dict[str, list[str]] = {}
    errors: list[str] = []
    dialect = postgresql.dialect()
    for name, table in tables.items():
        absent = []
        for column in table.columns:
            actual = found.get((name, column.name))
            if actual is None:
                absent.append(column.name)
                continue
            expected_type = str(column.type.compile(dialect=dialect))
            if _catalog_type(actual[0]) != _catalog_type(expected_type):
                errors.append(f"{name}.{column.name}: incompatible type")
            if actual[1] != (not column.nullable):
                errors.append(f"{name}.{column.name}: incompatible nullability")
        if absent:
            missing[name] = sorted(absent)
    if creditor_enabled:
        for name, columns in CREDITOR_1218_COLUMNS.items():
            for column, kind in columns.items():
                actual = found.get((name, column))
                if actual is None:
                    missing.setdefault(name, []).append(column)
                elif _catalog_type(actual[0]) != _catalog_type(kind) or not actual[1]:
                    errors.append(f"{name}.{column}: incompatible creditor column")
    if corrections_enabled:
        for (name, column), (kind, not_null) in CORRECTION_COLUMNS.items():
            actual = found.get((name, column))
            if actual is None:
                missing.setdefault(name, []).append(column)
            elif (_catalog_type(actual[0]), actual[1]) != (
                _catalog_type(kind),
                not_null,
            ):
                errors.append(f"{name}.{column}: incompatible correction column")

    rows = (
        await session.execute(
            text(
                "SELECT c.relname,k.conname,k.contype::text,k.convalidated, "
                "ARRAY(SELECT a.attname FROM unnest(k.conkey) WITH ORDINALITY "
                "AS key(attnum,ord) JOIN pg_attribute a ON a.attrelid=k.conrelid "
                "AND a.attnum=key.attnum ORDER BY key.ord), r.relname,rn.nspname, "
                "ARRAY(SELECT a.attname FROM unnest(k.confkey) WITH ORDINALITY "
                "AS key(attnum,ord) JOIN pg_attribute a ON a.attrelid=k.confrelid "
                "AND a.attnum=key.attnum ORDER BY key.ord), "
                "k.confdeltype::text,pg_get_constraintdef(k.oid) "
                "FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "LEFT JOIN pg_class r ON r.oid=k.confrelid "
                "LEFT JOIN pg_namespace rn ON rn.oid=r.relnamespace "
                "WHERE n.nspname=current_schema() AND c.relname=ANY(:names)"
            ),
            {"names": names},
        )
    ).all()
    installed_keys: set[tuple[Any, ...]] = set()
    installed_checks = {}
    for (
        name,
        label,
        kind,
        valid,
        columns,
        target,
        namespace,
        target_columns,
        deletion,
        definition,
    ) in rows:
        if not valid:
            continue
        if kind == "f":
            installed_keys.add(
                (
                    name,
                    kind,
                    tuple(columns),
                    target,
                    tuple(target_columns),
                    deletion,
                    namespace,
                )
            )
        elif kind in {"p", "u"}:
            installed_keys.add((name, kind, tuple(columns)))
        elif kind == "c":
            installed_checks[(name, label)] = _catalog_check(definition)
    schema = (await session.execute(text("SELECT current_schema()"))).scalar_one()
    expected_keys: set[tuple[Any, ...]] = set(EXPECTED_KEYS)
    if creditor_enabled:
        expected_keys.update(CREDITOR_1218_KEYS)
    if corrections_enabled:
        expected_keys.difference_update(CORRECTION_OBSOLETE_KEYS)
        expected_keys.update(CORRECTION_KEYS)
        if installed_keys & CORRECTION_OBSOLETE_KEYS:
            errors.append("Acreedores 1218: historical uniqueness remains installed")
    for key in expected_keys:
        expected = tuple(key)
        if expected[1] == "f":
            expected = (*expected, schema)
        if expected not in installed_keys:
            errors.append(f"{expected[0]}: missing compatible validated key")
    for key, definition in EXPECTED_CHECKS.items():
        if installed_checks.get(key) != _catalog_check(definition):
            errors.append(f"{key[0]}.{key[1]}: incompatible validated CHECK")
    if corrections_enabled:
        for key, expected_hash in CORRECTION_CHECK_HASHES.items():
            definition = installed_checks.get(key, "")
            if hashlib.sha256(definition.encode()).hexdigest() != expected_hash:
                errors.append(f"{key[0]}.{key[1]}: incompatible validated CHECK")

    triggers = (
        await session.execute(
            text(
                "SELECT t.tgname,c.relname,p.proname,t.tgtype::integer, "
                "t.tgdeferrable,t.tginitdeferred, "
                "ARRAY(SELECT a.attname::text FROM pg_attribute a WHERE a.attrelid=c.oid "
                "AND a.attnum=ANY(t.tgattr::smallint[]) ORDER BY a.attname), "
                "t.tgqual IS NULL, pg_get_triggerdef(t.oid) FROM pg_trigger t "
                "JOIN pg_class c ON c.oid=t.tgrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "JOIN pg_proc p ON p.oid=t.tgfoid "
                "JOIN pg_namespace pn ON pn.oid=p.pronamespace "
                "WHERE n.nspname=current_schema() AND pn.nspname=current_schema() "
                "AND NOT t.tgisinternal AND t.tgname=ANY(:names) "
                "AND t.tgenabled IN ('O','A')"
            ),
            {"names": sorted(expected_triggers)},
        )
    ).all()
    installed_triggers = {row[0]: tuple(row[1:6]) for row in triggers}
    missing_triggers = sorted(
        name
        for name, shape in expected_triggers.items()
        if installed_triggers.get(name) != shape
    )
    if creditor_enabled:
        fiscal_shapes = {row[0]: (tuple(row[6]), row[7]) for row in triggers}
        trigger_columns = CREDITOR_1218_FISCAL_TRIGGER_COLUMNS
        if corrections_enabled:
            trigger_columns = trigger_columns | CORRECTION_TRIGGER_COLUMNS
        for name, guard_columns in trigger_columns.items():
            if fiscal_shapes.get(name) != (guard_columns, True):
                errors.append(f"{name}: incompatible fiscal trigger columns or filter")
        if corrections_enabled:
            unfiltered = {
                name
                for name, _, _, _, _, _, columns, no_filter, _ in triggers
                if not columns and no_filter
            }
            for name in (
                CORRECTION_TRIGGERS.keys()
                - CORRECTION_TRIGGER_COLUMNS.keys()
                - {"ad_1218_execution_seal"}
            ):
                if name not in unfiltered:
                    errors.append(f"{name}: incompatible correction trigger filter")
            seal = next(
                (row for row in triggers if row[0] == "ad_1218_execution_seal"), None
            )
            expected_filter = (
                "((new.event_type = ANY "
                "(ARRAY['return_executed'::text, 'replacement_executed'::text])))"
            )
            actual_filter = (
                seal[8].partition(" WHEN ")[2].partition(" EXECUTE FUNCTION ")[0]
                if seal is not None
                else ""
            )
            if _catalog_check(actual_filter) != _catalog_check(expected_filter):
                errors.append("ad_1218_execution_seal: incompatible execution filter")
    functions = (
        await session.execute(
            text(
                "SELECT p.proname,p.prosrc FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid=p.pronamespace "
                "JOIN pg_language l ON l.oid=p.prolang "
                "WHERE n.nspname=current_schema() AND p.proname=ANY(:names) "
                "AND p.pronargs=0 AND p.prorettype='trigger'::regtype "
                "AND l.lanname='plpgsql'"
            ),
            {"names": sorted(expected_functions)},
        )
    ).all()
    installed_functions = {name: body for name, body in functions}
    for name, digest in expected_functions.items():
        body = installed_functions.get(name)
        if body is None or hashlib.sha256(body.encode()).hexdigest() != digest:
            errors.append(f"{name}: incompatible owner guard body")
    helpers = (
        await session.execute(
            text(
                "SELECT p.proname,p.prosrc FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid=p.pronamespace "
                "WHERE n.nspname=current_schema() AND p.proname=ANY(:names) "
                "AND p.proargtypes='2950'::oidvector "
                "AND p.prorettype IN ('text'::regtype,'void'::regtype)"
            ),
            {"names": sorted(EXPECTED_NO_CFDI_HELPER_HASHES)},
        )
    ).all()
    installed_helpers = {name: body for name, body in helpers}
    for name, digest in EXPECTED_NO_CFDI_HELPER_HASHES.items():
        body = installed_helpers.get(name)
        if body is None or hashlib.sha256(body.encode()).hexdigest() != digest:
            errors.append(f"{name}: incompatible owner helper body")
    if creditor_enabled:
        expected_creditor_helpers = CREDITOR_1218_HELPERS
        if corrections_enabled:
            expected_creditor_helpers = expected_creditor_helpers | CORRECTION_HELPERS
        creditor_helpers = (
            await session.execute(
                text(
                    "SELECT p.proname, oidvectortypes(p.proargtypes), p.prosrc "
                    "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                    "JOIN pg_language l ON l.oid=p.prolang "
                    "WHERE n.nspname=current_schema() AND p.proname=ANY(:names) "
                    "AND p.prorettype IN ('void'::regtype, 'text'::regtype, "
                    "'bool'::regtype, 'jsonb'::regtype) "
                    "AND l.lanname IN ('plpgsql', 'sql')"
                ),
                {"names": sorted(expected_creditor_helpers)},
            )
        ).all()
        shapes = {
            (name, args.replace(schema + ".", "").replace(", ", " ")): hashlib.sha256(
                body.encode()
            ).hexdigest()
            for name, args, body in creditor_helpers
        }
        for name, (args, body_hash) in expected_creditor_helpers.items():
            if shapes.get((name, args)) != body_hash:
                errors.append(f"{name}: incompatible creditor helper body")
    expected_indexes = EXPECTED_INDEXES | (
        CORRECTION_INDEXES if corrections_enabled else {}
    )
    indexes = (
        await session.execute(
            text(
                "SELECT c.relname,ic.relname,i.indisunique,i.indisvalid, "
                "pg_get_indexdef(i.indexrelid) FROM pg_index i "
                "JOIN pg_class c ON c.oid=i.indrelid "
                "JOIN pg_class ic ON ic.oid=i.indexrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=current_schema() AND ic.relname=ANY(:names)"
            ),
            {"names": sorted(expected_indexes)},
        )
    ).all()
    installed_indexes = {row[1]: row for row in indexes}
    for name, expected in expected_indexes.items():
        row = installed_indexes.get(name)
        # Namespace alone varies between isolated verification and production.
        if row is None or row[0] != expected[0] or not row[2] or not row[3]:
            errors.append(f"{name}: missing compatible unique index")
        elif _catalog_check(row[4].replace(schema + ".", "")) != _catalog_check(
            expected[1]
        ):
            errors.append(f"{name}: incompatible unique index predicate")
    view = (
        await session.execute(
            text(
                "SELECT pg_get_viewdef(c.oid,true) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE "
                "n.nspname=current_schema() "
                "AND c.relname='amex_direct_effective_sources' "
                "AND c.relkind='v'"
            )
        )
    ).scalar_one_or_none()
    if (
        view is None
        or hashlib.sha256(
            _catalog_check(view.replace(schema + ".", "")).encode()
        ).hexdigest()
        != EXPECTED_EFFECTIVE_VIEW_HASH
    ):
        errors.append(
            "amex_direct_effective_sources: incompatible owner view definition"
        )
    for name, expected_view_hash in EXPECTED_SETTLEMENT_VIEW_HASHES.items():
        definition = (
            await session.execute(
                text(
                    "SELECT pg_get_viewdef(c.oid,true) FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid=c.relnamespace "
                    + (
                        "WHERE n.nspname=current_schema() AND c.relname=:name "
                        "AND c.relkind='v'"
                    )
                ),
                {"name": name},
            )
        ).scalar_one_or_none()
        if definition is None or hashlib.sha256(
            _catalog_check(definition.replace(schema + ".", "")).encode()
        ).hexdigest() not in {
            expected_view_hash,
            EXPECTED_SETTLEMENT_TEXT_VIEW_HASHES[name],
        }:
            errors.append(name + ": incompatible settlement view definition")
    if corrections_enabled:
        errors.extend(await _inspect_correction_views(session, CORRECTION_VIEW_HASHES))
        errors.extend(
            await _inspect_correction_privileges(
                session,
                CREDITOR_1218_TABLES | {CORRECTION_TABLE},
                CORRECTION_VIEW_HASHES.keys() | {CORRECTION_AUTHORITY_TABLE},
            )
        )
    result = {
        "ready": not missing and not missing_triggers and not errors,
        "missing_columns": missing,
        "missing_triggers": missing_triggers,
    }
    if errors:
        result["schema_errors"] = sorted(set(errors))
    return result


async def _inspect_correction_views(
    session: AsyncConnection | AsyncSession, expected: dict[str, str]
) -> list[str]:
    rows = await session.execute(
        text(
            "SELECT c.relname, pg_get_viewdef(c.oid, true), n.nspname "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=current_schema() AND c.relname=ANY(:names) "
            "AND c.relkind='v'"
        ),
        {"names": sorted(expected)},
    )
    actual = {
        name: hashlib.sha256(
            _catalog_check(definition.replace(schema + ".", "")).encode()
        ).hexdigest()
        for name, definition, schema in rows
    }
    return [
        f"{name}: incompatible correction view definition"
        for name, digest in expected.items()
        if actual.get(name) != digest
    ]


async def _inspect_correction_privileges(
    session: AsyncConnection | AsyncSession,
    append_only: frozenset[str],
    read_only: set[str],
) -> list[str]:
    rows = await session.execute(
        text(
            "SELECT c.relname, "
            "has_table_privilege(c.oid, 'SELECT'), "
            "has_table_privilege(c.oid, 'INSERT'), "
            "(has_any_column_privilege(c.oid, 'UPDATE,REFERENCES') OR "
            "has_table_privilege(c.oid, 'DELETE,TRUNCATE,TRIGGER') OR "
            "has_table_privilege(c.oid, 'SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION') OR "
            "has_any_column_privilege(c.oid, 'INSERT') AND c.relname=ANY(:read_only)) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=current_schema() AND c.relname=ANY(:names) "
            "AND c.relowner <> (SELECT oid FROM pg_roles WHERE rolname=current_user) "
            "AND NOT (SELECT rolsuper FROM pg_roles WHERE rolname=current_user)"
        ),
        {"names": sorted(append_only | read_only), "read_only": sorted(read_only)},
    )
    return [
        f"{name}: incompatible correction runtime privileges"
        for name, select_allowed, insert_allowed, mutable in rows
        if not select_allowed or insert_allowed != (name in append_only) or mutable
    ]
