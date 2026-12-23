# -*- coding: utf-8 -*-
"""定时备份：把「增量同步」注册成 Windows 计划任务。

设计要点（踩过的坑）：
- 任务计划的工作目录是 System32，`python -m wxarchive` 会找不到模块，
  所以不直接注册 python，而是生成一个 .bat，里面先 cd 到项目目录。
- 用 pythonw.exe 而不是 python.exe，避免每次备份弹黑框。
- 任务名用 ASCII，中文名在 schtasks 的中文输出里容易和编码打架。
- 密钥不重扫：首次抓到的 key 已用 DPAPI 存在 keys.dat，定时任务只做
  快照 + 解密 + 增量入库，通常 10~30 秒。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

TASK_NAME = "WeChatArchive-AutoSync"
BAT_NAME = "auto_backup.bat"
LOG_NAME = "auto_sync.log"


def _pythonw() -> str:
    exe = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return str(exe)
    candidate = exe.with_name("pythonw.exe")
    return str(candidate if candidate.exists() else exe)


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def write_bat(home: Path) -> Path:
    """生成后台备份脚本。用户也可以直接双击它手动跑一次。

    用 %~dp0 相对定位项目根目录，不写死路径——项目放在中文目录时，
    cmd 按 GBK 解析 .bat，硬编码的中文路径很容易变成乱码，
    进而「找不到模块 wxarchive」。
    """
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    bat = home / BAT_NAME
    frozen = bool(getattr(sys, "frozen", False))

    if frozen:
        # 打包版：exe 自己会处理 backup 并把输出写进 auto_sync.log，
        # 所以 bat 里不要再重定向（GUI 子系统本来也没有 stdout）
        run = '"%s" backup\r\n' % sys.executable
    else:
        run = '"%s" -m wxarchive backup >> "%%~dp0auto_sync.log" 2>&1\r\n' % _pythonw()

    content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        'cd /d "%~dp0.."\r\n'
        "set PYTHONPATH=%CD%\r\n"
        "set PYTHONIOENCODING=utf-8\r\n"
        'echo ================ %date% %time% ================ >> "%~dp0auto_sync.log"\r\n'
        "{}"
        "exit /b %errorlevel%\r\n"
    ).format(run)
    # cmd 按 ANSI 码页解析 .bat，写 GBK 最稳（内容已无硬编码中文路径）
    bat.write_text(content, encoding="gbk", errors="replace")
    return bat


def _run(args: list[str]) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            args, capture_output=True, timeout=60,
            encoding="mbcs", errors="replace",   # mbcs = 当前 ANSI 码页，中英系统都能解
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return completed.returncode, (completed.stdout or "") + (completed.stderr or "")
    except FileNotFoundError:
        return 127, "找不到 schtasks 命令"
    except subprocess.TimeoutExpired:
        return 124, "schtasks 超时"


def create(home: Path, interval_hours: int = 6) -> dict:
    """注册（或覆盖）自动备份任务。24 小时按「每天 03:00」处理。"""
    interval_hours = max(1, min(24, int(interval_hours)))
    bat = write_bat(home)
    if interval_hours >= 24:
        schedule_args = ["/SC", "DAILY", "/ST", "03:00"]
    else:
        schedule_args = ["/SC", "HOURLY", "/MO", str(interval_hours)]
    code, out = _run([
        "schtasks", "/Create", "/TN", TASK_NAME, "/TR", str(bat),
    ] + schedule_args + ["/F"])
    if code != 0:
        return {"ok": False, "error": _clean(out), "code": code}
    info = query(home)
    info["ok"] = True
    info["interval_hours"] = interval_hours
    info["bat"] = str(bat)
    return info


def remove() -> dict:
    code, out = _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
    if code != 0:
        lowered = out.lower()
        if "无法找到" in out or "cannot find" in lowered or "does not exist" in lowered:
            return {"ok": True, "enabled": False}
        return {"ok": False, "error": _clean(out), "code": code}
    return {"ok": True, "enabled": False}


def run_now() -> dict:
    code, out = _run(["schtasks", "/Run", "/TN", TASK_NAME])
    if code != 0:
        return {"ok": False, "error": _clean(out)}
    return {"ok": True}


def query(home: Path | None = None) -> dict:
    """读任务状态。返回 enabled / interval_hours / next_run / last_result。"""
    code, out = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST", "/V"])
    result: dict = {"ok": True, "enabled": False, "task_name": TASK_NAME}
    if home:
        result["log"] = _tail_log(Path(home) / LOG_NAME)
    if code != 0:
        return result

    text = _clean(out)
    result["enabled"] = True
    for line in text.splitlines():
        if ":" not in line and "：" not in line:
            continue
        key, _, value = line.replace("：", ":").partition(":")
        key, value = key.strip(), value.strip()
        low = key.lower()
        if "下次运行" in key or low.startswith("next run"):
            result["next_run"] = value
        elif "上次运行" in key or low.startswith("last run"):
            result["last_run"] = value
        elif "上次结果" in key or low.startswith("last result"):
            result["last_result"] = value
        elif key in ("状态", "Status"):
            result["status"] = value
        elif key in ("Repeat", "重复"):
            # 中文「重复: 每:  6 小时， 0 分钟」/ 英文「Repeat: Every:  6 Hour(s)」
            # 同前缀还有 截止 / 如果还在运行，停止，解析不出间隔就跳过
            hours = re.search(r"(\d+)\s*(?:Hour|小时)", value, re.I)
            if hours:
                result["repeat"] = value
                result["interval_hours"] = int(hours.group(1))

    # schtasks 在「从未运行」时会回这些占位值，别直接摆给用户看
    if result.get("last_result") in ("267011", "267009", "0x41303", "0x41301"):
        result["last_result"] = "尚未运行"
    if str(result.get("last_run", "")).startswith("1999"):
        result.pop("last_run", None)
    return result


def _clean(text: str) -> str:
    return (text or "").strip()


def _tail_log(path: Path, lines: int = 6) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(data[-lines:])
    except Exception:
        return ""