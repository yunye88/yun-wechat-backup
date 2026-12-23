# -*- coding: utf-8 -*-
"""桌面应用入口。

    python -m wxarchive.app

数据默认放程序目录下的 `data/`，可用环境变量 WXARC_HOME 覆盖。

界面用 pywebview 承载（Windows 上走 WebView2），但 **不走 pywebview 的
Python↔JS 桥**：那条桥在 pythonnet 下会去遍历窗口的原生属性并在
`Rectangle.op_Equality` 上崩掉。这里改成一个只监听 127.0.0.1 的临时 HTTP
服务，前端用 fetch 调 `/api/<方法>`、用 SSE 收进度事件。好处是：路径带中文
也不影响加载，界面可以直接丢浏览器里调试，将来换 Tauri/Electron 只需换壳。
"""
from __future__ import annotations

import functools
import http.server
import json
import os
import queue
import socketserver
import sys
import threading
import traceback
from pathlib import Path

APP_TITLE = "云微信备份"


def resolve_home() -> Path:
    env = os.environ.get("WXARC_HOME")
    if env:
        return Path(env)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / "data"
    return Path(__file__).resolve().parent.parent / "data"


def resolve_web() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    candidates = []
    if meipass:
        base = Path(meipass)
        candidates += [base / "wxarchive" / "ui" / "web", base / "ui" / "web"]
    here = Path(__file__).resolve().parent
    candidates += [here / "ui" / "web"]
    for path in candidates:
        if (path / "index.html").exists():
            return path
    return candidates[-1]


class Handler(http.server.SimpleHTTPRequestHandler):
    """静态文件 + /api/<method> 的 REST 分发 + /api/events 的 SSE 流。"""

    api = None

    def __init__(self, *args, api=None, **kwargs):
        if api is not None:
            self.api = api
        super().__init__(*args, **kwargs)

    def log_message(self, *args):        # 不往控制台喷访问日志
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    # -------------------------------------------------- 响应工具
    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -------------------------------------------------- GET
    def do_GET(self):
        if self.path.split("?")[0] == "/api/events":
            return self._sse()
        return super().do_GET()

    def _sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        sub = self.api.subscribe()
        try:
            self.wfile.write(b"retry: 1000\n\n")
            self.wfile.flush()
            while True:
                try:
                    event = sub.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")   # 心跳，防连接被回收
                    self.wfile.flush()
                    continue
                data = json.dumps(event, ensure_ascii=False, default=str)
                self.wfile.write(("data: %s\n\n" % data).encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.api.unsubscribe(sub)

    # -------------------------------------------------- POST
    def do_POST(self):
        path = self.path.split("?")[0]
        if not path.startswith("/api/"):
            return self._json({"ok": False, "error": "未知接口"}, 404)
        name = path[len("/api/"):].strip("/")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"[]"
            payload = json.loads(raw or b"[]")
        except Exception as exc:
            return self._json({"ok": False, "error": "请求体不是合法 JSON：%s" % exc}, 400)

        method = getattr(self.api, name, None)
        if not callable(method) or name.startswith("_"):
            return self._json({"ok": False, "error": "没有这个方法：%s" % name}, 404)

        try:
            if isinstance(payload, dict):
                result = method(**payload)
            elif isinstance(payload, list):
                result = method(*payload)
            else:
                result = method(payload)
        except TypeError as exc:
            # 参数不匹配时给出明确线索，而不是 500
            return self._json({"ok": False, "error": "参数不对：%s" % exc}, 400)
        except Exception as exc:
            return self._json({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                               "trace": traceback.format_exc()[-800:]}, 500)
        return self._json(result if isinstance(result, dict) else {"ok": True, "data": result})


class StaticServer:
    """只绑 127.0.0.1 的静态文件 + API 服务，随进程退出。"""

    def __init__(self, directory: Path, api):
        handler = functools.partial(Handler, directory=str(directory), api=api)
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self.httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/index.html" % self.port

    def start(self) -> str:
        self.thread.start()
        return self.url

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def main() -> int:
    try:
        import webview
    except ImportError:
        print("缺少 pywebview，请执行：pip install pywebview pythonnet")
        return 1

    from .ui.bridge import Api

    home = resolve_home()
    web = resolve_web()
    if not (web / "index.html").exists():
        print("界面资源缺失：%s" % web)
        return 1

    api = Api(home)
    api.bind(None)
    server = StaticServer(web, api)
    url = server.start()
    start_view = (os.environ.get("WXARC_VIEW") or "").strip().lstrip("#")
    if start_view:
        url = "%s#%s" % (url, start_view)

    webview.create_window(APP_TITLE, url=url,
                          width=1360, height=880, min_size=(1080, 680))
    try:
        webview.start(debug=bool(os.environ.get("WXARC_DEBUG")))
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        input("按回车退出…")