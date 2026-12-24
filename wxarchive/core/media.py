"""微信 .dat 图片解密。

三代格式：
  OLD  : 无 magic，单字节 XOR
  V1   : 07 08 56 31 08 07，AES-ECB(固定 key cfcd208495d565ef) + XOR
  V2   : 07 08 56 32 08 07，AES-ECB(账户级 key，仅查看图片时驻留内存) + XOR

V2 的 key 通过 media_key.load_image_key() 读取，缺 key 时返回 None。
"""
from __future__ import annotations

import struct
from pathlib import Path

from Crypto.Cipher import AES

SIG_V1 = b"\x07\x08\x56\x31\x08\x07"
SIG_V2 = b"\x07\x08\x56\x32\x08\x07"

V1_KEY = b"cfcd208495d565ef"

# 图片魔数 -> 扩展名
MAGICS = [
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF8", ".gif"),
    (b"RIFF", ".webp"),
    (b"BM", ".bmp"),
    (b"wxgf", ".wxgf"),   # 微信自定义动画/表情容器
]


def sniff(data: bytes) -> str | None:
    for m, ext in MAGICS:
        if data.startswith(m):
            return ext
    # webp 需要看 RIFF....WEBP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def xor_key_from_thumb(tail: bytes) -> int | None:
    """从缩略图尾部反推 XOR key：JPEG 以 ff d9 结尾。"""
    if len(tail) < 2:
        return None
    if tail[-1] == 0xFF:
        return None
    k = tail[-1] ^ 0xFF
    # 校验前一个字节：d9 ^ k 应该是 ff
    if (tail[-2] ^ k) == 0xFF:
        return k
    return None


def xor_bytes(b: bytes, k: int) -> bytes:
    return bytes(x ^ k for x in b)


def _xor_key_by_magic(head: bytes) -> int | None:
    """单字节 XOR：用首字节与图片魔数反推。"""
    for m, _ in MAGICS:
        if len(head) < len(m):
            continue
        k = head[0] ^ m[0]
        if all((head[i] ^ k) == m[i] for i in range(len(m))):
            return k
    return None


def _dec_v1(raw: bytes) -> bytes | None:
    if len(raw) < 15:
        return None
    aes_size, xor_size = struct.unpack_from("<II", raw, 6)
    body = raw[15:]
    if aes_size > len(body):
        return None
    aes_seg = body[:aes_size]
    rest = body[aes_size:]
    plain = b""
    xor_seg = b""
    if xor_size <= len(rest):
        plain = rest[:len(rest) - xor_size - 16] if len(rest) - xor_size - 16 > 0 else b""
        xor_seg = rest[len(rest) - xor_size - 16: len(rest) - 16] if xor_size + 16 <= len(rest) else b""
    else:
        plain = rest
    try:
        dec = AES.new(V1_KEY, AES.MODE_ECB).decrypt(aes_seg)
    except ValueError:
        return None
    k = xor_key_from_thumb(xor_seg) if xor_seg else None
    if k is None:
        # 用已知尾部推：若 xor_seg 末尾是加密的 ff d9
        k = (xor_seg[-1] ^ 0xFF) if xor_seg else 0
    out = dec + plain + (xor_bytes(xor_seg, k) if xor_seg else b"")
    return out


def _dec_v2(raw: bytes, image_key: bytes) -> bytes | None:
    if len(raw) < 15 or len(image_key) != 16:
        return None
    aes_size, xor_size = struct.unpack_from("<II", raw, 6)
    body = raw[15:]
    if aes_size > len(body):
        return None
    aes_seg = body[:aes_size]
    rest = body[aes_size:]
    if xor_size + 16 <= len(rest):
        plain = rest[: len(rest) - xor_size - 16]
        xor_seg = rest[len(rest) - xor_size - 16: len(rest) - 16]
    else:
        plain = rest
        xor_seg = b""
    try:
        dec = AES.new(image_key, AES.MODE_ECB).decrypt(aes_seg)
    except ValueError:
        return None
    k = xor_key_from_thumb(xor_seg) if xor_seg else None
    if k is None:
        k = (xor_seg[-1] ^ 0xFF) if xor_seg else 0
    return dec + plain + (xor_bytes(xor_seg, k) if xor_seg else b"")


def decrypt_dat(path: Path, image_key: bytes | None = None,
                thumb_path: Path | None = None) -> tuple[bytes, str] | None:
    """返回 (明文, 扩展名)；无法解密返回 None。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) < 8:
        return None

    if raw[:6] == SIG_V2:
        if not image_key:
            return None
        out = _dec_v2(raw, image_key)
    elif raw[:6] == SIG_V1:
        out = _dec_v1(raw)
    else:
        k = _xor_key_by_magic(raw[:16])
        if k is None and thumb_path and thumb_path.exists():
            try:
                k = xor_key_from_thumb(thumb_path.read_bytes()[-8:])
            except OSError:
                k = None
        if k is None:
            return None
        out = xor_bytes(raw, k)

    if not out:
        return None
    ext = sniff(out)
    if ext:
        return out, ext
    # 尾部再校验一次
    return None


def thumb_of(path: Path) -> Path:
    """<hash>.dat -> <hash>_t.dat"""
    return path.with_name(path.stem + "_t" + path.suffix)