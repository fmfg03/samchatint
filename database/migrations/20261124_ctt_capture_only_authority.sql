-- Owner-run. Installs a separate, default-denied authority for Copa Telmex 2026.
BEGIN;

DO $preflight$
DECLARE owner_id oid;
BEGIN
    SELECT oid INTO owner_id FROM pg_catalog.pg_roles WHERE rolname = 'samchat_ctt_staff_owner'
        AND NOT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
        AND NOT rolreplication AND NOT rolbypassrls;
    IF owner_id IS NULL
        OR EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE roleid = owner_id OR member = owner_id)
        OR to_regprocedure('ctt_staff_private.batch_require_service(text)') IS NULL
        OR current_setting('max_prepared_transactions')::integer <> 0 THEN
        RAISE EXCEPTION 'CTT capture-only authority dependencies unavailable';
    END IF;
END
$preflight$;

CREATE TABLE ctt_staff_private.capture_only_authority_acl (
    column_name name PRIMARY KEY,
    was_granted boolean NOT NULL
);
INSERT INTO ctt_staff_private.capture_only_authority_acl
SELECT name, has_column_privilege(
    'samchat_ctt_staff_owner', 'public.copa_telmex_tournament_editions', name, 'SELECT')
FROM unnest(ARRAY['id','edition_year','roster_slug','active']) name;
DO $edition_acl$
DECLARE field name;
BEGIN
    FOR field IN SELECT column_name FROM ctt_staff_private.capture_only_authority_acl
        WHERE NOT was_granted LOOP
        EXECUTE format(
            'GRANT SELECT (%I) ON public.copa_telmex_tournament_editions TO samchat_ctt_staff_owner',
            field);
    END LOOP;
END
$edition_acl$;

CREATE TABLE ctt_staff_private.capture_only_faculties (
    faculty_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    backend_pin text NOT NULL,
    account_id uuid NOT NULL,
    principal_id uuid NOT NULL REFERENCES ctt_staff_private.review_principals,
    credential_id bytea NOT NULL,
    tenant_id text NOT NULL,
    edition_id uuid NOT NULL REFERENCES public.copa_telmex_tournament_editions,
    manifest_hashes text[] NOT NULL CHECK (cardinality(manifest_hashes) BETWEEN 1 AND 16),
    document_set_sha256 text NOT NULL CHECK (document_set_sha256 ~ '^[0-9a-f]{64}$'),
    authority_version bigint NOT NULL DEFAULT 1 CHECK (authority_version > 0),
    valid_from timestamptz NOT NULL,
    valid_until timestamptz NOT NULL,
    revoked_at timestamptz,
    approval_ref text NOT NULL CHECK (approval_ref ~ '^sha256:[0-9a-f]{64}$'),
    FOREIGN KEY (credential_id, principal_id)
        REFERENCES ctt_staff_private.review_credentials(credential_id, principal_id),
    FOREIGN KEY (backend_pin, account_id, tenant_id, edition_id)
        REFERENCES ctt_staff_private.review_account_links,
    CHECK (edition_id = '47bcc601-929a-4a8a-9005-99f10ee1aa58'::uuid),
    CHECK (valid_until > valid_from)
);
CREATE UNIQUE INDEX capture_only_active_faculty
    ON ctt_staff_private.capture_only_faculties (backend_pin, account_id, edition_id, manifest_hashes)
    WHERE revoked_at IS NULL;

CREATE TABLE ctt_staff_private.capture_only_runs (
    run_id uuid PRIMARY KEY,
    account_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    edition_id uuid NOT NULL REFERENCES public.copa_telmex_tournament_editions,
    backend_pin text NOT NULL,
    workflow_role name NOT NULL REFERENCES ctt_staff_private.review_batch_services,
    workflow_version bigint NOT NULL,
    writer_role name NOT NULL REFERENCES ctt_staff_private.review_batch_services,
    faculty_id uuid NOT NULL REFERENCES ctt_staff_private.capture_only_faculties,
    faculty_snapshot jsonb NOT NULL,
    manifest_hashes text[] NOT NULL,
    root_bytes bytea NOT NULL,
    plan_sha256 text NOT NULL CHECK (plan_sha256 ~ '^[0-9a-f]{64}$'),
    state text NOT NULL DEFAULT 'prepared' CHECK (state IN ('prepared', 'authorized', 'revoked')),
    valid_until timestamptz NOT NULL,
    consent_id uuid UNIQUE,
    proof_bytes bytea,
    proof_sha256 text CHECK (proof_sha256 ~ '^[0-9a-f]{64}$'),
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (edition_id = '47bcc601-929a-4a8a-9005-99f10ee1aa58'::uuid),
    CHECK (state <> 'authorized' OR
        (consent_id IS NOT NULL AND proof_bytes IS NOT NULL AND proof_sha256 IS NOT NULL))
);
CREATE TABLE ctt_staff_private.capture_only_documents (
    run_id uuid NOT NULL REFERENCES ctt_staff_private.capture_only_runs,
    document_id text NOT NULL CHECK (document_id ~ '^[0-9a-f]{64}$'),
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    pdf_sha256 text NOT NULL CHECK (pdf_sha256 ~ '^[0-9a-f]{64}$'),
    source_pages integer[] NOT NULL CHECK (cardinality(source_pages) BETWEEN 1 AND 4),
    payload_sha256 text NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    PRIMARY KEY (run_id, document_id),
    UNIQUE (run_id, pdf_sha256, source_pages)
);
CREATE TABLE ctt_staff_private.capture_only_challenges (
    challenge_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    consent_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES ctt_staff_private.capture_only_runs,
    challenge_bytes bytea NOT NULL UNIQUE CHECK (octet_length(challenge_bytes) = 32),
    issuer_role name NOT NULL REFERENCES ctt_staff_private.review_batch_services,
    issuer_version bigint NOT NULL,
    issuer_signing_kid text NOT NULL,
    issuer_public_key bytea NOT NULL CHECK (octet_length(issuer_public_key) = 32),
    issued_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (expires_at > issued_at)
);
CREATE INDEX capture_only_challenge_run ON ctt_staff_private.capture_only_challenges (run_id, issued_at DESC);

CREATE FUNCTION ctt_staff_private.capture_only_b64(value bytea)
RETURNS text LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $sql$
    SELECT replace(encode(value, 'base64'), E'\n', '')
$sql$;

-- The stored snapshot makes approval stale if any relevant authority changes.
-- Only the issuer takes the credential lock at write strength.
CREATE FUNCTION ctt_staff_private.capture_only_faculty_context(
    p_faculty uuid, p_lock_counter boolean
)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    cap ctt_staff_private.capture_only_faculties%ROWTYPE;
    link ctt_staff_private.review_account_links%ROWTYPE;
    principal ctt_staff_private.review_principals%ROWTYPE;
    credential ctt_staff_private.review_credentials%ROWTYPE;
    faculty ctt_staff_private.review_faculties%ROWTYPE;
    stamp timestamptz := clock_timestamp();
BEGIN
    SELECT * INTO cap FROM ctt_staff_private.capture_only_faculties
        WHERE faculty_id = p_faculty FOR SHARE;
    SELECT * INTO link FROM ctt_staff_private.review_account_links
        WHERE (backend_pin, account_id, tenant_id, edition_id) =
              (cap.backend_pin, cap.account_id, cap.tenant_id, cap.edition_id) FOR SHARE;
    SELECT * INTO principal FROM ctt_staff_private.review_principals
        WHERE principal_id = cap.principal_id FOR SHARE;
    SELECT * INTO faculty FROM ctt_staff_private.review_faculties rf
        WHERE (rf.principal_id, rf.tenant_id, rf.edition_id, rf.faculty) =
              (cap.principal_id, cap.tenant_id, cap.edition_id, 'capture_staff_v2') FOR SHARE;
    IF p_lock_counter THEN
        SELECT * INTO credential FROM ctt_staff_private.review_credentials
            WHERE credential_id = cap.credential_id FOR UPDATE;
    ELSE
        SELECT * INTO credential FROM ctt_staff_private.review_credentials
            WHERE credential_id = cap.credential_id FOR SHARE;
    END IF;
    IF cap.faculty_id IS NULL OR cap.revoked_at IS NOT NULL
        OR stamp < cap.valid_from OR stamp >= cap.valid_until
        OR faculty.principal_id IS NULL OR faculty.revoked_at IS NOT NULL
        OR stamp < faculty.valid_from OR stamp >= faculty.valid_until
        OR link.active IS DISTINCT FROM true OR link.principal_id IS DISTINCT FROM cap.principal_id
        OR principal.active IS DISTINCT FROM true OR credential.revoked_at IS NOT NULL
        OR credential.principal_id IS DISTINCT FROM cap.principal_id
        OR NOT EXISTS (
            SELECT FROM public.copa_telmex_tournament_editions
            WHERE id = cap.edition_id AND edition_year = 2026 AND active
                AND roster_slug = 'copa-telmex-2026'
        )
    THEN
        RAISE EXCEPTION 'CTT capture-only faculty unavailable' USING ERRCODE = '42501';
    END IF;
    RETURN jsonb_build_object(
        'snapshot', jsonb_build_object(
            'faculty_id', cap.faculty_id, 'capability_version', cap.authority_version,
            'document_set_sha256', cap.document_set_sha256,
            'backend_pin', cap.backend_pin, 'account_id', cap.account_id,
            'tenant_id', cap.tenant_id, 'edition_id', cap.edition_id,
            'principal_id', cap.principal_id, 'actor_role', link.actor_role,
            'manifest_hashes', to_jsonb(cap.manifest_hashes),
            'faculty_version', faculty.authority_version,
            'account_version', link.authority_version, 'principal_version', principal.authority_version,
            'credential_version', credential.authority_version,
            'credential_id', ctt_staff_private.capture_only_b64(credential.credential_id),
            'auth_profile', credential.auth_profile, 'auth_policy_hash', credential.auth_policy_hash,
            'backup_eligible', credential.backup_eligible
        ),
        'deadline', least(cap.valid_until, faculty.valid_until),
        'attested_credential', ctt_staff_private.capture_only_b64(credential.attested_credential),
        'user_handle', ctt_staff_private.capture_only_b64(credential.user_handle),
        'sign_count', credential.sign_count, 'backup_state', credential.backup_state
    );
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_workflow_run(p_account uuid, p_run uuid)
RETURNS ctt_staff_private.capture_only_runs
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    service ctt_staff_private.review_batch_services%ROWTYPE;
    run ctt_staff_private.capture_only_runs%ROWTYPE;
BEGIN
    service := ctt_staff_private.batch_require_service('workflow');
    SELECT * INTO run FROM ctt_staff_private.capture_only_runs WHERE run_id = p_run;
    IF run.run_id IS NULL OR run.account_id IS DISTINCT FROM p_account
        OR run.backend_pin IS DISTINCT FROM service.backend_pin
        OR run.workflow_role IS DISTINCT FROM service.service_role
        OR run.workflow_version IS DISTINCT FROM service.authority_version THEN
        RAISE EXCEPTION 'CTT capture-only run unavailable' USING ERRCODE = '42501';
    END IF;
    RETURN run;
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_status(p_account uuid, p_run uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    run ctt_staff_private.capture_only_runs%ROWTYPE;
    challenge uuid;
    document_count bigint;
    completed_count bigint := 0;
    counts jsonb := jsonb_build_object(
        'result_count', 0, 'captured', 0, 'already_captured', 0, 'omitted', 0,
        'teams', 0, 'players', 0, 'staff', 0, 'omitted_players', 0,
        'omitted_staff', 0, 'missing_player_dates', 0, 'missing_staff_dates', 0
    );
BEGIN
    run := ctt_staff_private.capture_only_workflow_run(p_account, p_run);
    -- Status is recoverable after the capture authority expires, but not
    -- after the operator's own live account link or principal is disabled.
    PERFORM 1
        FROM ctt_staff_private.review_account_links link
        JOIN ctt_staff_private.capture_only_faculties cap
            ON (link.backend_pin, link.account_id, link.tenant_id, link.edition_id) =
               (cap.backend_pin, cap.account_id, cap.tenant_id, cap.edition_id)
        JOIN ctt_staff_private.review_principals principal ON principal.principal_id = link.principal_id
        WHERE cap.faculty_id = run.faculty_id AND link.backend_pin = run.backend_pin
            AND link.account_id = p_account AND link.edition_id = run.edition_id
            AND link.principal_id = run.principal_id AND link.active AND principal.active;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'CTT capture-only status unavailable' USING ERRCODE = '42501';
    END IF;
    SELECT challenge_id INTO challenge FROM ctt_staff_private.capture_only_challenges
        WHERE run_id = p_run
            AND (consent_id = run.consent_id OR
                 (run.state = 'prepared' AND expires_at > clock_timestamp()))
        ORDER BY issued_at DESC LIMIT 1;
    SELECT count(*) INTO document_count
        FROM ctt_staff_private.capture_only_documents WHERE run_id = p_run;
    IF to_regclass('ctt_staff_private.capture_only_results') IS NOT NULL THEN
        SELECT count(*), jsonb_build_object(
            'result_count', count(*),
            'captured', count(*) FILTER (WHERE result->>'status' = 'captured'),
            'already_captured', count(*) FILTER (WHERE result->>'status' = 'already_captured'),
            'omitted', count(*) FILTER (WHERE result->>'status' = 'omitted'),
            'teams', coalesce(sum((result->>'teams')::bigint), 0),
            'players', coalesce(sum((result->>'players')::bigint), 0),
            'staff', coalesce(sum((result->>'staff')::bigint), 0),
            'omitted_players', coalesce(sum((result->>'omitted_players')::bigint), 0),
            'omitted_staff', coalesce(sum((result->>'omitted_staff')::bigint), 0),
            'missing_player_dates', coalesce(sum((result->>'missing_player_dates')::bigint), 0),
            'missing_staff_dates', coalesce(sum((result->>'missing_staff_dates')::bigint), 0)
        ) INTO completed_count, counts
        FROM ctt_staff_private.capture_only_results WHERE run_id = p_run;
    END IF;
    RETURN jsonb_build_object(
        'run_id', run.run_id, 'plan_sha256', run.plan_sha256, 'challenge_id', challenge,
        'state', CASE WHEN document_count > 0 AND completed_count = document_count THEN 'completed'
                      WHEN run.state <> 'revoked' AND run.valid_until <= clock_timestamp() THEN 'expired'
                      ELSE run.state END,
        'document_count', document_count
    ) || counts;
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_stage(
    p_account uuid, p_run uuid, p_manifests text[], p_documents jsonb
)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    service ctt_staff_private.review_batch_services%ROWTYPE;
    candidate ctt_staff_private.capture_only_faculties%ROWTYPE;
    writer_role name;
    existing ctt_staff_private.capture_only_runs%ROWTYPE;
    context jsonb;
    manifests text[];
    item jsonb;
    extraction jsonb;
    raw bytea;
    pages integer[];
    seen_ids text[] := '{}';
    seen_page_keys text[] := '{}';
    page_key text;
    refs jsonb;
    document_set_hash text;
    root bytea;
    root_hash text;
    deadline timestamptz;
    fixed_edition constant uuid := '47bcc601-929a-4a8a-9005-99f10ee1aa58';
BEGIN
    service := ctt_staff_private.batch_require_service('workflow');
    IF p_account IS NULL OR p_run IS NULL
        OR coalesce(cardinality(p_manifests), 0) NOT BETWEEN 1 AND 16
        OR jsonb_typeof(p_documents) IS DISTINCT FROM 'array'
        OR jsonb_array_length(p_documents) NOT BETWEEN 1 AND 384
        OR octet_length(p_documents::text) > 48 * 1024 * 1024 THEN
        RAISE EXCEPTION 'CTT capture-only invalid plan' USING ERRCODE = '22023';
    END IF;
    SELECT array_agg(DISTINCT value COLLATE "C" ORDER BY value COLLATE "C")
        INTO manifests FROM unnest(p_manifests) value WHERE value ~ '^[0-9a-f]{64}$';
    IF cardinality(manifests) IS DISTINCT FROM cardinality(p_manifests) THEN
        RAISE EXCEPTION 'CTT capture-only invalid manifests' USING ERRCODE = '22023';
    END IF;
    PERFORM 1 FROM ctt_staff_private.capture_only_runs WHERE run_id = p_run FOR SHARE;
    SELECT * INTO candidate FROM ctt_staff_private.capture_only_faculties
        WHERE backend_pin = service.backend_pin AND account_id = p_account
            AND edition_id = fixed_edition AND manifest_hashes = manifests
            AND revoked_at IS NULL;
    context := ctt_staff_private.capture_only_faculty_context(candidate.faculty_id, false);
    deadline := least((context->>'deadline')::timestamptz, service.valid_until);
    SELECT s.service_role INTO STRICT writer_role
        FROM ctt_staff_private.review_batch_services s
        WHERE s.kind = 'writer' AND s.backend_pin = service.backend_pin
            AND s.revoked_at IS NULL AND clock_timestamp() >= s.valid_from
            AND clock_timestamp() < s.valid_until
        FOR SHARE;
    FOR item IN SELECT value FROM jsonb_array_elements(p_documents) LOOP
        PERFORM ctt_staff_private.batch_require_keys(item, ARRAY[
            'manifest_sha256','document_id','pdf_sha256','source_pages','payload_sha256','payload_json'
        ]);
        IF NOT coalesce(item->>'manifest_sha256' = ANY(manifests), false)
            OR coalesce(item->>'document_id', '') !~ '^[0-9a-f]{64}$'
            OR coalesce(item->>'pdf_sha256', '') !~ '^[0-9a-f]{64}$'
            OR coalesce(item->>'payload_sha256', '') !~ '^[0-9a-f]{64}$'
            OR jsonb_typeof(item->'source_pages') IS DISTINCT FROM 'array'
            OR jsonb_array_length(item->'source_pages') NOT BETWEEN 1 AND 4
            OR jsonb_typeof(item->'payload_json') IS DISTINCT FROM 'string'
            OR (item->>'document_id') = ANY(seen_ids) THEN
            RAISE EXCEPTION 'CTT capture-only invalid document' USING ERRCODE = '22023';
        END IF;
        raw := convert_to(item->>'payload_json', 'UTF8');
        IF octet_length(raw) NOT BETWEEN 2 AND 131072
            OR encode(public.digest(raw, 'sha256'), 'hex') IS DISTINCT FROM item->>'payload_sha256' THEN
            RAISE EXCEPTION 'CTT capture-only payload mismatch' USING ERRCODE = '22023';
        END IF;
        extraction := (item->>'payload_json')::jsonb;
        IF jsonb_typeof(extraction->'team') IS DISTINCT FROM 'object'
            OR jsonb_typeof(extraction->'players') IS DISTINCT FROM 'array'
            OR jsonb_typeof(extraction->'staff') IS DISTINCT FROM 'array' THEN
            RAISE EXCEPTION 'CTT capture-only invalid payload shape' USING ERRCODE = '22023';
        END IF;
        IF jsonb_array_length(extraction->'players') > 35
            OR jsonb_array_length(extraction->'staff') > 2 THEN
            RAISE EXCEPTION 'CTT capture-only payload exceeds limits' USING ERRCODE = '22023';
        END IF;
        SELECT array_agg(value::integer ORDER BY ordinal)
            INTO pages
            FROM jsonb_array_elements(item->'source_pages') WITH ORDINALITY AS page(value, ordinal)
            WHERE jsonb_typeof(value) = 'number' AND value::text ~ '^[1-9][0-9]{0,4}$';
        IF cardinality(pages) IS DISTINCT FROM jsonb_array_length(item->'source_pages') THEN
            RAISE EXCEPTION 'CTT capture-only invalid pages' USING ERRCODE = '22023';
        END IF;
        FOREACH page_key IN ARRAY ARRAY(
            SELECT (item->>'pdf_sha256') || ':' || page::text FROM unnest(pages) page
        ) LOOP
            IF page_key = ANY(seen_page_keys) THEN
                RAISE EXCEPTION 'CTT capture-only duplicate physical page' USING ERRCODE = '22023';
            END IF;
            seen_page_keys := array_append(seen_page_keys, page_key);
        END LOOP;
        seen_ids := array_append(seen_ids, item->>'document_id');
    END LOOP;
    IF (SELECT count(DISTINCT value->>'manifest_sha256') FROM jsonb_array_elements(p_documents))
        <> cardinality(manifests) THEN
        RAISE EXCEPTION 'CTT capture-only manifest coverage mismatch' USING ERRCODE = '22023';
    END IF;
    SELECT
        jsonb_agg(value - 'payload_json' ORDER BY (value->>'document_id') COLLATE "C"),
        encode(public.digest(E'ctt.capture-only-documents.v1\n' || string_agg(
            concat_ws(':', value->>'document_id', value->>'manifest_sha256', value->>'pdf_sha256',
                array_to_string(ARRAY(SELECT jsonb_array_elements_text(value->'source_pages')), ','),
                value->>'payload_sha256'), E'\n' ORDER BY (value->>'document_id') COLLATE "C"
        ), 'sha256'), 'hex')
        INTO refs, document_set_hash FROM jsonb_array_elements(p_documents);
    IF document_set_hash IS DISTINCT FROM candidate.document_set_sha256 THEN
        RAISE EXCEPTION 'CTT capture-only document set is not authorized' USING ERRCODE = '42501';
    END IF;
    root := convert_to(jsonb_build_object(
        'schema', 'ctt.capture-only-plan.v1', 'run_id', p_run, 'account_id', p_account,
        'principal_id', candidate.principal_id, 'edition_id', fixed_edition,
        'backend_pin', service.backend_pin, 'workflow_role', service.service_role,
        'workflow_version', service.authority_version, 'writer_role', writer_role,
        'faculty_snapshot', context->'snapshot',
        'manifest_hashes', to_jsonb(manifests), 'document_set_sha256', document_set_hash,
        'documents', refs
    )::text, 'UTF8');
    root_hash := encode(public.digest(root, 'sha256'), 'hex');
    INSERT INTO ctt_staff_private.capture_only_runs (
        run_id, account_id, principal_id, edition_id, backend_pin, workflow_role, workflow_version,
        writer_role, faculty_id,
        faculty_snapshot, manifest_hashes, root_bytes, plan_sha256, valid_until
    ) VALUES (
        p_run, p_account, candidate.principal_id, fixed_edition, service.backend_pin,
        service.service_role, service.authority_version, writer_role,
        candidate.faculty_id, context->'snapshot', manifests, root, root_hash, deadline
    ) ON CONFLICT (run_id) DO NOTHING RETURNING * INTO existing;
    IF existing.run_id IS NULL THEN
        SELECT * INTO existing FROM ctt_staff_private.capture_only_runs WHERE run_id = p_run;
        IF existing.root_bytes IS DISTINCT FROM root THEN
            RAISE EXCEPTION 'CTT capture-only changed plan' USING ERRCODE = '40001';
        END IF;
    ELSE
        INSERT INTO ctt_staff_private.capture_only_documents (
            run_id, document_id, manifest_sha256, pdf_sha256, source_pages, payload_sha256, payload
        )
        SELECT p_run, value->>'document_id', value->>'manifest_sha256', value->>'pdf_sha256',
            ARRAY(SELECT page::integer FROM jsonb_array_elements(value->'source_pages') page),
            value->>'payload_sha256', (value->>'payload_json')::jsonb
        FROM jsonb_array_elements(p_documents);
    END IF;
    RETURN ctt_staff_private.capture_only_status(p_account, p_run);
EXCEPTION
    WHEN NO_DATA_FOUND OR TOO_MANY_ROWS THEN
        RAISE EXCEPTION 'CTT capture-only writer unavailable' USING ERRCODE = '42501';
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_challenge(p_account uuid, p_run uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    run ctt_staff_private.capture_only_runs%ROWTYPE;
    issuer ctt_staff_private.review_batch_services%ROWTYPE;
    challenge ctt_staff_private.capture_only_challenges%ROWTYPE;
    context jsonb;
    stamp timestamptz;
    deadline timestamptz;
BEGIN
    PERFORM ctt_staff_private.capture_only_workflow_run(p_account, p_run);
    SELECT * INTO run FROM ctt_staff_private.capture_only_runs WHERE run_id = p_run FOR UPDATE;
    context := ctt_staff_private.capture_only_faculty_context(run.faculty_id, false);
    stamp := clock_timestamp();
    IF run.state <> 'prepared' OR run.valid_until <= stamp
        OR run.faculty_snapshot IS DISTINCT FROM context->'snapshot' THEN
        RAISE EXCEPTION 'CTT capture-only challenge unavailable' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO STRICT issuer FROM ctt_staff_private.review_batch_services
        WHERE kind = 'issuer' AND backend_pin = run.backend_pin AND revoked_at IS NULL
            AND stamp >= valid_from AND stamp < valid_until
            AND signing_kid IS NOT NULL AND public_key IS NOT NULL FOR SHARE;
    deadline := least(run.valid_until, (context->>'deadline')::timestamptz, issuer.valid_until);
    SELECT * INTO challenge FROM ctt_staff_private.capture_only_challenges
        WHERE run_id = p_run AND expires_at > stamp AND issuer_role = issuer.service_role
            AND issuer_version = issuer.authority_version AND issuer_signing_kid = issuer.signing_kid
            AND issuer_public_key = issuer.public_key ORDER BY issued_at DESC LIMIT 1;
    IF challenge.challenge_id IS NULL THEN
        INSERT INTO ctt_staff_private.capture_only_challenges (
            run_id, challenge_bytes, issuer_role, issuer_version,
            issuer_signing_kid, issuer_public_key, issued_at, expires_at
        ) VALUES (
            p_run, public.gen_random_bytes(32), issuer.service_role,
            issuer.authority_version, issuer.signing_kid, issuer.public_key,
            stamp, least(stamp + interval '5 minutes', deadline)
        ) RETURNING * INTO challenge;
    END IF;
    RETURN jsonb_build_object(
        'run_id', p_run, 'challenge_id', challenge.challenge_id, 'root_hash', run.plan_sha256,
        'status', 'challenged', 'credential_id', context->'snapshot'->'credential_id',
        'challenge', ctt_staff_private.capture_only_b64(challenge.challenge_bytes)
    );
EXCEPTION
    WHEN NO_DATA_FOUND OR TOO_MANY_ROWS THEN
        RAISE EXCEPTION 'CTT capture-only issuer unavailable' USING ERRCODE = '42501';
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_revoke(p_account uuid, p_run uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE run ctt_staff_private.capture_only_runs%ROWTYPE;
BEGIN
    run := ctt_staff_private.capture_only_workflow_run(p_account, p_run);
    PERFORM 1 FROM ctt_staff_private.capture_only_runs WHERE run_id = p_run FOR UPDATE;
    PERFORM ctt_staff_private.capture_only_faculty_context(run.faculty_id, false);
    UPDATE ctt_staff_private.capture_only_runs SET state = 'revoked', revoked_at = clock_timestamp()
        WHERE run_id = p_run AND state <> 'revoked';
    RETURN ctt_staff_private.capture_only_status(p_account, p_run);
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_load_consent_context(p_challenge uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    issuer ctt_staff_private.review_batch_services%ROWTYPE;
    challenge ctt_staff_private.capture_only_challenges%ROWTYPE;
    run ctt_staff_private.capture_only_runs%ROWTYPE;
    workflow ctt_staff_private.review_batch_services%ROWTYPE;
    context jsonb;
    deadline timestamptz;
BEGIN
    issuer := ctt_staff_private.batch_require_service('issuer');
    SELECT * INTO challenge FROM ctt_staff_private.capture_only_challenges WHERE challenge_id = p_challenge;
    SELECT * INTO run FROM ctt_staff_private.capture_only_runs WHERE run_id = challenge.run_id FOR UPDATE;
    SELECT * INTO workflow FROM ctt_staff_private.review_batch_services
        WHERE service_role = run.workflow_role FOR SHARE;
    IF run.run_id IS NULL OR run.backend_pin IS DISTINCT FROM issuer.backend_pin
        OR challenge.issuer_role IS DISTINCT FROM session_user
        OR challenge.issuer_version IS DISTINCT FROM issuer.authority_version
        OR challenge.issuer_signing_kid IS DISTINCT FROM issuer.signing_kid
        OR challenge.issuer_public_key IS DISTINCT FROM issuer.public_key
        OR workflow.kind IS DISTINCT FROM 'workflow' OR workflow.backend_pin IS DISTINCT FROM run.backend_pin
        OR workflow.authority_version IS DISTINCT FROM run.workflow_version
        OR workflow.revoked_at IS NOT NULL
        OR clock_timestamp() < workflow.valid_from OR clock_timestamp() >= workflow.valid_until
        OR run.state = 'revoked' OR run.valid_until <= clock_timestamp() THEN
        RAISE EXCEPTION 'CTT capture-only issuer scope denied' USING ERRCODE = '42501';
    END IF;
    context := ctt_staff_private.capture_only_faculty_context(run.faculty_id, true);
    IF run.faculty_snapshot IS DISTINCT FROM context->'snapshot' THEN
        RAISE EXCEPTION 'CTT capture-only stale authority' USING ERRCODE = '42501';
    END IF;
    IF run.state = 'authorized' AND run.consent_id = challenge.consent_id THEN
        RETURN jsonb_build_object(
            'consent_id', run.consent_id, 'run_id', run.run_id, 'root_hash', run.plan_sha256,
            'proof_bytes', ctt_staff_private.capture_only_b64(run.proof_bytes), 'retained', true
        );
    END IF;
    IF run.state <> 'prepared' OR challenge.expires_at <= clock_timestamp() THEN
        RAISE EXCEPTION 'CTT capture-only challenge expired' USING ERRCODE = '42501';
    END IF;
    deadline := least(run.valid_until, (context->>'deadline')::timestamptz,
        issuer.valid_until, workflow.valid_until);
    RETURN (context - 'snapshot' - 'deadline') || run.faculty_snapshot || jsonb_build_object(
        'consent_id', challenge.consent_id, 'challenge_id', challenge.challenge_id,
        'run_id', run.run_id, 'principal_id', run.principal_id,
        'root_bytes', ctt_staff_private.capture_only_b64(run.root_bytes), 'root_hash', run.plan_sha256,
        'challenge_bytes', ctt_staff_private.capture_only_b64(challenge.challenge_bytes),
        'issued_at_seconds', floor(extract(epoch FROM challenge.issued_at))::bigint,
        'expires_at_seconds', floor(extract(epoch FROM challenge.expires_at))::bigint,
        'authority_deadline', floor(extract(epoch FROM deadline))::bigint,
        'service_version', issuer.authority_version, 'issuer_kid', issuer.signing_kid,
        'issuer_public_key', ctt_staff_private.capture_only_b64(issuer.public_key)
    );
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_register_consent(p_challenge uuid, p_proof bytea)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    context jsonb;
    envelope jsonb;
    body jsonb;
    proof_hash text;
    stamp bigint := floor(extract(epoch FROM clock_timestamp()));
    issued bigint;
    expires bigint;
    counter bigint;
BEGIN
    IF p_proof IS NULL OR octet_length(p_proof) NOT BETWEEN 2 AND 8192 THEN
        RAISE EXCEPTION 'CTT capture-only invalid consent proof' USING ERRCODE = '42501';
    END IF;
    context := ctt_staff_private.capture_only_load_consent_context(p_challenge);
    proof_hash := encode(public.digest(p_proof, 'sha256'), 'hex');
    IF context->'retained' = 'true'::jsonb THEN
        IF p_proof IS DISTINCT FROM decode(context->>'proof_bytes', 'base64') THEN
            RAISE EXCEPTION 'CTT capture-only changed proof' USING ERRCODE = '40001';
        END IF;
        RETURN (context - 'proof_bytes') ||
            jsonb_build_object('proof_hash', proof_hash, 'status', 'authorized');
    END IF;
    envelope := ctt_staff_private.batch_json(p_proof);
    PERFORM ctt_staff_private.batch_require_keys(envelope, ARRAY['body','signature']);
    body := envelope->'body';
    PERFORM ctt_staff_private.batch_require_keys(body, ARRAY[
        'schema','kid','consent_id','challenge_id','run_id','principal_id','credential_id','root_hash',
        'capability_version','credential_version','principal_version','account_version','service_version',
        'counter_before','counter_after','auth_profile','backup_eligible','backup_state',
        'auth_policy_hash','issued_at','expires_at'
    ]);
    issued := (body->>'issued_at')::bigint;
    expires := (body->>'expires_at')::bigint;
    counter := (body->>'counter_after')::bigint;
    IF body->>'schema' IS DISTINCT FROM 'ctt.capture-only-consent.v1'
        OR body->>'kid' IS DISTINCT FROM context->>'issuer_kid'
        OR EXISTS (
            SELECT FROM unnest(ARRAY[
                'consent_id','challenge_id','run_id','principal_id','credential_id','root_hash',
                'capability_version','credential_version','principal_version','account_version',
                'service_version','auth_profile','auth_policy_hash','backup_eligible'
            ]) key WHERE body->key IS DISTINCT FROM context->key
        )
        OR body->'counter_before' IS DISTINCT FROM context->'sign_count'
        OR counter IS NULL OR counter NOT BETWEEN 0 AND 4294967295
        OR NOT (counter > (context->>'sign_count')::bigint OR
            (context->>'auth_profile' = 'platform-passkey-v1'
             AND counter = 0 AND (context->>'sign_count')::bigint = 0))
        OR jsonb_typeof(body->'backup_state') IS DISTINCT FROM 'boolean'
        OR ((body->>'backup_state')::boolean AND NOT (context->>'backup_eligible')::boolean)
        OR (context->>'auth_profile' <> 'platform-passkey-v1'
            AND body->'backup_state' IS DISTINCT FROM context->'backup_state')
        OR issued IS NULL OR expires IS NULL OR issued NOT BETWEEN stamp - 10 AND stamp
        OR expires <= stamp OR expires > issued + 3600 OR expires > (context->>'authority_deadline')::bigint
        OR octet_length(decode(envelope->>'signature', 'base64')) IS DISTINCT FROM 64
    THEN
        RAISE EXCEPTION 'CTT capture-only consent proof denied' USING ERRCODE = '42501';
    END IF;
    UPDATE ctt_staff_private.review_credentials SET
        sign_count = counter, backup_state = (body->>'backup_state')::boolean
        WHERE credential_id = decode(context->>'credential_id', 'base64');
    UPDATE ctt_staff_private.capture_only_runs SET
        state = 'authorized', consent_id = (context->>'consent_id')::uuid,
        proof_bytes = p_proof, proof_sha256 = proof_hash, valid_until = to_timestamp(expires)
        WHERE run_id = (context->>'run_id')::uuid;
    RETURN jsonb_build_object(
        'run_id', context->'run_id', 'consent_id', context->'consent_id',
        'status', 'authorized', 'proof_hash', proof_hash, 'expires_at', to_timestamp(expires)
    );
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_require_authorized(p_run uuid)
RETURNS ctt_staff_private.capture_only_runs
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    writer ctt_staff_private.review_batch_services%ROWTYPE;
    issuer ctt_staff_private.review_batch_services%ROWTYPE;
    workflow ctt_staff_private.review_batch_services%ROWTYPE;
    challenge ctt_staff_private.capture_only_challenges%ROWTYPE;
    run ctt_staff_private.capture_only_runs%ROWTYPE;
    context jsonb;
    body jsonb;
    stamp timestamptz;
BEGIN
    writer := ctt_staff_private.batch_require_service('writer');
    SELECT * INTO run FROM ctt_staff_private.capture_only_runs WHERE run_id = p_run FOR SHARE;
    IF run.run_id IS NULL OR run.backend_pin IS DISTINCT FROM writer.backend_pin
        OR run.writer_role IS DISTINCT FROM writer.service_role
        OR run.state <> 'authorized' OR run.valid_until <= clock_timestamp() THEN
        RAISE EXCEPTION 'CTT capture-only authorization required' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO challenge FROM ctt_staff_private.capture_only_challenges
        WHERE consent_id = run.consent_id AND run_id = p_run;
    SELECT * INTO issuer FROM ctt_staff_private.review_batch_services
        WHERE service_role = challenge.issuer_role FOR SHARE;
    SELECT * INTO workflow FROM ctt_staff_private.review_batch_services
        WHERE service_role = run.workflow_role FOR SHARE;
    context := ctt_staff_private.capture_only_faculty_context(run.faculty_id, false);
    body := ctt_staff_private.batch_json(run.proof_bytes)->'body';
    stamp := clock_timestamp();
    IF issuer.kind IS DISTINCT FROM 'issuer' OR issuer.backend_pin IS DISTINCT FROM run.backend_pin
        OR issuer.authority_version IS DISTINCT FROM challenge.issuer_version
        OR issuer.signing_kid IS DISTINCT FROM challenge.issuer_signing_kid
        OR issuer.public_key IS DISTINCT FROM challenge.issuer_public_key
        OR issuer.revoked_at IS NOT NULL OR stamp < issuer.valid_from OR stamp >= issuer.valid_until
        OR workflow.kind IS DISTINCT FROM 'workflow' OR workflow.backend_pin IS DISTINCT FROM run.backend_pin
        OR workflow.authority_version IS DISTINCT FROM run.workflow_version
        OR workflow.revoked_at IS NOT NULL OR stamp < workflow.valid_from OR stamp >= workflow.valid_until
        OR run.faculty_snapshot IS DISTINCT FROM context->'snapshot'
        OR stamp >= least((context->>'deadline')::timestamptz, writer.valid_until, run.valid_until)
        OR body->>'root_hash' IS DISTINCT FROM run.plan_sha256
        OR encode(public.digest(run.root_bytes, 'sha256'), 'hex') IS DISTINCT FROM run.plan_sha256
        OR encode(public.digest(run.proof_bytes, 'sha256'), 'hex') IS DISTINCT FROM run.proof_sha256
        OR body->'backup_state' IS DISTINCT FROM context->'backup_state'
        OR body->>'kid' IS DISTINCT FROM issuer.signing_kid THEN
        RAISE EXCEPTION 'CTT capture-only authority expired' USING ERRCODE = '42501';
    END IF;
    RETURN run;
END
$sql$;

CREATE FUNCTION ctt_staff_private.capture_only_execution_documents(p_run uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $sql$
DECLARE
    writer ctt_staff_private.review_batch_services%ROWTYPE;
    run ctt_staff_private.capture_only_runs%ROWTYPE;
    documents jsonb;
    receipts jsonb;
BEGIN
    writer := ctt_staff_private.batch_require_service('writer');
    SELECT * INTO run FROM ctt_staff_private.capture_only_runs WHERE run_id = p_run FOR SHARE;
    IF run.run_id IS NULL OR run.backend_pin IS DISTINCT FROM writer.backend_pin
        OR run.writer_role IS DISTINCT FROM writer.service_role THEN
        RAISE EXCEPTION 'CTT capture-only result unavailable' USING ERRCODE = '42501';
    END IF;
    SELECT jsonb_agg(document_id ORDER BY document_id) INTO documents
        FROM ctt_staff_private.capture_only_documents WHERE run_id = p_run;
    IF to_regclass('ctt_staff_private.capture_only_results') IS NOT NULL THEN
        SELECT jsonb_agg(result ORDER BY document_id) INTO receipts
            FROM ctt_staff_private.capture_only_results WHERE run_id = p_run;
        IF documents IS NOT NULL AND receipts IS NOT NULL
            AND jsonb_array_length(documents) = jsonb_array_length(receipts) THEN
            RETURN jsonb_build_object(
                'run_id', run.run_id, 'state', 'completed', 'document_ids', documents,
                'plan_sha256', run.plan_sha256, 'receipts', receipts
            );
        END IF;
    END IF;
    run := ctt_staff_private.capture_only_require_authorized(p_run);
    RETURN jsonb_build_object(
        'run_id', run.run_id, 'state', run.state, 'document_ids', documents,
        'plan_sha256', run.plan_sha256, 'proof_bytes', ctt_staff_private.capture_only_b64(run.proof_bytes)
    );
END
$sql$;

DO $acl$
DECLARE
    relation regclass;
    proc regprocedure;
BEGIN
    FOREACH relation IN ARRAY ARRAY[
        'ctt_staff_private.capture_only_faculties'::regclass, 'ctt_staff_private.capture_only_runs'::regclass,
        'ctt_staff_private.capture_only_documents'::regclass, 'ctt_staff_private.capture_only_challenges'::regclass,
        'ctt_staff_private.capture_only_authority_acl'::regclass
    ] LOOP
        EXECUTE format('ALTER TABLE %s OWNER TO samchat_ctt_staff_owner', relation);
        EXECUTE format('REVOKE ALL ON TABLE %s FROM PUBLIC, devnous_user', relation);
        IF EXISTS (
            SELECT FROM pg_catalog.pg_class c
            CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) acl
            WHERE c.oid = relation AND acl.grantee <> c.relowner
        ) THEN
            RAISE EXCEPTION 'CTT capture-only inherited table ACL is invalid';
        END IF;
    END LOOP;
    FOREACH proc IN ARRAY ARRAY[
        'ctt_staff_private.capture_only_b64(bytea)'::regprocedure,
        'ctt_staff_private.capture_only_faculty_context(uuid,boolean)'::regprocedure,
        'ctt_staff_private.capture_only_workflow_run(uuid,uuid)'::regprocedure,
        'ctt_staff_private.capture_only_stage(uuid,uuid,text[],jsonb)'::regprocedure,
        'ctt_staff_private.capture_only_status(uuid,uuid)'::regprocedure,
        'ctt_staff_private.capture_only_challenge(uuid,uuid)'::regprocedure,
        'ctt_staff_private.capture_only_revoke(uuid,uuid)'::regprocedure,
        'ctt_staff_private.capture_only_load_consent_context(uuid)'::regprocedure,
        'ctt_staff_private.capture_only_register_consent(uuid,bytea)'::regprocedure,
        'ctt_staff_private.capture_only_require_authorized(uuid)'::regprocedure,
        'ctt_staff_private.capture_only_execution_documents(uuid)'::regprocedure
    ] LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO samchat_ctt_staff_owner', proc);
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, devnous_user', proc);
        IF EXISTS (
            SELECT FROM pg_catalog.pg_proc p
            CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) acl
            WHERE p.oid = proc AND acl.grantee <> p.proowner
        ) THEN
            RAISE EXCEPTION 'CTT capture-only inherited function ACL is invalid';
        END IF;
    END LOOP;
END
$acl$;

COMMIT;
