import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from expense_agent import __main__ as app, mail


class AgentMailClientTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = self.root / "agent-mail runtime"
        self.runtime.mkdir()
        for name in ("python.exe", "main.py"):
            (self.runtime / name).touch()
        self.config = {"runtime": str(self.runtime), "account": "work"}
        self.draft = {
            "to": "to@example.test", "cc": ["copy@example.test"],
            "subject": "Авансовый отчёт", "body": "Вложение.", "attachments": ["Отчёт 1.xlsx"],
            "expense_ids": ["000000abcdef"],
        }

    def test_preview_uses_stdin_in_report_directory_without_confirm(self):
        reply = {key: value for key, value in self.draft.items() if key != "expense_ids"}
        reply.update(sent=False, **{"from": "sender@example.test"})
        with patch("subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, json.dumps(reply).encode(), b"",
        )) as run:
            result = app.agent_mail_client.deliver(self.config, self.draft, self.root, confirm=False)
        self.assertEqual(result["from"], "sender@example.test")
        command = run.call_args.args[0]
        self.assertEqual(command[-5:], ["send", "--account", "work", "--draft", "-"])
        self.assertEqual(run.call_args.kwargs["cwd"], self.root)
        self.assertEqual(set(json.loads(run.call_args.kwargs["input"])), {
            "to", "cc", "subject", "body", "attachments",
        })

    def test_refusal_and_unknown_results_are_distinct(self):
        cases = [
            (2, {"code": 2}, mail.MailNotSent),
            (3, {"code": 3}, mail.MailNotSent),
            (4, {"code": 4, "state": "refused"}, mail.MailNotSent),
            (5, {"code": 5, "state": "partial"}, mail.MailUncertain),
            (5, {"code": 5, "state": "unknown"}, mail.MailUncertain),
            (4, {"code": 4}, mail.MailUncertain),
        ]
        for code, error, expected in cases:
            response = subprocess.CompletedProcess([], code, b"", json.dumps(error).encode())
            with self.subTest(error=error), patch("subprocess.run", return_value=response) as run:
                with self.assertRaises(expected):
                    app.agent_mail_client.deliver(self.config, self.draft, self.root, confirm=True)
                self.assertEqual(run.call_args.args[0][-1], "--confirm")
