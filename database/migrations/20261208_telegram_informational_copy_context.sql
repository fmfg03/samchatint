-- Owner-run. Activate in the application only after the runtime role can read
-- and insert these references. Rolling back application code needs no DDL.
BEGIN;

CREATE TABLE IF NOT EXISTS telegram_informational_copy_context (
    outbox_id uuid PRIMARY KEY REFERENCES telegram_notification_outbox(id) ON DELETE CASCADE,
    family varchar(40) NOT NULL,
    object_id uuid NOT NULL,
    occurred_at timestamptz NOT NULL,
    period_start date,
    CHECK (
        (family = 'amex_reconciliation' AND period_start IS NOT NULL
            AND EXTRACT(DAY FROM period_start) = 1)
        OR (family IN ('workflow_send_approver', 'solicitud_paid_requester',
                       'solicitud_paid_approver', 'finance_pending_payment',
                       'finance_odilon_approve') AND period_start IS NULL)
    )
);

REVOKE ALL ON telegram_informational_copy_context FROM PUBLIC;

COMMIT;
