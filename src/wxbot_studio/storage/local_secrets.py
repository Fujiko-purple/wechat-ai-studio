"""Protect only credentials explicitly entered in this Studio installation.

Windows current-user DPAPI, never a machine-wide key. No unencrypted fallback.
https://learn.microsoft.com/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata
"""

from __future__ import annotations
import ctypes as c
from ctypes import wintypes as wt
import os


class ProtectedError(ValueError):
    pass


class _Data(c.Structure):
    _fields_ = [("length", wt.DWORD), ("data", c.c_void_p)]


def available():
    return os.name == "nt"


def _transform(content, binding, protect):
    if not available():
        raise ProtectedError("新增本机凭据需要 Windows。仍可使用文件中已登记的服务。")
    source = c.create_string_buffer(content)
    salt = c.create_string_buffer(binding.encode("utf-8"))
    plain = _Data(len(content), c.addressof(source))
    entropy = _Data(c.sizeof(salt) - 1, c.addressof(salt))
    result = _Data()
    library = c.WinDLL("crypt32.dll", use_last_error=True)
    kernel = c.WinDLL("kernel32.dll", use_last_error=True)
    convert = library.CryptProtectData if protect else library.CryptUnprotectData
    convert.restype = wt.BOOL
    convert.argtypes = [
        c.POINTER(_Data),
        c.c_void_p,
        c.POINTER(_Data),
        c.c_void_p,
        c.c_void_p,
        wt.DWORD,
        c.POINTER(_Data),
    ]
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    try:
        if not convert(
            c.byref(plain), None, c.byref(entropy), None, None, 1, c.byref(result)
        ):
            raise ProtectedError("当前系统用户无法使用此凭据，请在本机重新配置。")
        return c.string_at(result.data, result.length)
    finally:
        c.memset(c.addressof(source), 0, len(content))
        if result.data:
            c.memset(result.data, 0, result.length)
            kernel.LocalFree(result.data)


def seal(secret, binding):
    if (
        not isinstance(secret, str)
        or not secret.isascii()
        or not 1 <= len(secret) <= 4096
        or any(not 33 <= ord(x) <= 126 for x in secret)
    ):
        raise ProtectedError("密钥格式不正确，请勿包含空格或换行。")
    return _transform(secret.encode("ascii"), binding, True)


def unseal(cipher, binding):
    if not isinstance(cipher, bytes) or not 1 <= len(cipher) <= 65536:
        raise ProtectedError("本机凭据无效，请重新配置。")
    return _transform(cipher, binding, False).decode("ascii")


def protect_text(text, binding):
    raw = text.encode("utf-8")
    if not 1 <= len(raw) <= 2_000_000:
        raise ProtectedError("迁入文本大小无效。")
    return _transform(raw, binding, True)


def open_text(cipher, binding):
    if not isinstance(cipher, bytes) or not 1 <= len(cipher) <= 2_100_000:
        raise ProtectedError("迁入记录不可读。")
    return _transform(cipher, binding, False).decode("utf-8")
