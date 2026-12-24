# -*- coding: utf-8 -*-
"""导出产物的打包：标准 ZIP / 超级压缩 / AES-256 加密。

为什么要单独一层：

* 导出的 HTML 会带一个 `assets/img/` 目录（解密出来的图片），
  上一版加密时只打了主文件，图片会丢。这里统一按「目标列表」收集，
  目录会被展开成相对路径，打包结构保持原样。
* 聊天记录是纯文本，deflate 只能压到 3~4 倍；LZMA2（xz）通常能到 8~15 倍，
  几十万条消息导出后从「几百 MB」变成「几十 MB」，这就是超级压缩。

三种打包方式：

    none   只打包不压缩（ZIP_STORED），最快的「我要马上拷走」
    zip    标准 zip（deflate 6），Windows 双击就能开，兼容性最好
    ultra  tar.xz（LZMA2 preset 6），体积最小，用 7-Zip / WinRAR 打开

加密统一走 pyzipper 的 AES-256：

    密码 + ultra 时先压成 .tar.xz，再以「不压缩」方式装进加密 zip。
    已经压过的数据再 deflate 一遍只会更慢，不会更小。

参考的开源实现：pyzipper（AES 加密 zip）、Python 标准库 lzma / tarfile。
"""
from __future__ import annotations

import os
import tarfile
from pathlib import Path

# LZMA2 预设：6 是压缩率与耗时的平衡点，9 慢一倍但只多压 3% 左右
ULTRA_PRESET = 6


def _collect(root: Path, targets) -> list[tuple[Path, Path]]:
    """把文件/目录列表展开成 (真实路径, 包内相对路径)。"""
    root = Path(root)
    pairs: list[tuple[Path, Path]] = []
    for item in targets:
        p = Path(item)
        if not p.exists():
            continue
        if p.is_dir():
            for sub in sorted(p.rglob("*")):
                if sub.is_file():
                    try:
                        pairs.append((sub, sub.relative_to(root)))
                    except ValueError:
                        pairs.append((sub, Path(p.name) / sub.relative_to(p)))
        elif p.is_file():
            try:
                pairs.append((p, p.relative_to(root)))
            except ValueError:
                pairs.append((p, Path(p.name)))
    return pairs


def _total_bytes(pairs) -> int:
    total = 0
    for p, _arc in pairs:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


def _write_zip(pairs, dest: Path, password: str, compression, emit, total: int):
    import pyzipper

    done = 0
    with pyzipper.AESZipFile(dest, "w", compression=compression,
                             allowZip64=True) as zf:
        if password:
            zf.setpassword(password.encode("utf-8"))
            zf.setencryption(pyzipper.WZ_AES, nbits=256)
        for path, arc in pairs:
            zf.write(path, arcname=arc.as_posix())
            try:
                done += path.stat().st_size
            except OSError:
                pass
            if emit and total:
                emit(done, total)


def _write_tar_xz(pairs, dest: Path, emit, total: int):
    """tar.xz 只按文件粒度报进度，LZMA 内部无法切分。"""
    done = 0
    with tarfile.open(dest, "w:xz", preset=ULTRA_PRESET) as tf:
        for path, arc in pairs:
            tf.add(path, arcname=arc.as_posix(), recursive=False)
            try:
                done += path.stat().st_size
            except OSError:
                pass
            if emit:
                emit(done, total)


def pack(root, targets, dest, compress: str = "zip", password: str = "",
         emit=None) -> dict:
    """按需打包，返回 {path, kind, bytes, raw_bytes, ratio}。

    compress: none / zip / ultra；password 非空即 AES-256 加密。
    只有「单文件 + 不压缩 + 不加密」时才原样返回，不生成多余压缩包。
    """
    root = Path(root)
    dest = Path(dest)
    compress = (compress or "zip").lower()
    if compress not in ("none", "zip", "ultra"):
        compress = "zip"

    pairs = _collect(root, targets)
    if not pairs:
        return {"ok": False, "error": "没有可打包的文件"}
    total = _total_bytes(pairs)

    # 单文件、不压缩、不加密 —— 直接用原文件
    if not password and compress == "none" and len(pairs) == 1:
        only = pairs[0][0]
        return {"ok": True, "path": str(only), "kind": "plain",
                "bytes": only.stat().st_size, "raw_bytes": total,
                "ratio": 1.0}

    dest.parent.mkdir(parents=True, exist_ok=True)
    kind = "zip"

    if password:
        import pyzipper
        if compress == "ultra":
            tmp = dest.with_name(dest.name + ".inner.tar.xz")
            try:
                _write_tar_xz(pairs, tmp, emit, total)
                _write_zip([(tmp, Path(tmp.name.replace(".inner", "")))], dest,
                           password, pyzipper.ZIP_STORED, emit, total)
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        else:
            comp = pyzipper.ZIP_DEFLATED if compress == "zip" else pyzipper.ZIP_STORED
            _write_zip(pairs, dest, password, comp, emit, total)
    elif compress == "ultra":
        _write_tar_xz(pairs, dest, emit, total)
        kind = "tar.xz"
    else:
        import pyzipper
        comp = pyzipper.ZIP_DEFLATED if compress == "zip" else pyzipper.ZIP_STORED
        _write_zip(pairs, dest, "", comp, emit, total)

    size = dest.stat().st_size if dest.exists() else 0
    return {
        "ok": True,
        "path": str(dest),
        "kind": kind,
        "bytes": size,
        "raw_bytes": total,
        "ratio": (float(size) / total) if total else 1.0,
        "encrypted": bool(password),
        "compress": compress,
    }


def human(n: float) -> str:
    step = 1024.0
    value = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < step or unit == "TB":
            return ("%.0f %s" % (value, unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= step
    return "%.1f TB" % value