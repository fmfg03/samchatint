# Supplier advances in third-party requests

Date: 2026-10-08. Evidence level: isolated repository candidate; no deployment,
production migration, data repair or Finance acceptance is claimed.

Runtime: `copa_telmex_dashboard.py`; domain: gastos third-party documents,
authorization, Payment Run, accounting and budget projections; data owner:
existing SQLAlchemy/PostgreSQL document services. No parallel database or
assistant write path is introduced.

Francisco authorized the supplier-advance implementation after reviewing the
workflow corrections. The initial payment and later invoice use separate
linked documents. The paid original request is retained with its operational
reference, support, payment evidence and responsible requester.

## Behavior

1. The requester selects **Anticipo a proveedor** on the existing third-party
   form and enters the expected invoice/comprobación date. Initial PDF is
   supporting evidence rather than fiscal intake. Initial XML/shared-CFDI
   capture is disallowed; fiscal invoices enter through the later controlled
   comprobación action.
2. The advance goes directly to the existing authorization route, then Payment
   Run. Approval and operational cutoff do not create a bank journal. Accounting
   payment confirmation posts 1215-001-001 against configured Santander
   1120-001-001, without creating a non-deductible expense.
3. The original remains `pagado`; its operational label and detail show
   **Pendiente de comprobar**, available/reserved/applied balances and history.
   Support uploads remain enabled. The owner uses **Comprobar anticipo** to
   attach a full stamped invoice XML and optional PDF.
4. Each invoice becomes one linked SOLICITUD in `control_presupuestal`. Its
   invoice total, advance allocation and remaining bank payable are separate
   persisted amounts. The issuer must match the active provider RFC; currency
   must match; the recipient must be an active configured RFC. A full invoice
   cannot be shared across requests. This checks uploaded evidence and existing
   duplicate reservations; it does not claim live SAT cancellation verification.
5. Budget assignment uses the full fiscal base before taxes, not the cash
   remainder. Final approval uses existing authorization checks and the existing
   canonical tax/account preview. The full invoice accrual and advance
   application are atomic, with a single full-invoice expense. Liability is
   2120-002-099. Missing accounts or inconsistent fiscal amounts block approval.
   **Recognition is at final approval**, preserving the existing third-party
   accounting hook, rather than at budget assignment. Rejected invoices therefore
   cannot leave an unapproved expense accrual.
6. A zero remainder closes the child as `cerrado`, without a bank transfer or
   payment timestamp. A positive remainder remains approved for Payment Run;
   confirmation posts only that remainder against the liability. The original
   advance is never paid again.
7. Partial/multiple invoices reserve the remaining advance under a parent row
   lock. Rejected/cancelled unapproved invoice children release reservations.
   A smaller invoice applies only its total, leaving the excess open. The system
   does not invent a supplier refund or silently move surplus to another request.

## Invariants

- Initial advance, invoice recognition, advance application and remainder payment
  have separate deterministic event identities and balanced journals.
- Duplicate browser submission keys return the same invoice child. Existing CFDI
  reservations are reused. PostgreSQL enforces unique active invoice/event keys,
  party identity, amount equality, a paid-parent prerequisite, allocation caps
  and immutable paid/approved evidence.
- Paid originals and approved invoice children cannot be reset, edited or
  deleted to undo accounting. Substitution/cancellation after approval requires
  a separately authorized accounting reversal; no reversal bypass is added.
- No generated expense is treated as payment evidence. A positive-remainder
  expense exists from invoice approval, while `gasto_generado_id` is populated
  only at payment confirmation; zero-remainder children close without payment.
- Same-currency allocation only. Conversion and cross-entity allocation are not
  added. This is not the planned three-company installation split.

## Fiscal scope and Finance validation

This change implements the operational advance and full-invoice settlement.
It reuses configured invoice tax mappings and does not automate the SAT fiscal
advance procedure, related advance/egreso CFDIs, or payment-complement issuance.
Contabilidad must verify those documents and the IVA/retention account treatment
for its actual transaction before go-live. Configured RFC acceptance does not
claim multi-company accounting segregation. A supplier refund, transfer of
surplus to another advance, and post-approval CFDI substitution retain explicit
manual/accounting ownership.

## Migration and rollout

Owner-run migration: `database/migrations/20261008_supplier_advances.sql`.
Apply after a backup and before deploying application code; the ORM expects the
new columns. No startup/runtime DDL is introduced. The migration is idempotent.

For rollback, restore the previous application release while retaining additive
columns, constraints and financial records. Do not drop this schema or delete
advance/invoice/journal rows once business records exist. No historical records
are reclassified or backfilled.

Before promotion verify the exact commit, release guards, health/readiness and
the authenticated UAT cases below. Migration authority, deployment and UAT are
separate from this implementation request.

## Validation

Focused Python tests cover initial web capture/submission, authorization/payment
ownership, equal/higher/lower invoices, multiple invoices and reservation release,
duplicate submissions/UUIDs, altered fiscal totals, missing configuration,
retention journals, zero-transfer closure, full-invoice expense creation and
budget SQL/Python parity. SQLite is used for isolated persistence/journals and
its advisory-lock functions are explicit no-op test stubs; these tests do not
claim real PostgreSQL concurrency verification.

`tests/integration/supplier_advance_migration.mjs` executes the owner migration
on isolated PostgreSQL/WASM, including rerun, payment evidence, identity,
overallocation, protected amounts/CFDI links, rejection release, prohibited
reopening/deletion, unique posting and ordinary-request compatibility. It does
not connect to production.

Local checks: runtime packaging, registration operational surface, accepted
regressions, PR policy contract, compilation and diff hygiene. Repository-wide
CI remains separate from the focused local suite.

## Finance UAT

| Case | Expected evidence |
| --- | --- |
| Initial advance | Direct approval, bank proof, 1215 debit/1120 credit, no expense |
| Equal invoice | Full budget classification and accrual; advance cleared; no bank payment |
| Higher invoice | Full fiscal expense/taxes; original advance applied; only difference scheduled/paid |
| Smaller invoice | Original excess stays visible and open; no automatic refund |
| Multiple invoices | Each linked invoice applied once; no allocation above original paid amount |
| Retentions/IVA | Existing configured tax preview validated against actual CFDI and payment evidence |
| Retry/rejection | No duplicate document/poliza; unapproved rejected reservation released |
| Evidence edits | Paid original and approved invoice reject unauthorized mutation |
| Reports/COI | Source/reference/approver/payment proof/journals and relevant exports agree |

Canon unchanged: the existing protected canons remain the integrity baseline;
this candidate preserves canonical ownership, human authority, idempotency,
source traceability and the operational-cutoff/payment-evidence distinction.
This dated feature specification records the additional behavior without
rewriting production/deployment/acceptance claims. No canon amendment is authored
or approved silently.


PR review corrections (2026-10-08): supplier advances are MXN only; creation, edits, invoice approval and bank postings fail closed without verified FX conversion. Supplier flags select supplier-transfer authorization thresholds independently of optional invoice number, urgency or free-form text. Invoice expenses are explicitly excluded from generic transfer COI exports because that path cannot represent the separate accrual/application/payment journals; those accounting events remain persisted, and a dedicated combined export is not included. One PDF upload creates one supporting attachment. New invoice submissions schedule the canonical Budget Control notification only after commit; browser replays do not schedule another notification.


## Cent precision correction — 2026-11-03

Story and technical specification approved in this session. Implementation is
an isolated repository candidate, not a production migration or Finance UAT.
See `docs/sprints/anticipo-proveedores-precision-001-spec.md`.

Apply `database/migrations/20261103_supplier_advance_cent_precision.sql` after
`20261008_supplier_advances.sql`. The new transaction replaces only the guard
function: its paid-balance cap uses `round(parent.monto_solicitado, 2)`, matching
Python `money()`/ROUND_HALF_UP for positive MXN amounts. No historical amounts,
documents or journals are rewritten. Parent locking, active reservations,
identity, confirmed-payment and evidence protections remain unchanged.

Before any separately authorized production activation, inspect the current
function/schema, preserve its exact definition and validate a database backup.
Apply through the owner and verify the definition and the incident comparison
with READ ONLY queries. Restore the saved prior function transactionally if
rollback is required; that restores the precision defect and does not undo any
legitimate new invoice document. Do not remove or rewrite those documents.

The regression suite reproduces the previous trigger failure for the exact raw
incident amount, then applies the new migration twice and verifies full and
partial applications, residues on both sides of a cent, rejection of a real
0.01 excess, and preservation of the original stored amount. The original SQL
protection tests run against the corrected function. Four new Python cases
verify cent balances/allocation directly without SQLite erasing the residue.

Validation on an isolated checkout: 43 pytest cases passed. The SQL suite passed
on disposable native PostgreSQL 16 using the existing PGlite-compatible test
interface and a temporary local adapter; no production connection was used.
Black, JavaScript syntax and diff hygiene passed. Full-file isort and flake8
still report pre-existing issues; see the specification closeout for attribution
and exact commands. Runtime source, API and dependencies are unchanged.

Canon unchanged: this precision correction preserves the canonical write owner,
financial limit and authority boundaries; it aligns the SQL comparison with the
existing monetary precision rather than creating a new financial workflow.


## Supplier audit action compatibility — 2026-11-03

Candidate ANTICIPO-PROVEEDORES-AUDITORIA-002 addresses Error ID 88aed23f94c2.
After the cent comparison was corrected, the real submission reached commit
and failed because the owner-managed `aprobaciones_accion_check` did not admit
`comprobar_anticipo_proveedor`, already emitted by the canonical service.
ORM-only SQLite fixtures did not install this CHECK.

Owner migration: `database/migrations/20261103_supplier_advance_audit_action.sql`,
after the 20261010 audit-action and 20261103 cent-precision migrations. The
migration accepts exactly the verified 25-action CHECK or its 26-action migrated
form for text/varchar columns. Missing, nonvalidated or unexpected definitions
abort before replacement. A table lock and transaction protect replacement;
all existing actions and rows remain supported. No runtime/source, startup DDL,
financial rule, permission or historical audit repair is introduced.

The new native PostgreSQL suite runs `submit_supplier_invoice`, the route handler
and actual commit with real audit/advance CHECKs and fiscal persistence. Independent
sessions verify document plus audit, replay, complete rollback and reuse of the
same CFDI after rollback. The legacy schema guard is exercised after migration
and leaves the constraint OID unchanged. Unknown actions remain rejected.
Authorization-route preparation/Telegram and fixture attachment-column discovery
are explicit doubles; no audit write, commit, constraint or fiscal parser is
mocked. This is technical acceptance, not authenticated Finance UAT.

Validation: 20 native PostgreSQL cases plus 43 existing Python cases passed;
the SQL migration/precision suite and scoped formatting/lint/release gates pass.
The approved specification carries exact commands, limitations and rollback.
This is an isolated candidate; this extension has not been applied in production.

Before separately authorized activation, preserve a validated database backup,
exact CHECK definition and row snapshots; apply as owner with bounded locks and
verify metadata/history and the existing precision correction afterward. A pure
SQL activation is sufficient for the already-served event. If the new event has
been recorded, rollback must not delete it or restore a CHECK that invalidates
it: retain the additive schema and use a separately reviewed forward correction.

Canon unchanged: compatibility for an already-emitted canonical audit event,
with existing authority, atomicity and financial meaning preserved.

## Supplier invoice budget assignment — 2026-11-30

Juan Pablo López Romero receives the budget task for invoices linked to a
paid supplier advance. The single and bulk assignment routes require his
active employee account and record the real actor. Budget uses the full
invoice fiscal base. At zero payable balance, budget assignment recognizes
the invoice and applies the advance in the same transaction. The invoice
closes without a payment date or a further approval request. A smaller
invoice leaves the unused advance balance open.

A positive payable balance follows the configured approval route after
budget assignment. For Operations this goes to Odilón when his position
owns the route. Payment Run uses the approved remainder, with the full
invoice recognized by the existing accounting service. This applies to
linked invoice documents awaiting budget assignment at the time of use.

Canon unchanged. The change uses the existing supplier invoice accounting
owner, audit action, payment evidence and approval policy for payable
amounts. The canonical documents describe those broader boundaries. The
new decision at budget assignment is documented here.
