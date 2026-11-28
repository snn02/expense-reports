from datetime import date
from decimal import Decimal
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from . import export_xlsx, storage
from .mail import valid_address
from .report_template import load_template


MAX_REPORT_ROWS = 1_048_576 - 5  # Four heading rows and one total row.


def format_day(value):
    return date.fromisoformat(value).strftime("%d.%m.%Y")


def source_hash(expenses, receipts):
    contents = {"expenses": sorted(expenses, key=lambda entry: entry["id"]), "receipts": sorted(receipts)}
    return hashlib.sha256(storage.json_bytes(contents)).hexdigest()


def check_sources(data, draft, expenses):
    expected = draft.get("source_hash")
    if expected is None:
        raise ValueError("Черновик создан без проверки исходных данных. Подготовьте отчёт заново.")
    included = set(draft["expense_ids"])
    records = [entry for entry in expenses if entry["id"] in included]
    receipts = (
        (path.name, storage.file_hash(path))
        for entry in records for path in storage.evidence_files(data, entry["id"])
    )
    if source_hash(records, receipts) != expected:
        raise ValueError("Расходы или подтверждения изменились. Подготовьте отчёт заново.")


def prepare(data, selected, recipient, include_missing=False, start=None, end=None):
    if not selected:
        raise ValueError("В выбранном диапазоне нет расходов для отчёта.")
    if recipient:
        valid_address(recipient)
    report_id = f"AO-{storage.moscow_now():%Y%m%d}-{uuid.uuid4().hex[:8]}"
    folder = data / "reports" / report_id
    rows, included, copies, skipped, prepared = [], [], [], [], []
    workbook = f"{report_id}.xlsx"
    for expense in selected:
        sources = storage.evidence_files(data, expense["id"])
        if not sources and not include_missing:
            skipped.append(expense["id"])
            continue
        kind = storage.effective_proof_kind(expense, sources)
        prepared.append((storage.proof_group(kind), expense, sources))

    for group, expense, sources in sorted(prepared, key=lambda entry: (entry[0], entry[1]["date"], entry[1]["id"])):
        included.append(expense)
        attachments = []
        for number, source in enumerate(sources, start=1):
            label = storage.safe_stem(expense["description"], 32)
            original = source.name.split("__", 2)[2]
            original_stem = storage.safe_stem(Path(original).stem, 28)
            name = f"{len(rows) + 1:02d}_{label}_{number:02d}_{original_stem}{source.suffix}"
            copies.append((source, name))
            attachments.append(f"{Path(original).stem.replace('_', ' ')} — {name}")
        rows.append({**expense, "proof": "\n".join(attachments) or storage.MISSING_PROOF,
                     "proof_group": storage.PROOF_GROUPS[group]})
    if not rows:
        return {"report_id": None, "excluded_without_proof": skipped}
    if len(rows) > MAX_REPORT_ROWS:
        raise ValueError("Разделите расходы на несколько отчётов, чтобы уложиться в ограничение Excel по числу строк.")

    start = start or min(row["date"] for row in rows)
    end = end or max(row["date"] for row in rows)
    period = f"с {format_day(start)} по {format_day(end)}"
    total = sum(Decimal(row["amount"]) for row in rows)
    body = f"Добрый день!\n\nПрилагаю авансовый отчёт {report_id} за период {period} на сумму {total:.2f} руб. и подтверждающие документы."
    if any(row["proof"] == storage.MISSING_PROOF for row in rows):
        body += "\nРасходы без подтверждений отмечены в таблице."
    draft = {
        "report_id": report_id,
        "from": start,
        "until": end,
        "to": recipient,
        "subject": f"Авансовый отчёт {report_id} за период {period}",
        "body": body + "\n",
        "expense_ids": [row["id"] for row in rows],
        "total": f"{total:.2f}",
        "attachments": [workbook] + [name for _, name in copies],
    }
    template = load_template({"from": format_day(start), "until": format_day(end), "report_id": report_id})
    folder.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder.parent, prefix=".draft-") as temporary:
        stage = Path(temporary)
        storage.atomic_write(stage / workbook, lambda stream: export_xlsx.render(stream, rows, total, template))
        for source, name in copies:
            storage.copy_file(source, stage / name)
        draft["attachment_hashes"] = {name: storage.file_hash(stage / name) for name in draft["attachments"]}
        receipt_hashes = ((source.name, draft["attachment_hashes"][name]) for source, name in copies)
        draft["source_hash"] = source_hash(included, receipt_hashes)
        storage.write_json(stage / "draft.json", draft)
        stage.rename(folder)
    return {"report_id": report_id, "folder": str(folder), "draft": draft, "excluded_without_proof": skipped}
