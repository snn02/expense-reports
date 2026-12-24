import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from expense_agent import __main__ as app, mail, storage


class ExpenseAgentTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.config = self.root / "config.local.json"
        self.data = self.root / "data"
        self.set_mode("local")
        self.receipt = self.root / "receipt.txt"
        self.receipt.write_bytes(b"synthetic receipt")

    def set_mode(self, mode):
        storage.write_json(self.config, {
            "mode": mode,
            "google_folder_url": "https://drive.google.com/drive/folders/TestFolder",
            "smtp": {"server": "smtp.example.test", "port": 465, "credential_name": "TEST_EXPENSE_SMTP"},
        })

    def run_cli(self, *args):
        with patch.object(sys, "argv", ["expense_agent", "--config", str(self.config), *map(str, args)]):
            return app.run(app.arguments())

    def add_expense(self, *args):
        result = self.run_cli("add", "--date", "2026-11-25", "--amount", "120", "--description", "Metro", *args)
        return {key: result[key] for key in ("id", "date", "amount", "description", "project", "url")}

    def prepare(self):
        return self.run_cli("prepare", "--all", "--include-missing", "--to", "recipient@example.test")

    def send(self, draft):
        return self.run_cli("send", draft["report_id"], "--confirm")

    def smtp(self, *, side_effect=None):
        self.enterContext(patch.dict(os.environ, {
            "TEST_EXPENSE_SMTP_USERNAME": "sender@example.test",
            "TEST_EXPENSE_SMTP_PASSWORD": "dummy",
        }))
        return self.enterContext(patch.object(mail, "send_message", side_effect=side_effect))

    def snapshot(self, *expenses, receipts=None, directory="snapshot"):
        self.set_mode("google")
        cloud = self.root / directory
        files = {f"expenses/{record['id']}.json": json.dumps(record).encode("utf-8") for record in expenses}
        files.update(receipts or {})
        entries = []
        for number, (path, raw) in enumerate(files.items()):
            file = cloud / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(raw)
            entries.append({"path": path, "id": f"file-{number}", "version": "1", "md5": hashlib.md5(raw).hexdigest()})
        storage.write_json(cloud / "index.json", {"folder_id": "TestFolder", "files": entries})
        return cloud

    def table_snapshot(self, expenses=(), sent=(), *, receipts=None, parent_id="TestFolder", id_last=False,
                       directory="snapshot"):
        cloud = self.snapshot(receipts=receipts, directory=directory)
        index_path = cloud / "index.json"
        index = storage.read_json(index_path)
        headers = ["ID", "Дата", "Сумма, ₽", "Описание", "Проект", "Подтверждение", "Файлы подтверждений",
                   "Аналитика подтверждения", "Ссылка на чек"]
        rows = [headers, *expenses]
        if id_last:
            rows = [[*row[1:], *([""] * (len(headers) - len(row))), row[0]] if row else [] for row in rows]
        index["spreadsheet"] = {"id": "TestSheet", "parent_id": parent_id, "name": "Реестр расходов", "tabs": {
            "expenses": {"sheet_id": 1, "rows": rows},
            "sent": {"sheet_id": 2, "rows": [["Номер АО", "ID расходов", "Отправлено"], *sent]},
        }}
        storage.write_json(index_path, index)
        return cloud

    def legacy_sync(self, *args):
        return self.run_cli("sync", "--legacy-drive", *args)

    def test_fresh_install_can_check_setup_without_creating_a_register(self):
        self.config.unlink()

        status = self.run_cli("setup-status")

        self.assertEqual(status["status"], "setup_required")
        self.assertFalse(self.config.exists())
        self.assertFalse(self.data.exists())

    def test_add_with_unconfigured_mode_does_not_write_data(self):
        storage.write_json(self.config, {})

        with self.assertRaises(ValueError):
            self.add_expense()

        self.assertFalse(self.data.exists())

    def test_download_failure_preserves_the_expense_and_link(self):
        link = "https://example.test/receipt"
        with patch.object(app, "download_receipt", side_effect=OSError("test download error")):
            result = self.run_cli("add", "--amount", "12", "--description", "Taxi", "--url", link,
                                  "--download", "--proof-kind", "fiscal")

        self.assertEqual(result["url"], link)
        self.assertEqual(result["proof_kind"], "missing")
        self.assertTrue(result["warnings"])

    def test_existing_local_install_can_offer_setup_without_losing_expenses(self):
        expense = self.add_expense()
        config = storage.read_json(self.config)
        storage.write_json(self.config, {**config, "setup_pending": True})

        self.assertEqual(self.run_cli("setup-status")["status"], "setup_required")
        self.assertEqual(self.run_cli("list")["expenses"][0]["id"], expense["id"])

    def test_explicit_local_setup_stays_configured(self):
        status = self.run_cli("setup-status")
        self.assertEqual((status["status"], status["mode"]), ("configured", "local"))
        self.assertEqual(status["folder_url"], "https://drive.google.com/drive/folders/TestFolder")
        self.assertFalse(self.data.exists())

    def test_google_setup_finds_spreadsheet_by_name_in_the_configured_folder(self):
        self.set_mode("google")
        status = self.run_cli("setup-status")
        self.assertEqual((status["status"], status["mode"]), ("configured", "google"))
        connector = self.run_cli("sync")
        self.assertEqual(connector["spreadsheet_name"], "Реестр расходов")
        self.assertEqual(connector["folder_id"], "TestFolder")
        self.assertEqual(connector["backend"], "sheets")
        self.assertEqual(connector["tabs"]["expenses"]["headers"][-1], "ID")

    def test_new_expense_uses_short_id_for_the_record_and_its_receipt(self):
        record = self.add_expense("--file", self.receipt)
        self.assertRegex(record["id"], r"\A[0-9a-f]{12}\Z")
        saved = storage.read_expense_records(self.data)[record["id"]]
        name, = saved["receipt_files"]
        self.assertTrue(name.startswith(record["id"] + "__"))
        self.assertTrue((self.data / "receipts" / name).is_file())

    def test_sheet_sync_reads_and_writes_short_id_in_the_last_column(self):
        local = self.add_expense()
        remote_id = "000000abcdef"
        cloud = self.table_snapshot([[remote_id, "2026-11-25", 225, "Такси"]], id_last=True)
        review = self.run_cli("sync", "--snapshot", cloud)
        result = self.run_cli("sync", "--snapshot", cloud, "--apply", review["plan_id"])

        upload, = result["uploads"]
        self.assertEqual(upload["id_column"], 9)
        self.assertEqual(upload["values"][0], "2026-11-25")
        self.assertEqual(upload["values"][-1], local["id"])
        self.assertIn(remote_id, storage.read_expense_records(self.data))

    def test_sheet_sync_imports_rows_into_one_register_and_exports_rows(self):
        local = self.add_expense("--file", self.receipt)
        remote_id = "b" * 32
        remote_file = f"{remote_id}__12345678__fiscal.pdf"
        cloud = self.table_snapshot([[remote_id, 46351, 225.5, "Такси", "", "", remote_file, "Фискальный чек"]],
                                    receipts={f"receipts/{remote_file}": b"remote document"})

        review = self.run_cli("sync", "--snapshot", cloud)
        applied = self.run_cli("sync", "--snapshot", cloud, "--apply", review["plan_id"])

        self.assertEqual(applied["status"], "pending_upload")
        self.assertEqual(applied["imported"], 2)
        receipt_upload, upload = applied["uploads"]
        self.assertEqual(upload["sheet_id"], 1)
        local_file, = (self.data / "receipts").glob(f"{local['id']}__*")
        self.assertEqual(receipt_upload["path"], f"receipts/{local_file.name}")
        self.assertEqual(upload["values"], [local["id"], "2026-11-25", 120, "Metro", "", "Приложено: receipt.txt",
                                            local_file.name, "Нужна проверка", ""])
        self.assertIsNone(upload["previous"])
        self.assertNotIn("local_path", upload)
        self.assertFalse((self.data / "expenses").exists())
        self.assertEqual(self.run_cli("list")["total"], "345.50")
        imported = storage.read_expense_records(self.data)[remote_id]
        self.assertEqual(imported["receipt_files"], [remote_file])
        self.assertEqual(imported["proof_kind"], "fiscal")

    def test_sheet_sync_exports_conflict_only_after_choice_and_rejects_stale_rows(self):
        local = self.add_expense()
        cloud = self.table_snapshot([[local["id"], "2026-11-25", 225, "Metro"]])
        before = self.run_cli("sync", "--snapshot", cloud)
        self.assertEqual(before["conflicts"][0]["changed_fields"], ["amount"])
        cloud = self.table_snapshot([[], [local["id"], "2026-11-25", 225, "Metro"]])
        choice = f"expenses/{local['id']}.json"

        self.assertEqual(self.run_cli("sync", "--snapshot", cloud, "--apply", before["plan_id"], "--use-local", choice)["status"], "stale")
        review = self.run_cli("sync", "--snapshot", cloud)
        applied = self.run_cli("sync", "--snapshot", cloud, "--apply", review["plan_id"], "--use-local", choice)

        upload, = applied["uploads"]
        self.assertEqual(upload["previous"]["row"], 3)
        self.assertEqual(upload["previous"]["values"][2], 225)
        self.assertEqual(upload["values"][2], 120)
        self.assertEqual(upload["spreadsheet_id"], "TestSheet")

    def test_sheet_version_with_missing_receipt_link_is_repaired_on_both_sides(self):
        expense = self.add_expense("--file", self.receipt)
        name, = (self.data / "receipts").iterdir()
        cloud = self.table_snapshot([[expense["id"], "2026-11-25", 225, "Metro"]],
                                    receipts={f"receipts/{name.name}": name.read_bytes()})
        review = self.run_cli("sync", "--snapshot", cloud)
        self.assertEqual(review["receipt_link_repairs"], [
            {"path": f"expenses/{expense['id']}.json", "side": "google", "files": [name.name]}
        ])
        applied = self.run_cli("sync", "--snapshot", cloud, "--apply", review["plan_id"],
                               "--use-google", f"expenses/{expense['id']}.json")

        upload, = applied["uploads"]
        self.assertEqual((upload["values"][2], upload["values"][6:8]), (225, [name.name, "Нужна проверка"]))
        cloud = self.table_snapshot([upload["values"]], receipts={f"receipts/{name.name}": name.read_bytes()})
        self.assertEqual(self.run_cli("sync", "--snapshot", cloud)["status"], "in_sync")

    def test_receipt_link_uses_drive_spelling_without_causing_a_windows_conflict(self):
        expense = self.add_expense("--file", self.receipt)
        local, = (self.data / "receipts").iterdir()
        drive_name = local.stem + ".TXT"
        receipts = {f"receipts/{drive_name}": local.read_bytes()}
        row = [expense["id"], "2026-11-25", 120, "Metro", "", "", drive_name, "Нужна проверка"]
        self.assertEqual(self.run_cli("sync", "--snapshot", self.table_snapshot([row], receipts=receipts))["status"],
                         "in_sync")

        row[6] = local.name
        cloud = self.table_snapshot([row], receipts=receipts)
        plan = self.run_cli("sync", "--snapshot", cloud)
        result = self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"])

        self.assertEqual(plan["status"], "review")
        upload, = result["uploads"]
        self.assertEqual(upload["values"][6], drive_name)

    def test_sheet_sync_imports_sent_history_and_blocks_duplicate_report(self):
        local = self.add_expense()
        cloud = self.table_snapshot([[local["id"], "2026-11-25", 120, "Metro"]],
                                    [["AO-20261126-12345678", local["id"], "2026-11-26T12:00:00+03:00"]])
        review = self.run_cli("sync", "--snapshot", cloud)
        applied = self.run_cli("sync", "--snapshot", cloud, "--apply", review["plan_id"])

        self.assertEqual(applied["imported"], 1)
        self.assertEqual(self.run_cli("list")["expenses"], [])
        self.assertEqual(self.run_cli("sync", "--snapshot", cloud)["status"], "in_sync")
        with self.assertRaises(ValueError):
            self.prepare()

    def test_import_only_copies_google_rows_receipts_and_history_without_exporting(self):
        local = self.add_expense()
        expense_id = "000000abcdef"
        report_id = "AO-20261126-12345678"
        name = f"{expense_id}__12345678__receipt.txt"
        rows = [[expense_id, "2026-11-25", 120, "Такси", "", "", name, "Фискальный чек"]]
        sent = [[report_id, expense_id, "2026-11-26T12:00:00+03:00"]]
        cloud = self.table_snapshot(rows, sent, receipts={f"receipts/{name}": b"receipt"})
        plan = self.run_cli("sync", "--snapshot", cloud)
        self.assertTrue(plan["auto_import_ready"])
        self.assertNotIn(expense_id, storage.read_expense_records(self.data))
        incoming = {item["path"] for item in plan["only_google"]}

        fresh = self.table_snapshot(rows, sent, receipts={f"receipts/{name}": b"receipt"}, directory="fresh")
        result = self.run_cli("sync", "--snapshot", fresh, "--import-only", plan["plan_id"])

        self.assertEqual((result["status"], result["imported"]), ("applied", 3))
        self.assertEqual(set(result["imported_paths"]), incoming)
        self.assertEqual(result["uploads"], [])
        self.assertFalse((fresh / "outgoing").exists())
        self.assertEqual((self.data / "receipts" / name).read_bytes(), b"receipt")
        self.assertEqual(storage.load_reported(self.data), {expense_id: report_id})
        verified = self.run_cli("sync", "--snapshot", fresh)
        self.assertEqual(verified["only_google"], [])
        self.assertEqual([item["path"] for item in verified["only_local"]], [f"expenses/{local['id']}.json"])

    def test_import_only_rejects_a_stale_plan_and_rechecks_afterward(self):
        row = ["000000abcdef", "2026-11-25", 120, "Такси"]
        cloud = self.table_snapshot([row])
        initial = self.run_cli("sync", "--snapshot", cloud)
        self.assertTrue(initial["auto_import_ready"])
        fresh = self.table_snapshot([[*row[:2], 125, row[3]]], directory="fresh")

        stale = self.run_cli("sync", "--snapshot", fresh, "--import-only", initial["plan_id"])

        self.assertEqual(stale["status"], "stale")
        self.assertTrue(stale["auto_import_ready"])
        self.assertFalse((self.data / storage.EXPENSE_REGISTER).exists())
        self.assertEqual(self.run_cli("sync", "--snapshot", fresh, "--import-only", stale["plan_id"])["imported"], 1)

    def test_import_only_stops_the_whole_plan_for_conflicts_and_receipt_problems(self):
        local = self.add_expense()
        other = ["000000abcdef", "2026-11-25", 120, "Такси"]
        path = f"receipts/{other[0]}__12345678__receipt.txt"
        scenarios = [
            ("conflicts", [[local["id"], "2026-11-25", 200, "Metro"], other], {}),
            ("missing_receipts", [[*other, "", "", Path(path).name, "Фискальный чек"]], {}),
            ("invalid_files", [[*other, "", "", Path(path).name, "Фискальный чек"]], {path: b""}),
            ("receipt_link_repairs", [other], {path: b"content"}),
            ("orphan_receipts", [other], {"receipts/111111abcdef__12345678__orphan.txt": b"content"}),
        ]
        for field, rows, receipts in scenarios:
            with self.subTest(field=field):
                cloud = self.table_snapshot(rows, receipts=receipts, directory=field)
                plan = self.run_cli("sync", "--snapshot", cloud)
                self.assertFalse(plan["auto_import_ready"])
                self.assertTrue(plan[field])
                blocked = self.run_cli("sync", "--snapshot", cloud, "--import-only", plan["plan_id"])
                self.assertFalse(blocked["auto_import_ready"])
                self.assertEqual(set(storage.read_expense_records(self.data)), {local["id"]})
                self.assertFalse((self.data / "receipts" / Path(path).name).exists())

    def test_import_only_defers_ambiguous_sent_history(self):
        local = self.add_expense()
        draft = self.prepare()
        storage.write_json(Path(draft["folder"]) / "sending.json", {})
        other = self.add_expense()
        rows = [[entry["id"], "2026-11-25", 120, "Metro"] for entry in (local, other)]
        timestamp = "2026-11-26T12:00:00+03:00"
        report_id = "AO-20261126-12345678"
        scenarios = [
            ("pending_smtp_conflicts", [[report_id, local["id"], timestamp]]),
            ("sent_collisions", [[report_id, local["id"], timestamp],
                                 ["AO-20261126-abcdef12", local["id"], timestamp]]),
            ("unknown_sent_expenses", [[report_id, "000000abcdef", timestamp]]),
            ("sent_draft_collisions", [[draft["report_id"], other["id"], timestamp]]),
        ]
        for field, sent in scenarios:
            with self.subTest(field=field):
                cloud = self.table_snapshot(rows, sent)
                plan = self.run_cli("sync", "--snapshot", cloud)
                self.assertFalse(plan["auto_import_ready"])
                self.assertTrue(plan[field])
                self.run_cli("sync", "--snapshot", cloud, "--import-only", plan["plan_id"])
                self.assertEqual(storage.load_reported(self.data), {})

    def test_sheet_sync_rejects_wrong_spreadsheet_and_duplicate_ids(self):
        row = ["a" * 32, "2026-11-25", 120, "Metro"]
        cloud = self.table_snapshot([row], parent_id="WrongFolder")
        with self.assertRaisesRegex(ValueError, "Таблиц"):
            self.run_cli("sync", "--snapshot", cloud)
        cloud = self.table_snapshot([row, row])
        with self.assertRaisesRegex(ValueError, "повтор"):
            self.run_cli("sync", "--snapshot", cloud)

    def test_sheet_sync_matches_legacy_numeric_yaml_amount_without_false_conflict(self):
        record = self.add_expense()
        storage.write_expense_records(self.data, {record["id"]: {**record, "amount": 120}})
        cloud = self.table_snapshot([[record["id"], "2026-11-25", 120, "Metro"]])
        self.assertEqual(self.run_cli("sync", "--snapshot", cloud)["status"], "in_sync")

    def test_dangling_receipt_reference_is_reported_and_cannot_qualify(self):
        record = self.add_expense("--file", self.receipt, "--proof-kind", "fiscal")
        stored, = (self.data / "receipts").iterdir()
        stored.unlink()
        cloud = self.table_snapshot([[record["id"], "2026-11-25", 120, "Metro", "", "", stored.name, "Фискальный чек"]])
        plan = self.run_cli("sync", "--snapshot", cloud)
        self.assertEqual(plan["status"], "review")
        self.assertEqual(plan["missing_receipts"], [{"expense_id": record["id"], "name": stored.name}])
        self.assertEqual(self.run_cli("list")["expenses"][0]["proof_kind"], "missing")
        with self.assertRaises(ValueError):
            self.run_cli("classify", record["id"], "--proof-kind", "fiscal")

    def test_sheet_sync_copies_receipt_and_saves_exact_name(self):
        record = self.add_expense()
        path = f"receipts/{record['id']}__12345678__receipt.txt"
        cloud = self.table_snapshot([[record["id"], "2026-11-25", 120, "Metro"]], receipts={path: b"receipt"})
        index_path = cloud / "index.json"
        index = storage.read_json(index_path)
        index["files"] = [{"path": path, "id": "file-1", "modified_time": "2026-11-28T17:33:55.035Z",
                           "sha256": hashlib.sha256(b"receipt").hexdigest()}]
        storage.write_json(index_path, index)
        review = self.run_cli("sync", "--snapshot", cloud)
        applied = self.run_cli("sync", "--snapshot", cloud, "--apply", review["plan_id"])

        self.assertEqual(applied["imported"], 1)
        self.assertEqual((self.data / path).read_bytes(), b"receipt")
        self.assertEqual(storage.read_expense_records(self.data)[record["id"]]["receipt_files"], [Path(path).name])

    def test_legacy_folder_can_import_expenses_without_writing_json_to_drive(self):
        local = self.add_expense()
        incoming = {**local, "id": "b" * 32, "amount": "50.00"}
        cloud = self.snapshot(incoming)
        review = self.run_cli("sync", "--legacy-drive", "--snapshot", cloud)
        applied = self.run_cli("sync", "--legacy-drive", "--snapshot", cloud, "--apply", review["plan_id"])

        self.assertEqual(applied["imported"], 1)
        self.assertEqual(applied["uploads"], [])
        self.assertEqual(self.run_cli("list")["total"], "170.00")

    def test_receipt_names_and_analytics_are_saved_in_the_yaml_register(self):
        expense = self.add_expense("--file", self.receipt)
        original, = (self.data / "receipts").iterdir()
        self.run_cli("classify", expense["id"], "--proof-kind", "fiscal")
        second = self.root / "second.txt"
        second.write_bytes(b"another receipt")
        self.run_cli("attach", expense["id"], "--file", second)

        record = storage.read_expense_records(self.data)[expense["id"]]
        self.assertEqual(record["receipt_files"], sorted(path.name for path in (self.data / "receipts").iterdir()))
        self.assertIn(original.name, record["receipt_files"])
        self.assertEqual(record["proof_kind"], "fiscal")

    def test_cannot_classify_an_expense_as_fiscal_without_a_file(self):
        expense = self.add_expense("--url", "https://example.test/receipt")
        with self.assertRaises(ValueError):
            self.run_cli("classify", expense["id"], "--proof-kind", "fiscal")
        record = storage.read_expense_records(self.data)[expense["id"]]
        self.assertEqual(record["receipt_files"], [])
        self.assertEqual(record["proof_kind"], "missing")

    def test_report_groups_proof_while_keeping_the_original_date_range(self):
        self.add_expense("--date", "2026-11-20", "--description", "Foreign", "--file", self.receipt,
                         "--proof-kind", "foreign")
        self.add_expense("--date", "2026-11-21", "--description", "Missing")
        self.add_expense("--date", "2026-11-24", "--description", "Fiscal", "--file", self.receipt,
                         "--proof-kind", "fiscal")
        self.add_expense("--date", "2026-11-25", "--description", "Review", "--file", self.receipt)

        result = self.prepare()
        draft = result["draft"]
        with ZipFile(Path(result["folder"]) / draft["attachments"][0]) as workbook:
            sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
        def cell_text(reference):
            return sheet.findtext(f".//{{*}}c[@r='{reference}']/{{*}}is/{{*}}t")

        self.assertEqual([cell_text(f"C{row}") for row in range(5, 9)], ["Fiscal", "Review", "Foreign", "Missing"])
        self.assertEqual([cell_text(f"G{row}") for row in range(5, 9)],
                         ["Подходит по правилу", "Нужна проверка", "Не подходит по правилу", "Не подходит по правилу"])
        self.assertEqual((draft["from"], draft["until"], draft["total"]), ("2026-11-20", "2026-11-25", "480.00"))

    def test_send_rejects_draft_after_sync_changes_amount(self):
        expense = self.add_expense("--file", self.receipt)
        draft = self.prepare()
        cloud = self.snapshot({**expense, "amount": "225.00"})
        plan = self.legacy_sync("--snapshot", cloud)
        self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"],
                     "--use-google", f"expenses/{expense['id']}.json")
        smtp = self.smtp()

        with self.assertRaisesRegex(ValueError, "Подготовьте"):
            self.send(draft)

        smtp.assert_not_called()
        self.assertEqual(self.run_cli("list")["total"], "225.00")

    def test_send_rejects_draft_after_adding_receipt(self):
        expense = self.add_expense()
        draft = self.prepare()
        self.run_cli("attach", expense["id"], "--file", self.receipt)
        smtp = self.smtp()

        with self.assertRaisesRegex(ValueError, "Подготовьте"):
            self.send(draft)

        smtp.assert_not_called()

    def test_send_rejects_draft_after_replacing_receipt_bytes(self):
        self.add_expense("--file", self.receipt)
        draft = self.prepare()
        stored, = (self.data / "receipts").iterdir()
        stored.write_bytes(b"changed receipt")
        smtp = self.smtp()

        with self.assertRaisesRegex(ValueError, "Подготовьте"):
            self.send(draft)

        smtp.assert_not_called()

    def test_legacy_draft_can_be_previewed_but_requires_preparing_again_to_send(self):
        self.add_expense()
        draft = self.prepare()
        path = Path(draft["folder"]) / "draft.json"
        saved = storage.read_json(path)
        saved.pop("source_hash", None)
        storage.write_json(path, saved)
        self.assertEqual(self.run_cli("preview", draft["report_id"])["total"], "120.00")
        smtp = self.smtp()

        with self.assertRaisesRegex(ValueError, "Подготовьте"):
            self.send(draft)

        smtp.assert_not_called()

    def test_unchanged_draft_can_be_previewed_and_sent_once(self):
        self.add_expense("--file", self.receipt)
        draft = self.prepare()
        folder = Path(draft["folder"])
        preview = self.run_cli("preview", draft["report_id"], "--to", "other@example.test")
        self.assertEqual(preview["to"], "other@example.test")
        self.assertEqual(len(preview["attachments"]), 2)
        with ZipFile(folder / preview["attachments"][0]) as workbook:
            sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
        for cell in ("E5", "E6"):
            self.assertEqual(sheet.findtext(f".//{{*}}c[@r='{cell}']/{{*}}v"), "120.00")
        smtp = self.smtp()

        self.assertTrue(self.send(draft)["sent"])
        self.assertTrue(self.send(draft)["already_sent"])

        smtp.assert_called_once()
        self.assertEqual(str(smtp.call_args.args[0]["To"]), "other@example.test")
        self.assertEqual(self.run_cli("list")["expenses"], [])

    def test_resolve_uncertain_send_after_receipt_changed(self):
        expense = self.add_expense()
        draft = self.prepare()
        self.smtp(side_effect=mail.MailUncertain("mock disconnect"))
        with self.assertRaises(mail.MailUncertain):
            self.send(draft)
        self.run_cli("attach", expense["id"], "--file", self.receipt)

        self.assertTrue(self.run_cli("resolve-send", draft["report_id"], "accepted")["sent"])
        self.assertEqual(self.run_cli("list")["expenses"], [])

    def test_preview_and_resolve_send_work_when_an_unrelated_expense_is_invalid(self):
        expense = self.add_expense()
        draft = self.prepare()
        self.smtp(side_effect=mail.MailUncertain("mock disconnect"))
        with self.assertRaises(mail.MailUncertain):
            self.send(draft)
        other = self.add_expense()
        records = storage.read_expense_records(self.data)
        records[other["id"]]["amount"] = "broken"
        storage.write_expense_records(self.data, records)

        self.assertTrue(self.run_cli("preview", draft["report_id"])["requires_smtp_review"])
        self.assertTrue(self.run_cli("resolve-send", draft["report_id"], "accepted")["sent"])
        self.assertEqual(storage.load_reported(self.data), {expense["id"]: draft["report_id"]})

    def test_resolve_not_sent_clears_attempt_when_another_report_claims_an_expense(self):
        first = self.add_expense()
        second = self.add_expense()
        draft = self.prepare()
        self.smtp(side_effect=mail.MailUncertain("mock disconnect"))
        with self.assertRaises(mail.MailUncertain):
            self.send(draft)
        other_id = "AO-20261126-12345678"
        storage.write_json(self.data / "sent" / f"{other_id}.json", {"report_id": other_id, "expense_ids": [first["id"]]})

        self.assertFalse(self.run_cli("resolve-send", draft["report_id"], "not-sent")["sent"])
        available, = self.run_cli("list")["expenses"]
        self.assertEqual(available["id"], second["id"])
        self.assertIsNone(available["pending_smtp_review"])

    def test_invalid_recipient_returns_validation_error(self):
        self.add_expense()
        for address in ("user@", "user@example..com", "user@example.test(comment)"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                self.run_cli("prepare", "--all", "--include-missing", "--to", address)

    def test_invalid_smtp_settings_do_not_create_a_pending_send(self):
        self.add_expense()
        draft = self.prepare()
        smtp = self.smtp()
        config = storage.read_json(self.config)
        config["smtp"]["port"] = None
        storage.write_json(self.config, config)

        with self.assertRaises(ValueError):
            self.send(draft)

        smtp.assert_not_called()
        self.assertFalse(self.run_cli("preview", draft["report_id"])["requires_smtp_review"])

    def test_agent_mail_unavailable_never_falls_back_to_smtp(self):
        self.add_expense("--file", self.receipt)
        draft = self.prepare()
        config = storage.read_json(self.config)
        config["agent_mail"] = {"account": "demo", "runtime": str(self.root / "missing")}
        storage.write_json(self.config, config)
        with patch.object(mail, "smtp_credentials") as credentials, patch.object(mail, "send_message") as send:
            with self.assertRaises(mail.MailNotSent):
                self.send(draft)
            credentials.assert_not_called()
            send.assert_not_called()
        self.assertFalse((Path(draft["folder"]) / "sending.json").exists())
        self.assertEqual(storage.load_reported(self.data), {})

    def test_agent_mail_rechecks_receipt_after_preflight(self):
        self.add_expense("--file", self.receipt)
        draft = self.prepare()
        config = storage.read_json(self.config)
        config["agent_mail"] = {"account": "demo"}
        storage.write_json(self.config, config)

        def preflight(settings, message, folder, *, confirm):
            self.assertFalse(confirm)
            (folder / message["attachments"][1]).write_bytes(b"changed")
            return {"sent": False}

        with patch.object(app.agent_mail_client, "deliver", side_effect=preflight) as client:
            with self.assertRaisesRegex(ValueError, "Вложения изменились"):
                self.send(draft)
            client.assert_called_once()
        self.assertFalse((Path(draft["folder"]) / "sending.json").exists())

    def test_agent_mail_preview_and_confirm_keep_report_history_consistent(self):
        self.add_expense("--file", self.receipt)
        draft = self.prepare()
        config = storage.read_json(self.config)
        config["agent_mail"] = {"account": "work"}
        storage.write_json(self.config, config)
        with patch.object(app.agent_mail_client, "deliver", return_value={"from": "sender@example.test"}) as client:
            preview = self.run_cli("preview", draft["report_id"], "--cc", "copy@example.test")
            self.assertEqual(preview["from"], "sender@example.test")
            self.assertFalse(preview["sent"])
            self.assertEqual(client.call_args.args[1]["cc"], ["copy@example.test"])
            self.assertFalse(client.call_args.kwargs["confirm"])
            self.assertFalse((Path(draft["folder"]) / "sending.json").exists())

            client.side_effect = [{"sent": False}, mail.MailUncertain("SMTP partial")]
            with self.assertRaises(mail.MailUncertain):
                self.send(draft)
            self.assertTrue(client.call_args.kwargs["confirm"])
            calls = client.call_count
            with self.assertRaisesRegex(ValueError, "Предыдущая попытка"):
                self.send(draft)
            self.assertEqual(client.call_count, calls)

        self.assertEqual(storage.load_reported(self.data), {})
        self.assertTrue(self.run_cli("preview", draft["report_id"])["requires_smtp_review"])

    def test_windows_credentials_are_read_only_for_the_first_confirmed_send(self):
        config = storage.read_json(self.config)
        config["smtp"]["credential_source"] = "windows"
        storage.write_json(self.config, config)
        smtp = self.smtp()
        with patch.object(mail, "read_windows_credential", return_value=("windows@example.test", "test-secret")) as read:
            self.add_expense()
            draft = self.prepare()
            self.run_cli("preview", draft["report_id"])
            read.assert_not_called()
            self.assertTrue(self.send(draft)["sent"])
            self.assertTrue(self.send(draft)["already_sent"])

        read.assert_called_once_with("TEST_EXPENSE_SMTP")
        smtp.assert_called_once()
        self.assertEqual(smtp.call_args.args[2:], ("windows@example.test", "test-secret"))

    def test_windows_credential_failure_does_not_use_env_or_create_a_pending_send(self):
        self.add_expense()
        draft = self.prepare()
        config = storage.read_json(self.config)
        config["smtp"]["credential_source"] = "windows"
        storage.write_json(self.config, config)
        smtp = self.smtp()

        with patch.object(mail, "read_windows_credential", side_effect=ValueError("Запись Windows не найдена")):
            with self.assertRaisesRegex(ValueError, "Запись Windows не найдена"):
                self.send(draft)

        smtp.assert_not_called()
        self.assertFalse(self.run_cli("preview", draft["report_id"])["requires_smtp_review"])

    def test_explicit_environment_credentials_still_work(self):
        self.add_expense()
        draft = self.prepare()
        config = storage.read_json(self.config)
        config["smtp"]["credential_source"] = "env"
        storage.write_json(self.config, config)
        smtp = self.smtp()

        self.assertTrue(self.send(draft)["sent"])
        self.assertEqual(smtp.call_args.args[2:], ("sender@example.test", "dummy"))

    def test_unknown_credential_source_is_rejected(self):
        self.add_expense()
        draft = self.prepare()
        config = storage.read_json(self.config)
        config["smtp"]["credential_source"] = "other"
        storage.write_json(self.config, config)
        smtp = self.smtp()

        with self.assertRaisesRegex(ValueError, "smtp.credential_source"):
            self.send(draft)

        smtp.assert_not_called()

    def test_smtp_encoding_error_does_not_disclose_password_or_block_retry(self):
        self.add_expense()
        draft = self.prepare()
        with patch.dict(os.environ, {
            "TEST_EXPENSE_SMTP_USERNAME": "sender@example.test",
            "TEST_EXPENSE_SMTP_PASSWORD": "секрет",
        }), patch.object(mail.smtplib, "SMTP_SSL") as connect:
            client = connect.return_value
            client.login.side_effect = lambda account, password: password.encode("ascii")
            with self.assertRaisesRegex(mail.MailNotSent, "^Не удалось войти на SMTP-сервер"):
                self.send(draft)

        client.send_message.assert_not_called()
        client.close.assert_called_once()
        self.assertFalse(self.run_cli("preview", draft["report_id"])["requires_smtp_review"])

    def test_report_generation_failure_leaves_no_partial_report(self):
        self.add_expense("--description", "x" * 32768)

        with self.assertRaises(ValueError):
            self.prepare()

        self.assertEqual(list((self.data / "reports").glob("*")), [])

    def test_failed_add_rolls_back_earlier_receipt(self):
        with self.assertRaises(ValueError):
            self.add_expense("--file", self.receipt, "--file", self.root / "missing.pdf")

        self.assertEqual(self.run_cli("list")["expenses"], [])
        self.assertEqual(list((self.data / "receipts").glob("*")), [])

    def test_register_write_failure_rolls_back_all_new_receipts(self):
        existing = self.add_expense("--file", self.receipt)
        original_receipts = list((self.data / "receipts").iterdir())
        with patch.object(storage, "write_expense_records", side_effect=OSError("disk write failed")):
            with self.assertRaises(OSError):
                self.add_expense("--file", self.receipt)

        self.assertEqual([row["id"] for row in self.run_cli("list")["expenses"]], [existing["id"]])
        self.assertEqual(list((self.data / "receipts").iterdir()), original_receipts)

    def test_sync_does_not_offer_legacy_orphan_receipt_for_upload(self):
        receipt = self.data / "receipts" / ("a" * 32 + "__12345678__receipt.txt")
        receipt.parent.mkdir(parents=True)
        receipt.write_bytes(b"orphan")
        cloud = self.snapshot()

        plan = self.legacy_sync("--snapshot", cloud)
        result = self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"])

        self.assertEqual(plan["only_local"], [])
        self.assertEqual(result["uploads"], [])
        self.assertTrue(receipt.is_file())

    def test_sync_defers_cloud_receipt_until_its_expense_exists(self):
        expense_id = "a" * 32
        relative = f"receipts/{expense_id}__12345678__receipt.txt"
        receipts = {relative: b"cloud receipt"}
        cloud = self.snapshot(receipts=receipts)

        plan = self.legacy_sync("--snapshot", cloud)
        applied = self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"])

        self.assertEqual(plan["only_google"], [])
        self.assertEqual(applied["imported"], 0)
        self.assertFalse((self.data / relative).exists())
        self.assertEqual(plan["orphan_receipts"][0]["google"]["bytes"], 13)

        record = {"id": expense_id, "date": "2026-11-25", "amount": "120.00", "description": "Metro",
                  "project": None, "url": None}
        cloud = self.snapshot(record, receipts=receipts)
        plan = self.legacy_sync("--snapshot", cloud)
        applied = self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"])

        self.assertEqual(applied["imported"], 2)
        self.assertEqual((self.data / relative).read_bytes(), b"cloud receipt")
        self.assertEqual(self.run_cli("list")["total"], "120.00")

    def test_sync_shows_both_copies_of_a_mismatched_orphan_without_transferring_them(self):
        relative = f"receipts/{'a' * 32}__12345678__receipt.txt"
        receipt = self.data / relative
        receipt.parent.mkdir(parents=True)
        receipt.write_bytes(b"local")
        cloud = self.snapshot(receipts={relative: b"cloud version"})

        plan = self.legacy_sync("--snapshot", cloud)
        applied = self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"])

        self.assertEqual(plan["status"], "review")
        orphan, = plan["orphan_receipts"]
        self.assertEqual(orphan["path"], relative)
        self.assertEqual(orphan["local"]["bytes"], 5)
        self.assertEqual(orphan["google"]["bytes"], 13)
        self.assertNotEqual(orphan["local"]["sha256"], orphan["google"]["sha256"])
        self.assertEqual(applied["uploads"], [])
        self.assertEqual(receipt.read_bytes(), b"local")

    def test_sync_can_replace_an_invalid_local_expense_and_keeps_other_records(self):
        expense = self.add_expense()
        unrelated = self.add_expense()
        damaged = {**expense, "amount": "bad"}
        storage.write_expense_records(self.data, {expense["id"]: damaged, unrelated["id"]: unrelated})
        cloud = self.snapshot({**expense, "amount": "225.00"})
        relative = f"expenses/{expense['id']}.json"

        plan = self.legacy_sync("--snapshot", cloud)

        self.assertEqual(plan["status"], "conflicts")
        conflict, = plan["conflicts"]
        self.assertEqual(conflict["path"], relative)
        self.assertIn("error", conflict["local"])
        self.assertEqual(conflict["google"]["record"]["amount"], "225.00")
        with self.assertRaises(ValueError):
            self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"], "--use-local", relative)
        repaired = self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"], "--use-google", relative)

        self.assertEqual(repaired["imported"], 1)
        self.assertEqual(dict((row["id"], row["amount"]) for row in self.run_cli("list")["expenses"]),
                         {expense["id"]: "225.00", unrelated["id"]: "120.00"})
        backup, = repaired["backups"]
        self.assertIn("bad", (self.data / backup).read_text(encoding="utf-8"))

    def test_sync_can_repair_unquoted_invalid_yaml_date(self):
        expense = self.add_expense()
        register = self.data / storage.EXPENSE_REGISTER
        register.write_text(f"- id: {expense['id']}\n  date: 2026-02-30\n  amount: 120.00\n  description: Metro\n",
                            encoding="utf-8")
        cloud = self.snapshot(expense)
        relative = f"expenses/{expense['id']}.json"

        plan = self.legacy_sync("--snapshot", cloud)
        repaired = self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"], "--use-google", relative)

        conflict, = plan["conflicts"]
        self.assertIn("error", conflict["local"])
        self.assertEqual(conflict["local"]["record"]["date"], "2026-02-30")
        self.assertIn("date", conflict["changed_fields"])
        self.assertEqual(self.run_cli("list")["expenses"][0]["date"], "2026-11-25")
        backup, = repaired["backups"]
        self.assertIn("2026-02-30", (self.data / backup).read_text(encoding="utf-8"))

    def test_sync_reports_invalid_local_expense_without_cloud_copy(self):
        expense = self.add_expense()
        storage.write_expense_records(self.data, {expense["id"]: {**expense, "amount": "bad"}})
        cloud = self.snapshot()

        plan = self.legacy_sync("--snapshot", cloud)

        file, = plan["invalid_files"]
        self.assertEqual(file["path"], f"expenses/{expense['id']}.json")
        self.assertEqual(file["side"], "local")
        self.assertEqual(self.legacy_sync("--snapshot", cloud, "--apply", plan["plan_id"])["status"], "conflicts")

    def test_sync_does_not_overwrite_a_registry_that_cannot_be_parsed(self):
        expense = self.add_expense()
        register = self.data / storage.EXPENSE_REGISTER
        register.write_text("[broken yaml", encoding="utf-8")
        cloud = self.snapshot(expense)

        with self.assertRaises(ValueError):
            self.legacy_sync("--snapshot", cloud)

        self.assertEqual(register.read_text(encoding="utf-8"), "[broken yaml")
