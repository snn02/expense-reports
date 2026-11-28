import ctypes
import unittest
from unittest.mock import patch

from expense_agent.win_credentials import CRED_TYPE_GENERIC, ERROR_NOT_FOUND, Credential, read_generic


class WindowsCredentialTests(unittest.TestCase):
    def setUp(self):
        self.load_library = self.enterContext(patch.object(ctypes, "WinDLL", create=True))
        self.api = self.load_library.return_value

    def provide_credential(self, password_bytes):
        blob = ctypes.create_string_buffer(password_bytes)
        entry = Credential(
            UserName="sender@example.test",
            CredentialBlob=ctypes.cast(blob, ctypes.c_void_p),
            CredentialBlobSize=len(password_bytes),
        )

        def return_credential(_name, _entry_type, _flags, output):
            pointer = ctypes.cast(output, ctypes.POINTER(ctypes.POINTER(Credential)))
            pointer[0] = ctypes.pointer(entry)
            return True

        self.api.CredReadW.side_effect = return_credential

    def test_reads_one_named_generic_credential_and_frees_it(self):
        self.provide_credential("sample-secret\0".encode("utf-16-le"))

        self.assertEqual(read_generic("expense-reports-smtp"), ("sender@example.test", "sample-secret"))

        self.load_library.assert_called_once_with("Advapi32.dll", use_last_error=True)
        self.assertEqual(self.api.CredReadW.call_args.args[:3], ("expense-reports-smtp", CRED_TYPE_GENERIC, 0))
        self.api.CredFree.assert_called_once()

    def test_invalid_password_encoding_is_hidden_and_entry_is_freed(self):
        self.provide_credential(b"\xff")

        with self.assertRaisesRegex(ValueError, "^Сохраните пароль заново"):
            read_generic("expense-reports-smtp")

        self.api.CredFree.assert_called_once()

    def test_missing_credential_and_unavailable_logon_are_reported_separately(self):
        self.api.CredReadW.return_value = False
        for error, message in ((ERROR_NOT_FOUND, "Запись Windows не найдена"), (1312, "текущего сеанса")):
            with self.subTest(error=error), patch.object(ctypes, "get_last_error", return_value=error, create=True):
                with self.assertRaisesRegex(ValueError, message):
                    read_generic("expense-reports-smtp")

        self.api.CredFree.assert_not_called()

    def test_windows_source_fails_with_a_clear_message_on_other_systems(self):
        with patch.object(ctypes, "WinDLL", None, create=True):
            with self.assertRaisesRegex(ValueError, r"credential_source = env"):
                read_generic("expense-reports-smtp")
