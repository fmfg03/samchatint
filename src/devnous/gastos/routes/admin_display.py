"""Presentation helpers for the Spanish-language administration pages."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

_MEXICO_CITY = ZoneInfo("America/Mexico_City")


def admin_date(value: date | str | None, *, timestamp: bool = False) -> str:
    """Preserve accounting dates and convert UTC audit instants to local time."""
    if not value:
        return "-"
    if isinstance(value, str):
        try:
            if len(value) == 7:
                return datetime.strptime(value, "%Y-%m").strftime("%m/%Y")
            value = (
                date.fromisoformat(value)
                if len(value) == 10
                else datetime.fromisoformat(value)
            )
        except ValueError:
            return "-"
    if timestamp and isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(_MEXICO_CITY).strftime("%d/%m/%Y %H:%M:%S")
    return value.strftime("%d/%m/%Y")


def admin_audit_time(value: str | None) -> str:
    """Format an ISO audit timestamp or preserve the absent-record label."""
    if not value or value == "No registrado":
        return "No registrado"
    return admin_date(value, timestamp=True)


def payroll_calculation_label(tag: str | None) -> str:
    """Show the calculation date from the stored payroll period tag."""
    if not tag:
        return "—"
    if tag.startswith("period:"):
        parts = tag.split(":", 2)
        if len(parts) == 3:
            return f"Período {parts[1]} · cálculo {admin_date(parts[2])}"
    return tag


_LABELS = {
    "update_poliza_header": "Modificación de encabezado",
    "poliza_line": "Partida de póliza",
    "set_line_account": "Asignación de cuenta",
    "close_checklist_item": "Requisito de cierre",
    "update_close_checklist_item": "Actualización de requisito de cierre",
    "close_period": "Cierre del período",
    "reopen_period": "Reapertura del período",
    "bulk_reclassify_period_code": "Reclasificación de cuentas",
    "di": "Diario",
    "eg": "Egreso",
    "ig": "Ingreso",
    "poliza": "Póliza",
    "create_manual_poliza": "Creación de póliza manual",
    "update_manual_poliza": "Modificación de póliza manual",
    "delete_manual_poliza": "Eliminación de póliza manual",
    "create_collected_income": "Registro de ingreso cobrado",
    "apply": "Aplicación",
    "dry_run": "Simulación",
    "completed": "Completado",
    "failed": "Fallido",
    "pending": "Pendiente",
    "processing": "En proceso",
    "draft": "Borrador",
    "calculated": "Calculada",
    "closed": "Cerrada",
    "weekly": "Semanal",
    "biweekly": "Quincenal",
    "monthly": "Mensual",
    "explicit": "Configurada",
    "heuristic": "Sugerida",
    "missing": "Sin asignar",
    "employer": "Patrón",
    "healthy": "En rango",
    "over_budget": "Presupuesto excedido",
    "at_risk": "En riesgo",
    "critical": "Crítica",
    "warning": "Advertencia",
    "info": "Informativa",
    "admin": "Administrador",
    "superadmin": "Superadministrador",
    "super_admin": "Superadministrador",
    "coi": "COI",
    "en_revision": "En revisión",
    "en_aprobacion": "En aprobación",
}


def admin_label(value: object) -> str:
    """Label an enum for presentation only. Escape the result at the HTML sink."""
    key = str(value or "-").strip().lower()
    return _LABELS.get(key, key.replace("_", " ").capitalize())
