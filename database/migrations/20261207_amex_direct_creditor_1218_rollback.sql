-- Empty-layer rollback only. With receipts, withdraw the policy and retain the evidence.
BEGIN;

LOCK TABLE amex_direct_1218_decisions, amex_direct_1218_handoffs IN ACCESS EXCLUSIVE MODE;

DO $$
DECLARE
    body text;
    schema_name text := current_schema();
BEGIN
    IF EXISTS (SELECT 1 FROM amex_direct_1218_handoffs)
       OR EXISTS (SELECT 1 FROM amex_direct_1218_decisions)
    THEN
        RAISE EXCEPTION '1218 handoff evidence prevents rollback';
    END IF;

    SELECT p.prosrc INTO body FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = schema_name AND p.proname = 'amex_direct_check_cut' AND p.pronargs = 0;
    IF encode(sha256(convert_to(body, 'UTF8')), 'hex') IS DISTINCT FROM
        '31070f3aba3d60bd048b0a4ca947f934ed170881c4ef2468e05a9b15108fa335' THEN
        RAISE EXCEPTION '1218 cut seal has changed since migration';
    END IF;
    body := replace(body,
        $old$'new','new_no_cfdi','partner_receivable','creditor_1218','settlement'$old$,
        $new$'new','new_no_cfdi','partner_receivable','settlement'$new$);
    body := replace(body,
        $old$'new','new_no_cfdi','partner_receivable','creditor_1218')$old$,
        $new$'new','new_no_cfdi','partner_receivable')$new$);
    body := replace(body,
        'WHERE ci.cut_id=cut.id AND ci.coverage_kind <> ''creditor_1218'' AND (' || chr(10) || ' ci.account_treatment_decision_id IS DISTINCT',
        'WHERE ci.cut_id=cut.id AND (' || chr(10) || ' ci.account_treatment_decision_id IS DISTINCT');
    body := replace(body,
        $old$coverage_kind IN('new_no_cfdi','partner_receivable','creditor_1218')) AND EXISTS($old$,
        $new$coverage_kind IN('new_no_cfdi','partner_receivable')) AND EXISTS($new$);
    body := replace(body, ' PERFORM amex_direct_1218_check_cut(cut.id);' || chr(10), '');
    IF encode(sha256(convert_to(body, 'UTF8')), 'hex') IS DISTINCT FROM
        'e42da74b9cc4fcc5c63bc0c8f801313ccfbbc43b4e7538e3242ae09f0d1cfddc' THEN
        RAISE EXCEPTION 'Unable to restore the predecessor AMEX cut seal';
    END IF;
    EXECUTE format('CREATE OR REPLACE FUNCTION %I.amex_direct_check_cut() RETURNS trigger LANGUAGE plpgsql AS %L',
        schema_name, body);

    SELECT p.prosrc INTO body FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = schema_name AND p.proname = 'amex_direct_cut_item_guard' AND p.pronargs = 0;
    IF encode(sha256(convert_to(body, 'UTF8')), 'hex') IS DISTINCT FROM
        '211ddd1c4777a03e76698d5634095e505a89b34604a70b9d786f2a81cd3f4f1a' THEN
        RAISE EXCEPTION '1218 cut membership guard has changed since migration';
    END IF;
    body := replace(body,
        $old$'new','new_no_cfdi','partner_receivable','creditor_1218','settlement','prior','credit_exclusion'$old$,
        $new$'new','new_no_cfdi','partner_receivable','settlement','prior','credit_exclusion'$new$);
    body := replace(body,
        'IF NEW.coverage_kind <> ''creditor_1218'' AND NEW.account_treatment_decision_id IS DISTINCT',
        'IF NEW.account_treatment_decision_id IS DISTINCT');
    body := replace(body, ' PERFORM amex_direct_1218_check_membership(NEW);' || chr(10), '');
    IF encode(sha256(convert_to(body, 'UTF8')), 'hex') IS DISTINCT FROM
        '86a7b9a35a4dd4949f5cb4989c3f2d270bf263e40a26374677b41ce3f167057d' THEN
        RAISE EXCEPTION 'Unable to restore the predecessor AMEX cut membership guard';
    END IF;
    EXECUTE format('CREATE OR REPLACE FUNCTION %I.amex_direct_cut_item_guard() RETURNS trigger LANGUAGE plpgsql AS %L',
        schema_name, body);
END $$;

DROP TRIGGER ad_1218_completion ON amex_direct_completion_receipts;
DROP TRIGGER ad_1218_sign ON amex_direct_sign_revisions;
DROP TRIGGER ad_1218_recovery ON amex_direct_coverage_revisions;
DROP TRIGGER ad_1218_source_selection ON amex_direct_events;
DROP TRIGGER ad_1218_state_projection ON amex_statement_direct_state;
DROP TRIGGER ad_1218_item_projection ON amex_direct_items;
DROP TRIGGER ad_1218_item_fiscal_owner ON amex_direct_items;
DROP TRIGGER ad_1218_document_fiscal_owner ON documentos;
DROP TRIGGER ad_1218_expense_fiscal_owner ON expense_reports;
DROP TRIGGER ad_1218_decision_insert ON amex_direct_1218_decisions;
DROP TRIGGER ad_1218_handoff_insert ON amex_direct_1218_handoffs;
DROP FUNCTION amex_direct_1218_check_cut(uuid);
DROP FUNCTION amex_direct_1218_check_membership(amex_direct_cut_items);
DROP FUNCTION amex_direct_1218_projection_guard();
DROP FUNCTION amex_direct_1218_decision_guard();
DROP FUNCTION amex_direct_1218_assert_fiscal(amex_direct_1218_handoffs, amex_direct_1218_decisions);
DROP FUNCTION amex_direct_1218_fiscal_owner_guard();
DROP FUNCTION amex_direct_1218_canonical_uuid(text);
DROP FUNCTION amex_direct_1218_handoff_guard();
DROP FUNCTION amex_direct_1218_require_open(uuid, uuid);
DROP FUNCTION amex_direct_1218_assert_source(amex_direct_1218_handoffs);

DROP TABLE amex_direct_1218_decisions;
DROP TABLE amex_direct_1218_handoffs;

COMMIT;
