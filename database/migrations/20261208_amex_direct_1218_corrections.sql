-- Owner-run migration. The existing handoffs and decisions remain untouched.
BEGIN;

LOCK TABLE amex_direct_1218_handoffs, amex_direct_1218_decisions IN ACCESS EXCLUSIVE MODE;

DO $$
DECLARE
    predecessor record;
    body_hash text;
BEGIN
    FOR predecessor IN SELECT * FROM (VALUES
        ('amex_direct_1218_handoff_guard', '9b39c9a736982e99bdc010b416c4b8e03682cfaa7735e679fef7cb02bad41adb'),
        ('amex_direct_1218_decision_guard', '115427db925951cca055bbe922c76fc04d18aa8afc421748497249867f3d7dc4'),
        ('amex_direct_1218_assert_fiscal', '07058ec9e9a4d9e9c611ac1c54ef6d3c3599b01a06dead3ad799335f310541f1'),
        ('amex_direct_1218_fiscal_owner_guard', '04e9dff78d6b80cf5038c4b4f6b49ffa74c75f1b6bb773ccded13f48f79826cb'),
        ('amex_direct_1218_projection_guard', '65b91c4c430166d3abe23be9fb2cf2987c4275c1e7c75bbd6a4d606dfdc97c4c'),
        ('amex_direct_1218_check_membership', 'f9d715d1b9db7a6e6342922b70d8ac5769ebf77b640b806c9511c88280a3aafe'),
        ('amex_direct_1218_check_cut', '133a90222242f2e3602f02e5346bfb341f70c2c75eda25ee1207229a5e3c069e')
    ) v(name, hash)
    LOOP
        SELECT encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') INTO STRICT body_hash
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = current_schema() AND p.proname = predecessor.name;
        IF body_hash IS DISTINCT FROM predecessor.hash THEN
            RAISE EXCEPTION 'Unexpected predecessor for %', predecessor.name;
        END IF;
    END LOOP;
END $$;

ALTER TABLE amex_direct_1218_handoffs
    DROP CONSTRAINT amex_direct_1218_handoffs_direct_item_id_key,
    ADD COLUMN idempotency_key uuid,
    ADD COLUMN request_hash text,
    ADD CONSTRAINT ad_1218_send_request CHECK (
        (idempotency_key IS NULL AND request_hash IS NULL)
        OR (idempotency_key IS NOT NULL AND COALESCE(request_hash ~ '^[0-9a-f]{64}$', false))
    ),
    ADD CONSTRAINT ad_1218_send_idempotency UNIQUE (actor_id, idempotency_key, direct_item_id);
CREATE INDEX ix_ad_1218_handoff_item ON amex_direct_1218_handoffs (direct_item_id);

ALTER TABLE amex_direct_1218_decisions
    DROP CONSTRAINT amex_direct_1218_decisions_handoff_id_key,
    DROP CONSTRAINT amex_direct_1218_decisions_cfdi_id_key,
    DROP CONSTRAINT amex_direct_1218_decisions_fiscal_uuid_key,
    ADD COLUMN replacement_request_id uuid,
    ADD CONSTRAINT ad_1218_replacement_request UNIQUE (replacement_request_id);
CREATE UNIQUE INDEX ux_ad_1218_initial_decision
    ON amex_direct_1218_decisions (handoff_id) WHERE replacement_request_id IS NULL;
CREATE INDEX ix_ad_1218_decision_cfdi ON amex_direct_1218_decisions (cfdi_id);
CREATE INDEX ix_ad_1218_decision_fiscal ON amex_direct_1218_decisions (fiscal_uuid);

-- Owner-managed authority. An empty table keeps correction writes disabled
-- even for the application role. HTTP separately authenticates each actor.
CREATE TABLE amex_direct_1218_correction_authority (
    actor_id uuid NOT NULL REFERENCES empleados (id),
    actor_role text NOT NULL CHECK (actor_role IN ('sports', 'p1218', 'finance')),
    PRIMARY KEY (actor_id, actor_role)
);

CREATE TABLE amex_direct_1218_correction_events (
    id uuid PRIMARY KEY,
    request_id uuid NOT NULL REFERENCES amex_direct_1218_correction_events (id),
    handoff_id uuid NOT NULL REFERENCES amex_direct_1218_handoffs (id),
    previous_decision_id uuid REFERENCES amex_direct_1218_decisions (id),
    replacement_decision_id uuid REFERENCES amex_direct_1218_decisions (id),
    sequence bigint NOT NULL CHECK (sequence > 0),
    event_type text NOT NULL CHECK (event_type IN (
        'preview_prepared', 'pending_returned', 'pending_withdrawn',
        'return_requested', 'return_approved', 'return_executed',
        'replacement_requested', 'replacement_approved', 'replacement_executed',
        'correction_rejected', 'correction_withdrawn'
    )),
    actor_id uuid NOT NULL REFERENCES empleados (id),
    actor_role text NOT NULL CHECK (actor_role IN ('sports', 'p1218', 'finance')),
    reason_code text NOT NULL CHECK (length(btrim(reason_code)) BETWEEN 1 AND 64),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000),
    proof jsonb NOT NULL CHECK (jsonb_typeof(proof) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    idempotency_key uuid NOT NULL,
    event_hash text NOT NULL CHECK (event_hash ~ '^[0-9a-f]{64}$'),
    UNIQUE (handoff_id, sequence),
    UNIQUE (actor_id, idempotency_key),
    UNIQUE (replacement_decision_id),
    CHECK (
        (event_type IN ('preview_prepared', 'pending_returned', 'pending_withdrawn',
                        'return_requested', 'replacement_requested')) = (request_id = id)
    ),
    CHECK (
        (event_type IN ('preview_prepared', 'pending_returned', 'pending_withdrawn'))
            = (previous_decision_id IS NULL)
    ),
    CHECK ((event_type = 'replacement_executed') = (replacement_decision_id IS NOT NULL))
);
CREATE INDEX ix_ad_1218_events_request
    ON amex_direct_1218_correction_events (request_id, sequence);
CREATE INDEX ix_ad_1218_events_previous
    ON amex_direct_1218_correction_events (previous_decision_id, event_type);
CREATE UNIQUE INDEX ux_ad_1218_end_handoff
    ON amex_direct_1218_correction_events (handoff_id)
    WHERE event_type IN ('pending_returned', 'pending_withdrawn', 'return_executed');
CREATE UNIQUE INDEX ux_ad_1218_end_decision
    ON amex_direct_1218_correction_events (previous_decision_id)
    WHERE event_type IN ('return_executed', 'replacement_executed');
ALTER TABLE amex_direct_1218_decisions
    ADD CONSTRAINT ad_1218_replacement_request_fk FOREIGN KEY (replacement_request_id)
    REFERENCES amex_direct_1218_correction_events (id);

CREATE VIEW amex_direct_1218_active_handoffs AS
SELECT h.*
FROM amex_direct_1218_handoffs h
WHERE NOT EXISTS (
    SELECT 1 FROM amex_direct_1218_correction_events e
    WHERE e.handoff_id = h.id
      AND e.event_type IN ('pending_returned', 'pending_withdrawn', 'return_executed')
);

CREATE VIEW amex_direct_1218_decision_state AS
SELECT d.id AS decision_id, d.handoff_id,
       CASE
           WHEN frozen.id IS NOT NULL THEN 'frozen'
           WHEN ended.event_type = 'replacement_executed' THEN 'superseded'
           WHEN ended.event_type = 'return_executed' THEN 'returned'
           WHEN d.replacement_request_id IS NOT NULL AND replacement.id IS NULL THEN 'staged'
           ELSE 'confirmed_1218'
       END AS decision_state
FROM amex_direct_1218_decisions d
JOIN amex_direct_1218_handoffs h ON h.id = d.handoff_id
LEFT JOIN amex_direct_cut_items frozen ON frozen.direct_item_id = h.direct_item_id
    AND frozen.coverage_kind = 'creditor_1218'
    AND frozen.snapshot_json->>'creditor_1218_decision_id' = d.id::text
LEFT JOIN amex_direct_1218_correction_events ended ON ended.previous_decision_id = d.id
    AND ended.event_type IN ('return_executed', 'replacement_executed')
LEFT JOIN amex_direct_1218_correction_events replacement ON replacement.replacement_decision_id = d.id;

CREATE VIEW amex_direct_1218_effective_decisions AS
SELECT d.*
FROM amex_direct_1218_decisions d
JOIN amex_direct_1218_decision_state s ON s.decision_id = d.id
WHERE s.decision_state IN ('confirmed_1218', 'frozen');

CREATE VIEW amex_direct_1218_effective_state AS
SELECT h.id AS handoff_id,
       CASE WHEN e.event_type IN ('return_requested', 'return_approved',
                                  'replacement_requested', 'replacement_approved')
            THEN e.request_id END AS correction_request_id,
       COALESCE(e.sequence, 0) AS version,
       CASE
           WHEN active.id IS NULL THEN 'returned'
           WHEN cut.id IS NOT NULL THEN 'posted'
           WHEN e.event_type IN ('return_requested', 'return_approved') THEN 'return_requested'
           WHEN e.event_type IN ('replacement_requested', 'replacement_approved') THEN 'replacement_requested'
           WHEN d.id IS NOT NULL THEN 'confirmed_1218'
           ELSE 'pending_1218'
       END AS effective_state,
       d.id AS decision_id,
       CASE WHEN e.event_type = 'preview_prepared' THEN e.proof->>'confirm_key' END AS preview_key,
       CASE WHEN cut.id IS NOT NULL THEN 'posted'
            WHEN current_handoff.id IS NULL THEN 'sports_pending' ELSE 'with_1218' END AS charge_state,
       CASE WHEN active.id IS NULL THEN 'returned' ELSE 'active' END AS handoff_state,
       CASE e.event_type
           WHEN 'return_requested' THEN 'requested'
           WHEN 'replacement_requested' THEN 'requested'
           WHEN 'return_approved' THEN 'approved'
           WHEN 'replacement_approved' THEN 'approved'
           WHEN 'return_executed' THEN 'executed'
           WHEN 'replacement_executed' THEN 'executed'
           WHEN 'correction_rejected' THEN 'rejected'
           WHEN 'correction_withdrawn' THEN 'withdrawn'
           ELSE 'none'
       END AS correction_state,
       CASE WHEN d.proof->>'mode' = 'unposted'
            THEN CASE WHEN cut.id IS NULL THEN 'reserved' ELSE 'consolidated' END
            ELSE 'none' END AS fiscal_state,
       CASE WHEN cut.id IS NULL THEN 'open' ELSE 'closed' END AS cut_state
FROM amex_direct_1218_handoffs h
LEFT JOIN amex_direct_1218_active_handoffs active ON active.id = h.id
LEFT JOIN amex_direct_1218_active_handoffs current_handoff ON current_handoff.direct_item_id = h.direct_item_id
LEFT JOIN amex_direct_1218_effective_decisions d ON d.handoff_id = h.id
LEFT JOIN amex_direct_accounting_cuts cut ON cut.import_id = h.import_id
LEFT JOIN LATERAL (
    SELECT e.request_id, e.sequence, e.event_type, e.proof
    FROM amex_direct_1218_correction_events e
    WHERE e.handoff_id = h.id
    ORDER BY e.sequence DESC LIMIT 1
) e ON true;

REVOKE ALL ON amex_direct_1218_correction_authority,
    amex_direct_1218_correction_events, amex_direct_1218_active_handoffs,
    amex_direct_1218_decision_state, amex_direct_1218_effective_decisions,
    amex_direct_1218_effective_state FROM PUBLIC;

CREATE FUNCTION amex_direct_1218_reserves_cfdi(fiscal text)
RETURNS boolean LANGUAGE sql STABLE STRICT AS $$
    SELECT EXISTS (
        SELECT 1 FROM amex_direct_1218_effective_decisions d
        WHERE d.fiscal_uuid = amex_direct_1218_canonical_uuid(fiscal)
          AND d.proof->>'mode' = 'unposted'
    )
$$;

-- Row/advisory locks serialize writers; the reads after a wait must observe the
-- previous writer. A fixed transaction snapshot could still see a retired head.
CREATE FUNCTION amex_direct_1218_require_current_snapshot()
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('transaction_isolation') NOT IN ('read committed', 'read uncommitted') THEN
        RAISE EXCEPTION '1218 writes require a current transaction snapshot'
            USING ERRCODE = '25001';
    END IF;
END $$;

CREATE FUNCTION amex_direct_1218_external_journals(decision amex_direct_1218_decisions)
RETURNS jsonb LANGUAGE sql STABLE STRICT AS $$
    WITH known_original AS (
        SELECT p.id
        FROM accounting_polizas p
        JOIN accounting_import_runs r ON r.id = p.import_run_id
        JOIN accounting_poliza_lines l ON l.poliza_id = p.id
        WHERE p.id::text = decision.proof->>'coi_poliza_id'
          AND r.source_type = 'coi' AND r.mode = 'apply' AND r.status = 'completed'
          AND (p.cfdi_report_id = decision.cfdi_id
               OR amex_direct_1218_canonical_uuid(p.cfdi_uuid) = decision.fiscal_uuid)
          AND (p.cfdi_report_id IS NULL OR p.cfdi_report_id = decision.cfdi_id)
          AND (p.cfdi_uuid IS NULL OR amex_direct_1218_canonical_uuid(p.cfdi_uuid) = decision.fiscal_uuid)
          AND p.fecha_poliza::date::text = decision.proof->'coi'->>'date'
          AND p.tipo_poliza = decision.proof->'coi'->>'type'
          AND p.numero_poliza = decision.proof->'coi'->>'number'
          AND l.line_no::text = decision.proof->'coi'->>'line'
          AND l.cuenta_codigo = decision.proof->'coi'->>'account'
          AND l.haber::numeric = (decision.proof->'coi'->>'amount')::numeric
          AND COALESCE(l.debe, 0) = 0
          AND NOT EXISTS (
              SELECT 1 FROM accounting_poliza_lines other
              WHERE other.poliza_id = p.id AND other.id <> l.id
                AND other.cuenta_contable_id = l.cuenta_contable_id
                AND (COALESCE(other.haber, 0) <> 0 OR COALESCE(other.debe, 0) <> 0)
          )
    ), impacts AS (
        SELECT p.id::text AS id
        FROM accounting_polizas p
        WHERE (p.cfdi_report_id = decision.cfdi_id
               OR amex_direct_1218_canonical_uuid(p.cfdi_uuid) = decision.fiscal_uuid)
          AND p.id::text IS DISTINCT FROM decision.proof->>'coi_poliza_id'
        UNION
        SELECT decision.proof->>'coi_poliza_id'
        WHERE decision.proof->>'coi_poliza_id' IS NOT NULL AND NOT EXISTS (SELECT 1 FROM known_original)
    )
    SELECT COALESCE(jsonb_agg(id ORDER BY id), '[]'::jsonb) FROM impacts
$$;

CREATE FUNCTION amex_direct_1218_external_fingerprint(decision amex_direct_1218_decisions)
RETURNS text LANGUAGE sql STABLE STRICT AS $$
    SELECT encode(sha256(convert_to(COALESCE(jsonb_agg(
        jsonb_build_object(
            'journal', to_jsonb(p) - ARRAY['created_at', 'updated_at'],
            'run', to_jsonb(r) - ARRAY['started_at', 'finished_at'],
            'lines', (SELECT jsonb_agg(to_jsonb(l) - 'created_at' ORDER BY l.line_no, l.id)
                      FROM accounting_poliza_lines l WHERE l.poliza_id = p.id)
        ) ORDER BY p.id), '[]'::jsonb)::text, 'UTF8')), 'hex')
    FROM accounting_polizas p
    LEFT JOIN accounting_import_runs r ON r.id = p.import_run_id
    WHERE p.cfdi_report_id = decision.cfdi_id
       OR amex_direct_1218_canonical_uuid(p.cfdi_uuid) = decision.fiscal_uuid
       OR p.id::text = decision.proof->>'coi_poliza_id'
$$;

CREATE FUNCTION amex_direct_1218_correction_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    handoff amex_direct_1218_handoffs%ROWTYPE;
    state amex_direct_1218_effective_state%ROWTYPE;
    previous amex_direct_1218_decisions%ROWTYPE;
    replacement amex_direct_1218_decisions%ROWTYPE;
    request amex_direct_1218_correction_events%ROWTYPE;
    head amex_direct_1218_correction_events%ROWTYPE;
    fiscal text;
    actor_db_role text;
    observed_journals jsonb;
    resolution jsonb;
BEGIN
    SELECT * INTO STRICT handoff FROM amex_direct_1218_handoffs WHERE id = NEW.handoff_id;
    PERFORM amex_direct_1218_require_current_snapshot();
    PERFORM amex_direct_1218_require_open(handoff.direct_item_id, handoff.import_id);
    SELECT * INTO STRICT state FROM amex_direct_1218_effective_state WHERE handoff_id = handoff.id;
    SELECT * INTO head FROM amex_direct_1218_correction_events
        WHERE handoff_id = handoff.id AND sequence = state.version;
    SELECT rol INTO actor_db_role FROM empleados WHERE id = NEW.actor_id AND activo IS TRUE;
    IF NOT EXISTS (
        SELECT 1 FROM amex_direct_1218_correction_authority a
        WHERE (a.actor_id, a.actor_role) = (NEW.actor_id, NEW.actor_role)
    ) THEN
        RAISE EXCEPTION '1218 actor has no correction authority for this role'
            USING ERRCODE = '23514';
    END IF;
    IF actor_db_role IS NULL OR state.handoff_state <> 'active'
       OR NEW.sequence IS DISTINCT FROM state.version + 1
       OR NEW.previous_decision_id IS DISTINCT FROM state.decision_id
    THEN
        RAISE EXCEPTION '1218 correction requires the active actor and current handoff version'
            USING ERRCODE = '23514';
    END IF;
    PERFORM amex_direct_1218_assert_source(handoff);

    IF NEW.event_type IN ('preview_prepared', 'pending_returned', 'pending_withdrawn') THEN
        IF state.effective_state <> 'pending_1218'
           OR (NEW.event_type IN ('preview_prepared', 'pending_returned') AND NEW.actor_role <> 'p1218')
           OR (NEW.event_type = 'pending_withdrawn'
               AND (NEW.actor_role <> 'sports' OR NEW.actor_id <> handoff.actor_id))
           OR (NEW.event_type = 'preview_prepared'
               AND (NEW.proof->>'confirm_key' ~ '^[0-9a-f]{64}$') IS DISTINCT FROM true)
        THEN
            RAISE EXCEPTION '1218 pending handoff does not allow this action' USING ERRCODE = '23514';
        END IF;
    ELSIF NEW.event_type IN ('return_requested', 'replacement_requested') THEN
        IF state.effective_state <> 'confirmed_1218'
           OR (NEW.event_type = 'return_requested' AND NEW.actor_role NOT IN ('sports', 'p1218'))
           OR (NEW.event_type = 'replacement_requested' AND (
                NEW.actor_role <> 'p1218'
                OR jsonb_typeof(NEW.proof->'decision_proof') IS DISTINCT FROM 'object'
                OR (NEW.proof->>'cfdi_id' ~ '^[0-9a-f-]{36}$') IS DISTINCT FROM true
           ))
        THEN
            RAISE EXCEPTION '1218 correction requires a confirmed decision and no open request'
                USING ERRCODE = '23514';
        END IF;
    ELSE
        SELECT * INTO request FROM amex_direct_1218_correction_events WHERE id = NEW.request_id;
        IF state.correction_request_id IS DISTINCT FROM request.id OR request.id IS NULL
           OR request.previous_decision_id IS DISTINCT FROM NEW.previous_decision_id
        THEN
            RAISE EXCEPTION '1218 correction must address the open request for this decision'
                USING ERRCODE = '23514';
        END IF;

        IF NEW.event_type IN ('return_approved', 'replacement_approved', 'correction_rejected')
           AND (NEW.actor_role <> 'finance' OR actor_db_role NOT IN ('finanzas', 'admin', 'superadmin', 'super_admin')
                OR request.actor_id = NEW.actor_id)
        THEN
            RAISE EXCEPTION '1218 authorization requires an independent Finance actor'
                USING ERRCODE = '23514';
        END IF;
        IF NEW.event_type = 'correction_withdrawn'
           AND (NEW.actor_id <> request.actor_id OR NEW.actor_role <> request.actor_role)
        THEN
            RAISE EXCEPTION '1218 withdrawal requires the request actor' USING ERRCODE = '23514';
        END IF;
        IF NEW.event_type IN ('return_approved', 'replacement_approved') AND (
            state.correction_state <> 'requested'
            OR NEW.event_type <> replace(request.event_type, '_requested', '_approved')
        ) THEN
            RAISE EXCEPTION '1218 approval does not match the requested correction' USING ERRCODE = '23514';
        END IF;

        IF NEW.event_type IN ('return_executed', 'replacement_executed') THEN
            IF state.correction_state <> 'approved'
               OR NEW.event_type <> replace(head.event_type, '_approved', '_executed')
               OR NEW.actor_role <> 'p1218'
               OR NOT EXISTS (
                   SELECT 1 FROM empleados approver
                   JOIN amex_direct_1218_correction_authority a
                     ON a.actor_id = approver.id AND a.actor_role = 'finance'
                   WHERE approver.id = head.actor_id
                     AND approver.activo IS TRUE AND approver.rol IN ('finanzas', 'admin', 'superadmin', 'super_admin')
               )
            THEN
                RAISE EXCEPTION '1218 execution requires the matching independent approval'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.event_type = 'replacement_executed' THEN
                SELECT * INTO STRICT replacement FROM amex_direct_1218_decisions
                WHERE id = NEW.replacement_decision_id;
                IF replacement.handoff_id <> handoff.id
                   OR replacement.replacement_request_id IS DISTINCT FROM request.id
                   OR replacement.actor_id IS DISTINCT FROM NEW.actor_id
                THEN
                    RAISE EXCEPTION '1218 execution must publish the approved replacement'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
        END IF;

        IF NEW.event_type IN ('return_approved', 'replacement_approved',
                              'return_executed', 'replacement_executed') THEN
            SELECT * INTO STRICT previous FROM amex_direct_1218_decisions WHERE id = state.decision_id;
            FOR fiscal IN SELECT DISTINCT f FROM unnest(ARRAY[previous.fiscal_uuid, replacement.fiscal_uuid]) AS value(f)
                          WHERE f IS NOT NULL ORDER BY f
            LOOP
                PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || fiscal));
            END LOOP;
            IF replacement.id IS NOT NULL THEN
                IF EXISTS (
                    SELECT 1 FROM amex_direct_1218_effective_decisions d
                    WHERE d.id <> previous.id
                      AND (d.cfdi_id = replacement.cfdi_id OR d.fiscal_uuid = replacement.fiscal_uuid)
                ) THEN
                    RAISE EXCEPTION '1218 replacement invoice already belongs to an effective decision'
                        USING ERRCODE = '23505';
                END IF;
                PERFORM amex_direct_1218_assert_fiscal(handoff, replacement);
            END IF;
            resolution := NEW.proof->'external_resolution';
            observed_journals := amex_direct_1218_external_journals(previous);
            IF jsonb_typeof(resolution) IS DISTINCT FROM 'object'
               OR resolution->'accounting_poliza_ids' IS DISTINCT FROM observed_journals
               OR resolution->>'fingerprint' IS DISTINCT FROM amex_direct_1218_external_fingerprint(previous)
               OR (observed_journals <> '[]'::jsonb AND COALESCE(length(btrim(resolution->>'reference')), 0) = 0)
               OR (NEW.event_type IN ('return_executed', 'replacement_executed')
                   AND resolution IS DISTINCT FROM head.proof->'external_resolution')
            THEN
                RAISE EXCEPTION '1218 correction requires current reconciled external evidence'
                    USING ERRCODE = '23514';
            END IF;
        END IF;
    END IF;

    NEW.created_at := clock_timestamp();
    NEW.event_hash := encode(sha256(convert_to(
        jsonb_build_object(
            'previous_event_hash', head.event_hash,
            'event', (to_jsonb(NEW) - ARRAY['event_hash', 'created_at']) || jsonb_build_object(
                'created_at_epoch_us', (extract(epoch FROM NEW.created_at) * 1000000)::bigint
            )
        )::text,
        'UTF8'
    )), 'hex');
    RETURN NEW;
END $$;

CREATE TRIGGER ad_1218_correction_insert
BEFORE INSERT ON amex_direct_1218_correction_events
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_correction_guard();

CREATE TRIGGER ad_1218_correction_immutable
BEFORE UPDATE OR DELETE OR TRUNCATE ON amex_direct_1218_correction_events
FOR EACH STATEMENT EXECUTE FUNCTION amex_direct_immutable();

CREATE FUNCTION amex_direct_1218_execution_seal()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    original amex_direct_1218_decisions%ROWTYPE;
    resolution jsonb := NEW.proof->'external_resolution';
BEGIN
    SELECT * INTO STRICT original FROM amex_direct_1218_decisions WHERE id = NEW.previous_decision_id;
    IF resolution->'accounting_poliza_ids' IS DISTINCT FROM amex_direct_1218_external_journals(original)
       OR resolution->>'fingerprint' IS DISTINCT FROM amex_direct_1218_external_fingerprint(original)
    THEN
        RAISE EXCEPTION '1218 external accounting evidence changed during execution'
            USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER ad_1218_execution_seal
AFTER INSERT ON amex_direct_1218_correction_events
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
WHEN (NEW.event_type IN ('return_executed', 'replacement_executed'))
EXECUTE FUNCTION amex_direct_1218_execution_seal();

CREATE FUNCTION amex_direct_1218_replacement_seal()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    handoff amex_direct_1218_handoffs%ROWTYPE;
    replacement amex_direct_1218_decisions%ROWTYPE;
BEGIN
    IF NEW.replacement_request_id IS NULL THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM amex_direct_1218_correction_events e
        WHERE e.replacement_decision_id = NEW.id AND e.request_id = NEW.replacement_request_id
          AND e.handoff_id = NEW.handoff_id AND e.event_type = 'replacement_executed'
    ) THEN
        RAISE EXCEPTION '1218 replacement requires an execution receipt in the same transaction'
            USING ERRCODE = '23514';
    END IF;
    SELECT * INTO replacement FROM amex_direct_1218_effective_decisions WHERE id = NEW.id;
    IF replacement.id IS NOT NULL THEN
        SELECT * INTO STRICT handoff FROM amex_direct_1218_handoffs WHERE id = NEW.handoff_id;
        PERFORM amex_direct_1218_assert_source(handoff);
        PERFORM amex_direct_1218_assert_fiscal(handoff, replacement);
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER ad_1218_replacement_seal
AFTER INSERT ON amex_direct_1218_decisions
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_replacement_seal();

ALTER FUNCTION amex_direct_1218_handoff_guard() RENAME TO amex_direct_1218_handoff_guard_v1;
CREATE FUNCTION amex_direct_1218_handoff_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM amex_direct_1218_require_current_snapshot();
    PERFORM amex_direct_1218_require_open(NEW.direct_item_id, NEW.import_id);
    IF NOT EXISTS (SELECT 1 FROM empleados WHERE id = NEW.actor_id AND activo IS TRUE) THEN
        RAISE EXCEPTION '1218 handoff requires an active actor' USING ERRCODE = '23514';
    END IF;
    IF EXISTS (SELECT 1 FROM amex_direct_1218_active_handoffs h WHERE h.direct_item_id = NEW.direct_item_id) THEN
        RAISE EXCEPTION '1218 charge already has an active handoff' USING ERRCODE = '23505';
    END IF;
    IF EXISTS (
        SELECT 1 FROM amex_direct_1218_handoffs h WHERE h.direct_item_id = NEW.direct_item_id
    ) THEN
        IF NEW.idempotency_key IS NULL OR NOT EXISTS (
            SELECT 1 FROM amex_direct_1218_correction_authority a
            WHERE a.actor_id = NEW.actor_id AND a.actor_role = 'sports'
        ) THEN
            RAISE EXCEPTION '1218 new handoff generation requires Sports authority and idempotency'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    IF NEW.idempotency_key IS NOT NULL AND EXISTS (
        SELECT 1 FROM amex_direct_1218_handoffs h
        WHERE h.actor_id = NEW.actor_id AND h.idempotency_key = NEW.idempotency_key
          AND h.request_hash IS DISTINCT FROM NEW.request_hash
    ) THEN
        RAISE EXCEPTION '1218 idempotency key already binds different send content'
            USING ERRCODE = '23505';
    END IF;
    PERFORM amex_direct_1218_assert_source(NEW);
    RETURN NEW;
END $$;

DROP TRIGGER ad_1218_handoff_insert ON amex_direct_1218_handoffs;
CREATE TRIGGER ad_1218_handoff_insert
BEFORE INSERT ON amex_direct_1218_handoffs
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_handoff_guard();

ALTER FUNCTION amex_direct_1218_decision_guard() RENAME TO amex_direct_1218_decision_guard_v1;
CREATE FUNCTION amex_direct_1218_decision_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    handoff amex_direct_1218_handoffs%ROWTYPE;
    state amex_direct_1218_effective_state%ROWTYPE;
    previous amex_direct_1218_decisions%ROWTYPE;
    request amex_direct_1218_correction_events%ROWTYPE;
    fiscal text;
    ephemeral_keys text[] := ARRAY['status_receipt_id', 'confirm_key', 'input_hash'];
BEGIN
    SELECT * INTO STRICT handoff FROM amex_direct_1218_handoffs WHERE id = NEW.handoff_id;
    PERFORM amex_direct_1218_require_current_snapshot();
    PERFORM amex_direct_1218_require_open(handoff.direct_item_id, handoff.import_id);
    SELECT * INTO STRICT state FROM amex_direct_1218_effective_state WHERE handoff_id = handoff.id;

    IF NEW.replacement_request_id IS NULL THEN
        IF state.effective_state <> 'pending_1218'
           OR (state.preview_key IS NOT NULL AND (
               NEW.proof->>'confirm_key' IS DISTINCT FROM state.preview_key
               OR NOT EXISTS (
                   SELECT 1 FROM amex_direct_1218_correction_events e
                   JOIN amex_direct_1218_correction_authority a
                     ON a.actor_id = e.actor_id AND a.actor_role = 'p1218'
                   WHERE e.handoff_id = handoff.id AND e.sequence = state.version
                     AND e.actor_id = NEW.actor_id
               )
           ))
        THEN
            RAISE EXCEPTION '1218 confirmation requires the active handoff and latest preview'
                USING ERRCODE = '23514';
        END IF;
    ELSE
        SELECT * INTO request FROM amex_direct_1218_correction_events WHERE id = NEW.replacement_request_id;
        SELECT * INTO previous FROM amex_direct_1218_decisions WHERE id = state.decision_id;
        IF state.effective_state <> 'replacement_requested' OR state.correction_state <> 'approved'
           OR state.correction_request_id IS DISTINCT FROM request.id OR request.id IS NULL
           OR NEW.cfdi_id::text IS DISTINCT FROM request.proof->>'cfdi_id'
           OR NEW.reason IS DISTINCT FROM request.reason
           OR (NEW.proof - ephemeral_keys) IS DISTINCT FROM ((request.proof->'decision_proof') - ephemeral_keys)
           OR NEW.proof->>'p1218_rfc' IS DISTINCT FROM previous.proof->>'p1218_rfc'
           OR NEW.sports_receivable_account_id IS DISTINCT FROM previous.sports_receivable_account_id
           OR NEW.p1218_payable_account_id IS DISTINCT FROM previous.p1218_payable_account_id
           OR NOT EXISTS (
               SELECT 1 FROM amex_direct_1218_correction_authority a
               WHERE a.actor_id = NEW.actor_id AND a.actor_role = 'p1218'
           )
        THEN
            RAISE EXCEPTION '1218 replacement requires the authorized evidence and same receiver'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    FOR fiscal IN SELECT DISTINCT f FROM unnest(ARRAY[NEW.fiscal_uuid, previous.fiscal_uuid]) AS value(f)
                  WHERE f IS NOT NULL ORDER BY f
    LOOP
        PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || fiscal));
    END LOOP;
    IF EXISTS (
        SELECT 1 FROM amex_direct_1218_effective_decisions d
        WHERE d.id IS DISTINCT FROM previous.id AND (d.cfdi_id = NEW.cfdi_id OR d.fiscal_uuid = NEW.fiscal_uuid)
    ) THEN
        RAISE EXCEPTION '1218 CFDI already belongs to an effective decision' USING ERRCODE = '23505';
    END IF;
    IF NEW.created_at < handoff.created_at OR NEW.created_at > clock_timestamp()
       OR NOT EXISTS (SELECT 1 FROM empleados WHERE id = NEW.actor_id AND activo IS TRUE)
    THEN
        RAISE EXCEPTION '1218 decision requires an active actor and current receipt time'
            USING ERRCODE = '23514';
    END IF;
    PERFORM amex_direct_1218_assert_source(handoff);
    PERFORM amex_direct_1218_assert_fiscal(handoff, NEW);
    RETURN NEW;
END $$;

DROP TRIGGER ad_1218_decision_insert ON amex_direct_1218_decisions;
CREATE TRIGGER ad_1218_decision_insert
BEFORE INSERT ON amex_direct_1218_decisions
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_decision_guard();

ALTER FUNCTION amex_direct_1218_assert_fiscal(amex_direct_1218_handoffs, amex_direct_1218_decisions)
    RENAME TO amex_direct_1218_assert_fiscal_v1;
CREATE FUNCTION amex_direct_1218_assert_fiscal(
    handoff amex_direct_1218_handoffs, decision amex_direct_1218_decisions
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    invoice cfdi_reports%ROWTYPE;
    receipt amex_cfdi_status_receipts%ROWTYPE;
    latest amex_cfdi_status_receipts%ROWTYPE;
    sports_rfc text;
    plan_mode text := decision.proof->>'mode';
    canonical_xml_hash text;
    accounting_day date;
    original_line accounting_poliza_lines%ROWTYPE;
    original_journal accounting_polizas%ROWTYPE;
    plans jsonb := decision.proof->'lines';
BEGIN
    IF jsonb_typeof(plans) IS DISTINCT FROM 'array'
       OR (decision.proof->>'accounting_date' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$') IS DISTINCT FROM true
    THEN
        RAISE EXCEPTION '1218 decision requires a dated accounting plan' USING ERRCODE = '23514';
    END IF;
    accounting_day := (decision.proof->>'accounting_date')::date;
    SELECT * INTO invoice FROM cfdi_reports WHERE id = decision.cfdi_id;
    SELECT * INTO receipt
    FROM amex_cfdi_status_receipts
    WHERE id::text = decision.proof->>'status_receipt_id' AND cfdi_id = invoice.id;
    SELECT ctx.receiver_rfc INTO sports_rfc
    FROM amex_direct_effective_sources i
    JOIN amex_statement_direct_contexts ctx ON ctx.id = i.context_id
    WHERE i.id = handoff.direct_item_id;
    canonical_xml_hash := encode(sha256(convert_to(invoice.xml_raw, 'UTF8')), 'hex');
    SELECT * INTO latest
    FROM amex_cfdi_status_receipts sr
    WHERE sr.cfdi_id = invoice.id
      AND sr.fiscal_uuid = decision.fiscal_uuid AND sr.xml_hash = canonical_xml_hash
      AND sr.receiver_rfc = invoice.receptor_rfc AND sr.issuer_rfc = invoice.emisor_rfc
      AND sr.amount = handoff.amount
    ORDER BY sr.observed_at DESC, sr.id DESC LIMIT 1;

    IF plan_mode <> 'unposted' THEN
        SELECT * INTO original_journal FROM accounting_polizas p
        WHERE p.id::text = decision.proof->>'coi_poliza_id'
          AND p.fecha_poliza IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM accounting_import_runs r WHERE r.id = p.import_run_id
                AND r.source_type = 'coi' AND r.mode = 'apply' AND r.status = 'completed'
          )
          AND (p.cfdi_report_id = decision.cfdi_id
               OR amex_direct_1218_canonical_uuid(p.cfdi_uuid) = decision.fiscal_uuid)
          AND (p.cfdi_report_id IS NULL OR p.cfdi_report_id = decision.cfdi_id)
          AND (p.cfdi_uuid IS NULL
               OR amex_direct_1218_canonical_uuid(p.cfdi_uuid) = decision.fiscal_uuid);
        SELECT * INTO original_line FROM accounting_poliza_lines l
        WHERE l.poliza_id = original_journal.id
          AND l.line_no::text = decision.proof->'coi'->>'line'
          AND l.cuenta_codigo = decision.proof->'coi'->>'account'
          AND l.haber::numeric = handoff.amount AND COALESCE(l.debe, 0) = 0;
    END IF;

    IF decision.handoff_id IS DISTINCT FROM handoff.id OR invoice.id IS NULL
       OR sports_rfc IS NULL OR decision.proof->>'p1218_rfc' = sports_rfc
       OR decision.proof->>'p1218_rfc' IS DISTINCT FROM invoice.receptor_rfc
       OR (invoice.receptor_rfc ~ '^[A-ZÑ&]{3,4}[0-9]{6}[A-Z0-9]{3}$') IS DISTINCT FROM true
       OR decision.fiscal_uuid IS DISTINCT FROM upper(invoice.cfdi_uuid)
       OR upper(invoice.moneda) IS DISTINCT FROM 'MXN'
       OR upper(invoice.tipo_de_comprobante) IS DISTINCT FROM 'I'
       OR invoice.origen IS NULL OR invoice.origen NOT IN ('sat', 'user_upload')
       OR invoice.xml_parsed IS DISTINCT FROM true OR canonical_xml_hash IS NULL
       OR round(invoice.total::numeric, 2) IS DISTINCT FROM handoff.amount
       OR (decision.proof->'identity') IS DISTINCT FROM jsonb_build_object(
           'uuid', decision.fiscal_uuid, 'rfc_emisor', invoice.emisor_rfc,
           'rfc_receptor', invoice.receptor_rfc, 'total', handoff.amount::text,
           'xml_hash', canonical_xml_hash
       )
       OR (receipt.fiscal_uuid, receipt.issuer_rfc, receipt.receiver_rfc, receipt.amount, receipt.xml_hash)
          IS DISTINCT FROM (decision.fiscal_uuid, invoice.emisor_rfc::varchar,
                            invoice.receptor_rfc::varchar, handoff.amount, canonical_xml_hash::varchar)
       OR lower(receipt.observed_status) IS DISTINCT FROM 'vigente'
       OR receipt.observed_at < decision.created_at - interval '24 hours'
       OR receipt.observed_at > decision.created_at
       OR lower(latest.observed_status) IS DISTINCT FROM 'vigente'
       OR latest.observed_at < clock_timestamp() - interval '24 hours'
       OR latest.observed_at > clock_timestamp()
       OR plan_mode IS NULL OR plan_mode NOT IN ('unposted', 'supplier_payable', 'already_payable')
       OR (plan_mode = 'unposted') IS DISTINCT FROM (decision.proof->>'coi_poliza_id' IS NULL)
       OR EXISTS (
           SELECT 1 FROM amex_direct_items i
           WHERE i.cfdi_id = invoice.id
              OR amex_direct_1218_canonical_uuid(i.declared_uuid) = decision.fiscal_uuid
       )
       OR (plan_mode = 'unposted' AND (
           EXISTS (SELECT 1 FROM accounting_polizas p
                   WHERE p.cfdi_report_id = invoice.id
                      OR amex_direct_1218_canonical_uuid(p.cfdi_uuid) = decision.fiscal_uuid)
           OR EXISTS (SELECT 1 FROM expense_reports e
                      WHERE e.estado_gasto = 'activo' AND (e.cfdi_report_id = invoice.id
                         OR amex_direct_1218_canonical_uuid(e.cfdi_uuid_manual) = decision.fiscal_uuid))
           OR EXISTS (SELECT 1 FROM documentos d
                      WHERE d.estado NOT IN ('cancelado', 'rechazado') AND (d.cfdi_report_id = invoice.id
                         OR amex_direct_1218_canonical_uuid(d.cfdi_uuid_manual) = decision.fiscal_uuid))
           OR EXISTS (SELECT 1 FROM aprobaciones a JOIN documentos d ON d.id = a.entidad_id
                      WHERE a.tipo_entidad = 'documento' AND a.accion = 'adjuntar_factura'
                        AND amex_direct_1218_canonical_uuid(a.comentario) = decision.fiscal_uuid AND d.estado IN (
                            'control_presupuestal', 'enviado', 'aprobado', 'en_proceso_pago',
                            'pagado', 'cerrado', 'reembolsado', 'aplicado', 'liquidado'
                        ))
       ))
       OR (plan_mode <> 'unposted' AND (
           original_line.id IS NULL OR original_line.cuenta_contable_id IS NULL
           OR decision.proof->'coi' IS DISTINCT FROM jsonb_build_object(
               'id', original_journal.id::text, 'date', original_journal.fecha_poliza::date::text,
               'type', original_journal.tipo_poliza, 'number', original_journal.numero_poliza,
               'line', original_line.line_no, 'account', original_line.cuenta_codigo,
               'amount', handoff.amount::text
           )
           OR EXISTS (
               SELECT 1
               FROM accounting_polizas p
               JOIN accounting_import_runs r ON r.id = p.import_run_id
               JOIN accounting_poliza_lines l ON l.poliza_id = p.id
               WHERE r.source_type = 'coi' AND r.mode = 'apply' AND r.status = 'completed'
                 AND (p.cfdi_report_id = invoice.id
                      OR amex_direct_1218_canonical_uuid(p.cfdi_uuid) = decision.fiscal_uuid)
                 AND (
                     (l.id <> original_line.id
                      AND l.cuenta_contable_id = original_line.cuenta_contable_id
                      AND (COALESCE(l.debe, 0) <> 0 OR COALESCE(l.haber, 0) <> 0))
                     OR (plan_mode = 'supplier_payable'
                         AND l.cuenta_contable_id = decision.p1218_payable_account_id
                         AND COALESCE(l.haber, 0) <> 0)
                 )
           )
       ))
       OR (plan_mode = 'already_payable' AND (
           plans <> '[]'::jsonb
           OR original_line.cuenta_contable_id IS DISTINCT FROM decision.p1218_payable_account_id
       ))
       OR (plan_mode <> 'already_payable' AND (
           coalesce((SELECT sum((l->>'debit')::numeric - (l->>'credit')::numeric)
                     FROM jsonb_array_elements(plans) l), 1) <> 0
           OR (SELECT count(*) FROM jsonb_array_elements(plans) l
               WHERE l->>'account_id' = decision.p1218_payable_account_id::text) <> 1
           OR NOT EXISTS (
               SELECT 1 FROM jsonb_array_elements(plans) l
               WHERE l->>'account_id' = decision.p1218_payable_account_id::text
                 AND (l->>'credit')::numeric = handoff.amount AND (l->>'debit')::numeric = 0
           )
           OR NOT EXISTS (
               SELECT 1 FROM accounting_close_periods p
               WHERE p.fiscal_year = extract(year FROM accounting_day)
                 AND p.fiscal_month = extract(month FROM accounting_day) AND p.status = 'open'
           )
           OR EXISTS (
               SELECT 1 FROM jsonb_array_elements(plans) l
               WHERE (l->>'debit')::numeric IS NULL OR (l->>'credit')::numeric IS NULL
                  OR (l->>'debit')::numeric < 0 OR (l->>'credit')::numeric < 0
                  OR ((l->>'debit')::numeric > 0) = ((l->>'credit')::numeric > 0)
                  OR l->>'account_id' = decision.sports_receivable_account_id::text
                  OR NOT EXISTS (
                      SELECT 1 FROM cuentas_contables a WHERE a.id::text = l->>'account_id'
                        AND a.activo IS TRUE AND a.codigo = l->>'account'
                  )
           )
       ))
       OR (plan_mode = 'supplier_payable' AND (
           jsonb_array_length(plans) <> 2
           OR NOT EXISTS (
               SELECT 1 FROM jsonb_array_elements(plans) l
               WHERE l->>'account_id' = original_line.cuenta_contable_id::text
                 AND (l->>'debit')::numeric = handoff.amount AND (l->>'credit')::numeric = 0
           )
       ))
       OR NOT EXISTS (
           SELECT 1 FROM cuentas_contables a
           WHERE a.id = decision.sports_receivable_account_id AND a.activo IS TRUE
               AND a.codigo = decision.proof->>'sports_receivable_code' AND a.codigo <> ''
       )
       OR NOT EXISTS (
           SELECT 1 FROM cuentas_contables a
           WHERE a.id = decision.p1218_payable_account_id AND a.activo IS TRUE
               AND a.codigo = decision.proof->>'p1218_payable_code' AND a.codigo <> ''
       )
    THEN
        RAISE EXCEPTION '1218 decision requires exact current fiscal and accounting evidence'
            USING ERRCODE = '23514';
    END IF;
END $$;

ALTER FUNCTION amex_direct_1218_fiscal_owner_guard() RENAME TO amex_direct_1218_fiscal_owner_guard_v1;
CREATE FUNCTION amex_direct_1218_fiscal_owner_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    report_id uuid;
    manual_uuid text;
    prior_report_id uuid;
    prior_manual_uuid text;
    active boolean := true;
    prior_active boolean := false;
    enters_reserving_state boolean := false;
    fiscal text;
    reserving_states text[] := ARRAY[
        'control_presupuestal', 'enviado', 'aprobado', 'en_proceso_pago',
        'pagado', 'cerrado', 'reembolsado', 'aplicado', 'liquidado'
    ];
BEGIN
    IF TG_TABLE_NAME = 'amex_direct_items' THEN
        report_id := NEW.cfdi_id;
        manual_uuid := NEW.declared_uuid;
        IF TG_OP = 'UPDATE' THEN
            prior_report_id := OLD.cfdi_id;
            prior_manual_uuid := OLD.declared_uuid;
            prior_active := true;
        END IF;
    ELSE
        report_id := NEW.cfdi_report_id;
        manual_uuid := NEW.cfdi_uuid_manual;
        IF TG_OP = 'UPDATE' THEN
            prior_report_id := OLD.cfdi_report_id;
            prior_manual_uuid := OLD.cfdi_uuid_manual;
        END IF;
        IF TG_TABLE_NAME = 'expense_reports' THEN
            active := NEW.estado_gasto = 'activo';
            prior_active := TG_OP = 'UPDATE' AND OLD.estado_gasto = 'activo';
        ELSE
            active := NEW.estado NOT IN ('cancelado', 'rechazado');
            prior_active := TG_OP = 'UPDATE' AND OLD.estado NOT IN ('cancelado', 'rechazado');
            enters_reserving_state := NEW.estado = ANY(reserving_states)
                AND (TG_OP = 'INSERT' OR OLD.estado <> ALL(reserving_states));
        END IF;
    END IF;
    IF NOT active OR (
        prior_active AND NOT enters_reserving_state AND (report_id, manual_uuid)
        IS NOT DISTINCT FROM (prior_report_id, prior_manual_uuid)
    ) THEN
        RETURN NEW;
    END IF;
    FOR fiscal IN
        SELECT canonical FROM (
            SELECT amex_direct_1218_canonical_uuid(cfdi_uuid) AS canonical
            FROM cfdi_reports WHERE id = report_id
            UNION SELECT amex_direct_1218_canonical_uuid(manual_uuid)
            UNION
            SELECT d.fiscal_uuid FROM amex_direct_1218_effective_decisions d
            WHERE d.cfdi_id = report_id AND d.proof->>'mode' = 'unposted'
            UNION
            SELECT amex_direct_1218_canonical_uuid(a.comentario)
            FROM aprobaciones a
            WHERE enters_reserving_state AND a.entidad_id = NEW.id
              AND a.tipo_entidad = 'documento' AND a.accion = 'adjuntar_factura'
        ) identities WHERE canonical IS NOT NULL ORDER BY canonical
    LOOP
        PERFORM amex_direct_1218_require_current_snapshot();
        PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || fiscal));
        IF amex_direct_1218_reserves_cfdi(fiscal) THEN
            RAISE EXCEPTION 'CFDI already reserved in Acreedores 1218' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NEW;
END $$;

DROP TRIGGER ad_1218_expense_fiscal_owner ON expense_reports;
CREATE TRIGGER ad_1218_expense_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_report_id, cfdi_uuid_manual, estado_gasto ON expense_reports
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

DROP TRIGGER ad_1218_document_fiscal_owner ON documentos;
CREATE TRIGGER ad_1218_document_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_report_id, cfdi_uuid_manual, estado ON documentos
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

DROP TRIGGER ad_1218_item_fiscal_owner ON amex_direct_items;
CREATE TRIGGER ad_1218_item_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_id, declared_uuid ON amex_direct_items
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

CREATE FUNCTION amex_direct_1218_invoice_fiscal_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    fiscal text;
BEGIN
    FOR fiscal IN
        SELECT DISTINCT amex_direct_1218_canonical_uuid(f)
        FROM unnest(ARRAY[OLD.cfdi_uuid, NEW.cfdi_uuid]) AS value(f)
        WHERE amex_direct_1218_canonical_uuid(f) IS NOT NULL
        ORDER BY 1
    LOOP
        PERFORM amex_direct_1218_require_current_snapshot();
        PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || fiscal));
    END LOOP;
    IF amex_direct_1218_canonical_uuid(OLD.cfdi_uuid) IS DISTINCT FROM
        amex_direct_1218_canonical_uuid(NEW.cfdi_uuid)
       AND EXISTS (SELECT 1 FROM amex_direct_1218_effective_decisions d WHERE d.cfdi_id = OLD.id)
    THEN
        RAISE EXCEPTION '1218 effective decision protects the CFDI identity' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER ad_1218_invoice_fiscal
BEFORE UPDATE OF cfdi_uuid, emisor_rfc, moneda, origen, receptor_rfc, tipo_de_comprobante,
    total, xml_parsed, xml_raw ON cfdi_reports
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_invoice_fiscal_guard();

CREATE FUNCTION amex_direct_1218_approval_fiscal_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    document_state text;
    fiscal text;
BEGIN
    IF NEW.tipo_entidad <> 'documento' OR NEW.accion <> 'adjuntar_factura' THEN
        RETURN NEW;
    END IF;
    fiscal := amex_direct_1218_canonical_uuid(NEW.comentario);
    IF fiscal IS NULL THEN
        RETURN NEW;
    END IF;
    PERFORM amex_direct_1218_require_current_snapshot();
    SELECT estado INTO document_state FROM documentos WHERE id = NEW.entidad_id FOR UPDATE;
    IF document_state IS NULL OR document_state IN ('cancelado', 'rechazado') THEN
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || fiscal));
    IF amex_direct_1218_reserves_cfdi(fiscal) THEN
        RAISE EXCEPTION 'CFDI already reserved in Acreedores 1218' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER ad_1218_approval_fiscal_owner
BEFORE INSERT OR UPDATE OF accion, comentario, entidad_id, tipo_entidad ON aprobaciones
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_approval_fiscal_guard();

-- COI imports are independent evidence. These locks serialize the recorded
-- impact facts with corrections without refusing valid external journal data.
CREATE FUNCTION amex_direct_1218_coi_fiscal_lock() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    journal_ids uuid[];
    invoice_ids uuid[];
    fiscal_values text[];
    fiscal text;
BEGIN
    IF TG_TABLE_NAME = 'accounting_polizas' THEN
        IF TG_OP <> 'DELETE' THEN
            invoice_ids := ARRAY[NEW.cfdi_report_id];
            fiscal_values := ARRAY[NEW.cfdi_uuid];
        END IF;
        IF TG_OP <> 'INSERT' THEN
            invoice_ids := array_append(invoice_ids, OLD.cfdi_report_id);
            fiscal_values := array_append(fiscal_values, OLD.cfdi_uuid);
        END IF;
    ELSIF TG_TABLE_NAME = 'accounting_import_runs' THEN
        SELECT array_agg(p.cfdi_report_id), array_agg(p.cfdi_uuid)
        INTO invoice_ids, fiscal_values
        FROM accounting_polizas p WHERE p.import_run_id = OLD.id;
    ELSE
        IF TG_OP <> 'DELETE' THEN
            journal_ids := ARRAY[NEW.poliza_id];
        END IF;
        IF TG_OP <> 'INSERT' THEN
            journal_ids := array_append(journal_ids, OLD.poliza_id);
        END IF;
        SELECT array_agg(p.cfdi_report_id), array_agg(p.cfdi_uuid)
        INTO invoice_ids, fiscal_values
        FROM accounting_polizas p WHERE p.id = ANY(journal_ids);
    END IF;
    FOR fiscal IN
        SELECT canonical FROM (
            SELECT amex_direct_1218_canonical_uuid(f) AS canonical FROM unnest(fiscal_values) AS value(f)
            UNION
            SELECT amex_direct_1218_canonical_uuid(c.cfdi_uuid) FROM cfdi_reports c
            WHERE c.id = ANY(invoice_ids)
        ) ids WHERE canonical IS NOT NULL ORDER BY canonical
    LOOP
        PERFORM amex_direct_1218_require_current_snapshot();
        PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || fiscal));
    END LOOP;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER ad_1218_coi_fiscal_lock
BEFORE INSERT OR UPDATE OR DELETE ON accounting_polizas
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_coi_fiscal_lock();

CREATE TRIGGER ad_1218_coi_line_fiscal_lock
BEFORE INSERT OR UPDATE OR DELETE ON accounting_poliza_lines
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_coi_fiscal_lock();

CREATE TRIGGER ad_1218_coi_import_fiscal_lock
BEFORE UPDATE OR DELETE ON accounting_import_runs
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_coi_fiscal_lock();

CREATE FUNCTION amex_direct_1218_sat_fiscal_lock() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM amex_direct_1218_require_current_snapshot();
    PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || NEW.fiscal_uuid));
    RETURN NEW;
END $$;

CREATE TRIGGER ad_1218_sat_fiscal_lock
BEFORE INSERT ON amex_cfdi_status_receipts
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_sat_fiscal_lock();

-- Serialize the original handoff and every correction against the cut header,
-- before any fiscal owners are locked by the prior cut guards.
CREATE FUNCTION amex_direct_1218_cut_order() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    fiscal text;
BEGIN
    PERFORM amex_direct_1218_require_current_snapshot();
    PERFORM 1 FROM amex_statement_imports WHERE id = NEW.import_id FOR UPDATE;
    PERFORM pg_advisory_xact_lock(hashtext('samchat:amex:shared-recognition'));
    FOR fiscal IN
        SELECT DISTINCT d.fiscal_uuid FROM amex_direct_1218_active_handoffs h
        JOIN amex_direct_1218_effective_decisions d ON d.handoff_id = h.id
        WHERE h.import_id = NEW.import_id ORDER BY d.fiscal_uuid
    LOOP
        PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || fiscal));
    END LOOP;
    RETURN NEW;
END $$;

CREATE TRIGGER ad_1218_cut_order
BEFORE INSERT ON amex_direct_accounting_cuts
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_cut_order();

ALTER FUNCTION amex_direct_1218_projection_guard() RENAME TO amex_direct_1218_projection_guard_v1;
CREATE FUNCTION amex_direct_1218_projection_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    blocked boolean;
BEGIN
    IF TG_TABLE_NAME = 'amex_direct_items' THEN
        blocked := EXISTS (SELECT 1 FROM amex_direct_1218_active_handoffs WHERE direct_item_id = OLD.id)
            AND (to_jsonb(OLD) - ARRAY['accounting_status','updated_at','source_version','source_hash'])
                IS DISTINCT FROM
                (to_jsonb(NEW) - ARRAY['accounting_status','updated_at','source_version','source_hash']);
    ELSIF TG_TABLE_NAME = 'amex_statement_direct_state' THEN
        blocked := (OLD.context_id, OLD.context_version) IS DISTINCT FROM (NEW.context_id, NEW.context_version)
            AND EXISTS (SELECT 1 FROM amex_direct_1218_active_handoffs WHERE import_id = OLD.import_id);
    ELSIF TG_TABLE_NAME = 'amex_direct_events' THEN
        blocked := NEW.action = 'expense_account_source_selected'
            AND EXISTS (SELECT 1 FROM amex_direct_1218_active_handoffs WHERE direct_item_id = NEW.item_id);
    ELSE
        blocked := EXISTS (SELECT 1 FROM amex_direct_1218_active_handoffs WHERE import_id = NEW.import_id);
    END IF;
    IF blocked THEN
        RAISE EXCEPTION 'Source changes conflict with the pending or sealed 1218 handoff'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER ad_1218_item_projection ON amex_direct_items;
CREATE TRIGGER ad_1218_item_projection
BEFORE UPDATE ON amex_direct_items FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
DROP TRIGGER ad_1218_state_projection ON amex_statement_direct_state;
CREATE TRIGGER ad_1218_state_projection
BEFORE UPDATE ON amex_statement_direct_state FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
DROP TRIGGER ad_1218_source_selection ON amex_direct_events;
CREATE TRIGGER ad_1218_source_selection
BEFORE INSERT ON amex_direct_events FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
DROP TRIGGER ad_1218_recovery ON amex_direct_coverage_revisions;
CREATE TRIGGER ad_1218_recovery
BEFORE INSERT ON amex_direct_coverage_revisions FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
DROP TRIGGER ad_1218_sign ON amex_direct_sign_revisions;
CREATE TRIGGER ad_1218_sign
BEFORE INSERT ON amex_direct_sign_revisions FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
DROP TRIGGER ad_1218_completion ON amex_direct_completion_receipts;
CREATE TRIGGER ad_1218_completion
BEFORE INSERT ON amex_direct_completion_receipts FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();

ALTER FUNCTION amex_direct_1218_check_membership(amex_direct_cut_items)
    RENAME TO amex_direct_1218_check_membership_v1;
ALTER FUNCTION amex_direct_1218_check_cut(uuid) RENAME TO amex_direct_1218_check_cut_v1;
CREATE FUNCTION amex_direct_1218_check_membership(member amex_direct_cut_items)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    handoff amex_direct_1218_handoffs%ROWTYPE;
    decision amex_direct_1218_decisions%ROWTYPE;
BEGIN
    SELECT * INTO handoff FROM amex_direct_1218_active_handoffs WHERE direct_item_id = member.direct_item_id;
    IF member.coverage_kind <> 'creditor_1218' AND handoff.id IS NULL
       AND NULLIF(member.snapshot_json->'creditor_1218_decision_id', 'null'::jsonb) IS NULL
    THEN
        RETURN;
    END IF;
    SELECT * INTO decision FROM amex_direct_1218_effective_decisions WHERE handoff_id = handoff.id;
    IF member.coverage_kind <> 'creditor_1218'
       OR decision.id IS NULL
       OR EXISTS (
           SELECT 1 FROM amex_direct_1218_effective_state s
           WHERE s.handoff_id = handoff.id AND s.correction_request_id IS NOT NULL
       )
       OR member.snapshot_json->>'creditor_1218_decision_id' IS DISTINCT FROM decision.id::text
       OR member.account_treatment_decision_id IS NOT NULL OR member.no_cfdi_decision_id IS NOT NULL
    THEN
        RAISE EXCEPTION '1218 handoff requires exclusive confirmed creditor coverage'
            USING ERRCODE = '23514';
    END IF;
END $$;

CREATE FUNCTION amex_direct_1218_check_cut(cut_uuid uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    member amex_direct_cut_items%ROWTYPE;
    current_cut amex_direct_accounting_cuts%ROWTYPE;
    handoff amex_direct_1218_handoffs%ROWTYPE;
    decision amex_direct_1218_decisions%ROWTYPE;
    consumption amex_recognition_consumptions%ROWTYPE;
    expected jsonb;
BEGIN
    SELECT * INTO current_cut FROM amex_direct_accounting_cuts WHERE id = cut_uuid;
    IF EXISTS (
        SELECT 1 FROM amex_direct_1218_active_handoffs h
        JOIN amex_direct_1218_effective_state s ON s.handoff_id = h.id
        WHERE h.import_id = current_cut.import_id AND (
           s.correction_request_id IS NOT NULL OR s.decision_id IS NULL OR NOT EXISTS (
               SELECT 1 FROM amex_direct_cut_items ci
               WHERE ci.cut_id = cut_uuid AND ci.direct_item_id = h.direct_item_id
                 AND ci.coverage_kind = 'creditor_1218'
                 AND ci.snapshot_json->>'creditor_1218_decision_id' = s.decision_id::text
           )
        )
    ) THEN
        RAISE EXCEPTION '1218 cut requires every active handoff resolved and frozen'
            USING ERRCODE = '23514';
    END IF;
    FOR member IN SELECT * FROM amex_direct_cut_items WHERE cut_id = cut_uuid AND coverage_kind = 'creditor_1218'
    LOOP
        PERFORM amex_direct_1218_check_membership(member);
        SELECT * INTO STRICT handoff FROM amex_direct_1218_active_handoffs WHERE direct_item_id = member.direct_item_id;
        SELECT * INTO STRICT decision FROM amex_direct_1218_effective_decisions WHERE handoff_id = handoff.id;
        SELECT * INTO STRICT consumption FROM amex_recognition_consumptions WHERE id = member.consumption_id;
        PERFORM amex_direct_1218_assert_source(handoff);
        PERFORM amex_direct_1218_assert_fiscal(handoff, decision);
        expected := jsonb_build_object(
            'coverage_kind', 'creditor_1218', 'creditor_1218_decision_id', decision.id::text,
            'direct_item_id', member.direct_item_id::text,
            'expense_id', member.imported_expense_id::text
        );
        IF member.snapshot_json->'creditor_1218_proof' IS DISTINCT FROM jsonb_build_object(
               'creditor_1218_decision_id', decision.id::text, 'handoff_id', handoff.id::text,
               'source_hash', handoff.source_hash,
               'sports_receivable_account_id', decision.sports_receivable_account_id::text
           )
           OR consumption.liability_account_id IN (decision.sports_receivable_account_id, decision.p1218_payable_account_id)
           OR NOT EXISTS (
               SELECT 1 FROM amex_card_accounts card
               JOIN cuentas_contables liability ON liability.id = card.liability_cuenta_contable_id
               WHERE card.id = consumption.card_account_id AND card.active IS TRUE
                 AND liability.id = consumption.liability_account_id AND liability.activo IS TRUE
                 AND liability.codigo = consumption.liability_code
           )
           OR NOT COALESCE(consumption.classification_json @> jsonb_build_object(
               'treatment', 'creditor_1218', 'creditor_1218_decision_id', decision.id::text,
               'sports_receivable_account_id', decision.sports_receivable_account_id::text,
               'context_id', current_cut.context_id::text
           ), false)
           OR NULLIF(member.snapshot_json->'cfdi', 'null'::jsonb) IS NOT NULL
           OR NULLIF(member.snapshot_json->'cfdi_id', 'null'::jsonb) IS NOT NULL
           OR NULLIF(member.snapshot_json->'taxes', 'null'::jsonb) IS NOT NULL
           OR NULLIF(member.snapshot_json->'budget_assignment_id', 'null'::jsonb) IS NOT NULL
           OR COALESCE(NULLIF(member.snapshot_json->'fiscal_retention_proof', 'null'::jsonb), '[]'::jsonb)
              <> '[]'::jsonb
           OR COALESCE(jsonb_array_length(member.snapshot_json->'journal_lines'), 0) <> 2
           OR (SELECT count(*) FROM accounting_poliza_lines l
               WHERE l.poliza_id = current_cut.accounting_poliza_id
                 AND l.raw_row_json->>'direct_item_id' = member.direct_item_id::text) <> 2
           OR (SELECT count(*) FROM accounting_poliza_lines l
               WHERE l.poliza_id = current_cut.accounting_poliza_id
                 AND l.raw_row_json->>'expense_id' = member.imported_expense_id::text) <> 2
           OR NOT EXISTS (
               SELECT 1 FROM accounting_poliza_lines l JOIN cuentas_contables a ON a.id = l.cuenta_contable_id
               WHERE l.poliza_id = current_cut.accounting_poliza_id
                 AND l.cuenta_contable_id = decision.sports_receivable_account_id
                 AND l.cuenta_codigo = a.codigo AND l.debe::numeric = handoff.amount
                 AND COALESCE(l.haber, 0) = 0
                 AND l.raw_row_json @> (expected || '{"movement":"debe_cxc_1218_amex"}'::jsonb)
           )
           OR NOT EXISTS (
               SELECT 1 FROM accounting_poliza_lines l
               WHERE l.poliza_id = current_cut.accounting_poliza_id
                 AND l.cuenta_contable_id = consumption.liability_account_id
                 AND l.cuenta_codigo = consumption.liability_code AND l.haber::numeric = handoff.amount
                 AND COALESCE(l.debe, 0) = 0
                 AND l.raw_row_json @> (expected || '{"movement":"haber_amex"}'::jsonb)
           )
           OR EXISTS (
               (SELECT f->>'cuenta_contable_id', f->>'cuenta_codigo', f->>'concepto',
                       COALESCE((f->>'debe')::numeric, 0), COALESCE((f->>'haber')::numeric, 0),
                       f->'raw_row_json'
                FROM jsonb_array_elements(member.snapshot_json->'journal_lines') f
                EXCEPT ALL
                SELECT l.cuenta_contable_id::text, l.cuenta_codigo, l.concepto,
                       COALESCE(l.debe, 0)::numeric, COALESCE(l.haber, 0)::numeric, l.raw_row_json
                FROM accounting_poliza_lines l WHERE l.poliza_id = current_cut.accounting_poliza_id
                  AND l.raw_row_json->>'direct_item_id' = member.direct_item_id::text)
           )
        THEN
            RAISE EXCEPTION '1218 cut requires exact exclusive Sports receivable/card journal'
                USING ERRCODE = '23514';
        END IF;
    END LOOP;
END $$;

-- Mirror the predecessor's explicit runtime access and grant it no mutation
-- privileges on any of the new evidence relations.
DO $$
DECLARE
    schema_name text := current_schema();
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'devnous_user') THEN
        EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON '
            '%1$I.amex_direct_1218_handoffs, %1$I.amex_direct_1218_decisions FROM devnous_user', schema_name);
        EXECUTE format('REVOKE ALL ON %1$I.amex_direct_1218_correction_authority, '
            '%1$I.amex_direct_1218_correction_events, '
            '%1$I.amex_direct_1218_active_handoffs, %1$I.amex_direct_1218_decision_state, '
            '%1$I.amex_direct_1218_effective_decisions, %1$I.amex_direct_1218_effective_state FROM devnous_user', schema_name);
        IF has_table_privilege('devnous_user', format('%I.amex_direct_1218_handoffs', schema_name), 'INSERT')
           AND has_table_privilege('devnous_user', format('%I.amex_direct_1218_decisions', schema_name), 'INSERT')
        THEN
            EXECUTE format('GRANT SELECT, INSERT ON %I.amex_direct_1218_correction_events TO devnous_user', schema_name);
            EXECUTE format('GRANT SELECT ON %1$I.amex_direct_1218_correction_authority, '
                '%1$I.amex_direct_1218_active_handoffs, '
                '%1$I.amex_direct_1218_decision_state, %1$I.amex_direct_1218_effective_decisions, '
                '%1$I.amex_direct_1218_effective_state TO devnous_user', schema_name);
        END IF;
    END IF;
END $$;

COMMIT;
