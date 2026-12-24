import argparse
from datetime import date
from decimal import Decimal
import json
import mimetypes
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
import uuid

from . import agent_mail_client, google_sheets, mail, report, storage, synchronization


ROOT = Path(__file__).resolve().parent.parent
MAX_DOWNLOAD = 30 * 1024 * 1024
GOOGLE_FOLDER_URL = re.compile(r"https://drive\.google\.com/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]+)/?(?:\?[^#\s]*)?")


def arguments():
    parser = argparse.ArgumentParser(description="Личный агент авансовых отчётов")
    parser.add_argument("--config", type=Path, default=ROOT / "config.local.json")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup-status", help="проверить, выбран ли режим работы")
    add = commands.add_parser("add", help="записать расход")
    add.add_argument("--date", default=storage.moscow_now().date().isoformat())
    add.add_argument("--amount", required=True)
    add.add_argument("--description", required=True)
    add.add_argument("--project")
    add.add_argument("--url")
    add.add_argument("--download", action="store_true")
    add.add_argument("--file", type=Path, action="append", default=[])
    attach = commands.add_parser("attach", help="добавить подтверждение к расходу")
    attach.add_argument("id")
    attach.add_argument("--file", type=Path, action="append", required=True)
    classify = commands.add_parser("classify", help="указать вид уже приложенного подтверждения")
    classify.add_argument("id")
    for command in (add, attach, classify):
        command.add_argument("--proof-kind", choices=[kind for kind in storage.PROOF_LABELS if kind != "missing"],
                             required=command is classify)
    listing = commands.add_parser("list", help="показать расходы без отправленного АО")
    listing.add_argument("--all", action="store_true")
    prepare = commands.add_parser("prepare", help="сформировать .xlsx и черновик письма")
    choice = prepare.add_mutually_exclusive_group(required=True)
    choice.add_argument("--all", action="store_true")
    choice.add_argument("--id", action="append")
    prepare.add_argument("--from", dest="start", type=date.fromisoformat)
    prepare.add_argument("--until", dest="end", type=date.fromisoformat)
    prepare.add_argument("--include-missing", action="store_true")
    prepare.add_argument("--to")
    for name, help_text in (("preview", "показать черновик письма"), ("send", "отправить подтверждённый отчёт")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("report_id")
        if name == "preview":
            command.add_argument("--to", help="указать адрес в черновике")
            copies = command.add_mutually_exclusive_group()
            copies.add_argument("--cc", action="append", help="заменить список копий (можно повторять)")
            copies.add_argument("--clear-cc", action="store_const", const=[], dest="cc", help="убрать все копии")
        else:
            command.add_argument("--confirm", required=True, action="store_true")
    resolve = commands.add_parser("resolve-send", help="зафиксировать проверенный вручную результат SMTP")
    resolve.add_argument("report_id")
    resolve.add_argument("outcome", choices=("accepted", "not-sent"))
    sync = commands.add_parser("sync", help="сверить локальный реестр и Google Таблицу")
    sync.add_argument("--legacy-drive", action="store_true", help="импортировать прежние JSON, оставляя файлы Drive без изменений")
    sync.add_argument("--snapshot", type=Path, metavar="DIR", help="локальный снимок, полученный через коннектор")
    sync_action = sync.add_mutually_exclusive_group()
    sync_action.add_argument("--apply", metavar="PLAN_ID", help="применить согласованный план сверки")
    sync_action.add_argument("--import-only", metavar="PLAN_ID",
                             help="принять только новые данные Google по безопасному плану")
    sync.add_argument("--use-local", metavar="PATH", action="append", default=[], help="выбрать локальную версию конфликта")
    sync.add_argument("--use-google", metavar="PATH", action="append", default=[], help="выбрать версию из Google")
    commands.add_parser("migrate", help="подготовить expenses.yaml и обновить ссылки на файлы")
    args = parser.parse_args()
    if args.command == "sync" and not args.apply and (args.use_local or args.use_google):
        sync.error("--use-local и --use-google требуют --apply PLAN_ID")
    if args.command == "sync" and args.apply and args.snapshot is None:
        sync.error("--apply требует актуальный --snapshot DIR")
    if args.command == "sync" and args.import_only and (args.snapshot is None or args.legacy_drive):
        sync.error("--import-only требует актуальный --snapshot DIR для Google Таблицы")
    return args


def download_receipt(data, expense_id, url):
    storage.validate_url(url)
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/pdf,image/*,*/*"})
    with urlopen(request, timeout=20) as response:
        storage.validate_url(response.geturl())
        content_type = response.headers.get_content_type()
        if content_type in {"text/html", "application/xhtml+xml"}:
            raise ValueError("По ссылке открылась веб-страница. Нужен скриншот или файл чека.")
        name = response.headers.get_filename() or Path(unquote(urlsplit(response.geturl()).path)).name
        if not re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", Path(name).suffix):
            suffix = mimetypes.guess_extension(content_type) or ".bin"
            name = "чек" + suffix
        name = storage.safe_stem(Path(name).stem) + Path(name).suffix
        with tempfile.TemporaryDirectory(dir=data) as directory:
            path = Path(directory) / name
            with path.open("xb") as stream:
                remaining = MAX_DOWNLOAD
                while chunk := response.read(min(65536, remaining + 1)):
                    if len(chunk) > remaining:
                        raise ValueError("Файл подтверждения превышает 30 МБ.")
                    stream.write(chunk)
                    remaining -= len(chunk)
            return storage.add_evidence(data, expense_id, path)


def configured_folder(config):
    url = config.get("google_folder_url")
    return GOOGLE_FOLDER_URL.fullmatch(url) if isinstance(url, str) else None


def sync_command(data, config, request):
    if config["mode"] == "local":
        return {"mode": "local", "status": "not_configured"}
    folder = configured_folder(config)
    if not folder:
        return {"mode": "google", "status": "not_configured", "warning": "Укажите ссылку на папку в google_folder_url."}
    targets = {"mode": "google", "backend": "legacy_drive" if request.legacy_drive else "sheets",
               "folder_id": folder[1], "folder_url": folder[0]}
    if not request.legacy_drive:
        targets.update(spreadsheet_name=google_sheets.TITLE, tabs=google_sheets.TABS)
    if request.snapshot is None:
        return {**targets, "status": "connector_required"}
    cloud = request.snapshot.resolve()
    if cloud == data or data in cloud.parents or cloud in data.parents:
        raise ValueError("Поместите временный снимок коннектора за пределами data/.")
    plan = synchronization.SyncPlan(data, cloud, folder[1], spreadsheet=not request.legacy_drive)
    pending = pending_sends(data, {}) if plan.incoming_sent else {}
    review = {"mode": "google", **plan.review(pending)}
    plan_id = request.import_only or request.apply
    if not plan_id:
        return review
    if plan_id != plan.id:
        return {**review, "status": "stale", "warning": "Хранилища изменились после сверки. Проверьте новый план."}
    if request.import_only:
        return {"mode": "google", **plan.apply(review, {}, import_only=True)}
    choices = {}
    for side, paths in (("local", request.use_local), ("google", request.use_google)):
        for path in paths:
            key = path.replace("\\", "/").casefold()
            if key in choices:
                raise ValueError(f"Для {path} укажите ровно одну версию.")
            choices[key] = side

    return {"mode": "google", **plan.apply(review, choices)}


def pending_sends(data, sent):
    pending = {}
    for state in (data / "reports").glob("*/sending.json"):
        if not storage.REPORT_ID.fullmatch(state.parent.name):
            continue
        draft = storage.read_json(state.parent / "draft.json")
        for expense_id in draft["expense_ids"]:
            if expense_id not in sent:
                pending[expense_id] = draft["report_id"]
    return pending


def record_command(args, data):
    records = storage.read_expense_records(data)
    if args.command == "add":
        expense_id = uuid.uuid4().hex[:storage.SHORT_EXPENSE_ID_LENGTH]
        while expense_id in records:
            expense_id = uuid.uuid4().hex[:storage.SHORT_EXPENSE_ID_LENGTH]
        record = storage.make_expense(expense_id, args.date, args.amount, args.description, args.project, args.url)
        if args.download and not args.url:
            raise ValueError("Для скачивания укажите --url.")
    else:
        if args.id not in records:
            raise ValueError("Расход не найден. Возьмите его идентификатор из списка.")
        expense_id = args.id
        record = records[expense_id]
    warnings = []
    before = set(storage.evidence_files(data, expense_id))
    try:
        for path in getattr(args, "file", ()):
            storage.add_evidence(data, expense_id, path.resolve())
        if args.command == "add" and args.download:
            try:
                download_receipt(data, expense_id, args.url)
            except (OSError, ValueError) as exc:
                warnings.append(f"Чек по ссылке не сохранён. {exc}")
        kind = args.proof_kind
        if kind and not storage.evidence_files(data, expense_id):
            if not warnings:
                raise ValueError("Сначала приложите или синхронизируйте файл подтверждения.")
            kind = None
        record = storage.with_receipt_files(data, record, kind=kind)
        records[expense_id] = record
        storage.write_expense_records(data, records)
    except Exception:
        for path in set(storage.evidence_files(data, expense_id)) - before:
            path.unlink(missing_ok=True)
        raise
    return {**record, "receipts": [p.name for p in storage.evidence_files(data, expense_id)], "warnings": warnings}


def prepare_command(args, data, expenses, reported, pending):
    available = {item["id"]: item for item in expenses if item["id"] not in reported and item["id"] not in pending}
    if args.id:
        unknown = set(args.id) - available.keys()
        if unknown:
            raise ValueError("Выбраны неизвестные, уже отправленные или ожидающие проверки расходы: " + ", ".join(sorted(unknown)))
    if args.start and args.end and args.start > args.end:
        raise ValueError("Начало периода позже окончания.")
    start = args.start.isoformat() if args.start else None
    end = args.end.isoformat() if args.end else None
    records = [
        entry for expense_id, entry in available.items()
        if (args.all or expense_id in args.id)
        and (not start or entry["date"] >= start)
        and (not end or entry["date"] <= end)
    ]
    result = report.prepare(data, records, args.to, args.include_missing, start, end)
    if result["report_id"]:
        result["draft"] = public_draft(result["draft"])
    return result


def public_draft(draft):
    return {key: value for key, value in draft.items() if key not in {"attachment_hashes", "source_hash"}}


def check_attachments(folder, draft):
    names = draft.get("attachments")
    hashes = draft.get("attachment_hashes")
    if (not isinstance(names, list) or not names or names[0] != f"{draft['report_id']}.xlsx"
            or not isinstance(hashes, dict) or len(names) != len(hashes)
            or any(not isinstance(n, str) or not n or n in (".", "..") or Path(n).name != n or ":" in n
                   for n in names)
            or set(names) != set(hashes)):
        raise ValueError("Состав вложений изменился. Подготовьте отчёт заново.")
    for name in names:
        path = folder / name
        if path.is_symlink() or not path.is_file() or storage.file_hash(path) != hashes[name]:
            raise ValueError("Вложения изменились. Подготовьте отчёт заново.")


def write_sent(data, draft):
    manifest = {
        "report_id": draft["report_id"], "expense_ids": draft["expense_ids"],
        "sent_at": storage.moscow_now().isoformat(timespec="seconds"),
    }
    storage.write_json(data / "sent" / f"{draft['report_id']}.json", manifest)
    return manifest


def report_command(args, data, config):
    if not storage.REPORT_ID.fullmatch(args.report_id):
        raise ValueError("Укажите номер АО из черновика.")
    folder = data / "reports" / args.report_id
    path = folder / "draft.json"
    if not path.is_file():
        raise ValueError("Черновик АО не найден на этом компьютере.")
    draft = storage.read_json(path)
    if draft["report_id"] != args.report_id:
        raise ValueError("Номер черновика не совпадает с папкой отчёта.")
    sent_path = data / "sent" / f"{args.report_id}.json"
    already_sent = sent_path.is_file()
    if already_sent:
        storage.parse_sent(storage.read_json(sent_path), args.report_id)
    sending = folder / "sending.json"
    if args.command == "preview":
        if args.to is not None or args.cc is not None:
            if already_sent or sending.exists():
                raise ValueError("Адрес можно изменить в черновике до попытки отправки.")
            if args.to is not None:
                draft["to"] = mail.valid_address(args.to)
            if args.cc is not None:
                draft["cc"] = [mail.valid_address(address) for address in args.cc]
        preview = public_draft(draft)
        preview.setdefault("cc", [])
        preview["period_from"] = draft["from"]
        if "agent_mail" in config:
            preview["from"] = None
        if sending.exists() and not already_sent:
            attempt = storage.read_json(sending)
            preview["state"] = attempt.get("state", "unknown")
            if "refused_indices" in attempt:
                preview["refused_indices"] = attempt["refused_indices"]
        if "agent_mail" in config and draft["to"] and not already_sent and not sending.exists():
            check_attachments(folder, draft)
            delivery = agent_mail_client.deliver(config["agent_mail"], draft, folder, confirm=False)
            preview["from"] = delivery["from"]
        if args.to is not None or args.cc is not None:
            storage.write_json(path, draft)
        return {**preview, "folder": str(folder), "sent": already_sent,
                "requires_smtp_review": sending.exists() and not already_sent}
    if already_sent:
        return {"report_id": args.report_id, "sent": True, "already_sent": True}
    if args.command == "resolve-send":
        if not sending.is_file():
            raise ValueError("Нет попытки отправки, требующей проверки.")
        if args.outcome == "not-sent":
            if storage.read_json(sending).get("state") == "partial":
                raise ValueError("Часть адресатов уже принята SMTP. Сверьте доставку и не повторяйте весь отчёт.")
            sending.unlink()
            return {"report_id": args.report_id, "sent": False}
    elif sending.exists():
        raise ValueError("Предыдущая попытка не подтверждена. Проверьте письмо у получателя и используйте resolve-send.")
    reported = storage.load_reported(data)
    pending = pending_sends(data, reported)
    for expense_id in draft["expense_ids"]:
        if expense_id in reported or (expense_id in pending and pending[expense_id] != args.report_id):
            raise ValueError("Часть расходов уже вошла в письмо или ожидает проверки SMTP. Подготовьте новый АО.")
    if args.command == "resolve-send":
        result = {**write_sent(data, draft), "sent": True}
        sending.unlink()
        return result
    if not draft["to"]:
        raise ValueError("Для отправки сначала укажите адрес получателя в черновике.")
    report.check_sources(data, draft, storage.load_expenses(data))
    check_attachments(folder, draft)
    if "agent_mail" in config:
        agent_mail_client.deliver(config["agent_mail"], draft, folder, confirm=False)
        # Recheck the approved copies after the preview subprocess has returned.
        check_attachments(folder, draft)
    else:
        settings = config.get("smtp")
        mail.validate_settings(settings)
        account, password = mail.smtp_credentials(settings)
        message = mail.build_message(draft, folder, account)
    attempt = {"attempted_at": storage.moscow_now().isoformat(timespec="seconds")}
    storage.write_json(sending, attempt)
    try:
        if "agent_mail" in config:
            agent_mail_client.deliver(config["agent_mail"], draft, folder, confirm=True)
        else:
            mail.send_message(message, settings, account, password)
    except mail.MailUncertain as exc:
        storage.write_json(sending, {**attempt, **exc.details})
        raise
    except mail.MailNotSent:
        sending.unlink(missing_ok=True)
        raise
    result = {**write_sent(data, draft), "sent": True}
    sending.unlink(missing_ok=True)
    return result


def read_config(path):
    config = storage.read_json(path)
    if not isinstance(config, dict):
        raise ValueError("Файл конфигурации должен содержать JSON-объект.")
    return config


def setup_status(path):
    config = read_config(path) if path.is_file() else {}
    mode = config.get("mode")
    folder = configured_folder(config)
    result = {"status": "setup_required"}
    if folder:
        result["folder_url"] = folder[0]
    if config.get("setup_pending") is True or mode not in ("local", "google"):
        return result
    result["mode"] = mode
    if mode == "local" or folder:
        result["status"] = "configured"
    return result


def run(args):
    if args.command == "setup-status":
        return setup_status(args.config)
    if not args.config.is_file():
        raise ValueError("Запустите install.ps1, чтобы выбрать режим и создать config.local.json.")
    config = read_config(args.config)
    if config.get("mode") not in ("local", "google"):
        raise ValueError("Выберите режим работы через install.ps1.")
    data = args.config.resolve().parent / "data"
    with storage.project_lock(data):
        if args.command == "sync":
            return sync_command(data, config, args)
        if args.command == "migrate":
            return storage.migrate_register(data)
        if args.command in {"add", "attach", "classify"}:
            result = record_command(args, data)
        elif args.command in {"list", "prepare"}:
            expenses = storage.load_expenses(data)
            reported = storage.load_reported(data)
            pending = pending_sends(data, reported)
            if args.command == "list":
                rows = []
                for entry in expenses:
                    expense_id = entry["id"]
                    if expense_id in reported and not args.all:
                        continue
                    sources = storage.evidence_files(data, expense_id)
                    receipts = [path.name.split("__", 2)[2] for path in sources]
                    rows.append({**entry, "receipts": receipts, "proof_kind": storage.effective_proof_kind(entry, sources),
                                 "report_id": reported.get(expense_id),
                                 "pending_smtp_review": pending.get(expense_id)})
                result = {"expenses": rows, "total": f"{sum((Decimal(e['amount']) for e in rows), Decimal(0)):.2f}"}
            else:
                result = prepare_command(args, data, expenses, reported, pending)
        else:
            result = report_command(args, data, config)
        return {**result, "storage": {"mode": config["mode"]}}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        result = run(arguments())
    except mail.MailUncertain as exc:
        print(json.dumps({"error": str(exc), **exc.details}, ensure_ascii=False))
        return 1
    except (ValueError, KeyError, TypeError, OSError, mail.MailNotSent) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
