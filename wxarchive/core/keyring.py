# -*- coding: utf-8 -*-
"""数据库钥匙的获取、校验与安全缓存。

微信 4.x 不在内存里明文放可用的 raw key，而是保留一个
`com.Tencent.WCDB.Config.Cipher` 配置对象，对象里是一段用固定掩码异或过的
`x'<64位hex密钥><32位hex盐>'` 字面量。

获取流程：
    1. 枚举 Weixin.exe 进程，按内存占用降序（主进程最大）
    2. 在可读区域找 "com.Tencent.WCDB.Config.Cipher" 字符串，记下所有出现地址
    3. 搜索引用该字符串的 {指针, 长度} 对，反推 std::string 节点
    4. 节点 +0x28 是配置对象地址，对象 +0x88 是 {数据指针, 长度}
    5. 读 blob，按固定掩码异或，正则切出 (key, salt) 候选
    6. 用目标库第 1 页的 HMAC-SHA512 逐个校验，通过才算数

三条原则：
  * 只读：OpenProcess 只要 PROCESS_VM_READ，不注入、不挂钩、不改内存
  * 可诊断：扫描的每一步都计数，失败时告诉用户卡在哪一环
  * 密钥落盘必须经 DPAPI，绑定当前 Windows 用户
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .crypto import KEY_SIZE, PAGE_SIZE, SALT_SIZE, derive_key, verify_key

IS_WINDOWS = sys.platform == "win32"

CIPHER_NEEDLE = b"com.Tencent.WCDB.Config.Cipher"
# 微信二进制里紧邻 Cipher 配置读取的一段指令字节，被当作异或掩码
CIPHER_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
MAX_USER_ADDR = 0x0000_8000_0000_0000
BLOB_MAX = 1024
LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
READABLE = {0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80}


class KeyError_(RuntimeError):
    """取钥失败，message 直接展示给用户。"""


@dataclass
class ScanStats:
    """每个进程的扫描计数，用于诊断"卡在哪一步"。"""
    pid: int = 0
    mem_mb: int = 0
    needles: int = 0
    references: int = 0
    config_objects: int = 0
    blobs: int = 0
    candidates: int = 0
    hits: int = 0
    error: str = ""

    def explain(self) -> str:
        if self.error:
            return self.error
        if not self.needles:
            return "内存里找不到 Cipher 配置串（微信版本可能已改变布局）"
        if not self.references:
            return "找到配置串但没找到引用（进程可能刚启动，库还没打开）"
        if not self.blobs:
            return "找到了配置对象但读不出数据块（偏移可能已变化）"
        if not self.candidates:
            return "数据块存在但解不出候选密钥（掩码可能已变化）"
        if not self.hits:
            return "解出了候选密钥但没有一把能通过库校验（可能属于其他账号）"
        return "正常"


@dataclass
class DatabaseKey:
    rel: str
    salt: str
    enc_key: str
    page1: bytes = field(repr=False, default=b"")


# --------------------------------------------------------------------------
# Win32 绑定
# --------------------------------------------------------------------------
if IS_WINDOWS:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _a32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _c32 = ctypes.WinDLL("crypt32", use_last_error=True)

    class _LUID(ctypes.Structure):
        _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]

    class _LUID_ATTR(ctypes.Structure):
        _fields_ = [("Luid", _LUID), ("Attributes", wt.DWORD)]

    class _TOKEN_PRIV(ctypes.Structure):
        _fields_ = [("PrivilegeCount", wt.DWORD), ("Privileges", _LUID_ATTR * 1)]

    class _MBI(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_uint64),
            ("AllocationBase", ctypes.c_uint64),
            ("AllocationProtect", wt.DWORD),
            ("_pad1", wt.DWORD),
            ("RegionSize", ctypes.c_uint64),
            ("State", wt.DWORD),
            ("Protect", wt.DWORD),
            ("Type", wt.DWORD),
            ("_pad2", wt.DWORD),
        ]

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k32.OpenProcess.restype = wt.HANDLE
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    _k32.ReadProcessMemory.restype = wt.BOOL
    _k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p,
                                    ctypes.POINTER(_MBI), ctypes.c_size_t]
    _k32.VirtualQueryEx.restype = ctypes.c_size_t
    _a32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    _a32.LookupPrivilegeValueW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.POINTER(_LUID)]
    _a32.AdjustTokenPrivileges.argtypes = [wt.HANDLE, wt.BOOL, ctypes.POINTER(_TOKEN_PRIV),
                                           wt.DWORD, ctypes.POINTER(_TOKEN_PRIV),
                                           ctypes.POINTER(wt.DWORD)]
    _k32.LocalFree.argtypes = [wt.HLOCAL]
    _k32.LocalFree.restype = wt.HLOCAL
    _c32.CryptProtectData.argtypes = [
        ctypes.POINTER(_BLOB), wt.LPCWSTR, ctypes.POINTER(_BLOB), ctypes.c_void_p,
        ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_BLOB)]
    _c32.CryptProtectData.restype = wt.BOOL
    _c32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_BLOB), ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_BLOB)]
    _c32.CryptUnprotectData.restype = wt.BOOL


def enable_debug_privilege() -> bool:
    """尝试获取 SeDebugPrivilege；没有管理员权限时安静地返回 False。"""
    if not IS_WINDOWS:
        return False
    TOKEN_ADJUST_PRIVILEGES, TOKEN_QUERY, SE_PRIVILEGE_ENABLED = 0x0020, 0x0008, 0x2
    token = wt.HANDLE()
    if not _a32.OpenProcessToken(_k32.GetCurrentProcess(),
                                 TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
                                 ctypes.byref(token)):
        return False
    try:
        luid = _LUID()
        if not _a32.LookupPrivilegeValueW(None, "SeDebugPrivilege", ctypes.byref(luid)):
            return False
        tp = _TOKEN_PRIV()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
        ctypes.set_last_error(0)
        ok = _a32.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None)
        return bool(ok) and ctypes.get_last_error() == 0
    finally:
        _k32.CloseHandle(token)


# --------------------------------------------------------------------------
# 进程与内存
# --------------------------------------------------------------------------
def weixin_processes() -> list[tuple[int, int]]:
    """返回 [(pid, 内存MB)]，按内存降序。"""
    if not IS_WINDOWS:
        return []
    import psutil
    found = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if (proc.info["name"] or "").lower() == "weixin.exe":
                try:
                    rss = proc.memory_info().rss // 1024 // 1024
                except (psutil.AccessDenied, psutil.NoSuchProcess):
                    rss = 0
                found.append((proc.info["pid"], rss))
        except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
            continue
    found.sort(key=lambda x: x[1], reverse=True)
    return found


def _open(pid: int):
    return _k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)


def _read(handle, addr: int, size: int) -> bytes | None:
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    if _k32.ReadProcessMemory(handle, addr, buf, size, ctypes.byref(got)):
        return buf.raw[:got.value]
    return None


def _regions(handle) -> list[tuple[int, int]]:
    out = []
    addr, mbi = 0, _MBI()
    while addr < 0x7FFF_FFFF_FFFF:
        if _k32.VirtualQueryEx(handle, addr, ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
            break
        if (mbi.State == MEM_COMMIT and mbi.Protect in READABLE
                and 0 < mbi.RegionSize < 512 * 1024 * 1024):
            out.append((mbi.BaseAddress, mbi.RegionSize))
        nxt = mbi.BaseAddress + mbi.RegionSize
        if nxt <= addr:
            break
        addr = nxt
    return out


def _chunks(regions, reader, chunk=2 * 1024 * 1024, overlap=0):
    """分块读取，overlap 避免特征串被块边界切断。"""
    for base, size in regions:
        off, tail, tail_base = 0, b"", base
        while off < size:
            cur = min(chunk, size - off)
            block = reader(base + off, cur) or b""
            data_base = tail_base if tail else base + off
            data = tail + block
            if data:
                yield data_base, data
                if overlap:
                    tail = data[-overlap:]
                    tail_base = data_base + max(0, len(data) - len(tail))
                else:
                    tail, tail_base = b"", base + off + cur
            else:
                tail, tail_base = b"", base + off + cur
            off += cur


def _u64(data: bytes, off: int) -> int:
    if off < 0 or off + 8 > len(data):
        return 0
    return struct.unpack_from("<Q", data, off)[0]


def _xor(data: bytes, mask: bytes) -> bytes:
    return bytes(v ^ mask[i % len(mask)] for i, v in enumerate(data))


def _plausible(key: bytes) -> bool:
    return (len(key) == KEY_SIZE and len(set(key)) >= 12
            and key != b"\x00" * KEY_SIZE and key != b"\xff" * KEY_SIZE)


# --------------------------------------------------------------------------
# 库清单
# --------------------------------------------------------------------------
def scan_databases(db_storage: str) -> list[dict]:
    """列出所有加密库及其 salt / 第 1 页。"""
    from .crypto import looks_encrypted

    found = []
    root = Path(db_storage)
    if not root.is_dir():
        return found
    for path in root.rglob("*.db"):
        try:
            if path.stat().st_size < PAGE_SIZE or not looks_encrypted(path):
                continue
            with open(path, "rb") as fh:
                page1 = fh.read(PAGE_SIZE)
        except OSError:
            continue
        if len(page1) < PAGE_SIZE:
            continue
        found.append({
            "rel": str(path.relative_to(root)).replace("\\", "/"),
            "path": str(path),
            "salt": page1[:SALT_SIZE].hex(),
            "page1": page1,
        })
    return found


# --------------------------------------------------------------------------
# 取钥器
# --------------------------------------------------------------------------
class KeyExtractor:
    """对一个账号的 db_storage 提取全部数据库密钥。"""

    def __init__(self, db_storage: str, log=None):
        self.db_storage = db_storage
        self.log = log or (lambda msg: None)
        self.databases: list[dict] = []
        self.by_salt: dict[str, list[dict]] = {}
        self.keys: dict[str, bytes] = {}
        self.stats: list[ScanStats] = []
        self.elapsed = 0.0

    # -- 准备 ---------------------------------------------------------
    def load_databases(self) -> int:
        self.databases = scan_databases(self.db_storage)
        self.by_salt = {}
        for item in self.databases:
            self.by_salt.setdefault(item["salt"], []).append(item)
        self.log("发现 %d 个加密数据库，%d 个不同 salt"
                 % (len(self.databases), len(self.by_salt)))
        return len(self.databases)

    def _try(self, candidate: bytes, salt_hint: str | None,
             as_passphrase: bool = False) -> int:
        """校验一个候选。candidate 可能是 enc_key，也可能是需要再派生的口令。"""
        if not _plausible(candidate):
            return 0
        if salt_hint and salt_hint in self.by_salt:
            targets = [salt_hint]
        else:
            targets = [s for s in self.by_salt if s not in self.keys]
        hits = 0
        for salt in targets:
            if salt in self.keys:
                continue
            page1 = self.by_salt[salt][0]["page1"]
            key = candidate
            if as_passphrase:
                key = derive_key(candidate, bytes.fromhex(salt))
            if verify_key(key, page1):
                self.keys[salt] = key
                hits += 1
        return hits

    # -- 主路径 -------------------------------------------------------
    def scan_process(self, pid: int, mem_mb: int = 0) -> ScanStats:
        st = ScanStats(pid=pid, mem_mb=mem_mb)
        handle = _open(pid)
        if not handle:
            st.error = ("无法打开微信进程（错误码 %d），请以管理员身份重试"
                        % ctypes.get_last_error())
            self.stats.append(st)
            return st
        try:
            regions = _regions(handle)
            reader = lambda a, s: _read(handle, a, s)

            pointer_offsets: set[int] = set()
            for base, data in _chunks(regions, reader,
                                      overlap=len(CIPHER_NEEDLE) - 1):
                pos = data.find(CIPHER_NEEDLE)
                while pos >= 0:
                    pointer_offsets.add(base + pos)
                    pos = data.find(CIPHER_NEEDLE, pos + 1)
            st.needles = len(pointer_offsets)
            if not pointer_offsets:
                st.error = st.explain()
                self.stats.append(st)
                return st

            # 引用形态：{指针, 长度} 连续 16 字节
            patterns = [struct.pack("<Q", a) + struct.pack("<Q", len(CIPHER_NEEDLE))
                        for a in pointer_offsets]
            seen_objects: set[int] = set()

            for base, data in _chunks(regions, reader, overlap=0x80):
                if len(self.keys) == len(self.by_salt):
                    break
                for pattern in patterns:
                    pos = data.find(pattern)
                    while pos >= 0:
                        if len(self.keys) == len(self.by_salt):
                            break
                        st.references += 1
                        node = reader(base + pos - 0x10, 0x50)
                        if node and len(node) >= 0x40:
                            if (_u64(node, 0x10) in pointer_offsets
                                    and _u64(node, 0x18) == len(CIPHER_NEEDLE)):
                                obj = _u64(node, 0x28)
                                if 0x10000 <= obj < MAX_USER_ADDR:
                                    seen_objects.add(obj)
                                    blob = self._read_blob(reader, obj, st)
                                    if blob:
                                        for key_hex, salt_hex in self._candidates(blob):
                                            st.candidates += 1
                                            st.hits += self._try(
                                                bytes.fromhex(key_hex), salt_hex)
                        pos = data.find(pattern, pos + 1)
            st.config_objects = len(seen_objects)
        finally:
            _k32.CloseHandle(handle)
        if not st.error:
            st.error = st.explain()
        self.stats.append(st)
        return st

    @staticmethod
    def _read_blob(reader, obj: int, st: ScanStats) -> bytes | None:
        header = reader(obj + 0x88, 0x28)
        if not header or len(header) < 0x18:
            return None
        data_ptr = _u64(header, 0x8)
        data_len = _u64(header, 0x10)
        if not (0 < data_len <= BLOB_MAX and 0x10000 <= data_ptr < MAX_USER_ADDR):
            return None
        blob = reader(data_ptr, int(data_len))
        if blob and len(blob) == data_len:
            st.blobs += 1
            return blob
        return None

    @classmethod
    def _candidates(cls, blob: bytes) -> list[tuple[str, str | None]]:
        """解出 blob 里的 x'...' 字面量，切成 (key_hex, salt_hex) 候选。"""
        decoded = _xor(blob, CIPHER_MASK)
        out: list[tuple[str, str | None]] = []
        for match in LITERAL_RE.finditer(decoded):
            run = match.group(1).decode("ascii").lower()
            starts = {0}
            if len(run) > 96:
                starts.update(range(0, len(run) - 63, 32))
                starts.add(len(run) - 64)
            for start in sorted(starts):
                if start < 0 or start + 64 > len(run):
                    continue
                key_hex = run[start:start + 64]
                try:
                    if not _plausible(bytes.fromhex(key_hex)):
                        continue
                except ValueError:
                    continue
                salt_hex = run[start + 64:start + 96] if start + 96 <= len(run) else None
                out.append((key_hex, salt_hex))
        return out

    # -- 回退：4.0.x 明文 raw key -------------------------------------
    def scan_legacy(self, pid: int) -> int:
        handle = _open(pid)
        if not handle:
            return 0
        hits = 0
        try:
            reader = lambda a, s: _read(handle, a, s)
            for _base, data in _chunks(_regions(handle), reader, overlap=200):
                if len(self.keys) == len(self.by_salt):
                    break
                if not data:
                    continue
                for match in LITERAL_RE.finditer(data):
                    run = match.group(1).decode().lower()
                    if len(run) >= 96:
                        hits += self._try(bytes.fromhex(run[:64]), run[64:96])
        finally:
            _k32.CloseHandle(handle)
        return hits

    # -- 回退：只有口令的版本 -----------------------------------------
    def scan_passphrase(self, pid: int, limit: int = 48) -> int:
        """少数 4.1+ 版本内存里只剩口令，需要按每库 salt 再派生一轮。"""
        handle = _open(pid)
        if not handle:
            return 0
        hits = 0
        tried = 0
        try:
            reader = lambda a, s: _read(handle, a, s)
            regions = _regions(handle)
            offsets: set[int] = set()
            for base, data in _chunks(regions, reader, overlap=len(CIPHER_NEEDLE) - 1):
                pos = data.find(CIPHER_NEEDLE)
                while pos >= 0:
                    offsets.add(base + pos)
                    pos = data.find(CIPHER_NEEDLE, pos + 1)
            if not offsets:
                return 0
            patterns = [struct.pack("<Q", a) + struct.pack("<Q", len(CIPHER_NEEDLE))
                        for a in offsets]
            for base, data in _chunks(regions, reader, overlap=0x80):
                if self.keys or tried >= limit:
                    break
                for pattern in patterns:
                    pos = data.find(pattern)
                    while pos >= 0:
                        if self.keys or tried >= limit:
                            break
                        node = reader(base + pos - 0x10, 0x50)
                        if node and len(node) >= 0x40 and _u64(node, 0x10) in offsets:
                            obj = _u64(node, 0x28)
                            if 0x10000 <= obj < MAX_USER_ADDR:
                                stub = ScanStats()
                                blob = self._read_blob(reader, obj, stub)
                                if blob:
                                    for key_hex, salt_hex in self._candidates(blob):
                                        tried += 1
                                        hits += self._try(bytes.fromhex(key_hex),
                                                          salt_hex, as_passphrase=True)
                        pos = data.find(pattern, pos + 1)
        finally:
            _k32.CloseHandle(handle)
        return hits

    # -- 对外 ---------------------------------------------------------
    def extract(self, cached: dict[str, str] | None = None) -> dict[str, bytes]:
        started = time.time()
        self.load_databases()
        if not self.databases:
            raise KeyError_("在 %s 下没有找到加密数据库" % self.db_storage)

        # 先用上次的钥匙试一遍：绝大多数情况下钥匙长期有效，省掉整整一次扫描
        if cached:
            for salt_hex, key_hex in cached.items():
                try:
                    self._try(bytes.fromhex(key_hex), salt_hex)
                except ValueError:
                    continue
            if self.keys:
                self.log("缓存钥匙命中 %d/%d 个库" % (len(self.keys), len(self.by_salt)))

        if len(self.keys) < len(self.by_salt):
            if not IS_WINDOWS:
                raise KeyError_("当前平台不支持内存取钥，请手动导入口令")
            enable_debug_privilege()
            procs = weixin_processes()
            if not procs:
                raise KeyError_("没有检测到微信进程。请先启动并登录微信，再重新扫描")
            self.log("检测到 %d 个微信进程" % len(procs))
            for pid, mem in procs:
                if len(self.keys) == len(self.by_salt):
                    break
                self.log("扫描 PID=%d（%d MB）…" % (pid, mem))
                st = self.scan_process(pid, mem)
                if st.hits:
                    self.log("  命中 %d 把钥匙" % st.hits)
                elif st.error != "正常":
                    self.log("  " + st.error)

            if len(self.keys) < len(self.by_salt) and not self.keys:
                self.log("尝试 4.0.x 兼容路径…")
                for pid, _mem in procs:
                    if self.scan_legacy(pid):
                        break
            if not self.keys:
                self.log("尝试 passphrase 派生（较慢）…")
                for pid, _mem in procs:
                    if self.scan_passphrase(pid):
                        break

        self.elapsed = time.time() - started
        return self.keys

    def result(self) -> dict[str, str]:
        """salt -> enc_key hex，可直接交给缓存层。"""
        return {salt: key.hex() for salt, key in self.keys.items()}

    def coverage(self) -> tuple[int, int]:
        """返回 (已拿到钥匙的库数, 库总数)，顺序固定，别反过来解包。"""
        return len(self.keys), len(self.by_salt)


# --------------------------------------------------------------------------
# DPAPI 保护的钥匙缓存
# --------------------------------------------------------------------------
CRYPTPROTECT_UI_FORBIDDEN = 0x1


def _dpapi(data: bytes, protect: bool) -> bytes:
    """用 Windows DPAPI 加密/解密，绑定当前用户账户。"""
    if not IS_WINDOWS:
        raise KeyError_("DPAPI 仅支持 Windows")

    holder = ctypes.create_string_buffer(data, len(data))
    src = _BLOB(len(data), ctypes.cast(holder, ctypes.POINTER(ctypes.c_char)))
    dst = _BLOB()
    if protect:
        ok = _c32.CryptProtectData(ctypes.byref(src), None, None, None, None,
                                   CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(dst))
    else:
        ok = _c32.CryptUnprotectData(ctypes.byref(src), None, None, None, None,
                                     CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(dst))
    if not ok:
        raise KeyError_("DPAPI 调用失败（错误码 %d）" % ctypes.get_last_error())
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        if dst.pbData:
            _k32.LocalFree(dst.pbData)


class KeyStore:
    """账号级钥匙缓存。落盘前经 DPAPI，文件离开本机也解不开。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_bytes()
            if raw[:4] == b"DPA1":
                raw = _dpapi(raw[4:], protect=False)
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def save(self, db_storage: str, wxid: str, keys: dict[str, str]) -> None:
        payload = {
            "version": 1,
            "db_storage": os.path.normcase(os.path.abspath(db_storage)),
            "wxid": wxid,
            "saved_at": int(time.time()),
            "keys": keys,
        }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        blob = b"DPA1" + _dpapi(raw, protect=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, self.path)

    def for_storage(self, db_storage: str) -> dict[str, str]:
        """只返回属于该数据目录的钥匙，避免串账号。"""
        data = self.load()
        if not data:
            return {}
        if os.path.normcase(os.path.abspath(data.get("db_storage", ""))) != \
                os.path.normcase(os.path.abspath(db_storage)):
            return {}
        keys = data.get("keys")
        return keys if isinstance(keys, dict) else {}