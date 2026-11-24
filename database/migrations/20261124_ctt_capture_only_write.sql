BEGIN;

-- The receipt and its page identities are committed with the official rows.
-- They are deliberately separate from V2/V3 eligibility and finality receipts.
CREATE TABLE ctt_staff_private.capture_only_results (
    run_id uuid NOT NULL,
    document_id text NOT NULL,
    receipt_id uuid NOT NULL UNIQUE,
    team_id uuid REFERENCES public.copa_telmex_teams(id) ON DELETE RESTRICT,
    writer_xid xid8 NOT NULL UNIQUE,
    result jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, document_id),
    FOREIGN KEY (run_id, document_id)
        REFERENCES ctt_staff_private.capture_only_documents(run_id, document_id),
    CHECK (jsonb_typeof(result) = 'object')
);
CREATE TABLE ctt_staff_private.capture_only_pending_teams (
    team_id uuid PRIMARY KEY REFERENCES public.copa_telmex_teams(id) ON DELETE RESTRICT,
    edition_id uuid NOT NULL REFERENCES public.copa_telmex_tournament_editions(id),
    run_id uuid NOT NULL,
    document_id text NOT NULL,
    UNIQUE (run_id, document_id),
    FOREIGN KEY (run_id, document_id)
        REFERENCES ctt_staff_private.capture_only_documents(run_id, document_id),
    CHECK (edition_id = '47bcc601-929a-4a8a-9005-99f10ee1aa58')
);
CREATE TABLE ctt_staff_private.capture_only_source_pages (
    edition_id uuid NOT NULL REFERENCES public.copa_telmex_tournament_editions(id),
    pdf_sha256 text NOT NULL CHECK (pdf_sha256 ~ '^[0-9a-f]{64}$'),
    pdf_page integer NOT NULL CHECK (pdf_page > 0),
    team_id uuid NOT NULL REFERENCES ctt_staff_private.capture_only_pending_teams(team_id),
    PRIMARY KEY (edition_id, pdf_sha256, pdf_page)
);
CREATE TABLE ctt_staff_private.capture_only_writer_rows (
    writer_xid xid8 NOT NULL,
    backend_pid integer NOT NULL,
    writer_role name NOT NULL,
    table_name text NOT NULL CHECK (table_name IN (
        'copa_telmex_teams', 'copa_telmex_players', 'copa_telmex_team_staff'
    )),
    row_id uuid NOT NULL,
    projected jsonb NOT NULL,
    PRIMARY KEY (writer_xid, backend_pid, table_name, row_id)
);
CREATE TABLE ctt_staff_private.capture_only_writer_baseline (
    signature text PRIMARY KEY,
    original_definition text NOT NULL,
    installed_hash text NOT NULL
);

-- Change only the narrow staff state domain. Record existing definitions for rollback.
CREATE TABLE ctt_staff_private.capture_only_staff_constraint_baseline (
    constraint_name text PRIMARY KEY,
    original_definition text NOT NULL
);
INSERT INTO ctt_staff_private.capture_only_staff_constraint_baseline
SELECT conname, pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid = 'public.copa_telmex_team_staff'::regclass
  AND conname IN ('copa_telmex_team_staff_governance_state_check', 'ck_ctt_team_staff_finality');
ALTER TABLE public.copa_telmex_team_staff
    DROP CONSTRAINT copa_telmex_team_staff_governance_state_check,
    DROP CONSTRAINT ck_ctt_team_staff_finality,
    ADD CONSTRAINT copa_telmex_team_staff_governance_state_check
        CHECK (governance_state IN ('PENDING_FINALITY', 'ACTIVE', 'PENDING_ELIGIBILITY')),
    ADD CONSTRAINT ck_ctt_team_staff_finality CHECK (
        governance_state = 'PENDING_FINALITY'
        OR (governance_state = 'ACTIVE' AND finality_receipt_id IS NOT NULL)
        OR (governance_state = 'PENDING_ELIGIBILITY' AND finality_receipt_id IS NULL)
    );

CREATE FUNCTION public.ctt_capture_only_pending(p_team_id uuid)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
    SELECT EXISTS (
        SELECT 1 FROM ctt_staff_private.capture_only_pending_teams
        WHERE team_id = p_team_id
    );
$fn$;
ALTER FUNCTION public.ctt_capture_only_pending(uuid) OWNER TO samchat_ctt_staff_owner;
REVOKE ALL ON FUNCTION public.ctt_capture_only_pending(uuid) FROM PUBLIC, devnous_user;
GRANT EXECUTE ON FUNCTION public.ctt_capture_only_pending(uuid) TO devnous_user;

CREATE FUNCTION ctt_staff_private.capture_only_exact_row(p_table text, p_id uuid)
RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
    SELECT projected
    FROM ctt_staff_private.capture_only_writer_rows
    WHERE writer_xid = pg_current_xact_id_if_assigned()
      AND backend_pid = pg_backend_pid()
      AND writer_role = session_user
      AND table_name = p_table
      AND row_id = p_id;
$fn$;

CREATE FUNCTION ctt_staff_private.capture_only_store_row(
    p_table text, p_id uuid, p_projected jsonb
)
RETURNS void
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
    INSERT INTO ctt_staff_private.capture_only_writer_rows
        (writer_xid, backend_pid, writer_role, table_name, row_id, projected)
    VALUES (pg_current_xact_id(), pg_backend_pid(), session_user, p_table, p_id, p_projected);
$fn$;

CREATE FUNCTION ctt_staff_private.capture_only_text(p_value text, p_limit integer)
RETURNS text
LANGUAGE sql IMMUTABLE STRICT
SET search_path = pg_catalog
AS $fn$
    SELECT CASE
       WHEN length(btrim(p_value)) BETWEEN 1 AND p_limit AND p_value !~ '[[:cntrl:]]'
       THEN btrim(p_value)
    END;
$fn$;

CREATE FUNCTION ctt_staff_private.capture_only_date(p_value text)
RETURNS date
LANGUAGE sql IMMUTABLE STRICT
SET search_path = pg_catalog
AS $fn$
    SELECT CASE
       WHEN p_value ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' AND pg_input_is_valid(p_value, 'date')
       THEN p_value::date
    END;
$fn$;

CREATE FUNCTION ctt_staff_private.capture_only_slot_page(p_value text)
RETURNS integer
LANGUAGE sql IMMUTABLE STRICT
SET search_path = pg_catalog
AS $fn$
    SELECT substring(p_value FROM '^page:([1-9][0-9]{0,5}):')::integer;
$fn$;

-- Match complete prior provenance. A partial overlap is an omission rather
-- than an assertion that the same team has already been registered.
CREATE FUNCTION ctt_staff_private.capture_only_prior_source(
    p_edition uuid, p_pdf text, p_pages integer[]
)
RETURNS TABLE (prior_team uuid, has_overlap boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
    WITH tracked AS (
        SELECT team_id, pdf_sha256, pdf_page
        FROM ctt_staff_private.capture_only_source_pages
        WHERE edition_id = p_edition
        UNION
        SELECT team_id, pdf_sha256, pdf_page
        FROM ctt_staff_private.review_batch_page_consumptions
        WHERE edition_id = p_edition
        UNION
        SELECT result.team_id, scope.value->>'pdf_sha256',
               coalesce(page.value->>'pdf_page', page.value#>>'{}')::integer
        FROM ctt_staff_private.capture_results result
        JOIN ctt_staff_private.capture_attempt_anchors anchor USING (attempt_id)
        CROSS JOIN LATERAL (
            SELECT convert_from(anchor.scope_bytes, 'UTF8')::jsonb AS value
        ) scope
        CROSS JOIN LATERAL jsonb_array_elements(scope.value->'source_pages') page
        WHERE anchor.edition_id = p_edition AND scope.value->>'pdf_sha256' IS NOT NULL
    ), candidates AS (
        SELECT DISTINCT team_id FROM tracked
        WHERE pdf_sha256 = p_pdf AND pdf_page = ANY(p_pages)
    ), matches AS (
        SELECT candidate.team_id,
               array_agg(tracked.pdf_page ORDER BY tracked.pdf_page) = p_pages
                   AND bool_and(tracked.pdf_sha256 = p_pdf) AS exact
        FROM candidates candidate
        JOIN tracked USING (team_id)
        GROUP BY candidate.team_id
    )
    SELECT CASE WHEN count(*) = 1 THEN (array_agg(team_id) FILTER (WHERE exact))[1] END,
           count(*) > 0
    FROM matches;
$fn$;

CREATE FUNCTION ctt_staff_private.capture_only_write_people(
    p_doc ctt_staff_private.capture_only_documents,
    p_team uuid,
    p_consent uuid,
    p_created timestamptz
)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
DECLARE
    player public.copa_telmex_players%ROWTYPE;
    technician public.copa_telmex_team_staff%ROWTYPE;
    member record;
    players_written integer := 0;
    staff_written integer := 0;
    staff_omitted integer := 0;
    dates_missing integer := 0;
    staff_dates_missing integer := 0;
    binding text := 'sha256:' || p_doc.payload_sha256;
BEGIN
    FOR member IN
        WITH candidates AS (
            SELECT value, position,
                   ctt_staff_private.capture_only_text(value->>'first_name', 100) AS first_name,
                   ctt_staff_private.capture_only_text(value->>'surnames', 100) AS last_name
            FROM jsonb_array_elements(p_doc.payload->'players') WITH ORDINALITY data(value, position)
        )
        SELECT *, count(*) OVER (PARTITION BY value->>'slot_ref') AS slot_count,
               count(*) OVER (PARTITION BY lower(first_name), lower(last_name)) AS name_count
        FROM candidates
        ORDER BY position
    LOOP
        IF member.first_name IS NULL OR member.last_name IS NULL
            OR jsonb_typeof(member.value->'first_name') IS DISTINCT FROM 'string'
            OR jsonb_typeof(member.value->'surnames') IS DISTINCT FROM 'string'
            OR member.slot_count <> 1 OR member.name_count <> 1
            OR coalesce(member.value->'field_statuses'->>'name', 'observed') <> 'observed'
            OR NOT coalesce(
                member.value->>'slot_ref' ~ '^page:[1-9][0-9]{0,5}:jugador_[1-9][0-9]{0,5}$'
                AND ctt_staff_private.capture_only_slot_page(member.value->>'slot_ref')
                    = ANY(p_doc.source_pages), false
            )
        THEN
            CONTINUE;
        END IF;
        player.id := gen_random_uuid();
        player.team_id := p_team;
        player.first_name := member.first_name;
        player.last_name := member.last_name;
        player.birth_date := CASE
            WHEN coalesce(member.value->'field_statuses'->>'birth_date', 'observed') = 'observed'
            THEN ctt_staff_private.capture_only_date(member.value->>'birth_date')
        END;
        player.roster_index := member.position;
        player.curp_valid := false;
        player.needs_review := true;
        player.verified_by_human := false;
        player.created_at := p_created AT TIME ZONE 'UTC';
        player.updated_at := player.created_at;
        player.governance_state := 'PENDING_ELIGIBILITY';
        player.governance_draft_id := 'capture-only:' || p_doc.document_id;
        player.governance_draft_version := 1;
        player.governance_decision_id := p_consent::text;
        player.roster_draft_binding := binding;
        player.preauthorization_receipt_id := p_consent::text;
        player.postcommit_revision := 1;
        player.postcommit_snapshot_hash := public.regs07_snapshot_hash(public.regs07_player_snapshot(player));
        PERFORM ctt_staff_private.capture_only_store_row(
            'copa_telmex_players', player.id, to_jsonb(player)
        );
        INSERT INTO public.copa_telmex_players SELECT (player).*;
        players_written := players_written + 1;
        IF player.birth_date IS NULL THEN dates_missing := dates_missing + 1; END IF;
    END LOOP;

    SELECT 2 - count(DISTINCT value->>'slot') INTO staff_omitted
    FROM jsonb_array_elements(p_doc.payload->'staff')
    WHERE value->>'slot' IN ('1', '2');
    FOR member IN
        SELECT value, count(*) OVER (PARTITION BY value->>'slot') AS slot_count
        FROM jsonb_array_elements(p_doc.payload->'staff')
    LOOP
        IF member.value->>'presence' = 'absent' THEN CONTINUE; END IF;
        technician.first_name := ctt_staff_private.capture_only_text(member.value->>'first_name', 100);
        technician.last_name := ctt_staff_private.capture_only_text(member.value->>'last_name', 200);
        technician.role := ctt_staff_private.capture_only_text(member.value->>'role', 40);
        IF member.value->>'presence' IS DISTINCT FROM 'present'
            OR technician.first_name IS NULL OR technician.last_name IS NULL
            OR jsonb_typeof(member.value->'first_name') IS DISTINCT FROM 'string'
            OR jsonb_typeof(member.value->'last_name') IS DISTINCT FROM 'string'
            OR member.slot_count <> 1
            OR NOT coalesce(
                (member.value->>'slot', technician.role) IN (('1', 'director_tecnico'), ('2', 'auxiliar'))
                AND member.value->>'slot_ref' ~ ('^page:[1-9][0-9]{0,5}:' || technician.role || '$')
                AND ctt_staff_private.capture_only_slot_page(member.value->>'slot_ref')
                    = ANY(p_doc.source_pages), false
            )
        THEN
            staff_omitted := staff_omitted + 1;
            CONTINUE;
        END IF;
        technician.id := gen_random_uuid();
        technician.team_id := p_team;
        technician.staff_slot := (member.value->>'slot')::integer;
        technician.birth_date := ctt_staff_private.capture_only_date(member.value->>'birth_date');
        technician.evidence := jsonb_build_object(
            'document_id', p_doc.document_id, 'payload_sha256', p_doc.payload_sha256,
            'slot_ref', member.value->>'slot_ref'
        );
        technician.governance_state := 'PENDING_ELIGIBILITY';
        technician.governance_draft_id := 'capture-only:' || p_doc.document_id;
        technician.governance_draft_version := 1;
        technician.governance_decision_id := p_consent::text;
        technician.roster_draft_binding := binding;
        technician.preauthorization_receipt_id := p_consent::text;
        technician.created_at := p_created;
        technician.updated_at := p_created;
        PERFORM ctt_staff_private.capture_only_store_row(
            'copa_telmex_team_staff', technician.id, to_jsonb(technician)
        );
        INSERT INTO public.copa_telmex_team_staff SELECT (technician).*;
        staff_written := staff_written + 1;
        IF technician.birth_date IS NULL THEN staff_dates_missing := staff_dates_missing + 1; END IF;
    END LOOP;
    RETURN jsonb_build_object(
        'players', players_written, 'staff', staff_written,
        'omitted_players', jsonb_array_length(p_doc.payload->'players') - players_written,
        'omitted_staff', staff_omitted, 'missing_player_dates', dates_missing,
        'missing_staff_dates', staff_dates_missing
    );
END
$fn$;

CREATE FUNCTION ctt_staff_private.capture_only_execute(p_run uuid, p_document text)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
DECLARE
    approved ctt_staff_private.capture_only_runs%ROWTYPE;
    document ctt_staff_private.capture_only_documents%ROWTYPE;
    team public.copa_telmex_teams%ROWTYPE;
    existing record;
    source_page integer;
    physical_pages jsonb;
    team_identity text;
    receipt_id uuid := gen_random_uuid();
    created timestamptz := clock_timestamp();
    result jsonb;
    counts jsonb := jsonb_build_object(
        'teams', 0, 'players', 0, 'staff', 0, 'omitted_players', 0,
        'omitted_staff', 0, 'missing_player_dates', 0, 'missing_staff_dates', 0
    );
    disposition text := 'omitted';
    reason text;
BEGIN
    PERFORM ctt_staff_private.current_finality_writer();
    IF NOT EXISTS (
        SELECT FROM ctt_staff_private.capture_only_runs
        WHERE run_id = p_run AND writer_role = session_user
          AND edition_id = '47bcc601-929a-4a8a-9005-99f10ee1aa58'::uuid
    ) THEN
        RAISE EXCEPTION 'CTT capture-only request denied' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO document
    FROM ctt_staff_private.capture_only_documents
    WHERE run_id = p_run AND document_id = p_document
    FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'CTT capture-only request denied' USING ERRCODE = '42501'; END IF;
    SELECT saved.result INTO result
    FROM ctt_staff_private.capture_only_results saved
    WHERE saved.run_id = p_run AND saved.document_id = p_document;
    IF FOUND THEN RETURN result; END IF;
    approved := ctt_staff_private.capture_only_require_authorized(p_run);
    IF approved.edition_id IS DISTINCT FROM '47bcc601-929a-4a8a-9005-99f10ee1aa58'::uuid
        OR approved.consent_id IS NULL OR approved.proof_sha256 IS NULL
        OR NOT EXISTS (
            SELECT 1 FROM public.copa_telmex_tournament_editions edition
            WHERE edition.id = approved.edition_id
              AND edition.roster_slug = 'copa-telmex-2026' AND edition.active
        )
        OR document.pdf_sha256 !~ '^[0-9a-f]{64}$'
        OR cardinality(document.source_pages) NOT BETWEEN 1 AND 4
        OR cardinality(document.source_pages) <> (
            SELECT count(DISTINCT page) FROM unnest(document.source_pages) page WHERE page > 0
        )
        OR jsonb_typeof(document.payload->'team') IS DISTINCT FROM 'object'
        OR jsonb_typeof(document.payload->'players') IS DISTINCT FROM 'array'
        OR jsonb_typeof(document.payload->'staff') IS DISTINCT FROM 'array'
        OR jsonb_array_length(document.payload->'players') > 35
        OR jsonb_array_length(document.payload->'staff') > 2
    THEN
        RAISE EXCEPTION 'CTT capture-only scope denied' USING ERRCODE = '42501';
    END IF;

    -- Same dispatch and physical-page lock order as the protected writer.
    PERFORM 1 FROM ctt_staff_private.review_batch_dispatch_slot WHERE singleton FOR SHARE;
    SELECT jsonb_agg(
        jsonb_build_object('pdf_sha256', document.pdf_sha256, 'pdf_page', page) ORDER BY page
    ) INTO physical_pages FROM unnest(document.source_pages) page;
    FOR source_page IN SELECT page FROM unnest(document.source_pages) page ORDER BY page LOOP
        PERFORM pg_advisory_xact_lock(
            1129600052, hashtext(approved.edition_id::text || ':' || document.pdf_sha256 || ':' || source_page)
        );
    END LOOP;
    SELECT * INTO existing FROM ctt_staff_private.capture_only_prior_source(
        approved.edition_id, document.pdf_sha256,
        ARRAY(SELECT page FROM unnest(document.source_pages) page ORDER BY page)
    );
    IF existing.prior_team IS NOT NULL THEN
        disposition := 'already_captured';
        team.id := existing.prior_team;
    ELSIF existing.has_overlap THEN
        reason := 'SOURCE_OVERLAP';
    ELSE
        PERFORM ctt_staff_private.batch_lock_capture_source_pages(
            approved.edition_id, physical_pages, receipt_id
        );
        team.name := ctt_staff_private.capture_only_text(document.payload->'team'->>'name', 100);
        team.category := ctt_staff_private.capture_only_text(document.payload->'team'->>'category', 20);
        team.gender := ctt_staff_private.capture_only_text(document.payload->'team'->>'gender', 10);
        team.state := ctt_staff_private.capture_only_text(document.payload->'team'->>'state', 50);
        team.municipality := ctt_staff_private.capture_only_text(document.payload->'team'->>'municipality', 100);
        IF team.name IS NULL OR jsonb_typeof(document.payload->'team'->'name') IS DISTINCT FROM 'string' THEN
            reason := 'TEAM_IDENTITY_MISSING';
        ELSE
            team_identity := regexp_replace(lower(team.name), '[[:space:]]+', ' ', 'g');
            PERFORM pg_advisory_xact_lock(1129600053, hashtext(approved.edition_id::text || ':' || team_identity));
            IF EXISTS (
                SELECT 1 FROM public.copa_telmex_teams saved
                WHERE saved.tournament_slug = 'copa-telmex-2026'
                  AND regexp_replace(lower(btrim(saved.name)), '[[:space:]]+', ' ', 'g') = team_identity
                  AND (team.state IS NULL OR saved.state IS NULL OR lower(team.state) = lower(btrim(saved.state)))
                  AND (team.category IS NULL OR saved.category IS NULL OR lower(team.category) = lower(btrim(saved.category)))
                  AND (team.gender IS NULL OR saved.gender IS NULL OR lower(team.gender) = lower(btrim(saved.gender)))
            ) THEN
                reason := 'POSSIBLE_DUPLICATE_TEAM';
            END IF;
        END IF;
        IF reason IS NULL THEN
            team.id := gen_random_uuid();
            team.tournament_slug := 'copa-telmex-2026';
            team.created_at := created AT TIME ZONE 'UTC';
            team.updated_at := team.created_at;
            team.postcommit_revision := 1;
            team.postcommit_snapshot_hash := public.regs07_snapshot_hash(public.regs07_team_snapshot(team));
            PERFORM ctt_staff_private.capture_only_store_row('copa_telmex_teams', team.id, to_jsonb(team));
            INSERT INTO public.copa_telmex_teams SELECT (team).*;
            INSERT INTO ctt_staff_private.capture_only_pending_teams
                (team_id, edition_id, run_id, document_id)
            VALUES (team.id, approved.edition_id, p_run, p_document);
            counts := ctt_staff_private.capture_only_write_people(document, team.id, approved.consent_id, created)
                || jsonb_build_object(
                    'teams', 1,
                    'missing_team_fields', to_jsonb(array_remove(ARRAY[
                        CASE WHEN team.category IS NULL THEN 'category' END,
                        CASE WHEN team.gender IS NULL THEN 'gender' END,
                        CASE WHEN team.state IS NULL THEN 'state' END,
                        CASE WHEN team.municipality IS NULL THEN 'municipality' END
                    ], NULL))
                );
            INSERT INTO ctt_staff_private.capture_only_source_pages (edition_id, pdf_sha256, pdf_page, team_id)
            SELECT approved.edition_id, document.pdf_sha256, page, team.id
            FROM unnest(document.source_pages) page;
            disposition := 'captured';
        END IF;
    END IF;

    -- Retest the live consent before the receipt. Its row lock serializes revocation.
    PERFORM ctt_staff_private.capture_only_require_authorized(p_run);
    DELETE FROM ctt_staff_private.capture_only_writer_rows
    WHERE writer_xid = pg_current_xact_id() AND backend_pid = pg_backend_pid();
    result := counts || jsonb_strip_nulls(jsonb_build_object(
        'status', disposition, 'reason', reason, 'run_id', p_run, 'document_id', p_document,
        'team_id', team.id, 'receipt_id', receipt_id
    ));
    INSERT INTO ctt_staff_private.capture_only_results
        (run_id, document_id, receipt_id, team_id, writer_xid, result)
    VALUES (p_run, p_document, receipt_id, team.id, pg_current_xact_id(), result);
    RETURN result;
END
$fn$;

-- Narrow, checked extensions preserve the previous V2/V3 definitions as fallback.
DO $extend$
DECLARE
    item record;
    original text;
    changed text;
BEGIN
    FOR item IN SELECT * FROM (VALUES
        ('ctt_staff_private.current_exact_capture_row(text,uuid)',
         E'BEGIN\n',
         E'BEGIN\n  answer:=ctt_staff_private.capture_only_exact_row(p_table,p_id);\n  IF answer IS NOT NULL THEN RETURN answer; END IF;\n',
         true),
        ('ctt_staff_private.guard_legacy_v2_boundary()',
         E'  PERFORM ctt_staff_private.lock_legacy_reference_ids(ids);',
         E'  PERFORM ctt_staff_private.lock_legacy_reference_ids(ids);\n'
         || $guard$
  IF TG_OP<>'INSERT' AND TG_TABLE_NAME IN ('copa_telmex_teams','copa_telmex_players') THEN
    IF public.ctt_capture_only_pending(
        (CASE WHEN TG_TABLE_NAME='copa_telmex_teams' THEN to_jsonb(OLD)->>'id' ELSE to_jsonb(OLD)->>'team_id' END)::uuid
    ) THEN RAISE EXCEPTION 'CTT pending eligibility mutation denied' USING ERRCODE='42501'; END IF;
  END IF;
  IF TG_OP='INSERT' AND TG_TABLE_NAME='copa_telmex_players' THEN
    IF (NEW.governance_state='PENDING_ELIGIBILITY' OR public.ctt_capture_only_pending(NEW.team_id))
      AND ctt_staff_private.capture_only_exact_row(TG_TABLE_NAME,NEW.id) IS NULL
    THEN RAISE EXCEPTION 'CTT pending eligibility insertion denied' USING ERRCODE='42501'; END IF;
  END IF;
  IF TG_OP='UPDATE' AND TG_TABLE_NAME='copa_telmex_players' THEN
    IF public.ctt_capture_only_pending(NEW.team_id)
    THEN RAISE EXCEPTION 'CTT pending eligibility reassignment denied' USING ERRCODE='42501'; END IF;
  END IF;
$guard$,
         true),
        ('ctt_staff_private.deny_staff_write()',
         E'BEGIN\n',
         E'BEGIN\n' || $guard$
  IF TG_OP='INSERT' AND NEW.governance_state='PENDING_ELIGIBILITY' THEN
    IF to_jsonb(NEW) IS DISTINCT FROM ctt_staff_private.capture_only_exact_row(TG_TABLE_NAME,NEW.id)
    THEN RAISE EXCEPTION 'CTT pending staff row denied' USING ERRCODE='42501'; END IF;
    RETURN NEW;
  END IF;
  IF TG_OP='INSERT' AND public.ctt_capture_only_pending(NEW.team_id)
  THEN RAISE EXCEPTION 'CTT pending staff insertion denied' USING ERRCODE='42501'; END IF;
$guard$,
         true),
        ('ctt_staff_private.batch_lock_capture_source_pages(uuid,jsonb,uuid)',
         E' IF EXISTS(SELECT 1 FROM ctt_staff_private.review_batch_page_consumptions pc',
         $guard$ IF EXISTS(
 SELECT 1 FROM ctt_staff_private.capture_only_source_pages occupied
 WHERE occupied.edition_id=p_edition AND occupied.pdf_sha256=page->>'pdf_sha256'
   AND occupied.pdf_page=(page->>'pdf_page')::integer
 ) THEN RAISE EXCEPTION 'CTT source page already captured' USING ERRCODE='55000'; END IF;
 IF EXISTS(SELECT 1 FROM ctt_staff_private.review_batch_page_consumptions pc$guard$,
         false)
    ) AS extensions(signature, needle, replacement, pin_batch) LOOP
        original := pg_get_functiondef(to_regprocedure(item.signature));
        IF original IS NULL OR position(item.needle IN original) = 0 OR (
            item.pin_batch AND NOT EXISTS (
                SELECT 1 FROM ctt_staff_private.batch_writer_baseline
                WHERE signature = item.signature AND installed_hash = md5(original)
            )
        ) OR (
            NOT item.pin_batch AND md5(original) <> 'feed936bc99625c16029ee43f21d5757'
        ) THEN RAISE EXCEPTION 'CTT capture-only writer baseline mismatch for %', item.signature; END IF;
        -- Apply a single literal splice, even when inner BEGIN blocks exist.
        changed := left(original, position(item.needle IN original) - 1)
            || item.replacement
            || substr(original, position(item.needle IN original) + length(item.needle));
        EXECUTE changed;
        INSERT INTO ctt_staff_private.capture_only_writer_baseline
        VALUES (item.signature, original, md5(pg_get_functiondef(to_regprocedure(item.signature))));
    END LOOP;
END
$extend$;

DO $secure$
DECLARE
    name text;
BEGIN
    FOREACH name IN ARRAY ARRAY[
        'capture_only_results', 'capture_only_pending_teams', 'capture_only_source_pages',
        'capture_only_writer_rows', 'capture_only_writer_baseline', 'capture_only_staff_constraint_baseline'
    ] LOOP
        EXECUTE format('ALTER TABLE ctt_staff_private.%I OWNER TO samchat_ctt_staff_owner', name);
        EXECUTE format('REVOKE ALL ON TABLE ctt_staff_private.%I FROM PUBLIC, devnous_user', name);
    END LOOP;
    FOREACH name IN ARRAY ARRAY[
        'capture_only_exact_row(text,uuid)', 'capture_only_store_row(text,uuid,jsonb)',
        'capture_only_text(text,integer)', 'capture_only_date(text)',
        'capture_only_slot_page(text)', 'capture_only_prior_source(uuid,text,integer[])',
        'capture_only_write_people(ctt_staff_private.capture_only_documents,uuid,uuid,timestamp with time zone)',
        'capture_only_execute(uuid,text)'
    ] LOOP
        EXECUTE 'ALTER FUNCTION ctt_staff_private.' || name || ' OWNER TO samchat_ctt_staff_owner';
        EXECUTE 'REVOKE ALL ON FUNCTION ctt_staff_private.' || name || ' FROM PUBLIC, devnous_user';
    END LOOP;
    FOREACH name IN ARRAY ARRAY[
        'capture_only_results', 'capture_only_pending_teams', 'capture_only_source_pages'
    ] LOOP
        EXECUTE format(
            'CREATE TRIGGER ctt_capture_only_immutable BEFORE UPDATE OR DELETE ON ctt_staff_private.%I
             FOR EACH ROW EXECUTE FUNCTION ctt_staff_private.reject_review_evidence_mutation()', name
        );
        EXECUTE format(
            'CREATE TRIGGER ctt_capture_only_no_truncate BEFORE TRUNCATE ON ctt_staff_private.%I
             FOR EACH STATEMENT EXECUTE FUNCTION ctt_staff_private.reject_review_evidence_mutation()', name
        );
    END LOOP;
END
$secure$;

COMMIT;
