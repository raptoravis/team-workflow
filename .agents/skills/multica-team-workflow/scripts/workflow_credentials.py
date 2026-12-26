"""Current-user OS credential storage for MTW online updates. Never use a file fallback."""
import ctypes
from ctypes import wintypes
import functools
import os
import sys


CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
STORES = {"win32": "Windows 凭据管理器", "darwin": "macOS 钥匙串", "linux": "Linux Secret Service"}


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p), ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


@functools.cache
def _wincred():
    api = ctypes.WinDLL("advapi32")
    ptr = ctypes.POINTER(_Credential)
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ptr)]
    api.CredReadW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    api.CredWriteW.argtypes = [ptr, wintypes.DWORD]
    api.CredWriteW.restype = wintypes.BOOL
    api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    api.CredDeleteW.restype = wintypes.BOOL
    return api


def enabled():
    return sys.platform in STORES and os.getenv("MTW_REMEMBER_PASSWORD", "").strip().lower() not in (
        "0", "off", "false", "no",
    )


def _keyring():
    # Do not allow automatic backend selection, including third-party plaintext file backends.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    elif sys.platform == "linux":
        from keyring.backends.SecretService import Keyring
    else:
        raise RuntimeError("当前系统不支持自动保存密码")
    return Keyring()


def _windows_read(target):
    api = _wincred()
    ptr = ctypes.POINTER(_Credential)()
    if not api.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        return None
    try:
        entry = ptr.contents
        if entry.CredentialBlob and 0 < entry.CredentialBlobSize <= 512 * 4:
            return ctypes.string_at(entry.CredentialBlob, entry.CredentialBlobSize)
    finally:
        api.CredFree(ptr)


def _windows_save(target, password):
    buffer = ctypes.create_string_buffer(password, len(password))
    try:
        entry = _Credential(Type=CRED_TYPE_GENERIC, TargetName=target, UserName="MTW",
                            CredentialBlobSize=len(password), CredentialBlob=ctypes.addressof(buffer),
                            Persist=CRED_PERSIST_LOCAL_MACHINE)
        if not _wincred().CredWriteW(ctypes.byref(entry), 0):
            raise OSError("CredWriteW failed")
    finally:
        ctypes.memset(buffer, 0, len(buffer))


def read(target):
    if not enabled():
        return None
    try:
        if sys.platform == "win32":
            return _windows_read(target)
        password = _keyring().get_password(target, "MTW")
        return password.encode("utf-8") if password else None
    except Exception:
        # Keychain, D-Bus and WinCred failures are optional. Never log backend exceptions.
        return None


def save(target, password):
    if not enabled():
        return
    try:
        if sys.platform == "win32":
            _windows_save(target, password)
        else:
            _keyring().set_password(target, "MTW", password.decode("utf-8"))
    except ImportError:
        print("无法保存密码，请在当前环境安装 requirements-workflow-access.txt 中的依赖。", file=sys.stderr)
    except Exception:
        print(f"无法保存到 {STORES[sys.platform]}，本次验证仍有效，下次更新需重新输入。", file=sys.stderr)
    else:
        print(f"密码已保存到本机 {STORES[sys.platform]}，后续线上更新将自动验证。", file=sys.stderr)


def forget(target):
    if not enabled():
        return
    try:
        if sys.platform == "win32":
            _wincred().CredDeleteW(target, CRED_TYPE_GENERIC, 0)
        else:
            _keyring().delete_password(target, "MTW")
    except Exception:
        pass
