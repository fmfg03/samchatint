"""Read and write the single-policy COI layout used by the payroll pilot."""

from __future__ import annotations

import io
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.xml.functions import iterparse

from .coi_poliza_exporter import COI_COLUMNS, COI_MONEY_NUMBER_FORMAT

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_MOVEMENTS = 5000
MAX_SHEET_ROWS = MAX_MOVEMENTS + 100
_CENT = Decimal("0.01")
_FLOAT_NOISE = Decimal("0.0000000001")
_MAX_AMOUNT = Decimal("1000000000000")
_ACCOUNT_CODE = re.compile(r"[0-9]+(?:-[0-9]+)*")
_CELL_ADDRESS = re.compile(r"([A-Z]+)([1-9][0-9]*)")
_AMOUNT_TEXT = re.compile(r"-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")
_IMSS_LABEL = re.compile(r"\bCUOTAS?\s+PATRONALES?\s+I\.?M\.?S\.?S\b", re.I)


@dataclass(frozen=True, slots=True)
class PayrollCoiWorkbookLine:
    row_number: int
    account_code: str
    concept: str
    movement_no: str | None
    debit: Decimal
    credit: Decimal


@dataclass(frozen=True, slots=True)
class PayrollCoiWorkbook:
    policy_type: str
    source_folio: str | None
    description: str
    declared_count: int | None
    lines: tuple[PayrollCoiWorkbookLine, ...]
    warnings: tuple[str, ...]
    source_sheet: str
    header_row_number: int


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _text(value: object, *, limit: int, field: str) -> str:
    if _blank(value):
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{field}: se requiere un texto válido.")
    result = str(value).strip()
    if len(result) > limit:
        raise ValueError(f"{field}: texto demasiado largo.")
    return result


def _amount(source_cell, cached_cell, *, row: int, column: str) -> Decimal:
    value = cached_cell.value
    label = f"Renglón {row}, {column}"
    if _blank(value):
        if source_cell.data_type == "f":
            raise ValueError(f"{label}: fórmula sin importe guardado.")
        return Decimal("0.00")
    try:
        if cached_cell.data_type == "e" or isinstance(value, bool):
            raise InvalidOperation
        if isinstance(value, str):
            value = value.strip()
            if len(value) > 40 or not _AMOUNT_TEXT.fullmatch(value):
                raise InvalidOperation
            value = value.replace(",", "")
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 <= amount < _MAX_AMOUNT:
            raise InvalidOperation
        cents = amount.quantize(_CENT)
        tolerance = _FLOAT_NOISE if isinstance(value, float) else Decimal(0)
        if abs(amount - cents) > tolerance:
            raise ValueError(f"{label}: el importe debe estar expresado a centavos.")
        return cents
    except InvalidOperation as exc:
        raise ValueError(f"{label}: importe inválido.") from exc


def _check_package(package: ZipFile) -> None:
    entries = package.infolist()
    if len(entries) > 10000 or len(entries) != len(set(package.namelist())):
        raise ValueError("El archivo XLSX contiene entradas inválidas.")
    if sum(entry.file_size for entry in entries) > MAX_UNCOMPRESSED_BYTES:
        raise ValueError("El contenido descomprimido del XLSX supera el límite.")
    if any("vbaproject" in entry.filename.casefold() for entry in entries):
        raise ValueError("El archivo XLSX no puede contener macros.")


def _check_sheet_bounds(package: ZipFile, path: str) -> None:
    # Real worksheet rows can exceed the range declared in the XML dimension.
    previous_row = 0
    with package.open(path.lstrip("/")) as stream:
        for _, element in iterparse(stream, events=("end",)):
            if not element.tag.endswith("}row"):
                continue
            row_number = int(element.get("r", previous_row + 1))
            if row_number > MAX_SHEET_ROWS:
                raise ValueError("La hoja supera el límite de renglones.")
            if row_number <= previous_row:
                raise ValueError("La hoja tiene renglones duplicados o desordenados.")
            columns: set[str] = set()
            for cell in element:
                if not cell.tag.endswith("}c"):
                    continue
                address = _CELL_ADDRESS.fullmatch(cell.get("r", ""))
                if (
                    not address
                    or int(address[2]) != row_number
                    or address[1] in columns
                ):
                    raise ValueError(
                        f"Renglón {row_number}: celda inválida o duplicada."
                    )
                column = address[1]
                columns.add(column)
                if (len(column) > 1 or column >= "J") and len(cell):
                    raise ValueError("La hoja contiene datos fuera del formato COI.")
            previous_row = row_number
            element.clear()


def _classification_warnings(lines: list[PayrollCoiWorkbookLine]) -> list[str]:
    # A peer comparison never decides which posting account is correct.
    imss_credits = [
        line for line in lines if line.credit and _IMSS_LABEL.search(line.concept)
    ]
    accounts = Counter(line.account_code for line in imss_credits)
    if len(accounts) < 2:
        return []
    common_account, count = accounts.most_common(1)[0]
    return [
        f"Renglón {line.row_number}: la cuota patronal IMSS usa la cuenta "
        f"{line.account_code}. Confirme su clasificación "
        "frente a los abonos equivalentes."
        for line in imss_credits
        if line.account_code != common_account or count * 2 <= len(imss_credits)
    ]


def _read_sheet(source_sheet, cached_sheet) -> PayrollCoiWorkbook:
    source_sheet.reset_dimensions()
    cached_sheet.reset_dimensions()
    rows = zip(
        source_sheet.iter_rows(max_col=COI_COLUMNS),
        cached_sheet.iter_rows(max_col=COI_COLUMNS),
        strict=True,
    )
    header_row = 0
    closed = False
    folio = ""
    description = ""
    declared_count = None
    lines: list[PayrollCoiWorkbookLine] = []
    for row_number, (source, cached) in enumerate(rows, start=1):
        values = [cell.value for cell in cached]
        if all(
            _blank(value) and cell.data_type != "f"
            for value, cell in zip(values, source, strict=True)
        ):
            continue
        if not header_row and values[0] == "|||" and all(map(_blank, values[1:])):
            continue
        if not header_row and values[0] == "Eg" and all(map(_blank, values[4:])):
            folio = _text(values[1], limit=50, field="Folio de origen")
            description = _text(values[2], limit=500, field="Concepto de la póliza")
            count_text = _text(values[3], limit=8, field="Partidas declaradas")
            if (
                not description
                or (count_text and not re.fullmatch(r"[0-9]+", count_text))
                or any(cell.data_type == "e" for cell in cached[:4])
                or any(
                    source[index].data_type == "f" and _blank(values[index])
                    for index in (1, 3)
                )
            ):
                raise ValueError("La cabecera Eg contiene datos inválidos.")
            declared_count = int(count_text) if count_text else None
            header_row = row_number
            continue
        if not header_row or closed:
            raise ValueError(f"Renglón {row_number}: se esperaba un único bloque Eg.")
        if values[1] == "FIN_PARTIDAS" and all(map(_blank, values[:1] + values[2:])):
            closed = True
            continue
        if len(lines) == MAX_MOVEMENTS:
            raise ValueError("La póliza supera el límite de movimientos.")
        label = f"Renglón {row_number}"
        code = _text(values[1], limit=100, field=f"{label}, cuenta")
        concept = _text(values[3], limit=500, field=f"{label}, concepto")
        movement_no = _text(values[4], limit=20, field=f"{label}, movimiento")
        if (
            not _blank(values[0])
            or not _blank(values[8])
            or str(values[2]).strip() != "0"
            or not isinstance(values[1], str)
            or not _ACCOUNT_CODE.fullmatch(code)
            or not concept
            or cached[3].data_type == "e"
            or cached[4].data_type == "e"
            or (source[4].data_type == "f" and _blank(values[4]))
        ):
            raise ValueError(f"{label}: movimiento fuera del formato COI.")
        debit = _amount(source[5], cached[5], row=row_number, column="Debe")
        credit = _amount(source[6], cached[6], row=row_number, column="Haber")
        if bool(debit) == bool(credit):
            raise ValueError(f"{label}: indique un importe positivo en Debe o Haber.")
        lines.append(
            PayrollCoiWorkbookLine(
                row_number, code, concept, movement_no or None, debit, credit
            )
        )

    if not closed or not lines:
        raise ValueError(
            "Se requiere una póliza Eg con movimientos y cierre FIN_PARTIDAS."
        )
    if sum(line.debit for line in lines) != sum(line.credit for line in lines):
        raise ValueError("La póliza no cuadra al centavo entre Debe y Haber.")
    warnings = _classification_warnings(lines)
    if declared_count != len(lines):
        declared = str(declared_count) if declared_count is not None else "sin dato"
        warnings.insert(
            0,
            f"Partidas declaradas en cabecera: {declared}. "
            f"Movimientos leídos: {len(lines)}.",
        )
    return PayrollCoiWorkbook(
        "Eg",
        folio or None,
        description,
        declared_count,
        tuple(lines),
        tuple(warnings),
        cached_sheet.title,
        header_row,
    )


def parse_payroll_coi_workbook(contents: bytes) -> PayrollCoiWorkbook:
    """Use stored values and keep external workbook links disabled."""
    if not contents or len(contents) > MAX_FILE_BYTES:
        raise ValueError("El archivo está vacío o supera 10 MiB.")
    try:
        with ZipFile(io.BytesIO(contents)) as package:
            _check_package(package)
            raw = load_workbook(io.BytesIO(contents), read_only=True, keep_links=False)
            try:
                if len(raw.sheetnames) != 1 or len(raw.worksheets) != 1:
                    raise ValueError("El XLSX debe contener una hoja de póliza COI.")
                _check_sheet_bounds(package, raw.active._worksheet_path)
                cached = load_workbook(
                    io.BytesIO(contents),
                    read_only=True,
                    data_only=True,
                    keep_links=False,
                )
                try:
                    return _read_sheet(raw.active, cached.active)
                finally:
                    cached.close()
            finally:
                raw.close()
    except (
        BadZipFile,
        InvalidFileException,
        KeyError,
        OSError,
        SyntaxError,
        TypeError,
        IndexError,
    ) as exc:
        raise ValueError("El archivo XLSX no se puede leer.") from exc


def render_payroll_coi_workbook(
    *,
    policy_type: str,
    folio: str,
    description: str,
    lines: Iterable[PayrollCoiWorkbookLine],
) -> bytes:
    """Write confirmed movements in COI layout, with text cells kept literal."""
    movements = tuple(lines)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Poliza COI"
    sheet.append((None,) * COI_COLUMNS)
    sheet.append(("|||", None, None, None, None, None, None, None, None))
    sheet.append(
        (
            policy_type,
            folio,
            description,
            str(len(movements)),
            None,
            None,
            None,
            None,
            None,
        )
    )
    for line in movements:
        sheet.append(
            (
                None,
                line.account_code,
                "0",
                line.concept,
                line.movement_no,
                line.debit or None,
                line.credit or None,
                None,
                None,
            )
        )
        for cell in sheet[sheet.max_row][5:7]:
            cell.number_format = COI_MONEY_NUMBER_FORMAT
    sheet.append((None, "FIN_PARTIDAS", None, None, None, None, None, None, None))
    for row in sheet.iter_rows():
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()
