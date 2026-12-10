"""Synthetic workbooks exercise the COI payroll contract without payroll records."""

from __future__ import annotations

import io
from decimal import Decimal
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.packaging.relationship import Relationship
from openpyxl.styles import Font
from openpyxl.workbook.external_link.external import ExternalBook, ExternalLink

from devnous.gastos.services import payroll_coi_workbook as coi
from devnous.gastos.services.import_coi_service import parse_coi_workbook

_SHEET = "xl/worksheets/sheet1.xml"
_XML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_FOOTER = (None, "FIN_PARTIDAS")


def _movement(code, *, debit=None, credit=None, concept="Concepto de prueba"):
    return (None, code, "0", concept, "1", debit, credit)


def _pair(
    *,
    debit_code="7001-001-001",
    credit_code="2001-001-001",
    amount=15.25,
    concept="Concepto de prueba",
):
    return (
        _movement(debit_code, debit=amount, concept=concept),
        _movement(credit_code, credit=amount, concept=concept),
    )


def _content(rows=(), *, declare=2, footer=_FOOTER, change=None):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(())
    sheet.append(("|||",))
    sheet.append(("Eg", None, "Póliza de prueba", declare))
    for row in rows:
        sheet.append(row)
    if footer:
        sheet.append(footer)
    if change:
        change(workbook, sheet)
    file = io.BytesIO()
    workbook.save(file)
    return file.getvalue()


def _change_sheet(data, edit):
    output = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as original, ZipFile(output, "w") as target:
        for item in original.infolist():
            contents = original.read(item)
            if item.filename == _SHEET:
                root = ElementTree.fromstring(contents)
                edit(root)
                contents = ElementTree.tostring(root, encoding="utf-8")
            target.writestr(item, contents)
    return output.getvalue()


def test_full_layout_preserves_source_rows_and_flags_peer_outlier():
    rows = [
        _movement("7001-001-001", debit=7.25),
        _movement("7001-001-002", debit=8),
        _movement("2001-001-001", credit=15.25),
    ]
    rows.extend(_pair() * 56)
    for area, account in (
        ("A", "2010-001-001"),
        ("B", "2010-001-001"),
        ("C", "2010-001-002"),
    ):
        rows.extend(
            _pair(credit_code=account, concept=f"Cuotas patronales IMSS {area}")
        )
    parsed = coi.parse_payroll_coi_workbook(_content(rows, declare=27))

    assert parsed.policy_type == "Eg"
    assert parsed.source_folio is None
    assert parsed.declared_count == 27
    assert parsed.header_row_number == 3
    assert len(parsed.lines) == 121
    assert parsed.lines[0] == coi.PayrollCoiWorkbookLine(
        4, "7001-001-001", "Concepto de prueba", "1", Decimal("7.25"), Decimal("0.00")
    )
    assert parsed.lines[-1].account_code == "2010-001-002"
    assert sum(line.debit for line in parsed.lines) == Decimal("915.00")
    assert sum(line.credit for line in parsed.lines) == Decimal("915.00")
    assert len(parsed.warnings) == 2
    assert "27" in parsed.warnings[0] and "121" in parsed.warnings[0]
    assert "Renglón 124" in parsed.warnings[1]
    assert "2010-001-002" in parsed.warnings[1]


def test_formula_cache_and_ignored_external_lookup():
    def add_formulas(workbook, sheet):
        external = ExternalLink(externalBook=ExternalBook(id="rId1"))
        external.file_link = Relationship(
            type="externalLinkPath",
            Target="file:///unreachable_test_catalog.xlsx",
            TargetMode="External",
        )
        workbook._external_links.append(external)
        sheet["F4"] = "=10+5.25"
        sheet["H4"] = "=[1]BALANZA!B2"

    source = _content(_pair(), change=add_formulas)

    def add_numeric_cache(xml):
        cache = xml.find(f".//{{{_XML}}}c[@r='F4']/{{{_XML}}}v")
        assert cache is not None
        cache.text = "15.249999999999"

    with pytest.raises(ValueError, match="fórmula sin importe guardado"):
        coi.parse_payroll_coi_workbook(source)

    loaded = coi.parse_payroll_coi_workbook(_change_sheet(source, add_numeric_cache))
    assert loaded.lines[0].debit == Decimal("15.25")
    assert loaded.lines[0].concept == "Concepto de prueba"


def test_export_rebuilds_coi_header_and_preserves_literal_text_and_amounts():
    loaded = coi.parse_payroll_coi_workbook(_content(_pair(), declare=101))
    literal = coi.PayrollCoiWorkbookLine(
        4, "7001-001-009", "=1+1", "1", Decimal("15.25"), Decimal("0")
    )
    exported = coi.render_payroll_coi_workbook(
        policy_type="Eg",
        folio="007",
        description="Póliza autorizada",
        lines=(literal, loaded.lines[1]),
    )
    worksheet = load_workbook(io.BytesIO(exported), read_only=True).active
    assert worksheet["D4"].data_type == "s"
    assert worksheet["D4"].value == "=1+1"
    result = coi.parse_payroll_coi_workbook(exported)
    assert result.source_folio == "007"
    assert result.declared_count == 2
    assert result.lines == (literal, loaded.lines[1])
    assert not result.warnings

    (imported,) = parse_coi_workbook("sintetica.xlsx", exported)
    assert imported.line_count_declared == 2
    assert imported.lines[0].cuenta_codigo == "7001-001-009"
    assert imported.lines[1].haber == 15.25


@pytest.mark.parametrize("amount", ("10,00", 15.251, "#REF!", -1, True, 10**12))
def test_invalid_amount_cannot_produce_a_workbook(amount):
    with pytest.raises(ValueError, match="importe|centavos"):
        coi.parse_payroll_coi_workbook(_content(_pair(amount=amount)))


@pytest.mark.parametrize(
    ("rows", "footer", "error"),
    (
        (_pair(), None, "cierre FIN_PARTIDAS"),
        ((), _FOOTER, "con movimientos"),
        ((_movement("7001-001-001", debit=1),), _FOOTER, "no cuadra"),
        ((_movement("7001-001-001", debit=1, credit=1),), _FOOTER, "Debe o Haber"),
        ((_movement("7001-001-001"),), _FOOTER, "Debe o Haber"),
        ((_movement("cuenta inválida", debit=1),), _FOOTER, "fuera del formato COI"),
        (_pair(), (None, "FIN_PARTIDAS", "texto sobrante"), "fuera del formato COI"),
        (
            (_pair()[0], ("Eg", None, "Otra póliza", 1)),
            _FOOTER,
            "fuera del formato COI",
        ),
    ),
)
def test_invalid_structure_or_balance_stops_preview(rows, footer, error):
    with pytest.raises(ValueError, match=error):
        coi.parse_payroll_coi_workbook(_content(rows, footer=footer))


def test_extra_policy_after_close_or_policy_on_another_sheet_is_rejected():
    def add_second_policy(_workbook, sheet):
        sheet.append(("Eg", "1", "Otra póliza", 2))
        for line in _pair():
            sheet.append(line)
        sheet.append(_FOOTER)

    with pytest.raises(ValueError, match="único bloque Eg"):
        coi.parse_payroll_coi_workbook(_content(_pair(), change=add_second_policy))

    def add_sheet(workbook, _sheet):
        workbook.create_sheet("Otra hoja")

    with pytest.raises(ValueError, match="una hoja"):
        coi.parse_payroll_coi_workbook(_content(_pair(), change=add_sheet))


def test_dimension_bounding_reads_real_rows_and_rejects_out_of_format_data(monkeypatch):
    def change_dimension(doc):
        doc.find(f"{{{_XML}}}dimension").set("ref", "A1:B4")

    source = _change_sheet(_content(_pair()), change_dimension)
    assert len(coi.parse_payroll_coi_workbook(source).lines) == 2

    def style_far_column(_workbook, sheet):
        sheet["XFD4"].font = Font(bold=True)

    assert (
        len(
            coi.parse_payroll_coi_workbook(
                _content(_pair(), change=style_far_column)
            ).lines
        )
        == 2
    )

    def add_far_data(_workbook, sheet):
        sheet["J4"] = "fuera"

    with pytest.raises(ValueError, match="fuera del formato"):
        coi.parse_payroll_coi_workbook(_content(_pair(), change=add_far_data))

    monkeypatch.setattr(coi, "MAX_SHEET_ROWS", 4)
    with pytest.raises(ValueError, match="límite de renglones"):
        coi.parse_payroll_coi_workbook(source)


def test_invalid_archive_size_and_movement_count(monkeypatch):
    with pytest.raises(ValueError, match="no se puede leer"):
        coi.parse_payroll_coi_workbook(b"no es un XLSX")

    source = _content(_pair())
    monkeypatch.setattr(coi, "MAX_MOVEMENTS", 1)
    with pytest.raises(ValueError, match="límite de movimientos"):
        coi.parse_payroll_coi_workbook(source)

    monkeypatch.setattr(coi, "MAX_UNCOMPRESSED_BYTES", 1)
    with pytest.raises(ValueError, match="descomprimido"):
        coi.parse_payroll_coi_workbook(source)

    monkeypatch.setattr(coi, "MAX_FILE_BYTES", 1)
    with pytest.raises(ValueError, match="10 MiB"):
        coi.parse_payroll_coi_workbook(source)


def test_duplicate_worksheet_rows_or_cells_cannot_hide_a_movement():
    raw = _content(_pair())

    def duplicate_row(xml):
        rows = xml.find(f"{{{_XML}}}sheetData")
        rows.append(rows[2])

    def duplicate_cell(xml):
        row = xml.find(f".//{{{_XML}}}row[@r='5']")
        row.append(row[1])

    with pytest.raises(ValueError, match="renglones duplicados"):
        coi.parse_payroll_coi_workbook(_change_sheet(raw, duplicate_row))
    with pytest.raises(ValueError, match="celda inválida o duplicada"):
        coi.parse_payroll_coi_workbook(_change_sheet(raw, duplicate_cell))
