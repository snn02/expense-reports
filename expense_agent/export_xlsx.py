"""XLSX report renderer adapted from the shared export skill for typed expense rows."""

from datetime import date
from decimal import Decimal
from enum import IntEnum
import re
import textwrap
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from .report_template import CELL_LIMIT, FIELD_WIDTHS


SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DOCUMENT_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
XML_HEADER = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
EXCEL_EPOCH = date(1899, 12, 31)
EXCEL_LEAP_BUG = date(1900, 3, 1)
EXCEL_ESCAPES = re.compile(r"_x[0-9a-fA-F]{4}_|[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


class Style(IntEnum):
    TITLE = 1
    CAPTION = 2
    HEADER = 3
    TEXT = 4
    DATE = 5
    AMOUNT = 6
    TOTAL_LABEL = 7
    TOTAL_AMOUNT = 8


PACKAGE_PARTS = {
    "[Content_Types].xml": f'''<Types xmlns="{CONTENT_NS}">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>''',
    "_rels/.rels": f'''<Relationships xmlns="{PACKAGE_REL_NS}">
  <Relationship Id="rId1" Type="{DOCUMENT_REL_NS}/officeDocument" Target="xl/workbook.xml"/>
</Relationships>''',
    "xl/workbook.xml": f'''<workbook xmlns="{SPREADSHEET_NS}" xmlns:r="{DOCUMENT_REL_NS}">
  <bookViews><workbookView/></bookViews>
  <sheets><sheet name="Авансовый отчёт" sheetId="1" r:id="rId1"/></sheets>
</workbook>''',
    "xl/_rels/workbook.xml.rels": f'''<Relationships xmlns="{PACKAGE_REL_NS}">
  <Relationship Id="rId1" Type="{DOCUMENT_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="{DOCUMENT_REL_NS}/styles" Target="styles.xml"/>
</Relationships>''',
    # The cellXfs entries follow the Style enum. Number format 4 is Excel's #,##0.00.
    "xl/styles.xml": f'''<styleSheet xmlns="{SPREADSHEET_NS}">
  <numFmts count="1"><numFmt numFmtId="164" formatCode="dd.mm.yyyy"/></numFmts>
  <fonts count="5">
    <font><sz val="11"/><color rgb="FF000000"/><name val="Calibri"/></font>
    <font><b/><sz val="17"/><color rgb="FF000080"/><name val="Calibri"/></font>
    <font><sz val="11"/><color rgb="FF808080"/><name val="Calibri"/></font>
    <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><b/><sz val="11"/><color rgb="FF000080"/><name val="Calibri"/></font>
  </fonts>
  <fills count="4">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF000080"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFCCFFFF"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border><left/><right/><top/><bottom style="thin"><color rgb="FFC0C0C0"/></bottom><diagonal/></border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="9">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
    <xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
    <xf numFmtId="0" fontId="3" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1">
      <alignment vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">
      <alignment vertical="top" wrapText="1"/>
    </xf>
    <xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="top"/>
    </xf>
    <xf numFmtId="4" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="right" vertical="top"/>
    </xf>
    <xf numFmtId="0" fontId="4" fillId="3" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1">
      <alignment wrapText="1"/>
    </xf>
    <xf numFmtId="4" fontId="4" fillId="3" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1"/>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>''',
}


def encode_text(value):
    def protect(match):
        fragment = match[0]
        if len(fragment) == 1:
            return f"_x{ord(fragment):04X}_"
        return "_x005F_" + fragment[1:]

    return escape(EXCEL_ESCAPES.sub(protect, value), {"\r": "&#13;"})


def cell(reference, value, style):
    attributes = f'r="{reference}" s="{style.value}"'
    if value is None:
        return f"<c {attributes}/>"
    if isinstance(value, str):
        return f'<c {attributes} t="inlineStr"><is><t xml:space="preserve">{encode_text(value)}</t></is></c>'
    return f'<c {attributes} t="n"><v>{value}</v></c>'


def row_xml(index, cells, height=None):
    sizing = f' ht="{height}" customHeight="1"' if height is not None else ""
    return f'<row r="{index}"{sizing}>{"".join(cells)}</row>'


def write_sheet(sheet, rows, total, template):
    def write(fragment):
        sheet.write(fragment.encode("utf-8"))

    widths = []
    for field, header, footer in zip(template.fields, template.headers, template.totals):
        label_width = max(len(header), len(footer) if footer != "{total}" else 0) + 2
        widths.append(max(FIELD_WIDTHS[field], min(label_width, 62)))
    # The report schema has at most six columns.
    columns = "ABCDEF"[:len(widths)]
    last_row = len(rows) + 5
    write(XML_HEADER + f'''<worksheet xmlns="{SPREADSHEET_NS}">
<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>
<dimension ref="A1:{columns[-1]}{last_row}"/>
<sheetViews><sheetView workbookViewId="0">
  <pane ySplit="4" topLeftCell="A5" activePane="bottomLeft" state="frozen"/>
  <selection pane="bottomLeft" activeCell="A5" sqref="A5"/>
</sheetView></sheetViews>
<sheetFormatPr defaultRowHeight="15"/>
<cols>''')
    for index, width in enumerate(widths, start=1):
        write(f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>')
    write("</cols><sheetData>")
    write(row_xml(1, [cell("A1", template.title, Style.TITLE)], 25))
    if template.caption:
        write(row_xml(2, [cell("A2", template.caption, Style.CAPTION)]))
    write(row_xml(4, (cell(f"{column}4", label, Style.HEADER)
                      for column, label in zip(columns, template.headers)), 22))

    for index, record in enumerate(rows, start=5):
        cells, max_lines = [], 1
        for column, field, width in zip(columns, template.fields, widths):
            if field == "number":
                value, style = index - 4, Style.TEXT
            elif field == "date":
                day = date.fromisoformat(record[field])
                value, style = (day - EXCEL_EPOCH).days + (day >= EXCEL_LEAP_BUG), Style.DATE
            elif field == "amount":
                value, style = Decimal(record[field]), Style.AMOUNT
            else:
                value, style = record[field] or "—", Style.TEXT
                if len(value) > CELL_LIMIT:
                    raise ValueError(f"Текст расхода № {index - 4} превышает ограничение Excel в 32 767 символов.")
                wrapped = sum(len(textwrap.wrap(line, max(1, width - 4))) or 1 for line in value.splitlines())
                max_lines = max(max_lines, wrapped)
            cells.append(cell(f"{column}{index}", value, style))
        write(row_xml(index, cells, min(405, 5 + 15 * max_lines)))

    write(row_xml(last_row, (
        cell(f"{column}{last_row}", total, Style.TOTAL_AMOUNT) if label == "{total}"
        else cell(f"{column}{last_row}", label or None, Style.TOTAL_LABEL)
        for column, label in zip(columns, template.totals)
    )))
    write("</sheetData>")
    merged = [f"A1:{columns[-1]}1"]
    if template.caption:
        merged.append(f"A2:{columns[-1]}2")
    write(f'<mergeCells count="{len(merged)}">')
    for reference in merged:
        write(f'<mergeCell ref="{reference}"/>')
    write('''</mergeCells>
<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>
<pageSetup orientation="landscape" fitToWidth="1" fitToHeight="0"/>
</worksheet>''')


def render(stream, rows, total, template):
    with ZipFile(stream, mode="w", compression=ZIP_DEFLATED) as workbook:
        for path, contents in PACKAGE_PARTS.items():
            workbook.writestr(path, XML_HEADER + contents)
        with workbook.open("xl/worksheets/sheet1.xml", mode="w", force_zip64=True) as sheet:
            write_sheet(sheet, rows, total, template)
