BEGIN;

-- Once receipts exist, operational deactivation only revokes the private action.
-- Do not discard traceability or roll back official rows.
DO $restore$
DECLARE
    item record;
BEGIN
    IF EXISTS (SELECT 1 FROM ctt_staff_private.capture_only_results)
        OR EXISTS (SELECT 1 FROM ctt_staff_private.capture_only_pending_teams)
        OR EXISTS (SELECT 1 FROM ctt_staff_private.capture_only_source_pages)
        OR EXISTS (SELECT 1 FROM ctt_staff_private.capture_only_writer_rows)
    THEN
        RAISE EXCEPTION 'CTT capture-only evidence exists; deactivate without deleting history';
    END IF;
    FOR item IN SELECT * FROM ctt_staff_private.capture_only_writer_baseline LOOP
        IF md5(pg_get_functiondef(to_regprocedure(item.signature))) IS DISTINCT FROM item.installed_hash THEN
            RAISE EXCEPTION 'CTT capture-only writer definition drift on %', item.signature;
        END IF;
        EXECUTE item.original_definition;
    END LOOP;
    FOR item IN SELECT * FROM ctt_staff_private.capture_only_staff_constraint_baseline LOOP
        EXECUTE format(
            'ALTER TABLE public.copa_telmex_team_staff DROP CONSTRAINT %I, ADD CONSTRAINT %I %s',
            item.constraint_name, item.constraint_name, item.original_definition
        );
    END LOOP;
END
$restore$;

DROP FUNCTION ctt_staff_private.capture_only_execute(uuid,text);
DROP FUNCTION ctt_staff_private.capture_only_write_people(
    ctt_staff_private.capture_only_documents,uuid,uuid,timestamp with time zone
);
DROP FUNCTION ctt_staff_private.capture_only_prior_source(uuid,text,integer[]);
DROP FUNCTION ctt_staff_private.capture_only_slot_page(text);
DROP FUNCTION ctt_staff_private.capture_only_date(text);
DROP FUNCTION ctt_staff_private.capture_only_text(text,integer);
DROP FUNCTION ctt_staff_private.capture_only_store_row(text,uuid,jsonb);
DROP FUNCTION ctt_staff_private.capture_only_exact_row(text,uuid);
DROP FUNCTION public.ctt_capture_only_pending(uuid);
DROP TABLE ctt_staff_private.capture_only_source_pages;
DROP TABLE ctt_staff_private.capture_only_pending_teams;
DROP TABLE ctt_staff_private.capture_only_results;
DROP TABLE ctt_staff_private.capture_only_writer_rows;
DROP TABLE ctt_staff_private.capture_only_writer_baseline;
DROP TABLE ctt_staff_private.capture_only_staff_constraint_baseline;

COMMIT;
