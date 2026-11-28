"""Read one Generic Credential from the current Windows user's vault."""

import ctypes
from ctypes import wintypes


CRED_TYPE_GENERIC = 1
ERROR_NOT_FOUND = 1168


class Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_generic(name):
    load_library = getattr(ctypes, "WinDLL", None)
    if load_library is None:
        raise ValueError("Диспетчер учётных данных доступен в Windows. Выберите smtp.credential_source = env.")

    api = load_library("Advapi32.dll", use_last_error=True)
    credential_pointer = ctypes.POINTER(Credential)
    pointer = credential_pointer()
    read = api.CredReadW
    read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(credential_pointer)]
    read.restype = wintypes.BOOL
    free = api.CredFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = None

    if not read(name, CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
        if ctypes.get_last_error() == ERROR_NOT_FOUND:
            raise ValueError("Запись Windows не найдена. Добавьте общие учётные данные с именем из smtp.credential_name.")
        raise ValueError("Не удалось прочитать учётные данные Windows для текущего сеанса пользователя.")

    try:
        entry = pointer.contents
        username = entry.UserName
        if not username or not entry.CredentialBlob or not entry.CredentialBlobSize:
            raise ValueError("Укажите логин и пароль в записи учётных данных Windows.")
        try:
            password = ctypes.string_at(entry.CredentialBlob, entry.CredentialBlobSize).decode("utf-16-le").rstrip("\0")
        except UnicodeError:
            raise ValueError("Сохраните пароль заново в записи учётных данных Windows.") from None
        if not password or "\0" in password:
            raise ValueError("Сохраните пароль заново в записи учётных данных Windows.")
        return username, password
    finally:
        free(pointer)
