# -*- coding: utf-8 -*-
"""桌面壳与内核之间的桥。

前端只认识这一组方法，不碰文件系统也不碰数据库连接。所有耗时动作
（扫描、取钥、解密、入库）都在后台线程里跑，进度通过 `window.__evt()`
推回界面，主线程永远不阻塞。
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import sqlite3
import threading
import time
import traceback
from pathlib import Path

from ..core import schema
from ..core.locate import find_storages, human_size, pick_account
from ..core.sync import sync
from ..version import APP_NAME

KIND_LABEL = {
    "text": "", "image": "[图片]", "voice": "[语音]", "video": "[视频]",
    "file": "[文件]", "link": "[链接]", "forward": "[合并转发]", "quote": "[引用]",
    "sticker": "[表情]", "location": "[位置]", "card": "[名片]", "voip": "[通话]",
    "transfer": "[转账]", "redpacket": "[红包]", "miniapp": "[小程序]",
    "system": "[系统消息]", "friend_request": "[好友申请]", "app": "[应用消息]",
    "other": "[未知消息]",
}


class Api:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.archive = self.home / "archive.db"
        self.keyfile = self.home / "keys.dat"
        self.window = None
        self._lock = threading.Lock()
        self._syncing = False
        self._exporting = False
        self._last_report: dict = {}
        self._subs: list[queue.Queue] = []
        self._wxid = ""
        self.exports = self.home / "exports"

    @property
    def self_wxid(self) -> str:
        """当前账号 wxid。第一次用到时从 account 表读，别指望调用方先调 bind()。"""
        if not self._wxid:
            con = None
            try:
                con = self._con()
                row = con.execute("SELECT wxid FROM account LIMIT 1").fetchone()
                if row and row["wxid"]:
                    self._wxid = row["wxid"]
            except Exception:
                pass
            finally:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass
        return self._wxid

    @self_wxid.setter
    def self_wxid(self, value) -> None:
        self._wxid = value or ""

    def bind(self, window=None) -> None:
        """记录当前账号 wxid。window 参数仅为兼容旧调用，可为 None。"""
        self.window = window
        self.self_wxid = self.self_wxid

    # ------------------------------------------------------------------
    # 基础设施
    # ------------------------------------------------------------------
    def _con(self) -> sqlite3.Connection:
        if not self.archive.exists():
            con = schema.connect(self.archive)
            schema.init(con)
            con.close()
        con = schema.connect(self.archive)
        return con

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        try:
            self._subs.remove(q)
        except ValueError:
            pass

    def _push(self, event: dict) -> None:
        """广播给所有 SSE 订阅者；没有订阅者时直接丢弃。"""
        if not self._subs:
            return
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except queue.Full:
                pass

    # ------------------------------------------------------------------
    # 第一步：扫描
    # ------------------------------------------------------------------
    def scan(self, scope: str = "auto", drives: list | None = None) -> dict:
        """按范围找微信数据目录。

        scope: auto（常见位置，几秒）｜full（所有盘逐个找，慢）｜drives（指定盘）
        """
        scope = (scope or "auto").strip().lower()
        if scope not in ("auto", "full", "drives"):
            scope = "auto"
        roots = [str(d).strip().upper().rstrip(":\\") for d in (drives or []) if str(d).strip()]
        if scope == "drives" and not roots:
            scope = "auto"

        label = {"auto": "常见位置", "full": "全盘", "drives": "指定磁盘"}[scope]
        self._push({"kind": "stage", "key": "scan",
                    "title": "正在%s查找微信数据目录" % label,
                    "detail": ("范围：" + "、".join(r + ":" for r in roots)) if roots else ""})

        def on_step(path: str, count: int) -> None:
            self._push({"kind": "scan_step", "path": path, "count": count})

        storages = find_storages(full=(scope in ("full", "drives")),
                                 roots=roots if scope == "drives" else None,
                                 on_step=on_step)
        accounts = []
        for storage in storages:
            for acc in storage.accounts:
                accounts.append({
                    "wxid": acc.wxid,
                    "folder": str(acc.folder),
                    "db_storage": str(acc.db_storage),
                    "db_count": acc.db_count,
                    "db_size": human_size(acc.db_bytes),
                    "db_bytes": acc.db_bytes,
                    "media_dir": str(acc.msg_dir or ""),
                    "ready": acc.ready,
                })
        accounts.sort(key=lambda a: a["db_bytes"], reverse=True)
        if accounts:
            self._push({"kind": "log",
                        "text": "找到 %d 个账号，共 %d 个加密库" %
                                (len(accounts), sum(a["db_count"] for a in accounts))})
        else:
            self._push({"kind": "log", "text": "没有找到 xwechat_files，请确认微信 4.x 已登录过"})
        return {"accounts": accounts, "scope": scope,
                "archive_exists": self.archive.exists(),
                "archive_size": human_size(self.archive.stat().st_size) if self.archive.exists() else "0 B"}

    def list_drives(self) -> dict:
        """给「指定磁盘」用的候选列表。光驱、空读卡器不算。"""
        out = []
        if os.name == "nt":
            import ctypes
            import shutil
            import string

            try:
                k32 = ctypes.WinDLL("kernel32")
                k32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
                k32.GetDriveTypeW.restype = ctypes.c_uint
            except Exception:
                k32 = None

            for letter in string.ascii_uppercase:
                root = "%s:\\" % letter
                try:
                    if not os.path.exists(root):
                        continue
                    if k32 and k32.GetDriveTypeW(root) == 5:      # DRIVE_CDROM
                        continue
                    usage = shutil.disk_usage(root)
                except OSError:
                    continue
                if usage.total < 1024 ** 3:                      # 太小的多半是虚拟盘
                    continue
                out.append({"letter": letter,
                            "total_bytes": usage.total,
                            "free_bytes": usage.free,
                            "total": human_size(usage.total),
                            "free": human_size(usage.free)})
        return {"ok": True, "drives": out}

    # 可以被整目录清掉的中间产物（导出结果与归档库不在其中）
    _CACHE_DIRS = ("_probe", "_test_img", "__pycache__")
    _CACHE_FILES = ("*.log", "*.tmp", "*.part", "*.bak")

    def _cache_scan(self) -> list:
        import shutil
        items = []
        for name in self._CACHE_DIRS:
            p = self.home / name
            if p.is_dir():
                size = 0
                for root, _d, files in os.walk(p):
                    for f in files:
                        try:
                            size += os.path.getsize(os.path.join(root, f))
                        except OSError:
                            pass
                items.append({"name": name, "size": size, "size_text": human_size(size), "kind": "dir"})
        for pat in self._CACHE_FILES:
            for p in self.home.glob(pat):
                if p.is_file():
                    try:
                        items.append({"name": p.name, "size": p.stat().st_size,
                                      "size_text": human_size(p.stat().st_size), "kind": "file"})
                    except OSError:
                        pass
        return items

    def cache_info(self) -> dict:
        items = self._cache_scan()
        total = sum(i["size"] for i in items)
        return {"ok": True, "items": items, "total": total, "total_text": human_size(total)}

    def clear_cache(self) -> dict:
        """只清临时与中间产物；归档库、密钥、导出结果一律不碰。"""
        import shutil
        freed, removed = 0, []
        for item in self._cache_scan():
            p = self.home / item["name"]
            try:
                if item["kind"] == "dir":
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink()
                freed += item["size"]
                removed.append(item["name"])
            except OSError:
                continue
        self._push({"kind": "log", "text": "清理缓存，释放 %s（%d 项）" %
                                            (human_size(freed), len(removed))})
        return {"ok": True, "freed": freed, "freed_text": human_size(freed), "removed": removed}

    # ------------------------------------------------------------------
    # 第二到五步：同步
    # ------------------------------------------------------------------
    def start_sync(self, wxid: str, full: bool = False) -> dict:
        with self._lock:
            if self._syncing:
                return {"ok": False, "error": "已有同步在进行中"}
            self._syncing = True

        def worker():
            try:
                storages = find_storages(deep=False) or find_storages(deep=True)
                target = None
                for storage in storages:
                    for acc in storage.accounts:
                        if acc.wxid == wxid:
                            target = acc
                            break
                if not target:
                    target = pick_account([a for s in storages for a in s.accounts])
                if not target:
                    self._push({"kind": "error", "text": "找不到账号 %s 的数据目录" % wxid})
                    return
                self.self_wxid = target.wxid
                report = sync(target, str(self.archive), str(self.keyfile),
                              emit=self._push, reprobe_keys=full)
                self._last_report = report.to_dict()
                self._push({"kind": "finished", "report": report.to_dict()})
            except Exception as exc:
                self._push({"kind": "error", "text": "%s: %s" % (type(exc).__name__, exc),
                            "trace": traceback.format_exc()[-600:]})
            finally:
                with self._lock:
                    self._syncing = False

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True}

    def is_syncing(self) -> bool:
        return self._syncing

    def last_report(self) -> dict:
        return self._last_report

    # ------------------------------------------------------------------
    # 浏览
    # ------------------------------------------------------------------
    def stats(self) -> dict:
        try:
            con = self._con()
            data = schema.stats(con)
            row = con.execute("SELECT wxid, display_name, last_sync FROM account LIMIT 1").fetchone()
            tokenizer = con.execute("SELECT value FROM meta WHERE key='tokenizer'").fetchone()
            con.close()
            return {
                "ok": True, **data,
                "wxid": row["wxid"] if row else "",
                "account_name": (row["display_name"] if row else "") or "",
                "last_sync": row["last_sync"] if row else 0,
                "tokenizer": tokenizer[0] if tokenizer else "none",
                "archive_size": human_size(self.archive.stat().st_size) if self.archive.exists() else "0 B",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def conversations(self, keyword: str = "", limit: int = 200) -> dict:
        try:
            con = self._con()
            sql = ("SELECT c.id, c.username, c.display_name, c.kind, c.last_time, "
                   "c.msg_count, c.last_summary, c.is_hidden, "
                   "(SELECT COUNT(*) FROM group_member g WHERE g.conversation_id = c.id) AS members "
                   "FROM conversation c WHERE c.msg_count > 0")
            args: list = []
            if keyword:
                sql += " AND (c.display_name LIKE ? OR c.username LIKE ?)"
                args += ["%" + keyword + "%", "%" + keyword + "%"]
            sql += " ORDER BY c.last_time DESC LIMIT ?"
            args.append(limit)
            rows = [dict(r) for r in con.execute(sql, args)]
            con.close()
            for row in rows:
                row["time_text"] = _fmt_time(row["last_time"])
                row["kind_label"] = {"group": "群聊", "official": "公众号",
                                     "system": "系统", "friend": "好友"}.get(row["kind"], row["kind"])
            return {"ok": True, "items": rows}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def messages(self, conv_id: int, before: int = 0, limit: int = 40,
                 keyword: str = "", since: int = 0, until: int = 0,
                 kinds: list | None = None) -> dict:
        try:
            from ..core.export import kinds_clause
            con = self._con()
            acc = con.execute("SELECT id FROM account LIMIT 1").fetchone()
            acc_id = int(acc[0]) if acc else 0
            sql = ("SELECT m.id, m.create_time, m.sender, m.base_type, m.sub_type, "
                   "m.content, m.fts_text, ct.display_name AS sender_name "
                   "FROM message m INDEXED BY ix_msg_time LEFT JOIN contact ct "
                   "ON ct.account_id = ? AND ct.username = m.sender "
                   "WHERE m.conversation_id = ?")
            args: list = [acc_id, conv_id]
            if before:
                sql += " AND m.create_time < ?"
                args.append(before)
            if since:
                sql += " AND m.create_time >= ?"
                args.append(int(since))
            if until:
                sql += " AND m.create_time <= ?"
                args.append(int(until))
            clause = kinds_clause(kinds)
            if clause:
                sql += " AND " + clause
            if keyword:
                sql += " AND m.fts_text LIKE ?"
                args.append("%" + keyword + "%")
            sql += " ORDER BY m.create_time DESC LIMIT ?"
            args.append(limit)
            rows = [dict(r) for r in con.execute(sql, args)]
            con.close()
            items = [_shape_message(r, self.self_wxid) for r in rows]
            items.reverse()
            return {"ok": True, "items": items}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def search(self, query: str, limit: int = 60, conv_id: int = 0) -> dict:
        if not query.strip():
            return {"ok": True, "items": [], "elapsed_ms": 0}
        started = time.time()
        from ..core.content import phrase
        try:
            con = self._con()
            match = phrase(query)
            base = ("SELECT m.id, m.create_time, m.sender, m.base_type, m.sub_type, m.content, "
                    "m.fts_text, c.display_name AS conv_name, c.id AS conv_id, "
                    "ct.display_name AS sender_name "
                    "FROM message m JOIN conversation c ON c.id = m.conversation_id "
                    "LEFT JOIN contact ct ON ct.username = m.sender AND ct.account_id = c.account_id ")
            args: list
            mode = "fts"
            if match:
                sql = base + ("JOIN message_fts f ON f.rowid = m.id "
                              "WHERE message_fts MATCH ? ")
                args = [match]
            else:
                sql = base + "WHERE m.fts_text LIKE ? "
                args = ["%" + query + "%"]
                mode = "like"
            if conv_id:
                sql += "AND m.conversation_id = ? "
                args.append(conv_id)
            sql += "ORDER BY m.create_time DESC LIMIT ?"
            args.append(limit)
            try:
                rows = [dict(r) for r in con.execute(sql, args)]
            except sqlite3.OperationalError:
                # 索引尚未建立时退化为模糊匹配，保证功能可用
                sql = base + "WHERE m.fts_text LIKE ? " + (
                    "AND m.conversation_id = ? " if conv_id else "") + \
                    "ORDER BY m.create_time DESC LIMIT ?"
                args = ["%" + query + "%"] + ([conv_id] if conv_id else []) + [limit]
                rows = [dict(r) for r in con.execute(sql, args)]
                mode = "like"
            con.close()
            items = []
            for row in rows:
                shaped = _shape_message(row, self.self_wxid)
                shaped["conv_name"] = row["conv_name"]
                shaped["conv_id"] = row["conv_id"]
                items.append(shaped)
            return {"ok": True, "items": items, "mode": mode,
                    "elapsed_ms": int((time.time() - started) * 1000)}
        except sqlite3.Error as exc:
            return {"ok": False, "error": "搜索失败：%s" % exc,
                    "elapsed_ms": int((time.time() - started) * 1000)}

    def conversation_head(self, conv_id: int) -> dict:
        try:
            con = self._con()
            row = con.execute(
                "SELECT id, username, display_name, kind, msg_count "
                "FROM conversation WHERE id = ?", (conv_id,)).fetchone()
            if not row:
                con.close()
                return {"ok": False, "error": "会话不存在"}
            # 首末时间各走一次索引两端查找（ORDER BY + LIMIT 1），
            # 一次扫完 24 万行做 MIN/MAX 反而要 1.8 秒
            first = con.execute(
                "SELECT create_time FROM message INDEXED BY ix_msg_time "
                "WHERE conversation_id = ? ORDER BY create_time ASC LIMIT 1",
                (conv_id,)).fetchone()
            last = con.execute(
                "SELECT create_time FROM message INDEXED BY ix_msg_time "
                "WHERE conversation_id = ? ORDER BY create_time DESC LIMIT 1",
                (conv_id,)).fetchone()
            con.close()
            data = dict(row)
            data["first_time"] = first[0] if first else None
            data["last_time"] = last[0] if last else None
            data["kind_label"] = {"group": "群聊", "official": "公众号",
                                  "system": "系统", "friend": "好友"}.get(data["kind"], "")
            data["range_text"] = "%s 至 %s" % (_fmt_time(data["first_time"]),
                                               _fmt_time(data["last_time"]))
            return {"ok": True, "item": data}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 定时备份
    # ------------------------------------------------------------------
    def schedule_status(self) -> dict:
        from ..core import schedule
        try:
            info = schedule.query(self.home)
            info["ok"] = True
            return info
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def schedule_enable(self, interval_hours: int = 6) -> dict:
        from ..core import schedule
        try:
            res = schedule.create(self.home, int(interval_hours or 6))
            return res if isinstance(res, dict) else {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def schedule_disable(self) -> dict:
        from ..core import schedule
        try:
            return schedule.remove()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def schedule_run_now(self) -> dict:
        from ..core import schedule
        try:
            return schedule.run_now()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 数据类型概览 / 范围计数（引导完成页与导出页共用）
    # ------------------------------------------------------------------
    def type_stats(self, conv_id: int = 0) -> dict:
        """按数据类型统计消息条数，给「选择要整理的数据」那排勾选框用。

        一次 GROUP BY 扫完（几十万行时约 1 秒），比 7 条独立 COUNT 各扫一遍
        快一个数量级；结果按库文件 mtime 缓存，切页面不重复算。
        """
        from ..core.export import GROUP_ORDER, GROUP_LABEL, group_of
        try:
            con = self._con()
            scope = " AND conversation_id = ?" if conv_id else ""
            args = [int(conv_id)] if conv_id else []
            counts = {key: 0 for key in GROUP_ORDER}
            total = 0
            for base, sub, n in con.execute(
                    "SELECT base_type, sub_type, COUNT(*) FROM message WHERE 1=1"
                    + scope + " GROUP BY base_type, sub_type", args):
                total += int(n)
                counts[group_of(base, sub)] += int(n)
            con.close()
            out = [{"key": k, "label": GROUP_LABEL[k], "count": counts[k],
                    "text": "{:,}".format(counts[k])} for k in GROUP_ORDER]
            return {"ok": True, "items": out, "total": total}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def range_count(self, conv_id: int = 0, since: int = 0, until: int = 0,
                    kinds: list | None = None) -> dict:
        """当前范围能出多少条，导出前实时显示。"""
        from ..core import export as export_mod
        try:
            res = export_mod.count_in_range(self.archive, int(conv_id or 0),
                                            int(since or 0), int(until or 0),
                                            kinds or None)
            return {"ok": True, "count": res.get("count", 0)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 偏好（同一次安装内的选择，存在 data/prefs.json）
    # ------------------------------------------------------------------
    @property
    def _prefs_file(self) -> Path:
        return self.home / "prefs.json"

    def prefs_get(self) -> dict:
        try:
            data = json.loads(self._prefs_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        return {"ok": True, "prefs": data}

    def prefs_set(self, patch: dict | None = None) -> dict:
        cur = self.prefs_get()["prefs"]
        if isinstance(patch, dict):
            for key, value in patch.items():
                if value is None:
                    cur.pop(key, None)
                else:
                    cur[key] = value
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            self._prefs_file.write_text(
                json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"ok": True, "prefs": cur}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 密钥查看与备份
    # ------------------------------------------------------------------
    def _keys_payload(self) -> dict:
        from ..core.keyring import KeyStore
        store = KeyStore(self.keyfile)
        data = store.load()
        keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
        return {
            "db_storage": data.get("db_storage", ""),
            "wxid": data.get("wxid", ""),
            "saved_at": data.get("saved_at", 0),
            "keys": keys,
        }

    def keys_info(self, reveal: bool = False) -> dict:
        """密钥概况。reveal=False 只给指纹，避免一进界面就满屏明文。"""
        try:
            payload = self._keys_payload()
            items = []
            for rel, key in sorted(payload["keys"].items()):
                digest = hashlib.sha256(str(key).encode()).hexdigest()[:12]
                shown = key if reveal else ("%s…%s" % (str(key)[:8], str(key)[-4:]))
                items.append({"rel": rel, "key": shown, "fingerprint": digest,
                              "len": len(str(key))})
            return {
                "ok": True,
                "count": len(items),
                "items": items,
                "wxid": payload["wxid"] or self.self_wxid,
                "db_storage": payload["db_storage"],
                "saved_at": payload["saved_at"],
                "revealed": bool(reveal),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def keys_export(self, password: str = "") -> dict:
        """把库密钥导成一份可读清单（txt + json），可选择打包加密。"""
        from ..core import pack as pack_mod
        try:
            payload = self._keys_payload()
            if not payload["keys"]:
                return {"ok": False, "error": "还没有可用密钥，先扫描一次微信"}
            self.exports.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M")
            base = "云微信备份-密钥-%s" % stamp
            txt = self.exports / (base + ".txt")
            js = self.exports / (base + ".json")
            head = ("%s · 数据库密钥备份\n"
                    "账号：%s\n数据目录：%s\n生成时间：%s\n库数量：%d\n"
                    "用途：在另一台电脑上用「导入密钥」直接解密，不必再抓一次内存。\n\n"
                    "库路径\t密钥\n" % (
                        APP_NAME, payload["wxid"] or "—", payload["db_storage"] or "—",
                        time.strftime("%Y-%m-%d %H:%M:%S"), len(payload["keys"])))
            body = "\n".join("%s\t%s" % (rel, key)
                             for rel, key in sorted(payload["keys"].items()))
            txt.write_text(head + body + "\n", encoding="utf-8")
            js.write_text(json.dumps({
                "app": APP_NAME, "wxid": payload["wxid"],
                "db_storage": payload["db_storage"],
                "exported_at": int(time.time()),
                "keys": payload["keys"],
            }, ensure_ascii=False, indent=2), encoding="utf-8")

            if password:
                dest = self.exports / (base + ".zip")
                bundle = pack_mod.pack(self.exports, [txt, js], dest, "zip", password)
                for item in (txt, js):
                    item.unlink(missing_ok=True)
                final = Path(bundle["path"])
            else:
                final = txt
            return {"ok": True, "path": str(final), "name": final.name,
                    "dir": str(self.exports), "count": len(payload["keys"]),
                    "encrypted": bool(password),
                    "size": human_size(final.stat().st_size if final.exists() else 0)}
        except Exception as exc:
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------
    def export_start(self, conv_ids: list | None = None, fmt: str = "csv",
                     password: str = "", since: int = 0, until: int = 0,
                     kinds: list | None = None, compress: str = "none") -> dict:
        """后台导出。conv_ids 为空表示导出全部会话。

        进度走 SSE（export_progress），完成后推 export_done 带完整结果。
        """
        with self._lock:
            if self._exporting:
                return {"ok": False, "error": "已有导出在进行中"}
            self._exporting = True

        self.exports.mkdir(parents=True, exist_ok=True)
        ids = [int(c) for c in conv_ids] if conv_ids else None

        def worker():
            from ..core import export as export_mod
            try:
                def emit(done, total):
                    self._push({"kind": "export_progress", "current": done, "total": total})

                result = export_mod.run(str(self.archive), str(self.exports), ids,
                                        fmt, password or "", emit,
                                        since=int(since or 0), until=int(until or 0),
                                        kinds=kinds or None, compress=compress)
            except Exception as exc:
                result = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                          "trace": traceback.format_exc()[-600:]}
            finally:
                with self._lock:
                    self._exporting = False
            self._push({"kind": "export_done", "result": result})

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "dir": str(self.exports)}

    def export_dir(self) -> dict:
        self.exports.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "dir": str(self.exports)}

    # ------------------------------------------------------------------
    # 图片密钥
    # ------------------------------------------------------------------
    def image_of(self, msg_id: int, width: int = 460) -> dict:
        """把一条图片消息的 .dat 解出来，缩到指定宽度后以 data URL 返回。

        微信 4.2 的 .dat 解密后动辄一两 MB，直接在消息流里塞原图会卡，
        所以这里统一缩到 width 宽（默认 460）再交给界面。
        """
        import base64
        import io

        cache = getattr(self, "_img_cache", None)
        if cache is None:
            cache = self._img_cache = {}
        ck = (int(msg_id), int(width))
        if ck in cache:
            return {"ok": True, "src": cache[ck]}
        # 磁盘缓存：同一张图缩过一次就落盘，下次开机直接读，首屏不再逐张解
        tb = self.home / "thumb"
        for ext, mime0 in ((".jpg", "image/jpeg"), (".png", "image/png")):
            f = tb / ("%d_%d%s" % (int(msg_id), int(width), ext))
            if f.exists():
                try:
                    raw = f.read_bytes()
                    src = "data:%s;base64,%s" % (mime0, base64.b64encode(raw).decode())
                    cache[ck] = src
                    return {"ok": True, "src": src}
                except OSError:
                    pass
        try:
            con = self._con()
            row = con.execute(
                "SELECT m.content, c.username FROM message m "
                "JOIN conversation c ON c.id = m.conversation_id WHERE m.id = ?",
                (int(msg_id),)).fetchone()
            con.close()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not row:
            return {"ok": False, "error": "没有这条消息"}

        from ..core import export as export_mod
        from ..core import imagekey, media

        info = imagekey.load_meta(self.home) or {}
        key = imagekey.load_key(self.home)
        if not key:
            return {"ok": False, "error": "还没有图片密钥，先去设置里获取",
                    "need_key": True}
        xk = info.get("xor_key")
        cands = export_mod.locate_image(row[1] or "", row[0] or "", self.self_wxid)
        if not cands:
            return {"ok": False,
                    "error": "微信没把这图存到本地，先在微信里点开大图，再回来点一下重试"}
        for f in cands:
            r = media.decrypt_dat(f, key, media.thumb_of(f),
                                  int(xk) if isinstance(xk, int) else None)
            if not r:
                continue
            data, ext = r
            try:
                from PIL import Image
                im = Image.open(io.BytesIO(data))
                if im.width > width:
                    im = im.resize((width, max(1, round(im.height * width / im.width))),
                                   Image.LANCZOS)
                if im.mode not in ("RGB", "RGBA", "L"):
                    im = im.convert("RGB")
                buf = io.BytesIO()
                fmt = "PNG" if ext == ".png" else "JPEG"
                im.save(buf, format=fmt, quality=82, optimize=True)
                # PNG 是无损的，缩完有时反而更大（重采样带出新细节），
                # 超过 120 KB 就改存 JPEG，肉眼几乎看不出差别，体积小一半以上
                if fmt == "PNG" and len(buf.getvalue()) > 120_000 and im.mode == "RGB":
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=82, optimize=True)
                    fmt = "JPEG"
                mime = "image/png" if fmt == "PNG" else "image/jpeg"
                raw = buf.getvalue()
                try:
                    tb.mkdir(parents=True, exist_ok=True)
                    (tb / ("%d_%d.%s" % (int(msg_id), int(width),
                                         "png" if fmt == "PNG" else "jpg"))).write_bytes(raw)
                except OSError:
                    pass
                src = "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode())
            except Exception:
                # Pillow 打不开（比如 wxgf 容器）就原样给出去，让浏览器自己试
                mime = "image/png" if ext == ".png" else "image/jpeg"
                src = "data:%s;base64,%s" % (mime, base64.b64encode(data).decode())
            if len(cache) > 400:
                cache.clear()
            cache[ck] = src
            return {"ok": True, "src": src}
        return {"ok": False, "error": "解不开这张图"}

    def keygrab_status(self) -> dict:
        """返回是否已有 key、来源、抓取进程是否在跑、日志尾部。"""
        from ..core import imagekey

        meta = imagekey.load_meta(self.home) or {}
        has = imagekey.load_key(self.home) is not None
        proc = getattr(self, "_keyproc", None)
        running = bool(proc and proc.poll() is None)
        lines = []
        logf = self.home / "keygrab.log"
        if logf.exists():
            try:
                txt = logf.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
                lines = txt[-6:]
            except OSError:
                pass
        return {"ok": True, "has_key": has, "running": running, "lines": lines,
                "source": meta.get("source") or "",
                "code": meta.get("code"),
                "xor_key": meta.get("xor_key"),
                "wxid": meta.get("wxid") or "",
                "kvcomm": bool(imagekey.kvcomm_codes())}

    def keygrab_start(self) -> dict:
        """先试离线派生（4.2+，毫秒级），不行再起后台子进程扫内存（4.0/4.1）。"""
        import subprocess
        import sys

        from ..core import imagekey

        if imagekey.load_key(self.home) is not None:
            return {"ok": True, "already": True}

        info = imagekey.derive(self.home, self.self_wxid)
        if info:
            imagekey.save_key(self.home, info)
            return {"ok": True, "done": True, "source": "kvcomm",
                    "code": info["code"], "xor_key": info["xor_key"]}

        proc = getattr(self, "_keyproc", None)
        if proc and proc.poll() is None:
            return {"ok": True, "running": True}

        logf = self.home / "keygrab.log"
        self.home.mkdir(parents=True, exist_ok=True)
        try:
            fh = open(logf, "w", encoding="utf-8")
        except OSError:
            fh = subprocess.DEVNULL

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--keyloop"]
        else:
            root = Path(__file__).resolve().parents[2]
            cmd = [sys.executable, str(root / "run.py"), "--keyloop"]

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._keyproc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                             creationflags=flags)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "running": True}

    def keygrab_stop(self) -> dict:
        proc = getattr(self, "_keyproc", None)
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return {"ok": True}

    def shutdown(self) -> dict:
        """窗口关闭时收尾：停掉后台抓密钥进程，别把它留在后台。"""
        try:
            self.keygrab_stop()
        except Exception:
            pass
        return {"ok": True}

    def about(self) -> dict:
        """界面上的版本号只从这里取，别在前端写死。"""
        from ..version import APP_AUTHOR, APP_LICENSE, REPO_URL, __version__
        return {"ok": True, "version": __version__,
                "author": APP_AUTHOR, "license": APP_LICENSE,
                "repo": REPO_URL,
                "wxid": self.self_wxid}

    def open_repo(self) -> dict:
        """用系统默认浏览器打开 GitHub 仓库主页。"""
        from ..version import REPO_URL
        try:
            import webbrowser
            webbrowser.open(REPO_URL)
            return {"ok": True, "url": REPO_URL}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "url": REPO_URL}

    def conversation_text(self, conv_id: int, limit: int = 0, since: int = 0,
                         until: int = 0, kinds: list | None = None) -> dict:
        """整段会话转纯文本，供界面「复制整段对话」。"""
        from ..core.export import conversation_text
        return conversation_text(self.archive, int(conv_id), int(limit or 0),
                                 int(since or 0), int(until or 0), kinds or None)

    def open_path(self, path: str = "") -> dict:
        """在资源管理器里定位一个文件，或打开一个目录。"""
        try:
            import subprocess
            target = Path(path) if path else self.exports
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                target.mkdir(parents=True, exist_ok=True)
                os.startfile(str(target))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # 维护
    # ------------------------------------------------------------------
    def open_data_dir(self) -> dict:
        try:
            os.startfile(str(self.home))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def wipe_archive(self) -> dict:
        try:
            for suffix in ("", "-wal", "-shm"):
                path = Path(str(self.archive) + suffix)
                if path.exists():
                    path.unlink()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


# ----------------------------------------------------------------------
def _fmt_time(ts: int | None) -> str:
    if not ts:
        return ""
    now = time.time()
    lt = time.localtime(ts)
    if now - ts < 86400 and time.strftime("%Y%m%d", lt) == time.strftime("%Y%m%d"):
        return time.strftime("今天 %H:%M", lt)
    if now - ts < 172800:
        return time.strftime("昨天 %H:%M", lt)
    if lt.tm_year == time.localtime().tm_year:
        return time.strftime("%m-%d %H:%M", lt)
    return time.strftime("%Y-%m-%d", lt)


def _shape_message(row: dict, self_wxid: str) -> dict:
    from ..core.content import kind_of, split_type

    base, sub = row["base_type"], row["sub_type"]
    local_type = (sub << 32) | base
    kind = kind_of(local_type)
    text = row.get("content") or ""
    display = text
    if kind != "text":
        # 非文本消息正文是 XML/二进制，界面只显示占位符和可读片段
        readable = row.get("fts_text") or ""
        label = KIND_LABEL.get(kind, "")
        display = label + (" " + readable if readable and len(readable) < 120 else "")
        if kind == "image":
            display = "[图片]"
        elif kind == "sticker":
            display = "[表情]"
    sender = row.get("sender") or ""
    is_self = bool(self_wxid and sender and (
        sender == self_wxid or sender.startswith(self_wxid)))
    return {
        "id": row["id"],
        "time": row["create_time"],
        "time_text": _fmt_time(row["create_time"]),
        "sender": sender,
        "sender_name": row.get("sender_name") or sender,
        "is_self": is_self,
        "kind": kind,
        "base_type": base,
        "sub_type": sub,
        "text": display,
        "raw_len": len(text),
    }