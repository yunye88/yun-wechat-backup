"""抓取微信图片密钥（V2 格式 .dat 的 AES-128 key）。

微信 4.x 从 2025-08 起把聊天图片换成 V2 容器：
    [6B 07 08 56 32 08 07][4B aes_size][4B xor_size][1B pad]
    [aes_size 字节 AES-128-ECB 密文][剩余明文][xor_size 字节单字节 XOR][16B 尾]
AES 密钥是账户级固定的 16 字节 ASCII 串，但只在微信查看图片时短暂驻留进程内存。
所以只能在用户点开图片的那几秒里扫内存把它抓出来，抓到后存进 data/image_key.txt，
之后所有 V2 图片都能解。

本模块既给软件界面用（bridge 起子进程），也能命令行直接跑：
    云微信备份.exe --keyloop
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import glob
import os
import subprocess
import time
from pathlib import Path

PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
MEM_COMMIT = 0x1000
MEM_PRIVATE = 0x20000
PAGE_GUARD = 0x100
RW_PROTECT = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}

PREFIXES = [bytes.fromhex(x) for x in
            ("ffd8ffe0", "ffd8ffe1", "ffd8ffdb", "ffd8ffee", "ffd8ffe2",
             "89504e47", "47494638")]

SIG_V2 = b"\x07\x08\x56\x32\x08\x07"

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.restype = wt.HANDLE
_k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_k32.VirtualQueryEx.restype = ctypes.c_size_t
_k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
_k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
_k32.ReadProcessMemory.restype = wt.BOOL


class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wt.DWORD), ("Alignment1", wt.DWORD),
                ("RegionSize", ctypes.c_size_t), ("State", wt.DWORD),
                ("Protect", wt.DWORD), ("Type", wt.DWORD), ("Alignment2", wt.DWORD)]


TARGETS: list[bytes] = []


def _init_worker(ts):
    del TARGETS[:]
    TARGETS.extend(ts)


def _build_lut():
    import numpy as np
    lut = np.zeros(256, dtype=bool)
    for b in b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz+/=_.-":
        lut[b] = True
    return lut


try:
    import numpy as _np0
    _LUT = _build_lut()
except Exception:      # numpy 没装时退化，模块仍可导入
    _LUT = None


def _regions(pid, heap_only=True, max_size=4 * 1024 * 1024):
    h = _k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
    if not h:
        return []
    out, addr, mbi = [], 0, _MBI()
    while _k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
        ok = (mbi.State == MEM_COMMIT and (mbi.Protect & 0xFF) in RW_PROTECT
              and not (mbi.Protect & PAGE_GUARD) and mbi.RegionSize >= 4096
              and mbi.RegionSize <= max_size)
        if ok and heap_only and mbi.Type != MEM_PRIVATE:
            ok = False
        if ok:
            out.append((mbi.BaseAddress, mbi.RegionSize))
        addr = (mbi.BaseAddress or 0) + mbi.RegionSize
        if addr == 0 or addr > 0x7FFFFFFF0000:
            break
    _k32.CloseHandle(h)
    return out


def _scan_chunk(job):
    import numpy as np
    from Crypto.Cipher import AES

    pid, base, size = job
    h = _k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
    if not h:
        return None
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    ok = _k32.ReadProcessMemory(h, ctypes.c_void_p(base), buf, size, ctypes.byref(got))
    _k32.CloseHandle(h)
    if not ok or got.value < 16:
        return None
    raw = buf.raw[:got.value]
    arr = np.frombuffer(raw, dtype=np.uint8)
    win = np.lib.stride_tricks.sliding_window_view(arr, 16)
    mask = _LUT[win].all(axis=1)
    idx = np.nonzero(mask)[0]
    if not len(idx):
        return None
    cand = np.ascontiguousarray(win[idx])
    uniq = np.unique(cand.view(np.dtype((np.void, 16))))
    c0 = TARGETS[0]
    for k in uniq:
        kb = k.tobytes()
        try:
            d = AES.new(kb, AES.MODE_ECB).decrypt(c0)
        except ValueError:
            continue
        if not any(d.startswith(p) for p in PREFIXES):
            continue
        good = True
        for c in TARGETS[1:]:
            dd = AES.new(kb, AES.MODE_ECB).decrypt(c)
            if not any(dd.startswith(p) for p in PREFIXES):
                good = False
                break
        if good:
            return (kb.hex(), base)
    return None


def _pids(names):
    out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                         text=True, encoding="gbk", errors="ignore").stdout
    res = []
    for line in out.splitlines():
        parts = [x.strip('"') for x in line.split('","')]
        if len(parts) >= 2 and parts[1].strip().isdigit() and parts[0].lower() in names:
            res.append(int(parts[1].strip()))
    return res


def _v2_samples(limit=12, cache_dir=None):
    """找最近的 V2 .dat 当验证样本，结果缓存到 cache_dir，避免每轮重扫磁盘。"""
    import json

    cache = None
    if cache_dir:
        cache = Path(cache_dir) / "v2_targets.json"
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            out = [bytes.fromhex(x) for x in data]
            if len(out) >= 2:
                return out
        except Exception:
            pass

    roots = []
    for drive in ("D:", "C:", "E:", "F:"):
        roots.append(Path(drive) / "xwechat_files")
    files = []
    for root in roots:
        if not root.is_dir():
            continue
        for month in ("2026-12", "2026-11", "2026-10", "2026-09", "2026-08"):
            files.extend(glob.glob(str(root / "*" / "msg" / "attach" / "*" / month / "Img" / "*.dat")))
        if len(files) > 3000:
            break
    seen, out = set(), []
    for p in files[:1500]:
        name = os.path.basename(p)
        if name.endswith(("_t.dat", "_h.dat")):
            continue
        try:
            with open(p, "rb") as f:
                head = f.read(31)
        except OSError:
            continue
        if head[:6] != SIG_V2 or len(head) < 31:
            continue
        c0 = head[15:31]
        if c0 in seen:
            continue
        seen.add(c0)
        out.append(c0)
        if len(out) >= limit:
            break

    if cache and len(out) >= 2:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps([x.hex() for x in out]), encoding="utf-8")
        except OSError:
            pass
    return out


def key_path(home) -> Path:
    return Path(home) / "image_key.txt"


def load_key(home):
    p = key_path(home)
    try:
        s = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if len(s) == 16:
        return s.encode("ascii", "ignore")
    if len(s) == 32:
        try:
            return bytes.fromhex(s)
        except ValueError:
            return None
    return None


def scan_once(home, with_renders=True) -> int:
    """扫一轮。0=抓到，1=没抓到，2=没有样本，3=没有微信进程。"""
    import multiprocessing as mp

    targets = _v2_samples(cache_dir=home)
    if len(targets) < 2:
        return 2
    names = ("weixin.exe", "wechatappex.exe") if with_renders else ("weixin.exe",)
    pids = _pids(names)
    if not pids:
        return 3

    jobs = []
    for pid in pids:
        for (b, s) in _regions(pid, heap_only=True):
            step = 512 * 1024
            off = 0
            while off < s:
                n = min(step, s - off)
                if n >= 16:
                    jobs.append((pid, b + off, n))
                off += n
    if not jobs:
        return 1

    with mp.Pool(8, initializer=_init_worker, initargs=(targets,)) as pool:
        try:
            for res in pool.imap_unordered(_scan_chunk, jobs, chunksize=4):
                if res:
                    p = key_path(home)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(res[0], encoding="utf-8")
                    pool.terminate()
                    return 0
        except Exception:
            return 1
    return 1


def controller(home, log, round_timeout=75) -> int:
    """主控：反复起子进程扫，卡住就杀掉重来，保证每轮都有上限。"""
    import sys

    frozen = getattr(sys, "frozen", False)
    if frozen:
        cmd = [sys.executable, "--keyscan"]
    else:
        root = Path(__file__).resolve().parents[2]
        cmd = [sys.executable, str(root / "run.py"), "--keyscan"]

    log("开始抓图片密钥。请在微信里点开两三张大图，并让图片窗口保持打开。")
    rnd = 0
    while True:
        rnd += 1
        t0 = time.time()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            try:
                proc.wait(timeout=round_timeout)
                code = proc.returncode
            except subprocess.TimeoutExpired:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True)
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                code = -1
        except Exception as exc:
            log("启动扫描失败：%s" % exc)
            return 4

        if code == 0:
            k = load_key(home)
            log("抓到图片密钥：%s" % (k.decode("ascii", "ignore") if k else "?"))
            return 0
        if code == 2:
            log("本机没有找到 V2 格式图片，无需抓取。")
            return 2
        if code == 3:
            log("没找到微信进程，请先登录微信。5 秒后重试…")
            time.sleep(5)
            continue
        log("第 %d 轮扫完（%.0fs）还没抓到，继续…" % (rnd, time.time() - t0))
        time.sleep(0.5)


def cli_keyloop(base_dir: str) -> int:
    """给 run.py --keyloop 用：把输出写到 data/keygrab.log。"""
    home = Path(base_dir)
    home.mkdir(parents=True, exist_ok=True)

    def log(msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        try:
            with open(home / "keygrab.log", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        print(line, flush=True)

    return controller(home, log)


def cli_keyscan(base_dir: str) -> int:
    """单轮扫描（由 controller 拉起）。"""
    return scan_once(Path(base_dir))