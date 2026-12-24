# -*- coding: utf-8 -*-
"""定位微信 4.x 的数据目录与账号。

微信 4.x 的布局（与 3.x 的 `WeChat Files` 完全不同）：

    xwechat_files/
    ├── all_users/            公共库、配置、头像
    │   ├── config/
    │   ├── sqlite/
    │   └── login/
    ├── <wxid>_<4位十六进制>/    每个登录过的账号一份
    │   ├── db_storage/       所有加密库
    │   ├── msg/              媒体原件（图片/语音/视频/文件）
    │   ├── cache/
    │   └── config/
    └── Backup/  old_backup/   微信自己的手机备份

用户可以把它放在任意盘，所以按"已知位置优先、再扫盘根"的顺序找。
"""
from __future__ import annotations

import os
import re
import string
from dataclasses import dataclass, field
from pathlib import Path

STORAGE_NAME = "xwechat_files"
ACCOUNT_RE = re.compile(r"^(?P<wxid>.+?)_(?P<tag>[0-9a-f]{4})$", re.IGNORECASE)

# 全盘遍历时直接跳过的目录：系统目录、回收站、包管理器缓存，都不可能有微信数据
_SKIP_DIRS = {
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "recovery", "msocache",
    "windows.old", "node_modules", ".git", "__pycache__", "appdata",
    "temp", "tmp", "installer", "packages",
}


@dataclass
class Account:
    wxid: str
    folder: Path
    db_storage: Path
    msg_dir: Path | None = None
    db_bytes: int = 0
    db_count: int = 0
    media_bytes: int = 0

    @property
    def label(self) -> str:
        return self.wxid

    @property
    def ready(self) -> bool:
        return self.db_storage.is_dir() and self.db_count > 0

    def to_dict(self) -> dict:
        return {
            "wxid": self.wxid,
            "folder": str(self.folder),
            "db_storage": str(self.db_storage),
            "msg_dir": str(self.msg_dir) if self.msg_dir else "",
            "db_bytes": self.db_bytes,
            "db_count": self.db_count,
            "media_bytes": self.media_bytes,
            "ready": self.ready,
        }


@dataclass
class Storage:
    root: Path
    accounts: list[Account] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"root": str(self.root),
                "accounts": [a.to_dict() for a in self.accounts]}


def _drive_roots() -> list[Path]:
    if os.name != "nt":
        return [Path("/")]
    roots = []
    for letter in string.ascii_uppercase:
        p = Path("%s:\\" % letter)
        try:
            if p.exists():
                roots.append(p)
        except OSError:
            continue
    return roots


def _guess_roots() -> list[Path]:
    """已知可疑位置，排在做全盘扫描之前。"""
    out: list[Path] = []
    home = Path.home()
    for cand in (home / "Documents" / STORAGE_NAME,
                 home / STORAGE_NAME,
                 home / "AppData" / "Roaming" / "Tencent" / STORAGE_NAME):
        out.append(cand)
    for drive in _drive_roots():
        out.append(drive / STORAGE_NAME)
        out.append(drive / "Documents" / STORAGE_NAME)
    return out


def _measure(account_dir: Path) -> tuple[int, int, int]:
    """统计 db 大小/数量与媒体大小。媒体目录可能很大，只累加文件尺寸。"""
    db_bytes = db_count = 0
    db_storage = account_dir / "db_storage"
    if db_storage.is_dir():
        for path in db_storage.rglob("*.db"):
            try:
                db_bytes += path.stat().st_size
                db_count += 1
            except OSError:
                continue
    media_bytes = 0
    msg = account_dir / "msg"
    if msg.is_dir():
        for root, _dirs, files in os.walk(msg):
            for name in files:
                try:
                    media_bytes += os.stat(os.path.join(root, name)).st_size
                except OSError:
                    continue
    return db_bytes, db_count, media_bytes


def scan_storage(root: Path, measure_media: bool = False) -> Storage:
    storage = Storage(root=root)
    if not root.is_dir():
        return storage
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        if child.name in ("all_users", "Backup", "old_backup"):
            continue
        match = ACCOUNT_RE.match(child.name)
        if not match:
            continue
        db_storage = child / "db_storage"
        if not db_storage.is_dir():
            continue
        db_bytes, db_count, media_bytes = _measure(child)
        if measure_media is False:
            media_bytes = 0
        storage.accounts.append(Account(
            wxid=match.group("wxid"),
            folder=child,
            db_storage=db_storage,
            msg_dir=(child / "msg") if (child / "msg").is_dir() else None,
            db_bytes=db_bytes,
            db_count=db_count,
            media_bytes=media_bytes,
        ))
    storage.accounts.sort(key=lambda a: a.db_bytes, reverse=True)
    return storage


def _walk_for_storage(root: Path, on_step=None, max_depth: int = 7):
    """从盘根往下找 `xwechat_files`，命中就收下且不再深入。

    全盘遍历最怕卡在系统目录和权限上，所以跳过一批已知无用的目录，
    并限制层数（微信一般把它放在盘根或一两层里）。
    """
    count = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        count += 1
        if on_step and count % 200 == 0:
            on_step(str(cur), count)
        if depth >= max_depth:
            continue
        try:
            entries = list(os.scandir(cur))
        except (PermissionError, OSError):
            continue
        for e in entries:
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            low = e.name.lower()
            if low == STORAGE_NAME:
                yield Path(e.path)
                continue
            if low in _SKIP_DIRS or low.startswith("$"):
                continue
            stack.append((Path(e.path), depth + 1))


def find_storages(deep: bool = True, roots: list[str] | None = None,
                  full: bool = False, on_step=None) -> list[Storage]:
    """找到所有 `xwechat_files` 目录。

    三种范围：
      * 默认（full=False, roots=None）—— 先查常见位置，再扫各盘根一层，几秒
      * full=True —— 每个盘逐个目录找下去，能找到藏在深层的，但慢
      * roots=["D", "F"] —— 只在这些盘里找，配合 full 用
    """
    seen: set[str] = set()
    found: list[Storage] = []

    def add(path: Path) -> None:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen or not path.is_dir():
            return
        seen.add(key)
        if on_step:
            on_step("统计 %s" % path, 0)
        storage = scan_storage(path)
        if storage.accounts:
            found.append(storage)

    if roots:
        base_dirs = [Path(r + ":\\") if len(r.rstrip(":\\")) == 1 else Path(r)
                     for r in roots]
    else:
        base_dirs = _drive_roots()

    # 已知位置先查一遍：白捡的，而且是绝大多数人的实际情况
    for cand in _guess_roots():
        if on_step:
            on_step(str(cand), 0)
        add(cand)

    if not (full or deep):
        return found

    if full:
        for base in base_dirs:
            if not base.is_dir():
                continue
            if on_step:
                on_step(str(base), 0)
            for hit in _walk_for_storage(base, on_step):
                add(hit)
        return found

    for drive in base_dirs:
        for name in (STORAGE_NAME, "WeChat Files", "Tencent"):
            base = drive / name
            if not base.is_dir():
                continue
            if on_step:
                on_step(str(base), 0)
            if name == "Tencent":
                for sub in base.glob("*/" + STORAGE_NAME):
                    add(sub)
            elif name == STORAGE_NAME:
                add(base)
            else:
                # 3.x 目录：只提示，不当作可处理目标
                for sub in base.glob("*/Msg"):
                    pass
    return found


def pick_account(accounts: list[Account]) -> Account | None:
    """默认选库最大的那个（通常是主用账号）。"""
    usable = [a for a in accounts if a.ready]
    if not usable:
        return None
    return max(usable, key=lambda a: a.db_bytes)


def human_size(num: int) -> str:
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < step:
            return "%.1f %s" % (num, unit) if unit != "B" else "%d B" % num
        num /= step
    return "%.1f PB" % num