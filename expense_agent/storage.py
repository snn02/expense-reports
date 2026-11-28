import hashlib
import json
import os
import re
import shutil
import sys
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SHORT_EXPENSE_ID_LENGTH = 12
EXPENSE_ID = re.compile(rf"[0-9a-f]{{{SHORT_EXPENSE_ID_LENGTH}}}(?:[0-9a-f]{{20}})?")
REPORT_ID = re.compile(r"AO-\d{8}-[0-9a-f]{8}")
RECEIPT_NAME = re.compile(EXPENSE_ID.pattern + r"__[0-9a-f]{8}__[\w.-]+")
SHARED_FILES = {
    "receipts": RECEIPT_NAME,
    "expenses": re.compile(EXPENSE_ID.pattern + r"\.json"),
    "sent": re.compile(REPORT_ID.pattern + r"\.json"),
}
MISSING_PROOF = "Подтверждение отсутствует"
EXPENSE_REGISTER = "expenses.yaml"
PROOF_LABELS = {
    "fiscal": "Фискальный чек",
    "stamped_ru_invoice": "Накладная на русском с печатью",
    "review": "Нужна проверка",
    "foreign": "Иностранный документ",
    "missing": "Нет подтверждения",
}
ACCEPTED_PROOF = {"fiscal", "stamped_ru_invoice"}
PROOF_GROUPS = ("Подходит по правилу", "Нужна проверка", "Не подходит по правилу")


def moscow_now():
    try:
        moscow = ZoneInfo("Europe/Moscow")
    except ZoneInfoNotFoundError:
        from datetime import timezone, timedelta

        moscow = timezone(timedelta(hours=3))
    return datetime.now(moscow)


def read_json(path):
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def atomic_write(path, write, *, commit=os.replace):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        commit(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def json_bytes(data):
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


def write_json(path, data):
    atomic_write(path, lambda stream: stream.write(json_bytes(data)))


def copy_file(source, target, *, commit=os.replace):
    def copy(stream):
        with source.open("rb") as original:
            shutil.copyfileobj(original, stream)

    atomic_write(target, copy, commit=commit)


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@contextmanager
def project_lock(data):
    import msvcrt

    data.mkdir(parents=True, exist_ok=True)
    with (data / "run.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise ValueError("Агент уже выполняет другую команду. Повторите после её завершения.") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def normalize_amount(value):
    try:
        amount = Decimal(str(value).replace(" ", "").replace("\u00a0", "").replace(",", "."))
        if amount.is_finite() and 0 < amount <= Decimal("999999999999.99"):
            rounded = amount.quantize(Decimal("0.01"))
            if amount == rounded:
                return str(rounded)
    except InvalidOperation:
        pass
    raise ValueError("Сумма должна быть положительной и содержать до двух знаков после запятой.")


def validate_url(value):
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Нужна ссылка на чек по HTTP или HTTPS без встроенных учётных данных.")
    return value


def make_expense(expense_id, day, amount, description, project=None, url=None):
    parsed_date = date.fromisoformat(day)
    description = description.strip()
    if not description:
        raise ValueError("Нужно описание расхода.")
    return {
        "id": expense_id,
        "date": parsed_date.isoformat(),
        "amount": normalize_amount(amount),
        "description": description,
        "project": project.strip() or None if project else None,
        "url": validate_url(url) if url else None,
    }


def parse_expense(record, expense_id):
    if not isinstance(record, dict) or record.get("id") != expense_id:
        raise ValueError("Идентификатор расхода не совпадает с именем файла.")
    try:
        expense = make_expense(
            expense_id, record["date"], record["amount"], record["description"],
            record.get("project"), record.get("url"),
        )
        return {**expense, **proof_metadata(expense_id, record.get("receipt_files", []), record.get("proof_kind"))}
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"Некорректные поля расхода {expense_id}: {exc}") from exc


def proof_metadata(expense_id, files, kind=None):
    if not isinstance(files, list) or any(
        not isinstance(name, str) or not RECEIPT_NAME.fullmatch(name) or not name.startswith(f"{expense_id}__")
        for name in files
    ):
        raise ValueError(f"Файлы подтверждения должны относиться к расходу {expense_id}.")
    if len({name.casefold() for name in files}) != len(files):
        raise ValueError(f"В расходе {expense_id} повторяется имя файла подтверждения.")
    kind = kind if kind is not None else "review" if files else "missing"
    if kind not in PROOF_LABELS or bool(files) == (kind == "missing"):
        raise ValueError("Вид подтверждения должен соответствовать наличию приложенных файлов.")
    return {"receipt_files": sorted(files), "proof_kind": kind}


def proof_group(kind):
    if kind in ACCEPTED_PROOF:
        return 0
    if kind == "review":
        return 1
    return 2


def effective_proof_kind(expense, sources):
    if not sources:
        return "missing"
    if {name.casefold() for name in expense.get("receipt_files", [])} - {path.name.casefold() for path in sources}:
        return "review"
    return expense.get("proof_kind") or "review"


def yaml_library():
    vendor = Path(__file__).resolve().parent.parent / "vendor" / "pyyaml-6.0.3.zip"
    if not vendor.is_file():
        raise ValueError(f"Отсутствует библиотека vendor/{vendor.name}.")
    sys.path.insert(0, str(vendor))
    try:
        import yaml
    finally:
        sys.path.remove(str(vendor))
    return yaml


def read_expense_records(data, *, validate_fields=True):
    register = data / EXPENSE_REGISTER
    if not register.exists():
        records = {}
        for path in sorted((data / "expenses").glob("*.json")):
            if EXPENSE_ID.fullmatch(path.stem):
                record = read_json(path)
                if validate_fields:
                    parse_expense(record, path.stem)
                records[path.stem] = record
        return records

    yaml = yaml_library()

    class RegisterLoader(yaml.SafeLoader):
        def construct_register_timestamp(self, node):
            try:
                return self.construct_yaml_timestamp(node)
            except (AttributeError, ValueError):
                return self.construct_scalar(node)

    RegisterLoader.add_constructor("tag:yaml.org,2002:timestamp", RegisterLoader.construct_register_timestamp)
    try:
        entries = yaml.load(register.read_text(encoding="utf-8-sig"), Loader=RegisterLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"Ошибка в {EXPENSE_REGISTER}: {exc}") from exc
    if not isinstance(entries, list):
        raise ValueError(f"В {EXPENSE_REGISTER} ожидается список расходов.")
    records = {}
    for record in entries:
        expense_id = record.get("id") if isinstance(record, dict) else None
        if not isinstance(expense_id, str) or not EXPENSE_ID.fullmatch(expense_id) or expense_id in records:
            raise ValueError(f"Некорректный или повторяющийся идентификатор в {EXPENSE_REGISTER}.")
        if type(record.get("date")) is date:
            record = {**record, "date": record["date"].isoformat()}
        if validate_fields:
            parse_expense(record, expense_id)
        records[expense_id] = record
    return records


def write_expense_records(data, records, *, commit=os.replace):
    entries = sorted(records.values(), key=lambda item: (item["date"], item["id"]))
    contents = yaml_library().safe_dump(entries, allow_unicode=True, sort_keys=False).encode("utf-8")
    atomic_write(data / EXPENSE_REGISTER, lambda stream: stream.write(contents), commit=commit)


def load_expenses(data):
    records = read_expense_records(data, validate_fields=False)
    return sorted((with_receipt_files(data, parse_expense(record, expense_id)) for expense_id, record in records.items()),
                  key=lambda item: (item["date"], item["id"]))


def with_receipt_files(data, record, *, kind=None):
    names = (path.name for path in evidence_files(data, record["id"]))
    return with_receipt_names(record, names, kind=kind)


def with_receipt_names(record, names, *, kind=None):
    expense_id = record["id"]
    stored = record.get("receipt_files", [])
    files = {name.casefold(): name for name in stored}
    files.update((name.casefold(), name) for name in names)
    if kind is None:
        kind = record.get("proof_kind")
        if len(files) > len(stored) and kind not in ACCEPTED_PROOF:
            kind = "review"
    return {**record, **proof_metadata(expense_id, list(files.values()), kind)}


def migrate_register(data):
    records = read_expense_records(data)
    updated = {expense_id: with_receipt_files(data, record) for expense_id, record in records.items()}
    register = data / EXPENSE_REGISTER
    if updated != records or not register.exists():
        write_expense_records(data, updated)
    return {"register": str(register), "expenses": len(updated)}


def parse_sent(manifest, report_id):
    if not isinstance(manifest, dict) or manifest.get("report_id") != report_id:
        raise ValueError("Идентификатор отчёта не совпадает с именем файла.")
    ids = manifest.get("expense_ids")
    if not isinstance(ids, list) or any(not isinstance(value, str) or not EXPENSE_ID.fullmatch(value) for value in ids):
        raise ValueError("Нужен список идентификаторов расходов в отметке об отправке.")
    if len(ids) != len(set(ids)):
        raise ValueError("В отметке об отправке повторяется идентификатор расхода.")
    return ids


def load_reported(data):
    reported = {}
    for path in (data / "sent").glob("*.json"):
        if not REPORT_ID.fullmatch(path.stem):
            continue
        for expense_id in parse_sent(read_json(path), path.stem):
            if expense_id in reported:
                raise ValueError(f"Расход {expense_id} отмечен в двух отправленных отчётах.")
            reported[expense_id] = path.stem
    return reported


def safe_stem(text, limit=55):
    return re.sub(r"[^\w-]+", "_", text).strip("_.-")[:limit].rstrip("_.-") or "подтверждение"


def evidence_files(data, expense_id):
    return sorted(
        path for path in (data / "receipts").glob(f"{expense_id}__*")
        if RECEIPT_NAME.fullmatch(path.name) and path.is_file() and path.stat().st_size
    )


def add_evidence(data, expense_id, source):
    suffix = source.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        raise ValueError(f"У файла подтверждения нет узнаваемого расширения: {source.name}.")
    if not source.is_file() or not source.stat().st_size:
        raise ValueError(f"Файл подтверждения отсутствует или пуст: {source.name}.")
    digest = file_hash(source)
    for existing in evidence_files(data, expense_id):
        if file_hash(existing) == digest:
            return existing
    name = f"{expense_id}__{uuid.uuid4().hex[:8]}__{safe_stem(source.stem)}{suffix}"
    destination = data / "receipts" / name
    copy_file(source, destination)
    return destination
