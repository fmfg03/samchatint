-- Restore #544 only if no correction evidence of any kind has been recorded.
-- Existing #544 handoffs, decisions and sealed cuts are retained.
BEGIN;

LOCK TABLE amex_direct_1218_handoffs, amex_direct_1218_decisions,
    amex_direct_1218_correction_events, amex_direct_1218_correction_authority IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM amex_direct_1218_correction_events)
       OR EXISTS (SELECT 1 FROM amex_direct_1218_correction_authority)
       OR EXISTS (SELECT 1 FROM amex_direct_1218_handoffs WHERE idempotency_key IS NOT NULL)
       OR EXISTS (SELECT 1 FROM amex_direct_1218_decisions WHERE replacement_request_id IS NOT NULL)
    THEN
        RAISE EXCEPTION '1218 authority, correction or replay evidence prevents rollback';
    END IF;
END $$;

DROP TRIGGER ad_1218_cut_order ON amex_direct_accounting_cuts;
DROP TRIGGER ad_1218_coi_fiscal_lock ON accounting_polizas;
DROP TRIGGER ad_1218_coi_line_fiscal_lock ON accounting_poliza_lines;
DROP TRIGGER ad_1218_coi_import_fiscal_lock ON accounting_import_runs;
DROP TRIGGER ad_1218_sat_fiscal_lock ON amex_cfdi_status_receipts;
DROP TRIGGER ad_1218_approval_fiscal_owner ON aprobaciones;
DROP TRIGGER ad_1218_invoice_fiscal ON cfdi_reports;
DROP TRIGGER ad_1218_replacement_seal ON amex_direct_1218_decisions;
DROP TRIGGER ad_1218_execution_seal ON amex_direct_1218_correction_events;
DROP TRIGGER ad_1218_correction_insert ON amex_direct_1218_correction_events;
DROP TRIGGER ad_1218_correction_immutable ON amex_direct_1218_correction_events;
DROP TRIGGER ad_1218_handoff_insert ON amex_direct_1218_handoffs;
DROP TRIGGER ad_1218_decision_insert ON amex_direct_1218_decisions;
DROP TRIGGER ad_1218_expense_fiscal_owner ON expense_reports;
DROP TRIGGER ad_1218_document_fiscal_owner ON documentos;
DROP TRIGGER ad_1218_item_fiscal_owner ON amex_direct_items;
DROP TRIGGER ad_1218_item_projection ON amex_direct_items;
DROP TRIGGER ad_1218_state_projection ON amex_statement_direct_state;
DROP TRIGGER ad_1218_source_selection ON amex_direct_events;
DROP TRIGGER ad_1218_recovery ON amex_direct_coverage_revisions;
DROP TRIGGER ad_1218_sign ON amex_direct_sign_revisions;
DROP TRIGGER ad_1218_completion ON amex_direct_completion_receipts;

DROP FUNCTION amex_direct_1218_cut_order();
DROP FUNCTION amex_direct_1218_coi_fiscal_lock();
DROP FUNCTION amex_direct_1218_sat_fiscal_lock();
DROP FUNCTION amex_direct_1218_approval_fiscal_guard();
DROP FUNCTION amex_direct_1218_invoice_fiscal_guard();
DROP FUNCTION amex_direct_1218_correction_guard();
DROP FUNCTION amex_direct_1218_replacement_seal();
DROP FUNCTION amex_direct_1218_execution_seal();
DROP FUNCTION amex_direct_1218_handoff_guard();
DROP FUNCTION amex_direct_1218_decision_guard();
DROP FUNCTION amex_direct_1218_assert_fiscal(amex_direct_1218_handoffs, amex_direct_1218_decisions);
DROP FUNCTION amex_direct_1218_fiscal_owner_guard();
DROP FUNCTION amex_direct_1218_projection_guard();
DROP FUNCTION amex_direct_1218_check_membership(amex_direct_cut_items);
DROP FUNCTION amex_direct_1218_check_cut(uuid);
DROP FUNCTION amex_direct_1218_external_fingerprint(amex_direct_1218_decisions);
DROP FUNCTION amex_direct_1218_external_journals(amex_direct_1218_decisions);
DROP FUNCTION amex_direct_1218_require_current_snapshot();
DROP FUNCTION amex_direct_1218_reserves_cfdi(text);

DROP VIEW amex_direct_1218_effective_state;
DROP VIEW amex_direct_1218_effective_decisions;
DROP VIEW amex_direct_1218_decision_state;
DROP VIEW amex_direct_1218_active_handoffs;

DROP INDEX ix_ad_1218_handoff_item, ux_ad_1218_initial_decision,
    ix_ad_1218_decision_cfdi, ix_ad_1218_decision_fiscal;
ALTER TABLE amex_direct_1218_decisions DROP CONSTRAINT ad_1218_replacement_request_fk;
DROP TABLE amex_direct_1218_correction_events;
DROP TABLE amex_direct_1218_correction_authority;
ALTER TABLE amex_direct_1218_handoffs
    DROP COLUMN idempotency_key,
    DROP COLUMN request_hash,
    ADD CONSTRAINT amex_direct_1218_handoffs_direct_item_id_key UNIQUE (direct_item_id);
ALTER TABLE amex_direct_1218_decisions
    DROP COLUMN replacement_request_id,
    ADD CONSTRAINT amex_direct_1218_decisions_handoff_id_key UNIQUE (handoff_id),
    ADD CONSTRAINT amex_direct_1218_decisions_cfdi_id_key UNIQUE (cfdi_id),
    ADD CONSTRAINT amex_direct_1218_decisions_fiscal_uuid_key UNIQUE (fiscal_uuid);

ALTER FUNCTION amex_direct_1218_handoff_guard_v1() RENAME TO amex_direct_1218_handoff_guard;
ALTER FUNCTION amex_direct_1218_decision_guard_v1() RENAME TO amex_direct_1218_decision_guard;
ALTER FUNCTION amex_direct_1218_assert_fiscal_v1(amex_direct_1218_handoffs, amex_direct_1218_decisions)
    RENAME TO amex_direct_1218_assert_fiscal;
ALTER FUNCTION amex_direct_1218_fiscal_owner_guard_v1() RENAME TO amex_direct_1218_fiscal_owner_guard;
ALTER FUNCTION amex_direct_1218_projection_guard_v1() RENAME TO amex_direct_1218_projection_guard;
ALTER FUNCTION amex_direct_1218_check_membership_v1(amex_direct_cut_items)
    RENAME TO amex_direct_1218_check_membership;
ALTER FUNCTION amex_direct_1218_check_cut_v1(uuid) RENAME TO amex_direct_1218_check_cut;

CREATE TRIGGER ad_1218_handoff_insert
BEFORE INSERT ON amex_direct_1218_handoffs
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_handoff_guard();

CREATE TRIGGER ad_1218_decision_insert
BEFORE INSERT ON amex_direct_1218_decisions
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_decision_guard();

CREATE TRIGGER ad_1218_expense_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_report_id, cfdi_uuid_manual, estado_gasto ON expense_reports
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

CREATE TRIGGER ad_1218_document_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_report_id, cfdi_uuid_manual, estado ON documentos
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

CREATE TRIGGER ad_1218_item_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_id, declared_uuid ON amex_direct_items
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

CREATE TRIGGER ad_1218_item_projection
BEFORE UPDATE ON amex_direct_items FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
CREATE TRIGGER ad_1218_state_projection
BEFORE UPDATE ON amex_statement_direct_state FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
CREATE TRIGGER ad_1218_source_selection
BEFORE INSERT ON amex_direct_events FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
CREATE TRIGGER ad_1218_recovery
BEFORE INSERT ON amex_direct_coverage_revisions FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
CREATE TRIGGER ad_1218_sign
BEFORE INSERT ON amex_direct_sign_revisions FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();
CREATE TRIGGER ad_1218_completion
BEFORE INSERT ON amex_direct_completion_receipts FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_projection_guard();

COMMIT;
