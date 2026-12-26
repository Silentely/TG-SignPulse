from __future__ import annotations

import os
import struct
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import (
    AEADEncryptionContext,
    Cipher,
    algorithms,
    modes,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from backend.core.config import get_settings

MAGIC = b"SPBAK"
FORMAT_VERSION = 0x01
KDF_PBKDF2_SHA256 = 0x01
CIPHER_AES_256_GCM = 0x01
MODE_APP_SECRET = 0x01
MODE_USER_PASSWORD = 0x02

HEADER_LENGTH = 41
TAG_LENGTH = 16
BACKUP_CHUNK_BYTES = 1024 * 1024
DEFAULT_ITERATIONS = 600_000
MIN_ITERATIONS = 200_000
MAX_ITERATIONS = 2_000_000
MAX_EXTRACT_BYTES = 500 * 1024 * 1024  # 500MB 解压炸弹上限
MAX_ENCRYPT_INPUT_BYTES = 100 * 1024 * 1024  # AES-GCM 单包加密内存上限


class BackupDecryptionError(Exception):
    """备份解密或完整性校验失败"""


def _derive_key(secret: str, salt: bytes, iterations: int) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(secret.encode("utf-8"))


def _encryption_material(
    password: Optional[str], iterations: int
) -> tuple[bytes, bytes, bytes]:
    if not (MIN_ITERATIONS <= iterations <= MAX_ITERATIONS):
        raise ValueError(
            f"iterations 必须在 {MIN_ITERATIONS} 到 {MAX_ITERATIONS} 之间，当前为 {iterations}"
        )

    if password:
        mode = MODE_USER_PASSWORD
        secret = password
    else:
        mode = MODE_APP_SECRET
        secret = get_settings().secret_key
        if not secret:
            raise ValueError("未配置 secret_key，无法执行默认加密备份")

    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_key(secret, salt, iterations)

    header = (
        MAGIC
        + bytes([FORMAT_VERSION, KDF_PBKDF2_SHA256, CIPHER_AES_256_GCM, mode])
        + struct.pack(">I", iterations)
        + salt
        + nonce
    )
    return header, key, nonce


def _decryption_material(
    header: bytes, password: Optional[str]
) -> Iterator[tuple[bytes, bytes]]:
    if len(header) != HEADER_LENGTH:
        raise BackupDecryptionError("备份文件长度过短，非合规 .spbak 格式")
    magic = header[:5]
    if magic != MAGIC:
        raise BackupDecryptionError("无效的魔数标识")

    version = header[5]
    if version != FORMAT_VERSION:
        raise BackupDecryptionError(f"不支持的归档格式版本: {version}")

    if header[6] != KDF_PBKDF2_SHA256:
        raise BackupDecryptionError("不支持的 KDF 算法")
    if header[7] != CIPHER_AES_256_GCM:
        raise BackupDecryptionError("不支持的加密算法")

    mode = header[8]
    iterations = struct.unpack(">I", header[9:13])[0]
    if not (MIN_ITERATIONS <= iterations <= MAX_ITERATIONS):
        raise BackupDecryptionError("Iterations 超出安全范围")

    salt = header[13:29]
    nonce = header[29:41]

    if mode == MODE_USER_PASSWORD:
        if not password:
            raise BackupDecryptionError("该归档由用户密码加密，请输入密码")
        candidates = (password,)
    elif mode == MODE_APP_SECRET:
        settings = get_settings()
        if not settings.secret_key:
            raise BackupDecryptionError("系统缺少 secret_key")
        candidates = settings.data_keyring.secrets
    else:
        raise BackupDecryptionError(f"未知的加密模式: {mode}")

    for secret in candidates:
        yield _derive_key(secret, salt, iterations), nonce


def encrypt_backup(
    data: bytes,
    password: Optional[str] = None,
    iterations: int = DEFAULT_ITERATIONS,
) -> bytes:
    if len(data) > MAX_ENCRYPT_INPUT_BYTES:
        raise ValueError(
            f"待加密数据超过单包内存安全上限 ({MAX_ENCRYPT_INPUT_BYTES} 字节)"
        )
    header, key, nonce = _encryption_material(password, iterations)
    return header + AESGCM(key).encrypt(nonce, data, header)


def decrypt_backup(spbak_bytes: bytes, password: Optional[str] = None) -> bytes:
    if len(spbak_bytes) < HEADER_LENGTH + TAG_LENGTH:
        raise BackupDecryptionError("备份文件长度过短，非合规 .spbak 格式")
    header = spbak_bytes[:HEADER_LENGTH]
    for key, nonce in _decryption_material(header, password):
        try:
            return AESGCM(key).decrypt(nonce, spbak_bytes[HEADER_LENGTH:], header)
        except InvalidTag:
            continue
    raise BackupDecryptionError("备份解密认证失败，密码错误或归档已被篡改")


class _EncryptedBackupWriter:
    def __init__(self, output: BinaryIO, cipher: AEADEncryptionContext) -> None:
        self._output = output
        self._cipher = cipher

    def write(self, data: bytes) -> int:
        self._output.write(self._cipher.update(data))
        return len(data)


@contextmanager
def encrypted_backup_writer(
    output: BinaryIO, *, password: Optional[str] = None
) -> Iterator[_EncryptedBackupWriter]:
    """将增量写入的明文编码成 v1 头部、连续密文与尾部认证标签。"""
    header, key, nonce = _encryption_material(password, DEFAULT_ITERATIONS)
    cipher = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(header)
    output.write(header)
    yield _EncryptedBackupWriter(output, cipher)
    output.write(cipher.finalize())
    output.write(cipher.tag)


@contextmanager
def open_decrypted_backup(
    source: BinaryIO, *, password: Optional[str] = None
) -> Iterator[BinaryIO]:
    """分块解密至仅当前进程可读的临时文件，认证通过后才交给调用方。"""
    end = source.seek(0, os.SEEK_END)
    if end < HEADER_LENGTH + TAG_LENGTH:
        raise BackupDecryptionError("备份文件长度过短，非合规 .spbak 格式")
    source.seek(end - TAG_LENGTH)
    tag = source.read(TAG_LENGTH)
    source.seek(0)
    header = source.read(HEADER_LENGTH)
    with tempfile.TemporaryFile(mode="w+b") as payload:
        for key, nonce in _decryption_material(header, password):
            source.seek(HEADER_LENGTH)
            payload.seek(0)
            payload.truncate()
            cipher = Cipher(algorithms.AES(key), modes.GCM(nonce, tag)).decryptor()
            cipher.authenticate_additional_data(header)
            remaining = end - HEADER_LENGTH - TAG_LENGTH
            while remaining:
                chunk = source.read(min(remaining, BACKUP_CHUNK_BYTES))
                if not chunk:
                    raise BackupDecryptionError("备份密文长度与文件大小不符")
                payload.write(cipher.update(chunk))
                remaining -= len(chunk)
            try:
                payload.write(cipher.finalize())
            except InvalidTag:
                continue
            payload.seek(0)
            yield payload
            return
    raise BackupDecryptionError("备份解密认证失败，密码错误或归档已被篡改")
