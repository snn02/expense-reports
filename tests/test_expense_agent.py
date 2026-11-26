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
            "smtp": {"credential_name": "TEST_EXPENSE_SMTP"},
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

    def snapshot(self, *expenses, receipts=None):
        self.set_mode("google")
        cloud = self.root / "snapshot"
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

    def test_fresh_install_can_check_setup_without_creating_a_register(self):
        self.config.unlink()

        status = self.run_cli("setup-status")

        self.assertEqual(status["status"], "setup_required")
        self.assertFalse(self.config.exists())
        self.assertFalse(self.data.exists())

    def test_existing_local_install_can_offer_setup_without_losing_expenses(self):
        expense = self.add_expense()
        config = storage.read_json(self.config)
        storage.write_json(self.config, {**config, "setup_pending": True})

        self.assertEqual(self.run_cli("setup-status")["status"], "setup_required")
        self.assertEqual(self.run_cli("list")["expenses"][0]["id"], expense["id"])

    def test_explicit_local_setup_stays_configured(self):
        self.assertEqual(self.run_cli("setup-status"), {"status": "configured", "mode": "local"})
        self.assertFalse(self.data.exists())

    def test_google_setup_requires_drive_folder_not_a_google_sheet(self):
        self.set_mode("google")
        self.assertEqual(self.run_cli("setup-status"), {"status": "configured", "mode": "google"})
        config = storage.read_json(self.config)
        storage.write_json(self.config, {**config, "google_folder_url": "https://docs.google.com/spreadsheets/d/Test/edit"})

        self.assertEqual(self.run_cli("setup-status"), {"status": "setup_required", "mode": "google"})
        self.assertFalse(self.data.exists())

    def test_send_rejects_draft_after_sync_changes_amount(self):
        expense = self.add_expense("--file", self.receipt)
        draft = self.prepare()
        cloud = self.snapshot({**expense, "amount": "225.00"})
        plan = self.run_cli("sync", "--snapshot", cloud)
        self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"],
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

        plan = self.run_cli("sync", "--snapshot", cloud)
        result = self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"])

        self.assertEqual(plan["only_local"], [])
        self.assertEqual(result["uploads"], [])
        self.assertTrue(receipt.is_file())

    def test_sync_defers_cloud_receipt_until_its_expense_exists(self):
        expense_id = "a" * 32
        relative = f"receipts/{expense_id}__12345678__receipt.txt"
        receipts = {relative: b"cloud receipt"}
        cloud = self.snapshot(receipts=receipts)

        plan = self.run_cli("sync", "--snapshot", cloud)
        applied = self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"])

        self.assertEqual(plan["only_google"], [])
        self.assertEqual(applied["imported"], 0)
        self.assertFalse((self.data / relative).exists())
        self.assertEqual(plan["orphan_receipts"][0]["google"]["bytes"], 13)

        record = {"id": expense_id, "date": "2026-11-25", "amount": "120.00", "description": "Metro",
                  "project": None, "url": None}
        cloud = self.snapshot(record, receipts=receipts)
        plan = self.run_cli("sync", "--snapshot", cloud)
        applied = self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"])

        self.assertEqual(applied["imported"], 2)
        self.assertEqual((self.data / relative).read_bytes(), b"cloud receipt")
        self.assertEqual(self.run_cli("list")["total"], "120.00")

    def test_sync_shows_both_copies_of_a_mismatched_orphan_without_transferring_them(self):
        relative = f"receipts/{'a' * 32}__12345678__receipt.txt"
        receipt = self.data / relative
        receipt.parent.mkdir(parents=True)
        receipt.write_bytes(b"local")
        cloud = self.snapshot(receipts={relative: b"cloud version"})

        plan = self.run_cli("sync", "--snapshot", cloud)
        applied = self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"])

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

        plan = self.run_cli("sync", "--snapshot", cloud)

        self.assertEqual(plan["status"], "conflicts")
        conflict, = plan["conflicts"]
        self.assertEqual(conflict["path"], relative)
        self.assertIn("error", conflict["local"])
        self.assertEqual(conflict["google"]["record"]["amount"], "225.00")
        with self.assertRaises(ValueError):
            self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"], "--use-local", relative)
        repaired = self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"], "--use-google", relative)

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

        plan = self.run_cli("sync", "--snapshot", cloud)
        repaired = self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"], "--use-google", relative)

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

        plan = self.run_cli("sync", "--snapshot", cloud)

        file, = plan["invalid_files"]
        self.assertEqual(file["path"], f"expenses/{expense['id']}.json")
        self.assertEqual(file["side"], "local")
        self.assertEqual(self.run_cli("sync", "--snapshot", cloud, "--apply", plan["plan_id"])["status"], "conflicts")

    def test_sync_does_not_overwrite_a_registry_that_cannot_be_parsed(self):
        expense = self.add_expense()
        register = self.data / storage.EXPENSE_REGISTER
        register.write_text("[broken yaml", encoding="utf-8")
        cloud = self.snapshot(expense)

        with self.assertRaises(ValueError):
            self.run_cli("sync", "--snapshot", cloud)

        self.assertEqual(register.read_text(encoding="utf-8"), "[broken yaml")
