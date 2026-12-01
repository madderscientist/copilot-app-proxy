"""Current-user token encryption helpers (Windows DPAPI and macOS Keychain + AES-GCM)."""

from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

__all__ = [
    "DpapiError",
    "load_protected_text",
    "protect_text",
    "save_protected_text",
    "unprotect_text",
]

_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_MAC_KEYCHAIN_SERVICE = "com.copilot-app-proxy.token-key"
_MAC_KEYCHAIN_ACCOUNT = "default"
_MAC_PAYLOAD_PREFIX = b"MACGCM1:"


class DpapiError(RuntimeError):
    """Raised when current-user token protection or unprotection fails."""


if sys.platform == "win32":
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def _macos_master_key(*, create: bool) -> bytes:
    """Retrieve (or create) a 32-byte key stored in the user's macOS login Keychain."""
    find = subprocess.run(
        [
            "security",
            "find-generic-password",
            "-s",
            _MAC_KEYCHAIN_SERVICE,
            "-a",
            _MAC_KEYCHAIN_ACCOUNT,
            "-w",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if find.returncode == 0:
        raw = find.stdout.strip()
        try:
            key = base64.b64decode(raw, validate=True)
            if len(key) == 32:
                return key
        except (binascii.Error, ValueError):
            pass
    if not create:
        raise DpapiError("macOS Keychain encryption key not found.")

    key = secrets.token_bytes(32)
    encoded = base64.b64encode(key).decode("ascii")
    add = subprocess.run(
        [
            "security",
            "add-generic-password",
            "-U",
            "-s",
            _MAC_KEYCHAIN_SERVICE,
            "-a",
            _MAC_KEYCHAIN_ACCOUNT,
            "-w",
            encoded,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if add.returncode != 0:
        raise DpapiError("Failed to store encryption key in macOS Keychain.")
    return key


def _macos_crypt_bytes(data: bytes, *, decrypt: bool) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    operation = "unprotect" if decrypt else "protect"
    if not data:
        raise DpapiError(f"Keychain {operation} failed: input is empty.")
    if not decrypt:
        key = _macos_master_key(create=True)
        nonce = secrets.token_bytes(12)
        aad = hashlib.sha256(_MAC_KEYCHAIN_SERVICE.encode("utf-8")).digest()
        cipher = AESGCM(key).encrypt(nonce, data, aad)
        return _MAC_PAYLOAD_PREFIX + nonce + cipher

    if not data.startswith(_MAC_PAYLOAD_PREFIX) or len(data) <= len(_MAC_PAYLOAD_PREFIX) + 12:
        raise DpapiError("Keychain unprotect failed: unrecognized payload format.")
    key = _macos_master_key(create=False)
    body = data[len(_MAC_PAYLOAD_PREFIX) :]
    nonce, cipher = body[:12], body[12:]
    aad = hashlib.sha256(_MAC_KEYCHAIN_SERVICE.encode("utf-8")).digest()
    try:
        return AESGCM(key).decrypt(nonce, cipher, aad)
    except InvalidTag as exc:
        raise DpapiError("Keychain unprotect failed: authentication tag mismatch.") from exc


def _crypt_bytes(data: bytes, *, decrypt: bool) -> bytes:
    if sys.platform == "darwin":
        return _macos_crypt_bytes(data, decrypt=decrypt)
    if sys.platform != "win32":
        raise DpapiError("Token protection is only supported on Windows and macOS.")

    operation = "unprotect" if decrypt else "protect"
    if not data:
        raise DpapiError(f"DPAPI {operation} failed: input is empty.")
    transform = _crypt32.CryptUnprotectData if decrypt else _crypt32.CryptProtectData
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    blob_in = _DataBlob(len(data), buf)
    blob_out = _DataBlob()
    if not transform(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    ):
        raise DpapiError(f"DPAPI {operation} failed.")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        # DPAPI allocates the output buffer; Python does not own this memory.
        _kernel32.LocalFree(blob_out.pbData)


def protect_text(plain_text: str) -> str:
    """Encrypt UTF-8 text and return a base64-encoded payload."""
    if not plain_text.strip():
        raise DpapiError("Protect failed: input is empty.")
    encrypted = _crypt_bytes(plain_text.encode("utf-8"), decrypt=False)
    return base64.b64encode(encrypted).decode("ascii")


def unprotect_text(encoded_text: str) -> str:
    """Decode base64 payload and return UTF-8 text."""
    stripped = encoded_text.strip()
    if not stripped:
        raise DpapiError("Unprotect failed: input is empty.")
    try:
        cipher = base64.b64decode(stripped, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DpapiError("Unprotect failed: invalid base64 payload.") from exc
    return _crypt_bytes(cipher, decrypt=True).decode("utf-8")


def save_protected_text(file_path: str | Path, plain_text: str) -> None:
    """Atomically write protected base64 text to disk with restrictive permissions."""
    target = Path(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    encrypted = protect_text(plain_text)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".dpapi", dir=target.parent)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encrypted)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_protected_text(file_path: str | Path) -> str:
    """Read and decrypt protected base64 text from disk."""
    encoded = Path(file_path).read_text(encoding="utf-8")
    return unprotect_text(encoded)
