-- Owner-run migration for supplier charges paid by Sports on behalf of 1218.
BEGIN;

CREATE TABLE amex_direct_1218_handoffs (
    id uuid PRIMARY KEY,
    direct_item_id uuid NOT NULL UNIQUE REFERENCES amex_direct_items(id),
    import_id uuid NOT NULL REFERENCES amex_statement_imports(id),
    actor_id uuid NOT NULL REFERENCES empleados(id),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000),
    source_hash text NOT NULL CHECK (source_hash ~ '^[0-9a-f]{64}$'),
    amount numeric(18,2) NOT NULL CHECK (amount > 0 AND amount <> 'NaN'::numeric),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX ix_amex_direct_1218_handoffs_import
    ON amex_direct_1218_handoffs (import_id);

CREATE TABLE amex_direct_1218_decisions (
    id uuid PRIMARY KEY,
    handoff_id uuid NOT NULL UNIQUE REFERENCES amex_direct_1218_handoffs(id),
    cfdi_id uuid NOT NULL UNIQUE REFERENCES cfdi_reports(id),
    fiscal_uuid text NOT NULL UNIQUE CHECK (
        fiscal_uuid ~ '^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$'
    ),
    actor_id uuid NOT NULL REFERENCES empleados(id),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000),
    sports_receivable_account_id uuid NOT NULL REFERENCES cuentas_contables(id),
    p1218_payable_account_id uuid NOT NULL REFERENCES cuentas_contables(id),
    proof jsonb NOT NULL CHECK (jsonb_typeof(proof) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (sports_receivable_account_id <> p1218_payable_account_id)
);

REVOKE ALL ON amex_direct_1218_handoffs, amex_direct_1218_decisions FROM PUBLIC;

CREATE TRIGGER ad_1218_handoff_immutable
BEFORE UPDATE OR DELETE OR TRUNCATE ON amex_direct_1218_handoffs
FOR EACH STATEMENT EXECUTE FUNCTION amex_direct_immutable();

CREATE TRIGGER ad_1218_decision_immutable
BEFORE UPDATE OR DELETE OR TRUNCATE ON amex_direct_1218_decisions
FOR EACH STATEMENT EXECUTE FUNCTION amex_direct_immutable();

CREATE FUNCTION amex_direct_1218_assert_source(handoff amex_direct_1218_handoffs)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    item amex_direct_effective_sources%ROWTYPE;
    expense expense_reports%ROWTYPE;
    header amex_statement_imports%ROWTYPE;
    anchor amex_direct_items%ROWTYPE;
BEGIN
    SELECT * INTO item FROM amex_direct_effective_sources WHERE id = handoff.direct_item_id;
    SELECT * INTO anchor FROM amex_direct_items WHERE id = handoff.direct_item_id;
    SELECT * INTO header FROM amex_statement_imports WHERE id = handoff.import_id;
    SELECT * INTO expense FROM expense_reports WHERE id = item.imported_expense_id;
    IF header.workflow_mode IS DISTINCT FROM 'direct'
       OR item.import_id IS DISTINCT FROM handoff.import_id
       OR item.movement_kind IS DISTINCT FROM 'debit'
       OR item.credit_excluded IS TRUE
       OR abs(item.raw_signed_amount) IS DISTINCT FROM handoff.amount
       OR item.source_json->>'currency' IS DISTINCT FROM 'MXN'
       OR handoff.source_hash IS DISTINCT FROM amex_direct_no_cfdi_source_hash(item.id)
       OR NOT EXISTS (
           SELECT 1 FROM amex_statement_direct_state st
           WHERE st.import_id = handoff.import_id
             AND st.context_id = item.context_id AND st.context_version = item.context_version
       )
       OR item.cfdi_id IS NOT NULL OR item.declared_uuid IS NOT NULL
       OR item.status_receipt_id IS NOT NULL OR item.match_proof IS NOT NULL
       OR NULLIF(btrim(item.source_json->>'declared_uuid'), '') IS NOT NULL
       OR item.budget_assignment_id IS NOT NULL
       OR item.budget_status IN ('sent', 'submitted', 'assigned')
       OR EXISTS (
           SELECT 1 FROM amex_direct_no_cfdi_decisions d
           WHERE d.id = anchor.no_cfdi_decision_id AND d.action = 'declare'
       )
       OR EXISTS (
           SELECT 1 FROM amex_direct_account_treatment_decisions d
           WHERE d.id = anchor.account_treatment_decision_id AND d.action = 'set'
       )
       OR expense.estado_gasto IS DISTINCT FROM 'activo'
       OR expense.origen IS DISTINCT FROM 'amex_batch'
       OR expense.pagado_con_amex_empresa IS DISTINCT FROM true
       OR upper(expense.currency) IS DISTINCT FROM 'MXN'
       OR round(expense.gasto_cantidad::numeric, 2) IS DISTINCT FROM handoff.amount
       OR expense.fecha::date IS DISTINCT FROM (item.source_json->>'date')::date
       OR expense.cfdi_report_id IS NOT NULL
       OR NULLIF(btrim(expense.cfdi_uuid_manual), '') IS NOT NULL
       OR expense.cfdi_compartido_confirmado IS TRUE
       OR expense.documento_id IS NOT NULL OR expense.informe_documento_id IS NOT NULL
       OR expense.solicitud_documento_id IS NOT NULL OR expense.cuenta_gastos_id IS NOT NULL
       OR expense.cuenta_iva_id IS NOT NULL
       OR COALESCE(expense.iva, 0) <> 0 OR COALESCE(expense.propina_no_deducible, 0) <> 0
       OR COALESCE(expense.hospedaje_impuesto_monto, 0) <> 0
       OR COALESCE(expense.retencion_cuentas_json, '{}'::jsonb) <> '{}'::jsonb
       OR EXISTS (
           SELECT 1 FROM (
               SELECT ev.payload_json->>'coverage_kind' kind
               FROM amex_direct_events ev
               WHERE ev.item_id = item.id AND ev.action = 'expense_account_source_selected'
               ORDER BY ev.created_at DESC, ev.id DESC LIMIT 1
           ) selection WHERE selection.kind IN ('prior', 'settlement')
       )
    THEN
        RAISE EXCEPTION '1218 handoff requires current exclusive Sports bank source'
            USING ERRCODE = '23514';
    END IF;
END $$;

CREATE FUNCTION amex_direct_1218_require_open(item_id uuid, statement_id uuid)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM amex_statement_imports WHERE id = statement_id FOR UPDATE;
    PERFORM pg_advisory_xact_lock(hashtext('samchat:amex:shared-recognition'));
    PERFORM 1 FROM amex_direct_items WHERE id = item_id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM amex_direct_accounting_cuts WHERE import_id = statement_id)
       OR EXISTS (SELECT 1 FROM amex_direct_completion_receipts WHERE import_id = statement_id)
       OR EXISTS (
           SELECT 1 FROM amex_direct_effective_sources i
           WHERE i.id = item_id AND (
               i.accounting_status <> 'pending'
               OR EXISTS (
                   SELECT 1 FROM amex_recognition_consumptions c
                   WHERE c.imported_expense_id = i.imported_expense_id
                      OR c.source_report_expense_id = i.imported_expense_id
               )
               OR EXISTS (
                   SELECT 1 FROM amex_recognition_representations r
                   WHERE r.expense_id = i.imported_expense_id
               )
           )
       )
    THEN
        RAISE EXCEPTION '1218 handoff requires an open unrecognized charge'
            USING ERRCODE = '23514';
    END IF;
END $$;

CREATE FUNCTION amex_direct_1218_handoff_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM amex_direct_1218_require_open(NEW.direct_item_id, NEW.import_id);
    IF NOT EXISTS (SELECT 1 FROM empleados WHERE id = NEW.actor_id AND activo IS TRUE) THEN
        RAISE EXCEPTION '1218 handoff requires an active actor' USING ERRCODE = '23514';
    END IF;
    PERFORM amex_direct_1218_assert_source(NEW);
    RETURN NEW;
END $$;

CREATE TRIGGER ad_1218_handoff_insert
BEFORE INSERT ON amex_direct_1218_handoffs
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_handoff_guard();

CREATE FUNCTION amex_direct_1218_canonical_uuid(fiscal text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN compact ~ '^[0-9A-Fa-f]{32}$' THEN upper(compact::uuid::text) END
    FROM (SELECT translate(regexp_replace(btrim(fiscal), '^urn:uuid:', ''), '{}-', '') AS compact) normalized
$$;

CREATE FUNCTION amex_direct_1218_assert_fiscal(
    handoff amex_direct_1218_handoffs, decision amex_direct_1218_decisions
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    invoice cfdi_reports%ROWTYPE;
    receipt amex_cfdi_status_receipts%ROWTYPE;
    latest amex_cfdi_status_receipts%ROWTYPE;
    sports_rfc text;
    mode text := decision.proof->>'mode';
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

    IF mode <> 'unposted' THEN
        SELECT * INTO original_journal FROM accounting_polizas p
        WHERE p.id::text = decision.proof->>'coi_poliza_id'
          AND p.import_run_id IS NOT NULL AND p.fecha_poliza IS NOT NULL
          AND (p.cfdi_report_id = decision.cfdi_id OR upper(p.cfdi_uuid) = decision.fiscal_uuid)
          AND (p.cfdi_report_id IS NULL OR p.cfdi_report_id = decision.cfdi_id)
          AND (p.cfdi_uuid IS NULL OR upper(p.cfdi_uuid) = decision.fiscal_uuid);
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
       OR mode IS NULL OR mode NOT IN ('unposted', 'supplier_payable', 'already_payable')
       OR (mode = 'unposted') IS DISTINCT FROM (decision.proof->>'coi_poliza_id' IS NULL)
       OR EXISTS (
           SELECT 1 FROM amex_direct_items i
           WHERE i.cfdi_id = invoice.id
              OR amex_direct_1218_canonical_uuid(i.declared_uuid) = decision.fiscal_uuid
       )
       OR (mode = 'unposted' AND (
           EXISTS (SELECT 1 FROM accounting_polizas p
                   WHERE p.cfdi_report_id = invoice.id OR upper(p.cfdi_uuid) = decision.fiscal_uuid)
           OR EXISTS (SELECT 1 FROM expense_reports e
                      WHERE e.estado_gasto = 'activo' AND (e.cfdi_report_id = invoice.id
                         OR amex_direct_1218_canonical_uuid(e.cfdi_uuid_manual) = decision.fiscal_uuid))
           OR EXISTS (SELECT 1 FROM documentos d
                      WHERE d.estado NOT IN ('cancelado', 'rechazado') AND (d.cfdi_report_id = invoice.id
                         OR amex_direct_1218_canonical_uuid(d.cfdi_uuid_manual) = decision.fiscal_uuid))
           OR EXISTS (SELECT 1 FROM aprobaciones a JOIN documentos d ON d.id = a.entidad_id
                      WHERE a.tipo_entidad = 'documento' AND a.accion = 'adjuntar_factura'
                        AND a.comentario = decision.fiscal_uuid AND d.estado IN (
                            'control_presupuestal', 'enviado', 'aprobado', 'en_proceso_pago',
                            'pagado', 'cerrado', 'reembolsado', 'aplicado', 'liquidado'
                        ))
       ))
       OR (mode <> 'unposted' AND (
           original_line.id IS NULL OR original_line.cuenta_contable_id IS NULL
           OR decision.proof->'coi' IS DISTINCT FROM jsonb_build_object(
               'id', original_journal.id::text, 'date', original_journal.fecha_poliza::date::text,
               'type', original_journal.tipo_poliza, 'number', original_journal.numero_poliza,
               'line', original_line.line_no, 'account', original_line.cuenta_codigo,
               'amount', handoff.amount::text
           )
       ))
       OR (mode = 'already_payable' AND (
           plans <> '[]'::jsonb
           OR original_line.cuenta_contable_id IS DISTINCT FROM decision.p1218_payable_account_id
       ))
       OR (mode <> 'already_payable' AND (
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
       OR (mode = 'supplier_payable' AND (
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

CREATE FUNCTION amex_direct_1218_decision_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    handoff amex_direct_1218_handoffs%ROWTYPE;
BEGIN
    SELECT * INTO STRICT handoff FROM amex_direct_1218_handoffs WHERE id = NEW.handoff_id;
    PERFORM amex_direct_1218_require_open(handoff.direct_item_id, handoff.import_id);
    PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || NEW.fiscal_uuid));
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

CREATE TRIGGER ad_1218_decision_insert
BEFORE INSERT ON amex_direct_1218_decisions
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_decision_guard();

-- A new 1218 expense reserves the whole invoice from confirmation. Existing COI
-- modes only refer to or reclassify the prior obligation.
CREATE FUNCTION amex_direct_1218_fiscal_owner_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    report_id uuid;
    manual_uuid text;
    prior_report_id uuid;
    prior_manual_uuid text;
    active boolean := true;
    prior_active boolean := false;
    fiscal text;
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
        END IF;
    END IF;
    IF NOT active OR (prior_active AND (report_id, manual_uuid)
                      IS NOT DISTINCT FROM (prior_report_id, prior_manual_uuid)) THEN
        RETURN NEW;
    END IF;
    manual_uuid := amex_direct_1218_canonical_uuid(manual_uuid);
    -- Lock before reading reservations even when the owner only supplies a UUID.
    FOR fiscal IN
        SELECT canonical FROM (
            SELECT upper(btrim(cfdi_uuid)) AS canonical FROM cfdi_reports WHERE id = report_id
            UNION SELECT manual_uuid
        ) identities WHERE canonical IS NOT NULL AND canonical <> '' ORDER BY canonical
    LOOP
        PERFORM pg_advisory_xact_lock(hashtext('cfdi-evidence:' || fiscal));
        IF EXISTS (SELECT 1 FROM amex_direct_1218_decisions d
                   WHERE d.fiscal_uuid = fiscal AND d.proof->>'mode' = 'unposted') THEN
            RAISE EXCEPTION 'CFDI already reserved in Acreedores 1218' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NEW;
END $$;

CREATE TRIGGER ad_1218_expense_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_report_id, cfdi_uuid_manual, estado_gasto ON expense_reports
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

CREATE TRIGGER ad_1218_document_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_report_id, cfdi_uuid_manual, estado ON documentos
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

CREATE TRIGGER ad_1218_item_fiscal_owner
BEFORE INSERT OR UPDATE OF cfdi_id, declared_uuid ON amex_direct_items
FOR EACH ROW EXECUTE FUNCTION amex_direct_1218_fiscal_owner_guard();

CREATE FUNCTION amex_direct_1218_projection_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    blocked boolean;
BEGIN
    IF TG_TABLE_NAME = 'amex_direct_items' THEN
        blocked := EXISTS (SELECT 1 FROM amex_direct_1218_handoffs WHERE direct_item_id = OLD.id)
            AND (to_jsonb(OLD) - ARRAY['accounting_status','updated_at','source_version','source_hash'])
                IS DISTINCT FROM
                (to_jsonb(NEW) - ARRAY['accounting_status','updated_at','source_version','source_hash']);
    ELSIF TG_TABLE_NAME = 'amex_statement_direct_state' THEN
        blocked := (OLD.context_id, OLD.context_version) IS DISTINCT FROM (NEW.context_id, NEW.context_version)
            AND EXISTS (SELECT 1 FROM amex_direct_1218_handoffs WHERE import_id = OLD.import_id);
    ELSIF TG_TABLE_NAME = 'amex_direct_events' THEN
        blocked := NEW.action = 'expense_account_source_selected'
            AND EXISTS (SELECT 1 FROM amex_direct_1218_handoffs WHERE direct_item_id = NEW.item_id);
    ELSE
        blocked := EXISTS (SELECT 1 FROM amex_direct_1218_handoffs WHERE import_id = NEW.import_id);
    END IF;
    IF blocked THEN
        RAISE EXCEPTION 'Source changes conflict with the pending or sealed 1218 handoff'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;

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

CREATE FUNCTION amex_direct_1218_check_membership(member amex_direct_cut_items)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    handoff amex_direct_1218_handoffs%ROWTYPE;
    decision amex_direct_1218_decisions%ROWTYPE;
BEGIN
    SELECT * INTO handoff FROM amex_direct_1218_handoffs WHERE direct_item_id = member.direct_item_id;
    IF member.coverage_kind <> 'creditor_1218' AND handoff.id IS NULL
       AND NULLIF(member.snapshot_json->'creditor_1218_decision_id', 'null'::jsonb) IS NULL
    THEN
        RETURN;
    END IF;
    SELECT * INTO decision FROM amex_direct_1218_decisions WHERE handoff_id = handoff.id;
    IF member.coverage_kind <> 'creditor_1218'
       OR decision.id IS NULL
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
    FOR member IN SELECT * FROM amex_direct_cut_items WHERE cut_id = cut_uuid AND coverage_kind = 'creditor_1218'
    LOOP
        PERFORM amex_direct_1218_check_membership(member);
        SELECT * INTO STRICT handoff FROM amex_direct_1218_handoffs WHERE direct_item_id = member.direct_item_id;
        SELECT * INTO STRICT decision FROM amex_direct_1218_decisions WHERE handoff_id = handoff.id;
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

-- Extend the current guards only from their proven 20261023 bodies. All other
-- cut coverage, membership, polarity, and accounting rules remain in force.
DO $$
DECLARE
    body text;
    schema_name text := current_schema();
BEGIN
    SELECT p.prosrc INTO body FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = schema_name AND p.proname = 'amex_direct_cut_item_guard' AND p.pronargs = 0;
    IF encode(sha256(convert_to(body, 'UTF8')), 'hex') IS DISTINCT FROM
        '86a7b9a35a4dd4949f5cb4989c3f2d270bf263e40a26374677b41ce3f167057d' THEN
        RAISE EXCEPTION 'Unexpected predecessor for AMEX cut membership guard';
    END IF;
    body := replace(body,
        $old$'new','new_no_cfdi','partner_receivable','settlement','prior','credit_exclusion'$old$,
        $new$'new','new_no_cfdi','partner_receivable','creditor_1218','settlement','prior','credit_exclusion'$new$);
    body := replace(body, 'IF NEW.account_treatment_decision_id IS DISTINCT',
        'IF NEW.coverage_kind <> ''creditor_1218'' AND NEW.account_treatment_decision_id IS DISTINCT');
    body := replace(body, ' RETURN NEW;', ' PERFORM amex_direct_1218_check_membership(NEW);' || chr(10) || ' RETURN NEW;');
    EXECUTE format('CREATE OR REPLACE FUNCTION %I.amex_direct_cut_item_guard() RETURNS trigger LANGUAGE plpgsql AS %L',
        schema_name, body);

    SELECT p.prosrc INTO body FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = schema_name AND p.proname = 'amex_direct_check_cut' AND p.pronargs = 0;
    IF encode(sha256(convert_to(body, 'UTF8')), 'hex') IS DISTINCT FROM
        'e42da74b9cc4fcc5c63bc0c8f801313ccfbbc43b4e7538e3242ae09f0d1cfddc' THEN
        RAISE EXCEPTION 'Unexpected predecessor for AMEX cut seal';
    END IF;
    body := replace(body,
        $old$'new','new_no_cfdi','partner_receivable','settlement'$old$,
        $new$'new','new_no_cfdi','partner_receivable','creditor_1218','settlement'$new$);
    body := replace(body,
        $old$'new','new_no_cfdi','partner_receivable')$old$,
        $new$'new','new_no_cfdi','partner_receivable','creditor_1218')$new$);
    -- Preserve the existing treatment proof check for its original coverage.
    body := replace(body,
        'WHERE ci.cut_id=cut.id AND (' || chr(10) || ' ci.account_treatment_decision_id IS DISTINCT',
        'WHERE ci.cut_id=cut.id AND ci.coverage_kind <> ''creditor_1218'' AND (' || chr(10) || ' ci.account_treatment_decision_id IS DISTINCT');
    body := replace(body,
        $old$coverage_kind IN('new_no_cfdi','partner_receivable')) AND EXISTS($old$,
        $new$coverage_kind IN('new_no_cfdi','partner_receivable','creditor_1218')) AND EXISTS($new$);
    body := replace(body, ' RETURN NULL;' || chr(10) || 'END ',
        ' PERFORM amex_direct_1218_check_cut(cut.id);' || chr(10) || ' RETURN NULL;' || chr(10) || 'END ');
    EXECUTE format('CREATE OR REPLACE FUNCTION %I.amex_direct_check_cut() RETURNS trigger LANGUAGE plpgsql AS %L',
        schema_name, body);
END $$;

COMMIT;
