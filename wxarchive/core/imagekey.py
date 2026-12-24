"""获取微信图片密钥（V2 格式 .dat 的 AES-128 key 与单字节 XOR key）。

微信 4.x 的聊天图片用 V2 容器：
    [6B 07 08 56 32 08 07][4B aes_size][4B xor_size][1B 保留]
    [PKCS7 补齐到 16 字节边界的 AES-128-ECB 密文][明文中段][xor_size 字节 XOR 尾部]

密钥来源分两代，这也是老版本扫内存一直抓不到的原因：
  微信 4.2 起  密钥不再常驻进程内存。微信把派生参数写进
      %APPDATA%\\Tencent\\xwechat\\**\\kvcomm\\key_<code>_*.statistic 的文件名里：
          aes_key = md5("%d%s" % (code, wxid))[:16]   （16 字节 ASCII）
          xor_key = code & 0xFF
      纯读文件就能算出来，毫秒级，不需要管理员权限，也不需要用户在微信里点开大图。
  微信 4.0/4.1  没有 kvcomm，只能趁查看图片时扫进程内存，保留作兜底。

结果写进 data/image_key.json（含 xor_key、code、来源）和 data/image_key.txt
（只有 AES key，给老代码读）。本模块既给界面用（bridge 起子进程），也能命令行：

    云微信备份.exe --keyloop
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime
import glob
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
MEM_COMMIT = 0x1000
MEM_PRIVATE = 0x20000
PAGE_GUARD = 0x100
RW_PROTECT = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}

# 解密后能认出来的图片魔数（wxgf 是微信自己的 HEVC 容器）
PREFIXES = [bytes.fromhex(x) for x in
            ("ffd8ffe0", "ffd8ffe1", "ffd8ffdb", "ffd8ffee", "ffd8ffe2",
             "89504e47", "47494638")] + [b"wxgf"]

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


# ----------------------------------------------------------------------
# 一、微信 4.2+：从 kvcomm 离线派生
# ----------------------------------------------------------------------
def kvcomm_dirs(max_depth=6) -> list[Path]:
    """列出 %APPDATA%\\Tencent\\xwechat 下所有 kvcomm 目录（多账号会有好几个）。"""
    base = Path(os.environ.get("APPDATA", "")) / "Tencent" / "xwechat"
    out: list[Path] = []
    if not base.is_dir():
        return out
    base_depth = len(base.parts)
    for dirpath, dirnames, _ in os.walk(base):
        if len(Path(dirpath).parts) - base_depth >= max_depth:
            dirnames[:] = []
            continue
        if os.path.basename(dirpath).lower() == "kvcomm":
            out.append(Path(dirpath))
            dirnames[:] = []
    return out


def kvcomm_codes() -> list[int]:
    """取 key_<code>_*.statistic 文件名里的 code，去重保序。"""
    codes: list[int] = []
    for d in kvcomm_dirs():
        try:
            files = list(d.glob("key_*_*.statistic"))
        except OSError:
            continue
        for p in files:
            m = re.match(r"key_(\d+)_", p.name)
            if not m:
                continue
            c = int(m.group(1))
            if c > 0 and c not in codes:
                codes.append(c)
    return codes


def data_roots() -> list[Path]:
    """微信数据根目录候选。"""
    out = []
    for drive in ("D:", "C:", "E:", "F:"):
        p = Path(drive) / "xwechat_files"
        if p.is_dir():
            out.append(p)
    return out


def account_dir(wxid) -> Path | None:
    """按 wxid 找到 xwechat_files 下的账号目录（名字带短 hash，用前缀匹配）。"""
    w = (wxid or "").strip()
    if not w:
        return None
    for root in data_roots():
        try:
            for d in root.iterdir():
                if d.is_dir() and d.name.startswith(w):
                    return d
        except OSError:
            continue
    return None


def wxid_candidates(home=None, extra=None) -> list[str]:
    """猜自己的 wxid：调用方传入的、归档库 account 表、账号目录名都算。"""
    import sqlite3

    cands: list[str] = []

    def add(v):
        v = (v or "").strip()
        if v and v not in cands:
            cands.append(v)

    add(extra)
    if home:
        db = Path(home) / "archive.db"
        if db.exists():
            try:
                con = sqlite3.connect("file:%s?mode=ro" % db.as_posix(), uri=True)
                try:
                    for (u,) in con.execute("select username from account"):
                        add(u)
                finally:
                    con.close()
            except Exception:
                pass
    # 账号目录形如 yun290130351_61aa，去掉后面的短 hash 再试一次
    for root in data_roots():
        try:
            for d in root.iterdir():
                if d.is_dir() and d.name not in ("all_users", "Backup", "old_backup"):
                    add(d.name)
                    add(re.sub(r"_[0-9a-fA-F]{4,}$", "", d.name))
        except OSError:
            continue
    return cands


def _match(key16: bytes, samples) -> int:
    """用样本首块验一验这把钥匙：返回命中的样本数。"""
    from Crypto.Cipher import AES

    hit = 0
    for s in samples:
        try:
            d = AES.new(key16, AES.MODE_ECB).decrypt(s)
        except ValueError:
            continue
        if any(d.startswith(p) for p in PREFIXES):
            hit += 1
    return hit


def derive(home, wxid=None) -> dict | None:
    """离线派生 V2 图片密钥；算不出来返回 None。

    多账号机器上一次可能挂好几个微信目录，所以按 wxid 分别取样本验证，
    谁的样本能解出来，就用哪把钥匙。
    """
    codes = kvcomm_codes()
    if not codes:
        return None
    tried = []
    for w in wxid_candidates(home, wxid):
        acct = account_dir(w)
        if acct is None or str(acct) in tried:
            continue
        tried.append(str(acct))
        samples = _v2_samples(cache_dir=home, account=acct)
        if not samples:
            continue
        for code in codes:
            k = hashlib.md5(("%d%s" % (code, w)).encode("utf-8")).hexdigest()[:16]
            hit = _match(k.encode("ascii"), samples)
            if hit:
                return {"aes_key": k, "xor_key": code & 0xFF, "code": code,
                        "source": "kvcomm", "wxid": w, "hits": hit,
                        "samples": len(samples)}
    # 没有可识别的账号目录时，退一步用全盘样本碰一次
    samples = _v2_samples(cache_dir=home)
    for code in codes:
        for w in wxid_candidates(home, wxid):
            k = hashlib.md5(("%d%s" % (code, w)).encode("utf-8")).hexdigest()[:16]
            hit = _match(k.encode("ascii"), samples)
            if hit >= 2:
                return {"aes_key": k, "xor_key": code & 0xFF, "code": code,
                        "source": "kvcomm", "wxid": w, "hits": hit,
                        "samples": len(samples)}
    return None


# ----------------------------------------------------------------------
# 二、微信 4.0/4.1：扫进程内存（兜底）
# ----------------------------------------------------------------------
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


def _recent_months(n=6) -> list[str]:
    """最近 n 个月的 YYYY-MM，跨年也不会断档。"""
    out = []
    d = datetime.date.today().replace(day=1)
    for _ in range(n):
        out.append(d.strftime("%Y-%m"))
        d = (d - datetime.timedelta(days=1)).replace(day=1)
    return out


def _v2_samples(limit=12, cache_dir=None, account=None):
    """找最近的 V2 .dat 当验证样本，结果缓存到 cache_dir，避免每轮重扫磁盘。

    account 给了就只在这个账号目录里取，多账号机器不会串。
    """
    cache = None
    if cache_dir:
        name = ("v2_targets_%s.json" % account.name) if account else "v2_targets.json"
        cache = Path(cache_dir) / name
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            out = [bytes.fromhex(x) for x in data]
            if len(out) >= 2:
                return out
        except Exception:
            pass

    if account is not None:
        bases = [Path(account) / "msg" / "attach"]
    else:
        bases = [root / "*" / "msg" / "attach" for root in data_roots()]
    files = []
    for base in bases:
        for month in _recent_months(6):
            files.extend(glob.glob(str(base / "*" / month / "Img" / "*.dat")))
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


# ----------------------------------------------------------------------
# 三、存盘 / 读取
# ----------------------------------------------------------------------
def key_path(home) -> Path:
    return Path(home) / "image_key.txt"


def meta_path(home) -> Path:
    return Path(home) / "image_key.json"


def save_key(home, info: dict) -> None:
    """同时写两份：json 带 xor_key 来源，txt 只有 AES key（老代码读这个）。"""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    payload = dict(info)
    payload.setdefault("derived_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    meta_path(home).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    key_path(home).write_text(payload["aes_key"], encoding="utf-8")


def load_meta(home) -> dict | None:
    """读回完整密钥信息；只有老 txt 时把 xor_key 留空交给解密侧自己推。"""
    home = Path(home)
    try:
        data = json.loads(meta_path(home).read_text(encoding="utf-8"))
        if isinstance(data, dict) and len(str(data.get("aes_key", ""))) == 16:
            return data
    except Exception:
        pass
    k = load_key(home)
    if k:
        return {"aes_key": k.decode("ascii", "ignore"), "xor_key": None,
                "source": "txt"}
    return None


def load_key(home):
    home = Path(home)
    try:
        data = json.loads(meta_path(home).read_text(encoding="utf-8"))
        k = str(data.get("aes_key", ""))
        if len(k) == 16:
            return k.encode("ascii", "ignore")
    except Exception:
        pass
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


# ----------------------------------------------------------------------
# 四、抓取入口
# ----------------------------------------------------------------------
def scan_once(home, with_renders=True) -> int:
    """抓一轮。0=抓到，1=没抓到，2=没有样本，3=没有微信进程。

    先试 4.2+ 的离线派生（几毫秒），不行再退回扫内存。
    """
    info = derive(home)
    if info:
        save_key(home, info)
        return 0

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
                    kb = bytes.fromhex(res[0])
                    # 内存里扫到的是原始 16 字节；微信 4.x 用 ASCII 十六进制串
                    # 做 key，两种都留，解密时按能解出来的算
                    info = {"aes_key": kb.decode("ascii", "ignore")
                            if kb.decode("ascii", "ignore").isprintable() else res[0],
                            "xor_key": None, "source": "memory"}
                    if len(info["aes_key"]) != 16:
                        info["aes_key"] = res[0]
                    save_key(home, info)
                    pool.terminate()
                    return 0
        except Exception:
            return 1
    return 1


def controller(home, log, round_timeout=75, max_rounds=0) -> int:
    """主控：先离线派生，派生不出来再反复起子进程扫内存。"""
    import sys

    log("正在从微信 kvcomm 离线派生图片密钥…")
    info = derive(home)
    if info:
        save_key(home, info)
        log("图片密钥已获取（来源 kvcomm，code=%d，XOR=%d，样本命中 %d/%d）"
            % (info["code"], info["xor_key"], info["hits"], info["samples"]))
        return 0
    if not kvcomm_codes():
        log("没找到 kvcomm 参数（微信 4.0/4.1 才有内存扫描这一说），改扫进程内存。")
    else:
        log("kvcomm 参数存在但样本验证没过，改扫进程内存。")

    frozen = getattr(sys, "frozen", False)
    if frozen:
        cmd = [sys.executable, "--keyscan"]
    else:
        root = Path(__file__).resolve().parents[2]
        cmd = [sys.executable, str(root / "run.py"), "--keyscan"]

    log("请在微信里点开两三张大图，并让图片窗口保持打开。")
    rnd = 0
    while True:
        rnd += 1
        if max_rounds and rnd > max_rounds:
            return 1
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