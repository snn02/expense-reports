from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import hashlib
from itertools import groupby
import json
import os
import re

from . import google_sheets, storage


@dataclass(frozen=True)
class Version:
    side: str
    relative: str
    sha256: str
    size: int
    record: dict | None = None
    error: str | None = None
    contents: bytes | None = None

    def details(self):
        details = {"path": self.relative, "sha256": self.sha256, "bytes": self.size}
        if self.error:
            details["error"] = self.error
        if self.record is not None:
            details["record"] = self.record
        elif self.error and self.contents is not None:
            details["yaml"] = self.contents.decode("utf-8")
        return details


def read_version(path, folder, side):
    relative = f"{folder}/{path.name}"
    if folder == "receipts":
        size = path.stat().st_size
        return Version(side, relative, storage.file_hash(path), size, error=None if size else "Пустой файл подтверждения.")

    raw = path.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        record = json.loads(raw.decode("utf-8-sig"))
        if folder == "expenses":
            record = storage.parse_expense(record, path.stem)
        else:
            storage.parse_sent(record, path.stem)
    except ValueError as exc:
        return Version(side, relative, sha256, len(raw), error=str(exc))
    return Version(side, relative, sha256, len(raw), record=record)


def local_expense_version(expense_id, record):
    relative = f"expenses/{expense_id}.json"
    raw = None
    error = None
    try:
        raw = storage.json_bytes(record)
        details = storage.parse_expense(record, expense_id)
    except (ValueError, TypeError, RecursionError) as exc:
        error = str(exc)
        details = json.loads(raw) if raw is not None and isinstance(record, dict) else None
        raw = storage.yaml_library().safe_dump(record, allow_unicode=True, sort_keys=False).encode("utf-8")
    return Version("local", relative, hashlib.sha256(raw).hexdigest(), len(raw), details, error, raw)


def snapshot(root, side, folders=storage.SHARED_FILES):
    versions = {}
    for folder, pattern in storage.SHARED_FILES.items():
        if folder not in folders:
            continue
        if side == "local" and folder == "expenses":
            for expense_id, record in storage.read_expense_records(root, validate_fields=False).items():
                version = local_expense_version(expense_id, record)
                versions[version.relative] = version
            continue
        try:
            paths = sorted((root / folder).iterdir())
        except FileNotFoundError:
            continue
        for path in paths:
            if not pattern.fullmatch(path.name):
                continue
            if path.is_symlink() or not path.is_file():
                raise OSError(f"Ожидался обычный файл в {side}: {folder}/{path.name}.")
            version = read_version(path, folder, side)
            key = version.relative.casefold()
            if key in versions:
                raise OSError(f"Совпадающие без учёта регистра имена в {side}: {versions[key].relative} и {version.relative}.")
            versions[key] = version
    return versions


def validate_connector_index(root, index, folder_id, versions):
    if not isinstance(index, dict) or index.get("folder_id") != folder_id or not isinstance(index.get("files"), list):
        raise ValueError("Проверьте folder_id и список файлов в index.json снимка коннектора.")
    metadata = {}
    ids = set()
    for item in index["files"]:
        if not isinstance(item, dict):
            raise ValueError("Некорректная запись в index.json.")
        path = item.get("path", "")
        file_id = item.get("id", "")
        if not isinstance(path, str) or not isinstance(file_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
            raise ValueError("В index.json нужны корректные path и id файла.")
        key = path.casefold()
        if key in metadata or file_id in ids:
            raise ValueError(f"Повторяющийся путь или ID файла Google Drive: {path}.")
        if key not in versions or versions[key].relative != path:
            raise ValueError(f"В снимке отсутствует файл из index.json: {path}.")
        version, md5 = item.get("version"), item.get("md5")
        if isinstance(version, str) and version.isdigit() and isinstance(md5, str) and re.fullmatch(r"[0-9a-f]{32}", md5):
            with (root / path).open("rb") as stream:
                if hashlib.file_digest(stream, "md5").hexdigest() != md5:
                    raise ValueError(f"Файл снимка не совпадает с версией Google Drive: {path}.")
            metadata[key] = {"id": file_id, "version": version, "md5": md5}
        else:
            modified, digest = item.get("modified_time"), item.get("sha256")
            try:
                timestamp = datetime.fromisoformat(modified)
            except (TypeError, ValueError):
                raise ValueError(f"Для файла {path} в снимке нужны дата изменения и SHA-256.") from None
            if timestamp.utcoffset() is None or digest != versions[key].sha256:
                raise ValueError(f"Не удалось проверить дату изменения или SHA-256 файла {path}.")
            metadata[key] = {"id": file_id, "modified_time": modified, "sha256": digest}
        ids.add(file_id)
    if metadata.keys() != versions.keys():
        raise ValueError("Снимок содержит файлы, которых нет в index.json.")
    return metadata


def comparable_record(version):
    record = version.record
    if record is not None and not version.error and version.relative.startswith("expenses/"):
        return {**record, "receipt_files": sorted(name.casefold() for name in record["receipt_files"])}
    return record


def equal(local, google):
    if local.error or google.error:
        return False
    if local.record is not None and google.record is not None:
        return comparable_record(local) == comparable_record(google)
    return local.sha256 == google.sha256


def duplicate_sends(versions):
    claims = defaultdict(set)
    for version in versions:
        if version.relative.startswith("sent/") and not version.error:
            report_id = version.record["report_id"]
            for expense_id in version.record["expense_ids"]:
                claims[expense_id].add(report_id)
    return [
        {"expense_id": expense_id, "report_ids": sorted(reports)}
        for expense_id, reports in sorted(claims.items()) if len(reports) > 1
    ]


class SyncPlan:
    def __init__(self, data, cloud, folder_id, *, spreadsheet):
        if not cloud.is_dir():
            raise OSError("Локальный снимок Google недоступен.")
        google_folders = ("receipts",) if spreadsheet else storage.SHARED_FILES
        local = snapshot(data, "local")
        google = snapshot(cloud, "google", google_folders)
        index_path = cloud / "index.json"
        raw_index = index_path.read_bytes()
        self.index_hash = hashlib.sha256(raw_index).hexdigest()
        index = json.loads(raw_index.decode("utf-8-sig"))
        self.metadata = validate_connector_index(cloud, index, folder_id, google)
        self.tabs = {}
        self.spreadsheet_id = None
        if spreadsheet:
            workbook = index.get("spreadsheet")
            self.tabs, rows = google_sheets.snapshot_rows(workbook, folder_id)
            self.spreadsheet_id = workbook["id"]
            for relative, (record, error, position) in rows.items():
                raw = storage.json_bytes(record)
                key = relative.casefold()
                google[key] = Version("google", relative, hashlib.sha256(raw).hexdigest(), len(raw),
                                      record=record, error=error, contents=raw)
                self.metadata[key] = position
        fingerprint = [str(data), folder_id, self.spreadsheet_id, self.tabs, sorted(self.metadata.items()), *(
            sorted((version.relative, version.sha256) for version in entries.values())
            for entries in (local, google)
        )]
        self.id = hashlib.sha256(json.dumps(fingerprint, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
        self.roots = {"local": data, "google": cloud}
        self.copies = []
        self.conflicts = {}
        self.unchanged = []
        self.orphan_receipts = []
        self.receipt_names = defaultdict(dict)
        for version in (*local.values(), *google.values()):
            if version.relative.startswith("receipts/") and not version.error:
                name = version.relative.split("/", 1)[1]
                expense_id = name.split("__", 1)[0]
                self.receipt_names[expense_id][name.casefold()] = name
        available_paths = local.keys() | google.keys()
        missing = {
            (version.record["id"], name)
            for version in (*local.values(), *google.values())
            if version.relative.startswith("expenses/") and not version.error
            for name in version.record["receipt_files"]
            if f"receipts/{name.casefold()}" not in available_paths
        }
        self.missing_receipts = [{"expense_id": expense_id, "name": name} for expense_id, name in sorted(missing)]
        self.link_repairs = []
        if spreadsheet:
            for version in (*local.values(), *google.values()):
                if version.relative.startswith("expenses/") and not version.error:
                    files = self.additional_receipts(version)
                    if files:
                        self.link_repairs.append({"path": version.relative, "side": version.side, "files": files})
        self.sheet_link_repairs = {repair["path"].casefold() for repair in self.link_repairs if repair["side"] == "google"}
        for key in dict.fromkeys((*local, *google)):
            left, right = local.get(key), google.get(key)
            if key.startswith("receipts/"):
                expense_id = key.split("/", 1)[1].split("__", 1)[0]
                expense_key = f"expenses/{expense_id}.json"
                if expense_key not in local and expense_key not in google:
                    self.orphan_receipts.append({
                        "path": (left or right).relative,
                        "local": left.details() if left else None,
                        "google": right.details() if right else None,
                    })
                    continue
            if left and right:
                if equal(left, right):
                    self.unchanged.append(left)
                else:
                    self.conflicts[key] = {"local": left, "google": right}
            else:
                self.copies.append(left or right)
        self.incoming_sent = [
            version.record for version in self.copies
            if spreadsheet and version.side == "google" and version.relative.startswith("sent/") and not version.error
        ]

    def additional_receipts(self, version):
        record = version.record
        current = {name.casefold(): name for name in record["receipt_files"]}
        return sorted(name for key, name in self.receipt_names[record["id"]].items()
                      if key not in current or (version.side == "google" and current[key] != name))

    def review(self, pending):
        conflicts = []
        invalid = [version for version in self.copies if version.error]
        possible_versions = [*self.unchanged, *self.copies]
        for pair in self.conflicts.values():
            local, google = pair["local"], pair["google"]
            conflict = {"path": local.relative, "local": local.details(), "google": google.details()}
            if local.record is not None and google.record is not None:
                left, right = comparable_record(local), comparable_record(google)
                conflict["changed_fields"] = sorted(
                    key for key in left.keys() | right.keys() if key not in left or key not in right or left[key] != right[key]
                )
            if local.error and google.error:
                invalid.extend((local, google))
            conflicts.append(conflict)
            possible_versions.extend(pair.values())

        duplicate = duplicate_sends(possible_versions)
        status = "in_sync"
        if conflicts or invalid or duplicate:
            status = "conflicts"
        elif self.copies or self.orphan_receipts or self.missing_receipts or self.link_repairs:
            status = "review"
        only_google = [v.details() for v in self.copies if v.side == "google"]
        expense_ids = {
            version.record["id"] for version in possible_versions
            if version.relative.startswith("expenses/") and not version.error
        }
        pending_conflicts = []
        unknown_expenses = []
        draft_collisions = []
        for manifest in self.incoming_sent:
            if (self.roots["local"] / "reports" / manifest["report_id"] / "draft.json").is_file():
                draft_collisions.append(manifest["report_id"])
            for expense_id in manifest["expense_ids"]:
                claim = {"expense_id": expense_id, "report_id": manifest["report_id"]}
                if expense_id in pending:
                    pending_conflicts.append({**claim, "local_report_id": pending[expense_id]})
                if expense_id not in expense_ids:
                    unknown_expenses.append(claim)
        auto_import_ready = self.spreadsheet_id is not None and status == "review" and bool(only_google) and not (
            self.orphan_receipts or self.missing_receipts or self.link_repairs or pending_conflicts or unknown_expenses
            or draft_collisions
        )
        return {
            "status": status, "plan_id": self.id,
            "auto_import_ready": auto_import_ready,
            "only_local": [v.details() for v in self.copies if v.side == "local"],
            "only_google": only_google,
            "orphan_receipts": self.orphan_receipts,
            "missing_receipts": self.missing_receipts,
            "receipt_link_repairs": self.link_repairs,
            "conflicts": conflicts,
            "invalid_files": [{"side": version.side, **version.details()} for version in invalid],
            "sent_collisions": duplicate,
            "pending_smtp_conflicts": pending_conflicts,
            "unknown_sent_expenses": unknown_expenses,
            "sent_draft_collisions": draft_collisions,
        }

    def apply(self, review, choices, *, import_only=False):
        if import_only and not review["auto_import_ready"]:
            return review
        for path, side in choices.items():
            pair = self.conflicts.get(path)
            if pair is None:
                raise ValueError(f"Файл {path} отсутствует в списке конфликтов этого плана.")
            if pair[side].error:
                raise ValueError(f"Версия {side} файла {pair[side].relative} повреждена. Выберите корректную версию.")

        unresolved = [pair["local"].relative for key, pair in self.conflicts.items() if key not in choices]
        if unresolved or review["invalid_files"]:
            return {**review, "unresolved": unresolved}

        replacements = [
            (pair[choices[key]], pair["google" if choices[key] == "local" else "local"])
            for key, pair in self.conflicts.items()
        ]
        lost_claims = []
        for winner, replaced in replacements:
            if winner.relative.startswith("sent/") and not replaced.error:
                missing = set(replaced.record["expense_ids"]) - set(winner.record["expense_ids"])
                if missing:
                    lost_claims.append({"path": replaced.relative, "expense_ids": sorted(missing)})
        if lost_claims:
            return {**review, "status": "conflicts", "lost_sent_claims": lost_claims,
                    "warning": "Выбранная версия убирает отметки об отправленных расходах. Сверьте историю отправки."}

        duplicate = duplicate_sends([*self.unchanged, *self.copies, *(winner for winner, _ in replacements)])
        if duplicate:
            return {**review, "status": "conflicts", "sent_collisions": duplicate}

        unresolved_receipts = self.orphan_receipts or self.missing_receipts
        result = {"status": "review" if unresolved_receipts else "in_sync", "plan_id": self.id,
                  "imported": 0, "imported_paths": [], "resolved": [], "backups": [], "uploads": [],
                  "orphan_receipts": self.orphan_receipts, "missing_receipts": self.missing_receipts}
        backup_root = self.roots["local"] / "sync-backups" / self.id
        outgoing = self.roots["google"] / "outgoing" / self.id
        try:
            if current_hash(self.roots["google"] / "index.json") != self.index_hash:
                raise OSError("Снимок изменился после сверки.")
            for _, replaced in replacements:
                backup = backup_root / replaced.side / replaced.relative
                if replaced.side == "local" and replaced.error and replaced.contents is not None:
                    backup = backup.with_suffix(".yaml")
                if current_hash(backup) != replaced.sha256:
                    self.save_version(replaced, backup)
                result["backups"].append(backup.relative_to(self.roots["local"]).as_posix())

            transfers = [(version, None) for version in self.copies if not import_only or version.side == "google"]
            transfers.extend(replacements)
            folder_order = {folder: index for index, folder in enumerate(storage.SHARED_FILES)}
            def folder_of(transfer):
                return transfer[0].relative.split("/", 1)[0]

            transfers.sort(key=lambda item: folder_order[folder_of(item)])
            receipts_imported = False
            for folder, group in groupby(transfers, key=folder_of):
                expense_imports = []
                for source, replaced in group:
                    relative = replaced.relative if replaced else source.relative
                    if source.side == "local":
                        if self.tabs:
                            result["uploads"].append(self.prepare_upload(folder, source, relative, outgoing))
                    elif folder == "expenses":
                        expense_imports.append((source, replaced))
                    else:
                        self.save_version(source, self.roots["local"] / relative, replaced.sha256 if replaced else None)
                        receipts_imported = receipts_imported or folder == "receipts"
                        result["imported_paths"].append(relative)
                        if replaced:
                            result["resolved"].append({"path": relative, "chosen": "google"})

                if expense_imports:
                    self.import_expenses(expense_imports)
                    result["imported_paths"].extend(source.relative for source, _ in expense_imports)
                    result["resolved"].extend({"path": source.relative, "chosen": "google"}
                                              for source, replaced in expense_imports if replaced)
                    if self.tabs and not import_only:
                        result["uploads"].extend(self.prepare_upload(folder, source, source.relative, outgoing)
                                                 for source, _ in expense_imports if self.additional_receipts(source))
            if self.tabs and not import_only:
                result["uploads"].extend(
                    self.prepare_upload("expenses", source, source.relative, outgoing)
                    for source in self.unchanged
                    if source.relative.casefold() in self.sheet_link_repairs
                )
            if not import_only and (receipts_imported or self.link_repairs):
                storage.migrate_register(self.roots["local"])
        except OSError as exc:
            result["imported"] = len(result["imported_paths"])
            return {**result, "status": "interrupted", "warning": f"Синхронизация прервана. Выполните новую сверку. {exc}"}

        result["imported"] = len(result["imported_paths"])
        if result["uploads"]:
            result["status"] = "pending_upload"
        elif result["imported"]:
            result["status"] = "applied"
        return result

    def prepare_upload(self, folder, source, relative, outgoing):
        upload = {"path": relative, "previous": self.metadata.get(relative.casefold())}
        if folder in self.tabs:
            tab = self.tabs[folder]
            record = source.record
            if folder == "expenses":
                record = storage.with_receipt_names(record, self.receipt_names[record["id"]].values())
            return {**upload, **tab, "spreadsheet_id": self.spreadsheet_id,
                    "values": google_sheets.encode_row(folder, record, id_column=tab["id_column"])}
        target = outgoing / relative
        if current_hash(target) != source.sha256:
            self.save_version(source, target)
        return {**upload, "local_path": str(target), "sha256": source.sha256}

    def save_version(self, version, destination, target_hash=None):
        commit = verified_commit(version.sha256, target_hash)
        if version.contents is not None:
            storage.atomic_write(destination, lambda stream: stream.write(version.contents), commit=commit)
        else:
            storage.copy_file(self.roots[version.side] / version.relative, destination, commit=commit)

    def import_expenses(self, transfers):
        data = self.roots["local"]
        register_hash = current_hash(data / storage.EXPENSE_REGISTER)
        records = storage.read_expense_records(data, validate_fields=False)
        for source, replaced in transfers:
            if source.contents is None and current_hash(self.roots["google"] / source.relative) != source.sha256:
                raise OSError(f"Изменился снимок файла {source.relative}.")
            expense_id = source.record["id"]
            prior = local_expense_version(expense_id, records[expense_id]) if expense_id in records else None
            digest = prior.sha256 if prior else None
            if digest != (replaced.sha256 if replaced else None):
                raise OSError(f"Изменился локальный расход {expense_id}.")
            records[expense_id] = storage.with_receipt_files(data, source.record)
        for expense_id, record in records.items():
            storage.parse_expense(record, expense_id)

        def commit(temporary, destination):
            if current_hash(destination) != register_hash:
                raise OSError("Локальный реестр расходов изменился после сверки.")
            replace_checked(temporary, destination, register_hash)

        storage.write_expense_records(data, records, commit=commit)


def current_hash(path):
    try:
        return storage.file_hash(path)
    except FileNotFoundError:
        return None


def verified_commit(source_hash, target_hash):
    def commit(temporary, destination):
        if storage.file_hash(temporary) != source_hash or current_hash(destination) != target_hash:
            raise OSError(f"Файл изменился после сверки: {destination.parent.name}/{destination.name}.")
        replace_checked(temporary, destination, target_hash)

    return commit


def replace_checked(source, destination, current_digest):
    if current_digest is None:
        # On Windows rename fails if the destination appeared since the check.
        os.rename(source, destination)
    else:
        os.replace(source, destination)
