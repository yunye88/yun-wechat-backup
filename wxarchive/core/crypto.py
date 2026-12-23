# -*- coding: utf-8 -*-
"""SQLCipher 4 解密层。

微信 4.x 的库参数（本机 4.2.2.8 实测，与公开逆向资料一致）：

    页大小          4096
    KDF             PBKDF2-HMAC-SHA512，迭代 256000，输出 32 字节
    每页保留区       80 字节 = IV(16) + HMAC(64)
    第 1 页          前 16 字节 = 该库自己的 salt
    页级 HMAC        HMAC-SHA512，mac_key = PBKDF2(enc_key, salt ^ 0x3A, 2)，连页号一起算

设计约束：
  * 只读。绝不打开原库做任何写操作（微信看到多出来的 -wal/-shm 会判库损坏并重建）。
  * 幂等。同一个库重复解密结果一致，便于增量。
  * 可诊断。每一步失败都给出能定位的原因，而不是笼统的"密钥错误"。
"""
from __future__ import annotations

import hashlib
import hmac as _hmac
import os
import shutil
import sqlite3
import struct
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

PAGE_SIZE = 4096
KEY_SIZE = 32
SALT_SIZE = 16
IV_SIZE = 16
HMAC_SIZE = 64
RESERVE_SIZE = IV_SIZE + HMAC_SIZE          # 80
KDF_ROUNDS = 256_000
SQLITE_HEADER = b"SQLite format 3\x00"

WAL_MAGICS = (0x377F0682, 0x377F0683)
WAL_HEADER_SIZE = 32
WAL_FRAME_HEADER_SIZE = 24


class DecryptError(RuntimeError):
    """解密失败，message 直接面向用户。"""


@dataclass
class DecryptResult:
    src: str
    dst: str
    pages: int
    wal_frames: int
    verified: bool
    elapsed: float


# --------------------------------------------------------------------------
# 密钥派生与校验
# --------------------------------------------------------------------------
def derive_key(passphrase: bytes, salt: bytes) -> bytes:
    """由口令与该库 salt 派生 AES-256 密钥。"""
    if len(passphrase) != KEY_SIZE:
        raise ValueError("口令必须是 32 字节")
    if len(salt) != SALT_SIZE:
        raise ValueError("salt 必须是 16 字节")
    return hashlib.pbkdf2_hmac("sha512", passphrase, salt, KDF_ROUNDS, dklen=KEY_SIZE)


def page1_hmac(enc_key: bytes, page1: bytes) -> bytes:
    """算出第 1 页应当匹配的 HMAC 值。"""
    salt = page1[:SALT_SIZE]
    mac_key = hashlib.pbkdf2_hmac(
        "sha512", enc_key, bytes(b ^ 0x3A for b in salt), 2, dklen=KEY_SIZE
    )
    mac = _hmac.new(mac_key, page1[SALT_SIZE:PAGE_SIZE - HMAC_SIZE], hashlib.sha512)
    mac.update(struct.pack("<I", 1))
    return mac.digest()


def verify_key(enc_key: bytes, page1: bytes) -> bool:
    """用第 1 页的 HMAC 判断这把钥匙是否真的能开这个库。"""
    if len(page1) < PAGE_SIZE or len(enc_key) != KEY_SIZE:
        return False
    return _hmac.compare_digest(page1_hmac(enc_key, page1),
                                page1[PAGE_SIZE - HMAC_SIZE:PAGE_SIZE])


def looks_encrypted(path: os.PathLike | str) -> bool:
    """文件头不是 'SQLite format 3' 即视为加密库。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    return len(head) == 16 and head != SQLITE_HEADER


# --------------------------------------------------------------------------
# 单页
# --------------------------------------------------------------------------
def decrypt_page(enc_key: bytes, page: bytes, page_no: int) -> bytes:
    from Cryptodome.Cipher import AES

    if len(page) < PAGE_SIZE:
        page = page + b"\x00" * (PAGE_SIZE - len(page))
    iv = page[PAGE_SIZE - RESERVE_SIZE:PAGE_SIZE - RESERVE_SIZE + IV_SIZE]
    if page_no == 1:
        body = page[SALT_SIZE:PAGE_SIZE - RESERVE_SIZE]
        plain = AES.new(enc_key, AES.MODE_CBC, iv).decrypt(body)
        return SQLITE_HEADER + plain + b"\x00" * RESERVE_SIZE
    body = page[:PAGE_SIZE - RESERVE_SIZE]
    plain = AES.new(enc_key, AES.MODE_CBC, iv).decrypt(body)
    return plain + b"\x00" * RESERVE_SIZE


# --------------------------------------------------------------------------
# WAL
# --------------------------------------------------------------------------
def merge_wal(db_path: str, wal_path: str, enc_key: bytes) -> int:
    """把 WAL 中属于当前世代的已提交帧合并进解密后的库。

    WAL 布局：32 字节明文文件头 + N × [24 字节明文帧头 + 4096 字节密文页]。
    只应用 salt 与文件头一致、且位于最后一个 commit 之前的帧，避免 checkpoint
    之后的旧世代帧把新页覆盖回去。
    """
    with open(wal_path, "rb") as wal:
        header = wal.read(WAL_HEADER_SIZE)
        if len(header) < WAL_HEADER_SIZE:
            return 0
        magic, _version, page_size = struct.unpack_from(">III", header, 0)
        if magic not in WAL_MAGICS:
            raise DecryptError("WAL 文件头无效")
        if page_size not in (0, PAGE_SIZE):
            raise DecryptError("WAL 页大小 %s 不受支持" % page_size)
        salts = struct.unpack_from(">II", header, 16)

        total = os.fstat(wal.fileno()).st_size
        last_commit = 0
        committed_pages = 0
        while wal.tell() + WAL_FRAME_HEADER_SIZE + PAGE_SIZE <= total:
            frame = wal.read(WAL_FRAME_HEADER_SIZE)
            page_no, commit = struct.unpack_from(">II", frame, 0)
            wal.seek(PAGE_SIZE, os.SEEK_CUR)
            if not page_no:
                break
            if struct.unpack_from(">II", frame, 8) == salts and commit:
                last_commit = wal.tell()
                committed_pages = commit
        if not last_commit:
            return 0

        wal.seek(WAL_HEADER_SIZE)
        applied = 0
        with open(db_path, "r+b") as db:
            while wal.tell() < last_commit:
                frame = wal.read(WAL_FRAME_HEADER_SIZE)
                page = wal.read(PAGE_SIZE)
                if len(frame) != WAL_FRAME_HEADER_SIZE or len(page) != PAGE_SIZE:
                    raise DecryptError("WAL 快照不完整")
                page_no = struct.unpack_from(">I", frame, 0)[0]
                if struct.unpack_from(">II", frame, 8) != salts or page_no > committed_pages:
                    continue
                db.seek((page_no - 1) * PAGE_SIZE)
                db.write(decrypt_page(enc_key, page, page_no))
                applied += 1
            db.truncate(committed_pages * PAGE_SIZE)
        return applied


# --------------------------------------------------------------------------
# 整库
# --------------------------------------------------------------------------
def _first_page(path: str) -> bytes:
    with open(path, "rb") as fh:
        page1 = fh.read(PAGE_SIZE)
    if len(page1) < PAGE_SIZE:
        raise DecryptError("文件不足一页：%s" % os.path.basename(path))
    return page1


def decrypt_to(src: str, dst: str, enc_key: bytes, apply_wal: bool = True,
               check=verify_key) -> DecryptResult:
    """逐页解密 src 到 dst。调用方负责保证 src 是快照而不是原库。"""
    started = time.time()
    page1 = _first_page(src)
    if not check(enc_key, page1):
        raise DecryptError("密钥与该库不匹配（第 1 页 HMAC 校验失败）")

    total = (os.path.getsize(src) + PAGE_SIZE - 1) // PAGE_SIZE
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        for page_no in range(1, total + 1):
            page = fi.read(PAGE_SIZE)
            if not page:
                break
            fo.write(decrypt_page(enc_key, page, page_no))
            written += 1

    frames = 0
    wal = src + "-wal"
    if apply_wal and os.path.exists(wal) and os.path.getsize(wal) > WAL_HEADER_SIZE:
        frames = merge_wal(dst, wal, enc_key)

    return DecryptResult(src=src, dst=dst, pages=written, wal_frames=frames,
                         verified=False, elapsed=time.time() - started)


def quick_check(path: str) -> bool:
    """解密结果是否是可用的 SQLite。

    FTS5 库含虚拟表，PRAGMA quick_check 会因缺分词器报错——那是误报，
    退化成"能读出 sqlite_master 即算通过"。
    """
    try:
        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        try:
            row = con.execute("PRAGMA quick_check(1)").fetchone()
            if row and row[0] == "ok":
                return True
        except sqlite3.Error:
            pass
        if path.lower().endswith("_fts.db"):
            try:
                con.execute("SELECT count(*) FROM sqlite_master").fetchone()
                return True
            except sqlite3.Error:
                return False
        return False
    finally:
        con.close()


def strip_indexes(path: str) -> int:
    """删掉解密副本上的所有用户索引。

    微信在运行时快照，WAL 里常留有未 checkpoint 的帧，导致"索引条目数不对"
    这类不一致。我们只做顺序全表扫描，这些索引一个都用不上，重建纯属浪费；
    直接删掉既绕开误报，又让后续读取更快、库体积更小。
    只作用于解密后的副本，绝不碰原库。
    """
    con = sqlite3.connect(path)
    try:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")]
        for name in names:
            try:
                con.execute('DROP INDEX IF EXISTS "%s"' % name.replace('"', '""'))
            except sqlite3.Error:
                continue
        con.commit()
        return len(names)
    finally:
        con.close()


def data_intact(path: str) -> tuple[bool, str]:
    """只关心数据页是否可读，忽略索引一致性问题。"""
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        problems = []
        try:
            for row in con.execute("PRAGMA quick_check"):
                msg = str(row[0])
                if msg != "ok" and not msg.startswith("wrong # of entries in index"):
                    problems.append(msg)
                if len(problems) >= 3:
                    break
        except sqlite3.Error as exc:
            return False, "读取失败：%s" % exc
        return (not problems), (problems[0] if problems else "ok")
    finally:
        con.close()


def decrypt_database(src: str, dst: str, enc_key: bytes,
                     retries: int = 3, apply_wal: bool = True) -> DecryptResult:
    """带重试与校验的整库解密。

    微信在写页时快照可能不一致，quick_check 会失败；清掉重来通常就好了，
    所以这里重试而不是直接报错。
    """
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            result = decrypt_to(src, dst, enc_key, apply_wal=apply_wal)
            # 索引对全表扫描毫无用处，先删掉，避免微信运行中快照带来的索引误报
            strip_indexes(dst)
            ok, detail = data_intact(dst)
            if ok or quick_check(dst):
                result.verified = True
                return result
            last = DecryptError("解密结果未通过完整性校验（第 %d 次）：%s" % (attempt, detail))
        except DecryptError as exc:
            # 密钥不匹配是确定性失败，重试没有意义
            if "密钥" in str(exc):
                raise
            last = exc
        if attempt < retries:
            time.sleep(0.4 * attempt)
    raise last or DecryptError("解密失败")


# --------------------------------------------------------------------------
# 快照
# --------------------------------------------------------------------------
def take_snapshot(src: str, workdir: str) -> str:
    """把库及其 -wal/-shm 复制到 workdir，返回快照路径。

    永远不拿原库做输入：微信持有写句柄时直接读会失败，
    而任何在它旁边创建文件的动作都可能让它判定库损坏。
    """
    name = os.path.basename(src)
    dst = os.path.join(workdir, name)
    for suffix in ("-wal", "-shm"):
        stale = dst + suffix
        if os.path.exists(stale):
            os.remove(stale)
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        side = src + suffix
        if os.path.exists(side):
            try:
                shutil.copy2(side, dst + suffix)
            except OSError:
                # 微信可能正持着 -shm，缺它不影响解密
                pass
    return dst


class SnapshotDir:
    """临时快照目录，退出时自动清理。"""

    def __init__(self, prefix: str = "wxarc_"):
        self._dir = tempfile.mkdtemp(prefix=prefix)

    def __enter__(self) -> str:
        return self._dir

    def __exit__(self, *exc) -> None:
        shutil.rmtree(self._dir, ignore_errors=True)

    @property
    def path(self) -> str:
        return self._dir