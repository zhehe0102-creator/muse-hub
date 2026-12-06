"""Muse Hub 零依赖口令加密备份模块（PBKDF2-HMAC-SHA256 + SHA256-CTR + HMAC-SHA256 认证加密）。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
import time
import zlib

MAGIC = "MUSEVAULT_V1"
PBKDF2_ITERATIONS = 200_000
MIN_PBKDF2_ITERATIONS = 100_000
MAX_PBKDF2_ITERATIONS = 2_000_000
MAX_DECOMPRESSED_BYTES = 50 * 1024 * 1024


def _derive_keys(passphrase: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        salt,
        int(iterations),
        dklen=64,
    )
    return dk[:32], dk[32:]


def _keystream_xor(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    pos = 0
    counter = 0
    total = len(data)
    while pos < total:
        block = hashlib.sha256(enc_key + nonce + struct.pack(">Q", counter)).digest()
        chunk_len = min(32, total - pos)
        for i in range(chunk_len):
            out[pos + i] = data[pos + i] ^ block[i]
        pos += chunk_len
        counter += 1
    return bytes(out)


def encrypt_vault(payload: dict, passphrase: str) -> dict:
    """将账号快照压缩并用口令进行 Encrypt-then-MAC 认证加密，返回可保存为 .musevault 的 JSON 对象。"""
    pw = (passphrase or "").strip()
    if len(pw) < 6:
        raise ValueError("加密口令至少需要 6 位字符")
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    compressed = zlib.compress(raw, level=6)
    salt = os.urandom(16)
    nonce = os.urandom(16)
    enc_key, mac_key = _derive_keys(pw, salt)
    ciphertext = _keystream_xor(enc_key, nonce, compressed)
    mac_input = MAGIC.encode("ascii") + salt + nonce + ciphertext
    tag = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    return {
        "format": MAGIC,
        "created_at": int(time.time()),
        "kdf": "PBKDF2-HMAC-SHA256",
        "iterations": PBKDF2_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }


def decrypt_vault(envelope: dict, passphrase: str) -> dict:
    """校验 MAC 并解密 .musevault 加密备份，口令错误或文件被篡改将直接抛出 ValueError。"""
    if not isinstance(envelope, dict) or envelope.get("format") != MAGIC:
        raise ValueError("不是有效的 .musevault 加密备份文件")
    pw = (passphrase or "").strip()
    if not pw:
        raise ValueError("请输入解密口令")
    try:
        raw_iters = envelope.get("iterations", PBKDF2_ITERATIONS)
        iterations = int(raw_iters)
        if not (MIN_PBKDF2_ITERATIONS <= iterations <= MAX_PBKDF2_ITERATIONS):
            raise ValueError("加密备份 KDF 迭代参数超出安全范围")
        salt = base64.b64decode(envelope["salt"])
        nonce = base64.b64decode(envelope["nonce"])
        ciphertext = base64.b64decode(envelope["ciphertext"])
        tag = base64.b64decode(envelope["tag"])
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError("加密备份文件格式损坏") from exc

    enc_key, mac_key = _derive_keys(pw, salt, iterations=iterations)
    mac_input = MAGIC.encode("ascii") + salt + nonce + ciphertext
    expected_tag = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("解密口令不正确或备份文件已被篡改")

    try:
        compressed = _keystream_xor(enc_key, nonce, ciphertext)
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(compressed, MAX_DECOMPRESSED_BYTES + 1)
        if len(raw) > MAX_DECOMPRESSED_BYTES or decompressor.unconsumed_tail:
            raise ValueError("备份解压体积超出安全上限")
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("备份数据结构异常")
        return obj
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError("解密后数据解析失败") from exc
