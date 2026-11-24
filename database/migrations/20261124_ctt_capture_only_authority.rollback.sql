-- Preserve used authority and receipts. After use, revoke or disable the ingress.
BEGIN;

DO $rollback$
DECLARE field name;
BEGIN
    IF EXISTS (SELECT FROM ctt_staff_private.capture_only_faculties)
        OR EXISTS (SELECT FROM ctt_staff_private.capture_only_runs) THEN
        RAISE EXCEPTION 'CTT capture-only authority is in use';
    END IF;
    FOR field IN SELECT column_name FROM ctt_staff_private.capture_only_authority_acl
        WHERE NOT was_granted LOOP
        EXECUTE format(
            'REVOKE SELECT (%I) ON public.copa_telmex_tournament_editions FROM samchat_ctt_staff_owner',
            field);
    END LOOP;
END
$rollback$;

DROP FUNCTION ctt_staff_private.capture_only_execution_documents(uuid);
DROP FUNCTION ctt_staff_private.capture_only_require_authorized(uuid);
DROP FUNCTION ctt_staff_private.capture_only_register_consent(uuid,bytea);
DROP FUNCTION ctt_staff_private.capture_only_load_consent_context(uuid);
DROP FUNCTION ctt_staff_private.capture_only_revoke(uuid,uuid);
DROP FUNCTION ctt_staff_private.capture_only_challenge(uuid,uuid);
DROP FUNCTION ctt_staff_private.capture_only_status(uuid,uuid);
DROP FUNCTION ctt_staff_private.capture_only_stage(uuid,uuid,text[],jsonb);
DROP FUNCTION ctt_staff_private.capture_only_workflow_run(uuid,uuid);
DROP FUNCTION ctt_staff_private.capture_only_faculty_context(uuid,boolean);
DROP FUNCTION ctt_staff_private.capture_only_b64(bytea);
DROP TABLE ctt_staff_private.capture_only_challenges;
DROP TABLE ctt_staff_private.capture_only_documents;
DROP TABLE ctt_staff_private.capture_only_runs;
DROP TABLE ctt_staff_private.capture_only_faculties;
DROP TABLE ctt_staff_private.capture_only_authority_acl;

COMMIT;
