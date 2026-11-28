from datetime import date, timedelta
import re

from . import storage


TITLE = "Реестр расходов"
TABS = {
    "expenses": {"title": "Расходы", "headers": ["Дата", "Сумма, ₽", "Описание", "Проект", "Подтверждение",
                                                 "Файлы подтверждений", "Аналитика подтверждения", "Ссылка на чек", "ID"]},
    "sent": {"title": "Отправленные АО", "headers": ["Номер АО", "ID расходов", "Отправлено"]},
}
PROOF_CODES = {label: kind for kind, label in storage.PROOF_LABELS.items()}


def expense_date(value):
    if type(value) in {int, float} and value % 1 == 0:
        try:
            return (date(1899, 12, 30) + timedelta(days=value)).isoformat()
        except OverflowError:
            pass
    return value


def decode_row(kind, values):
    if kind == "expenses":
        identity, day, amount, description, project, _, files, analytics, url = values
        names = files.splitlines() if isinstance(files, str) else files
        record = {"id": identity, "date": expense_date(day), "amount": amount, "description": description,
                  "project": project or None, "url": url or None, "receipt_files": names,
                  "proof_kind": PROOF_CODES.get(analytics, analytics) if analytics else None}
    else:
        identity, ids, sent_at = values
        expense_ids = [item.strip() for item in ids.split(",")] if isinstance(ids, str) and ids.strip() else ids
        record = {"report_id": identity, "expense_ids": expense_ids, "sent_at": sent_at}
    try:
        if kind == "expenses":
            record = storage.parse_expense(record, identity)
        else:
            storage.parse_sent(record, identity)
    except ValueError as exc:
        return record, str(exc)
    return record, None


def encode_row(kind, record, *, id_column):
    if kind == "expenses":
        expense = storage.parse_expense(record, record["id"])
        files = expense["receipt_files"]
        confirmation = "Приложено: " + ", ".join(name.split("__", 2)[2] for name in files) if files else "Не приложено"
        values = [expense["date"], float(expense["amount"]), expense["description"], expense["project"] or "",
                  confirmation, "\n".join(files), storage.PROOF_LABELS[expense["proof_kind"]], expense["url"] or ""]
        values.insert(id_column - 1, expense["id"])
        return values
    return [record["report_id"], ", ".join(record["expense_ids"]), record.get("sent_at") or ""]


def snapshot_rows(workbook, folder_id):
    if (not isinstance(workbook, dict) or workbook.get("parent_id") != folder_id or workbook.get("name") != TITLE
            or not isinstance(workbook.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]+", workbook["id"])
            or not isinstance(workbook.get("tabs"), dict)):
        raise ValueError(f"В снимке нужна Google Таблица «{TITLE}» из подключённой папки.")
    tabs = {}
    rows = {}
    for kind, schema in TABS.items():
        tab = workbook["tabs"].get(kind)
        if not isinstance(tab, dict) or type(tab.get("sheet_id")) is not int or tab["sheet_id"] < 0:
            raise ValueError(f"В снимке отсутствует ID вкладки «{schema['title']}».")
        sheet_id = tab["sheet_id"]
        values = tab.get("rows")
        headers = schema["headers"]
        if not isinstance(values, list) or not values:
            raise ValueError(f"Проверьте заголовки вкладки «{schema['title']}».")
        if kind == "expenses" and values[0] == [headers[-1], *headers[:-1]]:
            headers = values[0]
        if values[0] != headers:
            raise ValueError(f"Проверьте заголовки вкладки «{schema['title']}».")
        id_position = headers.index("ID") if kind == "expenses" else 0
        tabs[kind] = {"sheet_id": sheet_id, "id_column": id_position + 1}
        pattern = storage.EXPENSE_ID if kind == "expenses" else storage.REPORT_ID
        for number, values_row in enumerate(values[1:], start=2):
            label = f"«{schema['title']}», строка {number}"
            if not isinstance(values_row, list) or len(values_row) > len(headers) or any(
                value is not None and type(value) not in {str, int, float, bool} for value in values_row
            ):
                raise ValueError(f"Некорректная строка {label}.")
            if all(value is None or value == "" for value in values_row):
                continue
            padded = ["" if value is None else value for value in values_row] + [""] * (len(headers) - len(values_row))
            identity = padded[id_position]
            if not isinstance(identity, str) or not pattern.fullmatch(identity):
                raise ValueError(f"В {label} нужен корректный ID в столбце {id_position + 1}.")
            relative = f"{kind}/{identity}.json"
            if relative in rows:
                raise ValueError(f"Обнаружен повтор ID {identity} во вкладке «{schema['title']}».")
            ordered = [identity, *padded[:id_position], *padded[id_position + 1:]]
            record, error = decode_row(kind, ordered)
            rows[relative] = (record, error, {"sheet_id": sheet_id, "row": number, "values": padded})
    if len({tab["sheet_id"] for tab in tabs.values()}) != len(tabs):
        raise ValueError("Для расходов и отправленных АО нужны разные вкладки Google Таблицы.")
    return tabs, rows
