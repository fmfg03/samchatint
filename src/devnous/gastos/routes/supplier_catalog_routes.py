"""Read-only views of the installation's supplier catalog."""

import logging
from html import escape
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Empleado, ProveedorCliente
from ..services.access_control_service import SUPPLIER_CATALOG_READ_PATH
from .dependencies import get_current_empleado, get_db_session

router = APIRouter(prefix=SUPPLIER_CATALOG_READ_PATH)
logger = logging.getLogger(__name__)
PAGE_SIZE = 50


def _supplier_projection() -> Select:
    return select(
        ProveedorCliente.id,
        ProveedorCliente.nombre,
        ProveedorCliente.rfc,
        ProveedorCliente.activo,
    ).where(ProveedorCliente.tipo == "proveedor")


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html>
        <html lang="es">
        <head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>{escape(title)} · SamChat</title>
            <style>
                body {{ font: 1rem system-ui, sans-serif; padding: 1.5rem; }}
                main {{ max-width: 62rem; margin: auto; }}
                form, nav {{ display: flex; flex-wrap: wrap; gap: .75rem; }}
                input, button {{ font: inherit; }}
                table {{ width: 100%; border-collapse: collapse; margin: 1rem 0; }}
                th, td {{
                    text-align: left;
                    padding: .6rem;
                    border-bottom: 1px solid #ccc;
                }}
                dd {{ margin: 0 0 .75rem; }}
            </style>
        </head>
        <body><main>
            <a href="/panel">Panel principal</a>
            <h1>{escape(title)}</h1>
            {body}
        </main></body>
        </html>""",
        headers={"Cache-Control": "private, no-store"},
    )


def _audit_read(
    empleado: Empleado, action: str, supplier_id: UUID | None = None
) -> None:
    actor_id = getattr(empleado, "impersonator_empleado_id", None) or empleado.id
    logger.info(
        "supplier_catalog.read action=%s actor_id=%s employee_id=%s supplier_id=%s",
        action,
        actor_id,
        empleado.id,
        supplier_id,
    )


@router.get("", response_class=HTMLResponse)
async def supplier_catalog(
    session: AsyncSession = Depends(get_db_session),
    current_empleado: Empleado = Depends(get_current_empleado),
    search: str = Query("", max_length=120),
    page: int = Query(1, ge=1, le=1_000_000),
) -> HTMLResponse:
    """List suppliers by name or RFC, with a bounded page size."""
    search = search.strip()
    query = _supplier_projection()
    if search:
        query = query.where(
            or_(
                ProveedorCliente.nombre.icontains(search, autoescape=True),
                ProveedorCliente.rfc.icontains(search, autoescape=True),
            )
        )
    result = await session.execute(
        query.order_by(ProveedorCliente.nombre, ProveedorCliente.id)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    )
    suppliers = result.all()
    rows = "".join(
        f"""<tr>
            <td><a href="{SUPPLIER_CATALOG_READ_PATH}/{supplier.id}">
                {escape(supplier.nombre)}</a></td>
            <td>{escape(supplier.rfc or "—")}</td>
            <td>{"Activo" if supplier.activo else "Inactivo"}</td>
        </tr>"""
        for supplier in suppliers[:PAGE_SIZE]
    )

    def page_link(number: int, label: str) -> str:
        params = escape(urlencode({"search": search, "page": number}))
        return f'<a href="{SUPPLIER_CATALOG_READ_PATH}?{params}">{label}</a>'

    previous_page = page_link(page - 1, "Anterior") if page > 1 else ""
    next_page = page_link(page + 1, "Siguiente") if len(suppliers) > PAGE_SIZE else ""
    empty_row = '<tr><td colspan="3">No se encontraron proveedores.</td></tr>'
    _audit_read(current_empleado, "list")
    return _page(
        "Proveedores · Solo lectura",
        f"""
        <form method="get" action="{SUPPLIER_CATALOG_READ_PATH}">
            <label for="search">Nombre o RFC</label>
            <input id="search" name="search" value="{escape(search)}" maxlength="120">
            <button type="submit">Buscar</button>
        </form>
        <table>
            <thead><tr><th>Proveedor</th><th>RFC</th><th>Estado</th></tr></thead>
            <tbody>{rows or empty_row}</tbody>
        </table>
        <nav aria-label="Paginación">
            {previous_page}<span>Página {page}</span>{next_page}
        </nav>""",
    )


@router.get("/{supplier_id}", response_class=HTMLResponse)
async def supplier_detail(
    supplier_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_empleado: Empleado = Depends(get_current_empleado),
) -> HTMLResponse:
    """Read the basic fields of one supplier from the same catalog scope."""
    result = await session.execute(
        _supplier_projection().where(ProveedorCliente.id == supplier_id)
    )
    supplier = result.one_or_none()
    if supplier is None:
        raise HTTPException(status_code=404, detail="Proveedor no encontrado")

    _audit_read(current_empleado, "detail", supplier_id)
    return _page(
        supplier.nombre,
        f"""
        <dl>
            <dt>RFC</dt><dd>{escape(supplier.rfc or "—")}</dd>
            <dt>Estado</dt><dd>{"Activo" if supplier.activo else "Inactivo"}</dd>
        </dl>
        <a href="{SUPPLIER_CATALOG_READ_PATH}">Volver a proveedores</a>""",
    )
