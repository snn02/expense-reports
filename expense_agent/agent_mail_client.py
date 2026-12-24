"""Use the local agent-mail client for report mail."""

import json
from pathlib import Path
import re
import subprocess

from . import mail


def json_object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def deliver(settings, draft, folder, *, confirm):
    executable_dir = settings.get("runtime") if isinstance(settings, dict) else None
    account = settings.get("account") if isinstance(settings, dict) else None
    if not isinstance(executable_dir, str) or not Path(executable_dir).is_absolute():
        raise mail.MailNotSent("Укажите абсолютный путь к runtime в agent_mail.runtime.")
    if not isinstance(account, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", account):
        raise mail.MailNotSent("Укажите имя почтового профиля в agent_mail.account.")
    directory = Path(executable_dir)
    python, entry = directory / "python.exe", directory / "main.py"
    if not python.is_file() or not entry.is_file():
        raise mail.MailNotSent("Установленный agent-mail недоступен. Проверьте agent_mail.runtime.")
    payload = {field: draft[field] for field in ("to", "subject", "body", "attachments")}
    payload["cc"] = draft.get("cc", [])
    if not isinstance(payload["attachments"], list) or not payload["attachments"]:
        raise mail.MailNotSent("Пустой список вложений. Подготовьте отчёт заново.")
    if not isinstance(payload["cc"], list):
        raise mail.MailNotSent("Проверьте список копий.")
    for name in payload["attachments"]:
        if not isinstance(name, str) or not name or name == ".." or Path(name).name != name:
            raise mail.MailNotSent("Имя вложения не соответствует файлу отчёта. Подготовьте отчёт заново.")

    command = [str(python), "-I", "-B", str(entry), "send", "--account", account, "--draft", "-"]
    if confirm:
        command.append("--confirm")
    try:
        response = subprocess.run(
            command, input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            cwd=folder, capture_output=True, timeout=120,
        )
    except OSError:
        raise mail.MailNotSent("Не удалось запустить agent-mail.") from None
    except subprocess.TimeoutExpired:
        if confirm:
            raise mail.MailUncertain("agent-mail не ответил вовремя. Проверьте доставку перед повтором.") from None
        raise mail.MailNotSent("agent-mail не успел проверить черновик.") from None

    output = json_object(response.stdout)
    matched = ("to", "cc", "attachments") if confirm else payload.keys()
    if (response.returncode == 0 and not response.stderr and output.get("sent") is confirm
            and all(output.get(key) == payload[key] for key in matched)):
        if confirm or isinstance(output.get("from"), str) and output["from"]:
            return output
    status = json_object(response.stderr)
    if not confirm or response.returncode == status.get("code") == 2:
        raise mail.MailNotSent("agent-mail отклонил черновик или профиль. Проверьте адреса, вложения и настройки профиля.")
    if response.returncode == status.get("code") == 3:
        raise mail.MailNotSent("Недоступна запись Windows для agent-mail. Письмо не передано.")
    if response.returncode == status.get("code") == 4 and status.get("state") == "refused":
        raise mail.MailNotSent("SMTP отклонил письмо. Проверьте отправителя и адресатов.")
    if response.returncode == status.get("code") == 5 and status.get("state") == "partial":
        indices = status.get("refused_indices")
        if not (isinstance(indices, list) and 0 < len(indices) <= len(payload["cc"])
                and all(type(i) is int and 0 <= i <= len(payload["cc"]) for i in indices)
                and len(set(indices)) == len(indices)):
            indices = None
        raise mail.MailUncertain(
            "SMTP принял письмо только для части адресатов. Не повторяйте отправку. Сверьте доставку каждому.",
            state="partial", refused_indices=indices,
        )
    raise mail.MailUncertain("agent-mail не подтвердил результат SMTP. Проверьте доставку перед повтором.")
