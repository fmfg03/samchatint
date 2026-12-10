-- Run as schema owner after the canonical payroll and budget schemas exist.
BEGIN;
CREATE TABLE IF NOT EXISTS payroll_coi_imports (
    id uuid PRIMARY KEY,
    employer_id uuid NOT NULL REFERENCES payroll_employers(id),
    period_id uuid NOT NULL REFERENCES payroll_periods(id),
    poliza_id uuid NOT NULL REFERENCES accounting_polizas(id),
    confirmed_by_employee_id uuid NOT NULL REFERENCES empleados(id),
    policy_date date NOT NULL,
    file_sha256 varchar(64) NOT NULL,
    content_sha256 varchar(64) NOT NULL,
    posted_sha256 varchar(64) NOT NULL,
    reference varchar(50) NOT NULL UNIQUE,
    source_folio varchar(50),
    confirmed_description text NOT NULL,
    review_note text NOT NULL,
    debit numeric(18,2) NOT NULL,
    credit numeric(18,2) NOT NULL,
    result_total numeric(18,2) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_payroll_coi_period UNIQUE (employer_id, period_id),
    CONSTRAINT uq_payroll_coi_poliza UNIQUE (poliza_id),
    CONSTRAINT ck_payroll_coi_balanced CHECK (debit > 0 AND debit = credit)
);
CREATE INDEX IF NOT EXISTS ix_payroll_coi_imports_file_sha256
    ON payroll_coi_imports(file_sha256);
CREATE INDEX IF NOT EXISTS ix_payroll_coi_imports_content_sha256
    ON payroll_coi_imports(content_sha256);
CREATE INDEX IF NOT EXISTS ix_payroll_coi_imports_posted_sha256
    ON payroll_coi_imports(posted_sha256);

CREATE TABLE IF NOT EXISTS payroll_coi_budget_applications (
    id uuid PRIMARY KEY,
    batch_id uuid NOT NULL REFERENCES payroll_coi_imports(id),
    accounting_line_id uuid NOT NULL UNIQUE REFERENCES accounting_poliza_lines(id),
    budget_version_id uuid NOT NULL REFERENCES budget_versions(id),
    budget_line_id uuid NOT NULL REFERENCES budget_lines(id),
    budget_concept_id uuid NOT NULL REFERENCES budget_concepts(id),
    applied_by_employee_id uuid NOT NULL REFERENCES empleados(id),
    amount numeric(18,2) NOT NULL CHECK (amount <> 0),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_payroll_coi_budget_applications_batch_id
    ON payroll_coi_budget_applications(batch_id);
COMMIT;
