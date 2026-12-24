"""SMTP с TLS и именованными учётными данными."""

from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
import mimetypes
import os
import re
import smtplib
import ssl

from .win_credentials import read_generic as read_windows_credential


def validate_settings(settings):
    server = settings.get("server") if isinstance(settings, dict) else None
    if not isinstance(server, str) or not server.strip():
        raise ValueError("Укажите адрес SMTP-сервера в smtp.server.")
    port = settings.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Укажите порт SMTP от 1 до 65535 в smtp.port.")


def smtp_credentials(settings):
    source = settings.get("credential_source", "env")
    name = settings.get("credential_name")
    if source == "windows":
        if not isinstance(name, str) or not name or name != name.strip() or "\0" in name:
            raise ValueError("Укажите имя записи Windows в smtp.credential_name.")
        username, password = read_windows_credential(name)
    elif source == "env":
        if not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            raise ValueError("Укажите имя учётных данных в smtp.credential_name, например EXPENSE_REPORTS_SMTP.")
        username = os.environ.get(f"{name}_USERNAME")
        password = os.environ.get(f"{name}_PASSWORD")
        if not username or not password:
            raise ValueError(f"Загрузите учётные данные в окружение агента: {name}_USERNAME и {name}_PASSWORD.")
    else:
        raise ValueError("Укажите источник учётных данных в smtp.credential_source: windows или env.")
    return valid_address(username), password


def valid_address(value):
    if not isinstance(value, str) or not value or any(c.isspace() or c in ",;<>" for c in value):
        raise ValueError("Укажите один почтовый адрес без имени.")
    try:
        address = Address(addr_spec=value)
        if not address.username or "." not in address.domain or address.addr_spec != value:
            raise ValueError()
    except (HeaderParseError, IndexError, ValueError, TypeError):
        raise ValueError("Некорректный почтовый адрес.") from None
    return value


def build_message(draft, folder, account):
    message = EmailMessage()
    message["From"] = valid_address(account)
    message["To"] = valid_address(draft["to"])
    if draft.get("cc"):
        message["Cc"] = ", ".join(valid_address(address) for address in draft["cc"])
    message["Subject"] = draft["subject"]
    message["Message-ID"] = f"<{draft['report_id']}@{account.rsplit('@', 1)[1]}>"
    message.set_content(draft["body"])
    for name in draft["attachments"]:
        mime_type, encoding = mimetypes.guess_type(name)
        if not mime_type or encoding:
            mime_type = "application/octet-stream"
        main_type, subtype = mime_type.split("/", 1)
        message.add_attachment((folder / name).read_bytes(), main_type, subtype, filename=name)
    return message


class MailNotSent(RuntimeError):
    """SMTP-сервер не принял письмо."""


class MailUncertain(RuntimeError):
    """Передача требует сверки с получателями до любого повтора."""

    def __init__(self, message, *, state="unknown", refused_indices=None):
        super().__init__(message)
        self.details = {"state": state, "requires_smtp_review": True}
        if refused_indices is not None:
            self.details["refused_indices"] = refused_indices



def send_message(message, settings, account, password):
    recipients = list(dict.fromkeys(
        address.addr_spec for field in ("To", "Cc") if field in message for address in message[field].addresses
    ))
    try:
        client = smtplib.SMTP_SSL(
            settings["server"], settings["port"], timeout=30, context=ssl.create_default_context(),
        )
    except (OSError, smtplib.SMTPException):
        raise MailNotSent("Не удалось установить SMTP-соединение.") from None
    try:
        try:
            client.login(account, password)
        except (OSError, smtplib.SMTPException, UnicodeError):
            raise MailNotSent("Не удалось войти на SMTP-сервер. Проверьте конфигурацию и учётные данные.") from None
        try:
            refused = client.send_message(message, from_addr=account, to_addrs=recipients)
        except (smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError,
                smtplib.SMTPNotSupportedError, smtplib.SMTPHeloError):
            raise MailNotSent("SMTP-сервер отклонил письмо.") from None
        except (OSError, smtplib.SMTPException):
            raise MailUncertain("SMTP не подтвердил результат. Проверьте письмо у получателя перед повтором.") from None
        if refused:
            if len(refused) < len(recipients):
                raise MailUncertain("SMTP принял письмо только для части адресатов. Сверьте доставку каждому.",
                                    state="partial")
            raise MailNotSent("SMTP-сервер отклонил получателя.")
    finally:
        # Принятие ответа на DATA уже известно, даже если закрытие сокета даст сбой.
        try:
            client.close()
        except OSError:
            pass
