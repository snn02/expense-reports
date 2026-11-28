from dataclasses import dataclass
from pathlib import Path
import re

from .mdtable import split_cells


TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "templates" / "expense-report.md"
FIELD_WIDTHS = {"number": 6, "date": 14, "description": 47, "project": 21, "amount": 17, "proof": 62,
                "proof_group": 27}
REQUIRED_FIELDS = {"date", "description", "amount", "proof"}
CELL_LIMIT = 32767


@dataclass(frozen=True)
class ReportTemplate:
    title: str
    caption: str
    headers: list[str]
    fields: list[str]
    totals: list[str]


def load_template(caption_values):
    def invalid(reason):
        return ValueError(f"Шаблон templates/{TEMPLATE_PATH.name}: {reason}")

    def parse_row(line):
        if not line.startswith("|") or not line.endswith("|"):
            raise invalid("каждая строка таблицы должна начинаться и заканчиваться символом |.")
        return split_cells(line)

    def replace_caption(match):
        field = match[1]
        if field not in caption_values:
            raise invalid(f"неизвестный подстановочный параметр {match[0]} в строке под заголовком.")
        return caption_values[field]

    try:
        lines = [line.strip() for line in TEMPLATE_PATH.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    except (OSError, UnicodeError) as exc:
        raise invalid(f"не удалось прочитать файл в UTF-8. {exc}") from exc

    if len(lines) not in (5, 6) or not lines[0].startswith("# "):
        raise invalid("ожидаются заголовок первого уровня, необязательная строка под ним и четыре строки таблицы.")
    title = lines[0][2:].strip()
    caption = re.sub(r"\{([^{}]+)\}", replace_caption, lines[1]) if len(lines) == 6 else ""
    if "{" in caption or "}" in caption:
        raise invalid("проверьте фигурные скобки в строке под заголовком.")

    headers, separators, detail, totals = map(parse_row, lines[-4:])
    if not all(headers) or any(len(row) != len(headers) for row in (separators, detail, totals)):
        raise invalid("заполните названия колонок и выровняйте число ячеек во всех строках таблицы.")
    if any(not re.fullmatch(r":?-{3,}:?", cell) for cell in separators):
        raise invalid("после названий колонок нужна строка-разделитель Markdown.")
    fields = [cell[1:-1] for cell in detail]
    if any(cell != f"{{{field}}}" or field not in FIELD_WIDTHS for cell, field in zip(detail, fields)):
        allowed = ", ".join(f"{{{field}}}" for field in FIELD_WIDTHS)
        raise invalid(f"в строке расхода укажите поля {allowed}.")
    if len(set(fields)) != len(fields):
        raise invalid("каждое поле в строке расхода можно использовать один раз.")
    if not REQUIRED_FIELDS.issubset(fields):
        missing = ", ".join(f"{{{name}}}" for name in sorted(REQUIRED_FIELDS - set(fields)))
        raise invalid(f"добавьте обязательные поля {missing}.")
    if totals[fields.index("amount")] != "{total}" or totals.count("{total}") != 1:
        raise invalid("поставьте {total} ровно один раз под колонкой {amount}.")
    if any("{" in cell or "}" in cell for cell in totals if cell != "{total}"):
        raise invalid("остальные ячейки итоговой строки могут содержать текст или быть пустыми.")
    if any(len(cell) > CELL_LIMIT for cell in [title, caption, *headers, *totals]):
        raise invalid("текст одной ячейки превышает ограничение Excel в 32 767 символов.")

    return ReportTemplate(title, caption, headers, fields, totals)
