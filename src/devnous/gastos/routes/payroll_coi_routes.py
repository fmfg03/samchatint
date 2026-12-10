"""Finance workspace for reviewing and confirming payroll COI files."""

import hashlib
import os
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from html import escape
from typing import Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.datastructures import FormData, UploadFile

from samchat.budgets import payroll_coi as budgeting

from ..models import Empleado, PayrollPeriod
from ..services import payroll_coi_service as accounting
from ..services.payroll_coi_identity import sha256_json
from ..services.payroll_coi_workbook import MAX_FILE_BYTES, MAX_MOVEMENTS
from .dependencies import require_admin_finanzas

_PATH = "/admin/nomina/polizas-coi"
_PRIVATE = {"Cache-Control": "private, no-store"}
_CSRF_KEY = "payroll_coi_csrf"
_MAX_FORM_FIELDS = MAX_MOVEMENTS + 10
_MAX_MULTIPART_BYTES = MAX_FILE_BYTES + 2 * 1024 * 1024
_TOKEN_AGE_SECONDS = 1800


def _html(value: Any) -> str:
    return escape(str(value), quote=True)


def _money(amount: Any) -> str:
    return f"{amount:,.2f} MXN"


def _input(name: str, value: Any) -> str:
    return f'<input type="hidden" name="{_html(name)}" value="{_html(value)}">'


def _csrf_token(request: Request) -> str:
    return cast(str, request.session.setdefault(_CSRF_KEY, secrets.token_urlsafe(32)))


def _require_csrf(request: Request, form: FormData) -> str:
    submitted = form.get("csrf_token")
    expected = request.session.get(_CSRF_KEY, "")
    if (
        not isinstance(submitted, str)
        or not submitted.isascii()
        or not expected
        or not secrets.compare_digest(expected, submitted)
    ):
        raise HTTPException(403, "Formulario inválido. Abre otra vez Pólizas COI.")
    return submitted


def _signer() -> URLSafeTimedSerializer:
    secret = (os.getenv("SESSION_SECRET_KEY") or "").strip()
    if not secret:
        raise HTTPException(503, "La carga de pólizas COI no está configurada.")
    return URLSafeTimedSerializer(secret, salt="samchat-payroll-coi-preview-v1")


def _intent(
    *, actor: Empleado, csrf: str, stage: str, scope: list[str]
) -> dict[str, Any]:
    return {
        "actor": str(actor.id),
        "session": hashlib.sha256(csrf.encode()).hexdigest(),
        "stage": stage,
        "scope": scope,
    }


def _verified_digest(form: FormData, intent: dict[str, Any]) -> str:
    token = form.get("preview_token")
    if not isinstance(token, str) or len(token) > 4000:
        raise HTTPException(409, "Vista previa inválida. Prepara otra revisión.")
    try:
        claim = _signer().loads(token, max_age=_TOKEN_AGE_SECONDS)
    except BadSignature:
        raise HTTPException(
            409, "Vista previa inválida o vencida. Prepara otra revisión."
        ) from None
    if not isinstance(claim, dict):
        raise HTTPException(409, "Vista previa inválida. Prepara otra revisión.")
    digest = claim.pop("digest", None)
    if claim != intent or not isinstance(digest, str) or not digest:
        raise HTTPException(409, "La vista previa no corresponde a esta selección.")
    return digest


def _required(form: FormData, key: str) -> str:
    value = form.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Completa la empresa, la quincena y la fecha contable.")
    return value.strip()


def _corrections(form: FormData) -> dict[int, str]:
    result = {}
    seen = set()
    for name, value in form.multi_items():
        if not name.startswith("cuenta_"):
            continue
        row_text = name.removeprefix("cuenta_")
        if not row_text.isascii() or not row_text.isdecimal() or len(row_text) > 7:
            raise ValueError("El renglón de la cuenta corregida es inválido.")
        row = int(row_text)
        if row < 1 or row in seen or not isinstance(value, str) or len(value) > 100:
            raise ValueError("La corrección de cuenta es inválida.")
        seen.add(row)
        if value.strip():
            result[row] = value.strip()
    return result


@dataclass(frozen=True)
class _AccountingForm:
    employer_id: UUID
    period_id: UUID
    policy_date: date
    corrections: dict[int, str]
    review_note: str

    @classmethod
    def from_request_form(cls, form: FormData):
        note = form.get("review_note", "")
        if not isinstance(note, str) or len(note) > 1000:
            raise ValueError(
                "El motivo de revisión puede tener hasta 1,000 caracteres."
            )
        return cls(
            employer_id=UUID(_required(form, "employer_id")),
            period_id=UUID(_required(form, "period_id")),
            policy_date=date.fromisoformat(_required(form, "policy_date")),
            corrections=_corrections(form),
            review_note=note.strip(),
        )

    def scope(self, contents: bytes) -> list[str]:
        return [
            str(self.employer_id),
            str(self.period_id),
            self.policy_date.isoformat(),
            hashlib.sha256(contents).hexdigest(),
            sha256_json({"corrections": self.corrections, "note": self.review_note}),
        ]

    def values(self, contents: bytes) -> dict[str, Any]:
        return {
            "employer_id": self.employer_id,
            "period_id": self.period_id,
            "policy_date": self.policy_date,
            "contents": contents,
            "corrections": self.corrections,
            "review_note": self.review_note,
        }

    def hidden_context(self) -> str:
        return (
            _input("employer_id", self.employer_id)
            + _input("period_id", self.period_id)
            + _input("policy_date", self.policy_date.isoformat())
        )


def _require_request_size(request: Request) -> None:
    length = request.headers.get("content-length")
    if length and length.isdecimal() and int(length) > _MAX_MULTIPART_BYTES:
        raise HTTPException(413, "El archivo supera el límite de 10 MiB.")


async def _workbook_bytes(form: FormData) -> bytes:
    file = form.get("file")
    if (
        not isinstance(file, UploadFile)
        or not file.filename
        or not file.filename.lower().endswith(".xlsx")
    ):
        raise ValueError("Selecciona un archivo de póliza .xlsx.")
    data = await file.read(MAX_FILE_BYTES + 1)
    if not data:
        raise ValueError("El archivo está vacío.")
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, "El archivo supera el límite de 10 MiB.")
    return data


def _targets(form: FormData) -> dict[UUID, UUID]:
    result = {}
    seen = set()
    for name, value in form.multi_items():
        if not name.startswith("partida_"):
            continue
        line_id = UUID(name.removeprefix("partida_"))
        if line_id in seen or not isinstance(value, str):
            raise ValueError("Selecciona una sola partida por renglón.")
        seen.add(line_id)
        if value.strip():
            result[line_id] = UUID(value.strip())
    if not result:
        raise ValueError("Selecciona al menos una partida para revisar.")
    return result


def _budget_scope(batch_id: UUID, targets: dict[UUID, UUID]) -> list[str]:
    return [
        str(batch_id),
        sha256_json({str(line): str(target) for line, target in targets.items()}),
    ]


def _notice(messages: tuple[str, ...], *, alert: bool = False) -> str:
    if not messages:
        return ""
    items = "".join(f"<li>{_html(message)}</li>" for message in messages)
    kind = "error" if alert else "notice"
    return f'<div class="{kind}" role="alert"><ul>{items}</ul></div>'


def _table(headers: tuple[str, ...], rows: str) -> str:
    labels = "".join(f'<th scope="col">{_html(label)}</th>' for label in headers)
    return (
        '<div class="table-wrap"><table>'
        f"<thead><tr>{labels}</tr></thead><tbody>{rows}</tbody></table></div>"
    )


def _cells(values: tuple[Any, ...]) -> str:
    return "".join(f"<td>{_html(value)}</td>" for value in values)


def _accounting_totals(debit: Any, credit: Any, results: Any) -> str:
    return (
        f'<dl class="totals"><div><dt>Debe</dt><dd>{_money(debit)}</dd></div>'
        f"<div><dt>Haber</dt><dd>{_money(credit)}</dd></div>"
        f"<div><dt>Resultado candidato a presupuesto</dt>"
        f"<dd>{_money(results)}</dd></div></dl>"
    )


def _accounting_preview_body(
    plan: Any,
    data: _AccountingForm,
    *,
    csrf: str,
    intent: dict[str, Any],
    can_confirm: bool,
) -> str:
    rows = []
    for row in plan.rows:
        source = row.line
        row_no = source.row_number
        previous = data.corrections.get(row_no, "")
        cells = _cells(
            (
                row_no,
                source.concept,
                source.account_code,
                " · ".join(filter(None, (row.destination_code, row.destination_name)))
                or "Pendiente",
                _money(source.debit),
                _money(source.credit),
            )
        )
        rows.append(
            f'<tr>{cells}<td><input name="cuenta_{row_no}" value="{_html(previous)}"'
            f' maxlength="100" aria-label="Cuenta corregida para el renglón {row_no}">'
            "</td></tr>"
        )
    table = _table(
        (
            "Renglón",
            "Concepto",
            "Origen",
            "Destino",
            "Debe",
            "Haber",
            "Corregir cuenta",
        ),
        "".join(rows),
    )
    hidden = _input("csrf_token", csrf) + data.hidden_context()
    file_field = (
        "<label>Vuelve a seleccionar el mismo Excel "
        '<input type="file" name="file" accept=".xlsx" required></label>'
    )
    stage = ""
    if not plan.blockers and plan.action == "replay" and plan.existing_id:
        stage = (
            f"<section><p>Ya existe una póliza para esta quincena. "
            f'<a href="{_PATH}/{_html(plan.existing_id)}">Consultar recibo</a>'
            "</p></section>"
        )
    elif not plan.blockers and plan.action == "create":
        if can_confirm:
            token = _signer().dumps({**intent, "digest": plan.digest})
            corrections = "".join(
                _input(f"cuenta_{row}", code) for row, code in data.corrections.items()
            )
            stage = f"""<section><h2>Confirmación contable</h2>
            <form method="post" action="{_PATH}/confirmar"
                  enctype="multipart/form-data">
              {hidden}{corrections}{_input("review_note", data.review_note)}
              {_input("preview_token", token)}{file_field}
              <label><input type="checkbox" name="confirmed" value="true" required>
              Confirmo la clasificación y la generación de la póliza.</label>
              <button>Confirmar y generar póliza</button>
            </form></section>"""
        else:
            stage = (
                "<section><p>Contabilidad puede revisar y confirmar la póliza "
                "con este Excel desde su propia sesión.</p></section>"
            )
    declared = plan.declared_count if plan.declared_count is not None else "Sin dato"
    return f"""<section><h2>Vista previa contable</h2>
    <p>{_html(plan.employer.legal_name)} · {_html(plan.period.start_date)}
    a {_html(plan.period.end_date)}</p>
    <p>{_html(plan.description)} · Fecha contable {_html(data.policy_date)}
    · Folio de origen {_html(plan.source_folio or "Sin folio")}</p>
    <p>Renglones leídos {len(plan.rows)} · Partidas declaradas {_html(declared)}</p>
    {_accounting_totals(plan.debit, plan.credit, plan.result_total)}
    {_notice(plan.blockers, alert=True)}{_notice(plan.warnings)}
    <form method="post" action="{_PATH}/preview" enctype="multipart/form-data">
      {hidden}{table}
      <label>Motivo y resolución de observaciones
      <textarea name="review_note" rows="3" maxlength="1000"
        aria-describedby="payroll-coi-review-help">{_html(data.review_note)}</textarea></label>
      <p id="payroll-coi-review-help">Si la cabecera difiere, escribe el número de
      renglones leídos. Corrige la cuenta de los renglones observados o documenta
      su resolución indicando el número de renglón.</p>
      {file_field}
      <button>Volver a revisar</button>
    </form></section>{stage}"""


def _batch_body(batch: Any) -> str:
    totals = _accounting_totals(batch.debit, batch.credit, batch.result_total)
    review = (
        f"<p>Resolución de observaciones: {_html(batch.review_note)}</p>"
        if batch.review_note
        else ""
    )
    rows = "".join(
        "<tr>"
        + _cells(
            (
                row.row_number,
                row.concept,
                row.source_code,
                row.destination_code,
                _money(row.debit),
                _money(row.credit),
                "Candidato a presupuesto" if row.is_result else "En póliza",
            )
        )
        + "</tr>"
        for row in batch.lines
    )
    table = _table(
        ("Renglón", "Concepto", "Origen", "Destino", "Debe", "Haber", "Tipo"),
        rows,
    )
    return f"""<section><h2>Recibo de póliza</h2>
    <p><strong>{_html(batch.reference)}</strong> · {_html(batch.company_name)}
    · {_html(batch.period_label)} · {_html(batch.policy_date)}</p>
    <p>{_html(batch.description)} · Folio de origen
    {_html(batch.source_folio or "Sin folio")}</p>
    {review}<a class="button" href="{_PATH}/{batch.id}/coi.xlsx">Descargar Excel COI</a>
    {totals}<details><summary>Movimientos contables ({len(batch.lines)})</summary>
    {table}</details></section>"""


def _target_options(line: Mapping[str, Any], choices: list[Mapping[str, Any]]) -> str:
    suggestion = line["suggested_budget_line_id"]
    options = ['<option value="">Pendiente de partida</option>']
    for option in choices:
        if option["account_code"] and option["account_code"] != line["account_code"]:
            continue
        option_id = str(option["id"])
        selected = " selected" if option_id == str(suggestion) else ""
        label = " / ".join(
            str(option[key]) for key in ("project", "phase", "label") if option[key]
        )
        options.append(
            f'<option value="{_html(option_id)}"{selected}>{_html(label)}</option>'
        )
    return "".join(options)


def _budget_options_body(batch_id: UUID, data: Mapping[str, Any], csrf: str) -> str:
    if not data["lines"]:
        return (
            "<section><h2>Presupuestos</h2>"
            "<p>Sin movimientos de resultados.</p></section>"
        )
    choices = data["options"]
    labels = {str(item["id"]): item["label"] for item in choices}
    rows = []
    pending = 0
    for line in data["lines"]:
        applied = line["applied_budget_line_id"]
        cells = _cells(
            (
                line["row_number"],
                line["concept"],
                line["account_code"],
                _money(line["amount"]),
            )
        )
        if applied:
            label = labels.get(str(applied), "Partida aplicada")
            receipt = _html(line["application_id"])
            field = f"{_html(label)} · Recibo {receipt}"
        else:
            pending += 1
            name = f"partida_{line['accounting_line_id']}"
            options = _target_options(line, choices)
            field = (
                f'<select name="{_html(name)}" aria-label="Partida para el renglón '
                f'{_html(line["row_number"])}">{options}</select>'
            )
        rows.append(f"<tr>{cells}<td>{field}</td></tr>")
    table = _table(
        ("Renglón", "Concepto", "Cuenta", "Importe", "Partida"), "".join(rows)
    )
    review = (
        "<button>Revisar impacto presupuestal</button>" if pending and choices else ""
    )
    status = (
        f"<p>{pending} renglones pendientes de aplicación.</p>"
        if choices or not pending
        else "<p>No hay partidas autorizadas para esta póliza.</p>"
    )
    applied_total = sum(
        item["amount"] for item in data["lines"] if item["applied_budget_line_id"]
    )
    pending_total = sum(
        item["amount"] for item in data["lines"] if not item["applied_budget_line_id"]
    )
    return f"""<section><h2>Presupuestos</h2>{status}
    <p>Importe aplicado {_money(applied_total)} ·
    Importe pendiente {_money(pending_total)}</p>
    <form method="post" action="{_PATH}/{batch_id}/presupuesto/preview">
    {_input("csrf_token", csrf)}{table}{review}</form></section>"""


def _budget_result_body(
    batch_id: UUID,
    data: Mapping[str, Any],
    *,
    confirmation: str = "",
) -> str:
    rows = "".join(
        "<tr>"
        + _cells(
            (
                item["project"],
                item["phase"] or "—",
                item["label"],
                item["account_code"],
                _money(item["amount"]),
                item["application_id"] or "Por aplicar",
            )
        )
        + "</tr>"
        for item in data["rows"]
    )
    table = _table(("Proyecto", "Fase", "Partida", "Cuenta", "Importe", "Recibo"), rows)
    impact_rows = "".join(
        "<tr>"
        + _cells(
            (
                item["project"],
                item["label"],
                _money(item["current_real"]),
                _money(item["addition"]),
                _money(item["projected_real"]),
            )
        )
        + "</tr>"
        for item in data["impact"]
    )
    impact = (
        _table(
            ("Proyecto", "Partida", "Real actual", "Cambio", "Real proyectado"),
            impact_rows,
        )
        if impact_rows
        else ""
    )
    title = "Vista previa presupuestal" if confirmation else "Recibo presupuestal"
    return f"""<section><h2>{title}</h2><p>Importe seleccionado
    {_money(data["selected_total"])} · Importe aplicado {_money(data["applied_total"])}
    · Importe pendiente {_money(data["pending_total"])}</p>{impact}{table}
    {confirmation}<p><a href="{_PATH}/{batch_id}">Volver a la póliza</a></p>
    </section>"""


async def _budget_transaction(
    auth_session: AsyncSession,
    operation: Callable[..., Any],
    *,
    read_only: bool,
    **kwargs: Any,
):
    bind = auth_session.bind
    if not isinstance(bind, AsyncEngine):
        raise RuntimeError("Se requiere el engine canónico de Gastos.")
    try:
        async with AsyncSession(bind=bind, expire_on_commit=False) as session:
            async with session.begin():
                condition = " READ ONLY" if read_only else ""
                await session.execute(
                    text(f"SET TRANSACTION ISOLATION LEVEL SERIALIZABLE{condition}")
                )
                await session.execute(text("SET LOCAL lock_timeout='5s'"))
                await session.execute(text("SET LOCAL statement_timeout='120s'"))
                return await operation(session, **kwargs)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) in {"40001", "40P01", "55P03", "57014"}:
            raise ValueError(
                "El contexto presupuestal cambió. Prepara otra vista previa."
            ) from None
        raise


async def _stage_available(
    session: AsyncSession, *, actor: Empleado, stage: str, employer_id: UUID
) -> bool:
    try:
        await accounting.require_payroll_coi_actor(
            session, actor=actor, action=stage, employer_id=employer_id
        )
    except PermissionError:
        return False
    return True


def register_payroll_coi_routes(
    router: APIRouter,
    *,
    get_session: Callable[..., Any],
    render_navigation: Callable[[Empleado], str],
    render_subnavigation: Callable[[str], str],
) -> None:
    def page(actor: Empleado, body: str, *, status_code: int = 200) -> HTMLResponse:
        html = f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Pólizas COI de nómina</title><style>
        body {{font: 15px Arial,sans-serif; margin:0;
          background:#f6f8fb; color:#15223c}}
        main {{max-width:1480px; margin:auto; padding:24px}}
        section {{background:white; border:1px solid #dbe2ea; border-radius:12px;
          padding:20px; margin:16px 0}}
        h1,h2 {{margin-top:0}} label {{display:block; margin:12px 0}}
        input,select,textarea {{max-width:100%; padding:8px; border:1px solid #aebaca;
          border-radius:6px; font:inherit; box-sizing:border-box}}
        textarea {{display:block; width:min(100%,36rem); margin-top:6px}}
        button,.button {{padding:10px 14px; border:0; border-radius:8px; color:white;
          background:#0f665f; font:inherit; font-weight:700; cursor:pointer;
          text-decoration:none; display:inline-block}}
        .table-wrap {{overflow:auto}} table {{width:100%; border-collapse:collapse}}
        th,td {{padding:9px; text-align:left; border-bottom:1px solid #e1e7ef}}
        th {{background:#f3f6f9; white-space:nowrap}} td select {{max-width:24rem}}
        td input {{max-width:124px}} summary {{cursor:pointer}}
        .totals {{display:flex; flex-wrap:wrap; gap:12px 28px}} dd {{margin:4px 0;
          font-weight:700; font-variant-numeric:tabular-nums}}
        .notice,.error {{padding:3px 14px; border-radius:8px}}
        .notice {{background:#fff5da; color:#684307}}
        .error {{background:#feecec; color:#811818}}
        </style></head><body><main>{render_navigation(actor)}
        {render_subnavigation("polizas-coi")}
        <h1>Pólizas COI de nómina</h1>{body}
        <p><a href="{_PATH}">Inicio de Pólizas COI</a></p></main></body></html>"""
        return HTMLResponse(html, status_code=status_code, headers=_PRIVATE)

    def form_error(actor: Empleado, exc: ValueError, status: int) -> HTMLResponse:
        return page(actor, _notice((str(exc),), alert=True), status_code=status)

    @router.get("/admin/nomina/polizas-coi", response_class=HTMLResponse)
    async def payroll_coi_home(
        request: Request,
        session: AsyncSession = Depends(get_session),
        actor: Empleado = require_admin_finanzas(),
    ):
        try:
            employer = await accounting.configured_employer(session, actor=actor)
            if employer is None:
                return page(
                    actor,
                    "<section>El piloto de Pólizas COI no está habilitado.</section>",
                )
            recent = await accounting.list_recent_batches(session, actor=actor)
        except PermissionError:
            raise HTTPException(
                403, "Sin acceso a las pólizas COI de nómina."
            ) from None
        entries = "".join(
            f'<li><a href="{_PATH}/{item.id}">{_html(item.reference)}</a>'
            f" · {_html(item.policy_date)}</li>"
            for item in recent
        )
        history = entries or "<li>Sin pólizas confirmadas.</li>"
        history_panel = (
            f"<section><h2>Pólizas recientes</h2><ul>{history}</ul></section>"
        )
        if not await _stage_available(
            session, actor=actor, stage="preview", employer_id=cast(UUID, employer.id)
        ):
            return page(actor, history_panel)
        periods = (
            await session.scalars(
                select(PayrollPeriod)
                .where(
                    PayrollPeriod.period_type == "biweekly",
                    PayrollPeriod.status.in_(accounting.OPEN_PAYROLL_STATUSES),
                )
                .order_by(PayrollPeriod.start_date.desc())
            )
        ).all()
        choices = "".join(
            f'<option value="{period.id}">{_html(period.start_date)} a '
            f"{_html(period.end_date)}</option>"
            for period in periods
        )
        return page(
            actor,
            f"""<section><h2>Cargar Excel de Contabilidad</h2>
            <form method="post" action="{_PATH}/preview" enctype="multipart/form-data">
              {_input("csrf_token", _csrf_token(request))}
              <label>Empresa <select name="employer_id" required>
              <option value="{employer.id}">{_html(employer.legal_name)}</option>
              </select></label>
              <label>Quincena <select name="period_id" required>
              <option value="">Selecciona un periodo</option>{choices}</select></label>
              <label>Fecha contable
              <input type="date" name="policy_date" required></label>
              <label>Archivo Excel (máximo 10 MiB)
              <input type="file" name="file" accept=".xlsx" required></label>
              <button>Revisar póliza</button>
            </form></section>{history_panel}""",
        )

    @router.post("/admin/nomina/polizas-coi/preview", response_class=HTMLResponse)
    async def payroll_coi_accounting_preview(
        request: Request,
        session: AsyncSession = Depends(get_session),
        actor: Empleado = require_admin_finanzas(),
    ):
        _require_request_size(request)
        try:
            async with request.form(max_files=1, max_fields=_MAX_FORM_FIELDS) as form:
                csrf = _require_csrf(request, form)
                data = _AccountingForm.from_request_form(form)
                contents = await _workbook_bytes(form)
            plan = await accounting.preview_accounting(
                session, actor=actor, **data.values(contents)
            )
        except PermissionError:
            raise HTTPException(403, "Sin permiso para revisar la póliza.") from None
        except ValueError as exc:
            return form_error(actor, exc, 422)
        intent = _intent(
            actor=actor, csrf=csrf, stage="accounting", scope=data.scope(contents)
        )
        can_confirm = (
            plan.action == "create"
            and not plan.blockers
            and await _stage_available(
                session, actor=actor, stage="accounting", employer_id=data.employer_id
            )
        )
        return page(
            actor,
            _accounting_preview_body(
                plan, data, csrf=csrf, intent=intent, can_confirm=can_confirm
            ),
            status_code=422 if plan.blockers else 200,
        )

    @router.post("/admin/nomina/polizas-coi/confirmar")
    async def payroll_coi_accounting_confirm(
        request: Request,
        session: AsyncSession = Depends(get_session),
        actor: Empleado = require_admin_finanzas(),
    ):
        _require_request_size(request)
        try:
            async with request.form(max_files=1, max_fields=_MAX_FORM_FIELDS) as form:
                csrf = _require_csrf(request, form)
                if form.get("confirmed") != "true":
                    raise HTTPException(409, "Confirma la clasificación de la póliza.")
                data = _AccountingForm.from_request_form(form)
                contents = await _workbook_bytes(form)
                digest = _verified_digest(
                    form,
                    _intent(
                        actor=actor,
                        csrf=csrf,
                        stage="accounting",
                        scope=data.scope(contents),
                    ),
                )
            batch = await accounting.confirm_accounting(
                session, actor=actor, **data.values(contents), expected_digest=digest
            )
        except PermissionError:
            raise HTTPException(403, "Sin permiso para confirmar la póliza.") from None
        except ValueError as exc:
            return form_error(actor, exc, 409)
        return RedirectResponse(
            f"{_PATH}/{batch.id}", status_code=303, headers=_PRIVATE
        )

    @router.get("/admin/nomina/polizas-coi/{batch_id}", response_class=HTMLResponse)
    async def payroll_coi_detail(
        batch_id: UUID,
        request: Request,
        session: AsyncSession = Depends(get_session),
        actor: Empleado = require_admin_finanzas(),
    ):
        try:
            batch = await accounting.get_batch(session, actor=actor, batch_id=batch_id)
        except PermissionError:
            raise HTTPException(403, "Sin acceso a la póliza.") from None
        if batch is None:
            raise HTTPException(404, "Póliza de nómina no encontrada.")
        body = _batch_body(batch)
        try:
            options = await budgeting.get_budget_options(
                session, actor=actor, batch_id=batch_id
            )
        except PermissionError:
            body += (
                "<section><h2>Presupuestos</h2>"
                "<p>Se requiere acceso presupuestal para revisar la aplicación.</p>"
                "</section>"
            )
        except ValueError as exc:
            body += _notice((str(exc),), alert=True)
        else:
            body += _budget_options_body(batch_id, options, _csrf_token(request))
        return page(actor, body)

    @router.get("/admin/nomina/polizas-coi/{batch_id}/coi.xlsx")
    async def payroll_coi_download(
        batch_id: UUID,
        session: AsyncSession = Depends(get_session),
        actor: Empleado = require_admin_finanzas(),
    ):
        try:
            payload = await accounting.export_batch(
                session, actor=actor, batch_id=batch_id
            )
        except PermissionError:
            raise HTTPException(403, "Sin acceso a la descarga COI.") from None
        except ValueError as exc:
            return form_error(actor, exc, 409)
        if payload is None:
            raise HTTPException(404, "Póliza de nómina no encontrada.")
        return Response(
            payload,
            media_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            headers={
                **_PRIVATE,
                "Content-Disposition": (
                    f'attachment; filename="poliza-nomina-{batch_id}.xlsx"'
                ),
            },
        )

    @router.post(
        "/admin/nomina/polizas-coi/{batch_id}/presupuesto/preview",
        response_class=HTMLResponse,
    )
    async def payroll_coi_budget_preview(
        batch_id: UUID,
        request: Request,
        session: AsyncSession = Depends(get_session),
        actor: Empleado = require_admin_finanzas(),
    ):
        try:
            async with request.form(max_files=0, max_fields=_MAX_FORM_FIELDS) as form:
                csrf = _require_csrf(request, form)
                targets = _targets(form)
            plan = await _budget_transaction(
                session,
                budgeting.preview_budget,
                read_only=True,
                actor=actor,
                batch_id=batch_id,
                targets=targets,
            )
        except PermissionError:
            raise HTTPException(403, "Sin permiso para revisar Presupuestos.") from None
        except ValueError as exc:
            return form_error(actor, exc, 422)
        intent = _intent(
            actor=actor,
            csrf=csrf,
            stage="budget",
            scope=_budget_scope(batch_id, targets),
        )
        token = _signer().dumps({**intent, "digest": plan["digest"]})
        hidden = "".join(
            _input(f"partida_{line}", target) for line, target in targets.items()
        )
        confirm_path = f"{_PATH}/{batch_id}/presupuesto/confirmar"
        confirmation = f"""<form method="post" action="{confirm_path}">
          {_input("csrf_token", csrf)}{_input("preview_token", token)}{hidden}
          <label><input type="checkbox" name="confirmed" value="true" required>
          Confirmo enviar estos movimientos al real ejercido.</label>
          <button>Aplicar a Presupuestos</button></form>"""
        return page(
            actor, _budget_result_body(batch_id, plan, confirmation=confirmation)
        )

    @router.post(
        "/admin/nomina/polizas-coi/{batch_id}/presupuesto/confirmar",
        response_class=HTMLResponse,
    )
    async def payroll_coi_budget_confirm(
        batch_id: UUID,
        request: Request,
        session: AsyncSession = Depends(get_session),
        actor: Empleado = require_admin_finanzas(),
    ):
        try:
            async with request.form(max_files=0, max_fields=_MAX_FORM_FIELDS) as form:
                csrf = _require_csrf(request, form)
                if form.get("confirmed") != "true":
                    raise HTTPException(409, "Confirma la aplicación presupuestal.")
                targets = _targets(form)
                digest = _verified_digest(
                    form,
                    _intent(
                        actor=actor,
                        csrf=csrf,
                        stage="budget",
                        scope=_budget_scope(batch_id, targets),
                    ),
                )
            plan = await _budget_transaction(
                session,
                budgeting.confirm_budget,
                read_only=False,
                actor=actor,
                batch_id=batch_id,
                targets=targets,
                expected_digest=digest,
            )
        except PermissionError:
            raise HTTPException(
                403, "Sin permiso para aplicar a Presupuestos."
            ) from None
        except ValueError as exc:
            return form_error(actor, exc, 409)
        return page(actor, _budget_result_body(batch_id, plan))
