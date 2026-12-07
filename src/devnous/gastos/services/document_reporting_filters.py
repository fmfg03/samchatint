"""Edition and creation-date filters for document reports."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Final, Literal

from sqlalchemy.sql.elements import ColumnElement

from ..models import Documento
from ..utils.mexico_city_dates import MEXICO_CITY_TZ

WITHOUT_EDITION: Final = "sin_edicion"


def _read_edition(value: str | None) -> int | Literal["sin_edicion"] | None:
    value = (value or "").strip()
    if not value:
        return None
    if value == WITHOUT_EDITION:
        return WITHOUT_EDITION
    try:
        edition = int(value)
    except ValueError as exc:
        raise ValueError("Indica una edición válida.") from exc
    if not -(2**31) <= edition < 2**31:
        raise ValueError("Indica una edición válida.")
    return edition


def _read_date(value: str | None, label: str) -> date | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise ValueError(f"Indica una fecha válida en «{label}».")


@dataclass(frozen=True, slots=True)
class DocumentReportingFilters:
    edition: int | Literal["sin_edicion"] | None
    created_from: date | None
    created_through: date | None

    @classmethod
    def parse(
        cls, edition: str | None, created_from: str | None, created_through: str | None
    ) -> "DocumentReportingFilters":
        edition_value = _read_edition(edition)
        start = _read_date(created_from, "Desde")
        end = _read_date(created_through, "Hasta")
        if start is not None and end is not None and start > end:
            raise ValueError(
                "La fecha Desde debe ser anterior o igual a la fecha Hasta."
            )
        if end == date.max:
            raise ValueError(
                "Indica una fecha Hasta anterior al 31 de diciembre de 9999."
            )
        return cls(edition_value, start, end)

    def query_params(self) -> dict[str, str]:
        values = {
            "edicion": self.edition,
            "fecha_desde": self.created_from,
            "fecha_hasta": self.created_through,
        }
        return {key: str(value) for key, value in values.items() if value is not None}

    def conditions(self) -> list[ColumnElement[bool]]:
        filters: list[ColumnElement[bool]] = []
        if self.edition == WITHOUT_EDITION:
            filters.append(Documento.edicion.is_(None))
        elif self.edition is not None:
            filters.append(Documento.edicion == self.edition)
        if self.created_from is not None:
            start = datetime.combine(self.created_from, time.min, tzinfo=MEXICO_CITY_TZ)
            filters.append(Documento.creado_en >= start.astimezone(timezone.utc))
        if self.created_through is not None:
            next_day = self.created_through + timedelta(days=1)
            end = datetime.combine(next_day, time.min, tzinfo=MEXICO_CITY_TZ)
            filters.append(Documento.creado_en < end.astimezone(timezone.utc))
        return filters
