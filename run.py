# -*- coding: utf-8 -*-
"""PyInstaller 打包入口。

两种用法：
    云微信备份.exe            打开界面
    云微信备份.exe backup     静默增量同步（给计划任务用）

窗口版 exe 没有控制台，所以 backup 模式下自己把 stdout/stderr 接到
data/auto_sync.log；启动期异常写到 data/startup_error.log，否则用户只会
看到「点了没反应」。
"""
from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / "data"
    return Path(__file__).resolve().parent / "data"


def _open_log(name: str):
    base = _base_dir()
    try:
        base.mkdir(parents=True, exist_ok=True)
        return open(base / name, "a", encoding="utf-8", buffering=1)
    except Exception:
        return None


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--keyloop":
        from wxarchive.core.imagekey import cli_keyloop
        base = _base_dir()
        base.mkdir(parents=True, exist_ok=True)
        return cli_keyloop(str(base))
    if argv and argv[0] == "--keyscan":
        from wxarchive.core.imagekey import cli_keyscan
        return cli_keyscan(str(_base_dir()))
    if argv:
        fh = _open_log("auto_sync.log") if getattr(sys, "frozen", False) else None
        if fh is not None:
            sys.stdout = fh
            sys.stderr = fh
        from wxarchive.cli import main as cli_main
        return cli_main(argv)

    from wxarchive.app import main as app_main
    return app_main()


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        fh = _open_log("startup_error.log")
        if fh is not None:
            with fh:
                fh.write("\n===== %s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
                fh.write(traceback.format_exc())
        raise