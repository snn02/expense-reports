from collections import defaultdict
from dataclasses import dataclass
import hashlib
from itertools import groupby
import json
import os
import re

from . import storage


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
            storage.parse_expense(record, path.stem)
        else:
            storage.parse_sent(record, path.stem)
    except ValueError as exc:
        return Version(side, relative, sha256, len(raw), error=str(exc))
    return Version(side, relative, sha256, len(raw), record=record)


def local_expense_version(expense_id, record):
    relative = f"expenses/{expense_id}.json"
    details = None
    error = None
    try:
        raw = storage.json_bytes(record)
        if isinstance(record, dict):
            details = json.loads(raw)
        storage.parse_expense(record, expense_id)
    except (ValueError, TypeError, RecursionError) as exc:
        error = str(exc)
        raw = storage.yaml_library().safe_dump(record, allow_unicode=True, sort_keys=False).encode("utf-8")
    return Version("local", relative, hashlib.sha256(raw).hexdigest(), len(raw), details, error, raw)


def snapshot(root, side):
    versions = {}
    for folder, pattern in storage.SHARED_FILES.items():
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


def validate_connector_index(root, folder_id, versions):
    index = storage.read_json(root / "index.json")
    if not isinstance(index, dict) or index.get("folder_id") != folder_id or not isinstance(index.get("files"), list):
        raise ValueError("Снимок коннектора должен содержать index.json для указанной папки Google Drive.")
    metadata = {}
    ids = set()
    for item in index["files"]:
        if not isinstance(item, dict):
            raise ValueError("Некорректная запись в index.json.")
        path = item.get("path", "")
        file_id, version, md5 = (item.get(key, "") for key in ("id", "version", "md5"))
        if not all(isinstance(value, str) for value in (path, file_id, version, md5)):
            raise ValueError("В index.json поля path, id, version и md5 должны быть строками.")
        key = path.casefold()
        if key in metadata or file_id in ids:
            raise ValueError(f"Повторяющийся путь или ID файла Google Drive: {path}.")
        if not re.fullmatch(r"[\w-]+", file_id, re.ASCII) or not version.isdigit() or not re.fullmatch(r"[0-9a-f]{32}", md5):
            raise ValueError(f"Некорректные ID, версия или контрольная сумма Google Drive для {path}.")
        if key not in versions or versions[key].relative != path:
            raise ValueError(f"В снимке отсутствует файл из index.json: {path}.")
        with (root / path).open("rb") as stream:
            if hashlib.file_digest(stream, "md5").hexdigest() != md5:
                raise ValueError(f"Файл снимка не совпадает с версией Google Drive: {path}.")
        metadata[key] = {"id": file_id, "version": version, "md5": md5}
        ids.add(file_id)
    if metadata.keys() != versions.keys():
        raise ValueError("Снимок содержит файлы, которых нет в index.json.")
    return metadata


def equal(local, google):
    if local.error or google.error:
        return False
    if local.record is not None and google.record is not None:
        return local.record == google.record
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
    def __init__(self, data, cloud, folder_id):
        if not cloud.is_dir():
            raise OSError("Локальный снимок Google Drive недоступен.")
        local = snapshot(data, "local")
        google = snapshot(cloud, "google")
        self.metadata = validate_connector_index(cloud, folder_id, google)
        fingerprint = [str(data), folder_id, sorted(self.metadata.items()), *(
            sorted((version.relative, version.sha256) for version in entries.values())
            for entries in (local, google)
        )]
        self.id = hashlib.sha256(json.dumps(fingerprint, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
        self.roots = {"local": data, "google": cloud}
        self.copies = []
        self.conflicts = {}
        self.unchanged = []
        self.orphan_receipts = []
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

    def review(self):
        conflicts = []
        invalid = [version for version in self.copies if version.error]
        possible_versions = [*self.unchanged, *self.copies]
        for pair in self.conflicts.values():
            local, google = pair["local"], pair["google"]
            conflict = {"path": local.relative, "local": local.details(), "google": google.details()}
            if local.record is not None and google.record is not None:
                conflict["changed_fields"] = sorted(
                    key for key in local.record.keys() | google.record.keys()
                    if key not in local.record or key not in google.record or local.record[key] != google.record[key]
                )
            if local.error and google.error:
                invalid.extend((local, google))
            conflicts.append(conflict)
            possible_versions.extend(pair.values())

        duplicate = duplicate_sends(possible_versions)
        status = "in_sync"
        if conflicts or invalid or duplicate:
            status = "conflicts"
        elif self.copies or self.orphan_receipts:
            status = "review"
        return {
            "status": status, "plan_id": self.id,
            "only_local": [v.details() for v in self.copies if v.side == "local"],
            "only_google": [v.details() for v in self.copies if v.side == "google"],
            "orphan_receipts": self.orphan_receipts,
            "conflicts": conflicts,
            "invalid_files": [{"side": version.side, **version.details()} for version in invalid],
            "sent_collisions": duplicate,
        }

    def apply(self, review, choices):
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

        result = {"status": "in_sync", "plan_id": self.id, "imported": 0, "exported": 0,
                  "resolved": [], "backups": [], "uploads": [], "orphan_receipts": self.orphan_receipts}
        backup_root = self.roots["local"] / "sync-backups" / self.id
        outgoing = self.roots["google"] / "outgoing" / self.id
        try:
            for _, replaced in replacements:
                backup = backup_root / replaced.side / replaced.relative
                if replaced.error and replaced.contents is not None:
                    backup = backup.with_suffix(".yaml")
                if current_hash(backup) != replaced.sha256:
                    self.save_version(replaced, backup)
                result["backups"].append(backup.relative_to(self.roots["local"]).as_posix())

            transfers = [(version, None) for version in self.copies] + replacements
            folder_order = {folder: index for index, folder in enumerate(storage.SHARED_FILES)}
            def folder_of(transfer):
                return transfer[0].relative.split("/", 1)[0]

            transfers.sort(key=lambda item: folder_order[folder_of(item)])
            for folder, group in groupby(transfers, key=folder_of):
                expense_imports = []
                for source, replaced in group:
                    relative = replaced.relative if replaced else source.relative
                    if source.side == "local":
                        target = outgoing / relative
                        if current_hash(target) != source.sha256:
                            self.save_version(source, target)
                        result["uploads"].append({"path": relative, "local_path": str(target),
                                                  "sha256": source.sha256,
                                                  "previous": self.metadata.get(relative.casefold())})
                    elif folder == "expenses":
                        expense_imports.append((source, replaced))
                    else:
                        self.save_version(source, self.roots["local"] / relative, replaced.sha256 if replaced else None)
                        result["imported"] += 1
                        if replaced:
                            result["resolved"].append({"path": relative, "chosen": "google"})

                if expense_imports:
                    self.import_expenses(expense_imports)
                    result["imported"] += len(expense_imports)
                    result["resolved"].extend({"path": source.relative, "chosen": "google"}
                                              for source, replaced in expense_imports if replaced)
        except OSError as exc:
            return {**result, "status": "interrupted", "warning": f"Синхронизация прервана. Выполните новую сверку. {exc}"}

        if result["uploads"]:
            result["status"] = "pending_upload"
        elif transfers:
            result["status"] = "applied"
        return result

    def save_version(self, version, destination, target_hash=None):
        if version.contents is not None:
            storage.atomic_write(destination, lambda stream: stream.write(version.contents),
                                 commit=verified_commit(version.sha256, target_hash))
        else:
            copy_verified(self.roots[version.side] / version.relative, destination, version.sha256, target_hash)

    def import_expenses(self, transfers):
        data = self.roots["local"]
        register_hash = current_hash(data / storage.EXPENSE_REGISTER)
        records = storage.read_expense_records(data, validate_fields=False)
        for source, replaced in transfers:
            if current_hash(self.roots["google"] / source.relative) != source.sha256:
                raise OSError(f"Изменился снимок файла {source.relative}.")
            expense_id = source.record["id"]
            prior = local_expense_version(expense_id, records[expense_id]) if expense_id in records else None
            digest = prior.sha256 if prior else None
            if digest != (replaced.sha256 if replaced else None):
                raise OSError(f"Изменился локальный расход {expense_id}.")
            records[expense_id] = source.record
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


def copy_verified(source, target, source_hash, target_hash=None):
    storage.copy_file(source, target, commit=verified_commit(source_hash, target_hash))
