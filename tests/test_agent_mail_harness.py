"""Opt-in Windows integration test. Only a disposable copy gets the fake SMTP transport."""

from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import is_zipfile


# Runs inside the embedded Python without any test dependencies.
OFFLINE = r'''
import os
from pathlib import Path
import runpy
import sys

def offline(event, args):
    if event.startswith("socket."):
        raise RuntimeError("network disabled")

sys.addaudithook(offline)
from agent_mail import delivery

class FakeSMTP:
    def __init__(self, server, port, **kwargs):
        assert server == "smtp.example.test" and port == 465
        assert "--confirm" in sys.argv

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def login(self, sender, password):
        assert sender == "sender@example.test" and password == "fake"

    def send_message(self, message, *, from_addr, to_addrs):
        assert from_addr == "sender@example.test"
        assert to_addrs == ["to@example.test", "a@example.test", "b@example.test"]
        with Path("captured.eml").open("xb") as stream:
            stream.write(message.as_bytes())
        outcome = os.environ["FAKE_OUTCOME"]
        if outcome == "unknown":
            raise TimeoutError
        if outcome == "partial":
            return {to_addrs[2]: (550, b"private diagnostic")}
        assert outcome == "accepted"
        return {}

delivery.password_from_windows = lambda *_: "fake"
delivery.smtplib.SMTP_SSL = FakeSMTP
runpy.run_path(str(Path(__file__).with_name("original.py")), run_name="__main__")
'''


@unittest.skipUnless(os.environ.get("AO_TEST_RUNTIME"), "set AO_TEST_RUNTIME to a trusted agent-mail runtime")
class OfflineHarness(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "Тест АО"
        self.root.mkdir()
        runtime = shutil.copytree(Path(os.environ["AO_TEST_RUNTIME"]), self.root / "runtime")
        entry = runtime / "main.py"
        entry.rename(runtime / "original.py")
        entry.write_text(OFFLINE, encoding="utf-8")
        profile = self.root / "agent-mail" / "accounts" / "demo.json"
        profile.parent.mkdir(parents=True)
        profile.write_text(json.dumps({
            "account": "sender@example.test", "mode": "full", "credential_target": "fake",
            "smtp": {"server": "smtp.example.test", "port": 465},
        }), encoding="utf-8")
        self.config = self.root / "config.local.json"
        self.config.write_text(json.dumps({
            "mode": "local", "agent_mail": {"runtime": str(runtime), "account": "demo"},
        }), encoding="utf-8")
        self.receipt = self.root / "Чек такси № 5.pdf"
        self.receipt.write_bytes(b"%PDF-1.4\n% synthetic receipt\n%%EOF")
        self.cli("add", "--date", "2026-12-01", "--amount", "123", "--description", "Такси",
                 "--file", str(self.receipt), "--proof-kind", "fiscal")
        prepared = self.cli("prepare", "--all", "--to", "to@example.test")
        self.report = prepared["report_id"]
        self.folder = Path(prepared["folder"])
        self.preview = self.cli("preview", self.report, "--cc", "a@example.test", "--cc", "b@example.test")
        self.assertEqual(self.preview["from"], "sender@example.test")
        self.assertEqual(self.preview["period_from"], "2026-12-01")
        self.assertFalse(self.preview["sent"])
        self.assertFalse((self.folder / "captured.eml").exists())

    def cli(self, *args, outcome="disabled", code=0):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "expense_agent", "--config", str(self.config), *args],
            env={**os.environ, "LOCALAPPDATA": str(self.root), "FAKE_OUTCOME": outcome},
            capture_output=True, timeout=30, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, code, (result.stdout + result.stderr).decode("utf-8", "replace"))
        return json.loads(result.stdout)

    def test_accepted_message_and_history(self):
        self.assertTrue(self.cli("send", self.report, "--confirm", outcome="accepted")["sent"])
        msg = BytesParser(policy=policy.default).parsebytes((self.folder / "captured.eml").read_bytes())
        self.assertEqual([a.addr_spec for a in msg["Cc"].addresses], self.preview["cc"])
        for header in ("From", "To", "Subject"):
            self.assertEqual(str(msg[header]), self.preview[header.lower()])
        self.assertEqual(msg.get_body().get_content(), self.preview["body"])
        files = {part.get_filename(): part.get_payload(decode=True) for part in msg.iter_attachments()}
        workbook, receipt = self.preview["attachments"]
        self.assertTrue(is_zipfile(self.folder / workbook))
        self.assertEqual(files, {workbook: (self.folder / workbook).read_bytes(), receipt: self.receipt.read_bytes()})
        self.assertTrue(self.cli("send", self.report, "--confirm")["already_sent"])
        self.assertEqual(self.cli("list")["expenses"], [])

    def check_review(self, state):
        result = self.cli("send", self.report, "--confirm", outcome=state, code=1)
        self.assertEqual(result["state"], state)
        self.assertTrue(result["requires_smtp_review"])
        self.assertNotIn("private diagnostic", str(result))
        self.assertEqual(self.cli("preview", self.report)["state"], state)
        self.assertEqual(self.cli("list")["expenses"][0]["pending_smtp_review"], self.report)
        self.assertIn("Предыдущая попытка", self.cli("send", self.report, "--confirm", code=1)["error"])
        self.assertIn("нет расходов", self.cli("prepare", "--all", code=1)["error"])
        return result

    def test_partial(self):
        self.assertEqual(self.check_review("partial")["refused_indices"], [2])
        self.cli("resolve-send", self.report, "not-sent", code=1)
        self.assertTrue(self.cli("resolve-send", self.report, "accepted")["sent"])

    def test_unknown(self):
        self.check_review("unknown")
        self.assertFalse(self.cli("resolve-send", self.report, "not-sent")["sent"])

    def test_edit_copies_and_missing_file(self):
        self.cli("preview", self.report, "--cc", self.preview["to"], code=1)
        self.assertEqual(self.cli("preview", self.report)["cc"], self.preview["cc"])
        self.assertEqual(self.cli("preview", self.report, "--clear-cc")["cc"], [])
        (self.folder / self.preview["attachments"][1]).unlink()
        self.cli("preview", self.report, code=1)
        self.cli("send", self.report, "--confirm", code=1)
        self.assertFalse((self.folder / "sending.json").exists())
        self.assertFalse((self.folder / "captured.eml").exists())
