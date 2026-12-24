# -*- coding: utf-8 -*-
"""同步流水线：定位 → 取钥 → 快照解密 → 入库。

对外只有一个入口 `sync()`，它把事情按阶段推进并通过 `emit` 抛出事件，
界面层拿这些事件画进度，命令行层直接打印。

关键设计：

* **只解密需要的库**。`contact` / `session` / `message_N` 三个目录之外的库
  （全文索引、媒体索引、朋友圈）在 MVP 阶段不解密，省掉大量时间。
* **解密产物用完即删**。明文只存在于临时目录里，进程退出就没了，
  不给"忘了删"留机会。
* **任何单库失败都不中断整条流水线**。微信在写库时快照可能不一致，
  跳过重试即可，最后汇总报告里列出失败的库。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from . import crypto, schema
from .ingest import Ingestor
from .keyring import KeyExtractor, KeyStore, KeyError_
from .locate import Account

# 需要解密的库（相对 db_storage 的路径前缀）
WANTED = (
    "contact/contact.db",
    "session/session.db",
)
MESSAGE_DIR = "message/"


@dataclass
class SyncReport:
    ok: bool = False
    account: str = ""
    archive: str = ""
    keys_total: int = 0
    keys_found: int = 0
    dbs_done: int = 0
    dbs_failed: list[str] = field(default_factory=list)
    contacts: int = 0
    conversations: int = 0
    messages: int = 0
    elapsed: float = 0.0
    error: str = ""
    events: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "account": self.account, "archive": self.archive,
            "keys_total": self.keys_total, "keys_found": self.keys_found,
            "dbs_done": self.dbs_done, "dbs_failed": self.dbs_failed,
            "contacts": self.contacts, "conversations": self.conversations,
            "messages": self.messages, "elapsed": round(self.elapsed, 1),
            "error": self.error,
        }


class Emitter:
    """把进度事件同时写进报告和回调。"""

    def __init__(self, report: SyncReport, callback=None):
        self.report = report
        self.callback = callback

    def __call__(self, kind: str, **payload):
        event = {"kind": kind, "ts": time.time(), **payload}
        self.report.events.append(event)
        if self.callback:
            try:
                self.callback(event)
            except Exception:
                pass


def _wanted(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    if rel in WANTED:
        return True
    if not rel.startswith(MESSAGE_DIR):
        return False
    name = os.path.basename(rel)
    if not name.startswith("message_") or name == "message_resource.db":
        return False
    if name.endswith("_fts.db") or name.endswith("_resource.db"):
        return False
    return name.endswith(".db")


def sync(account: Account, archive_path: str, key_file: str,
         workdir: str | None = None, emit=None,
         reprobe_keys: bool = False) -> SyncReport:
    """把一个账号的数据同步进归档库。"""
    started = time.time()
    report = SyncReport(account=account.wxid, archive=str(archive_path))
    out = Emitter(report, emit)

    out("stage", key="prepare", title="准备归档库")
    con = schema.connect(archive_path)
    tokenizer = schema.init(con)
    # 批量导入期间放松落盘，最后统一同步；崩溃只会丢本次导入，重跑即可补回
    con.execute("PRAGMA synchronous = OFF")
    out("log", text="归档库就绪，全文分词方案：%s" % tokenizer)

    ingestor = Ingestor(con, account.wxid, log=lambda m: out("log", text=m))
    ingestor.ensure_account(str(account.db_storage))
    ingestor._refresh_conv_cache()

    temp_root = None
    try:
        # ---------- 取钥 ----------
        out("stage", key="keys", title="读取数据库密钥")
        store = KeyStore(key_file)
        cached = {} if reprobe_keys else store.for_storage(str(account.db_storage))
        if cached:
            out("log", text="载入上次保存的 %d 把密钥，先验证是否仍有效" % len(cached))

        extractor = KeyExtractor(str(account.db_storage), log=lambda m: out("log", text=m))
        keys = extractor.extract(cached)
        found, total = extractor.coverage()      # (命中库数, 库总数)
        report.keys_found, report.keys_total = found, total
        out("stage", key="keys_done", title="密钥就绪",
            detail="命中 %d/%d 个库" % (found, total))
        if not keys:
            report.error = "未能获取任何数据库密钥"
            for stat in extractor.stats:
                report.error += "\nPID %d：%s" % (stat.pid, stat.explain())
            return report

        store.save(str(account.db_storage), account.wxid, extractor.result())

        # ---------- 解密 + 入库 ----------
        temp_root = tempfile.mkdtemp(prefix="wxarc_", dir=workdir)
        targets = [db for db in extractor.databases if _wanted(db["rel"])]
        order = {"contact/contact.db": 0, "session/session.db": 1}
        targets.sort(key=lambda d: (order.get(d["rel"], 2), d["rel"]))
        out("stage", key="decrypt", title="解密并入库", total=len(targets),
            detail="共 %d 个库待解密" % len(targets))

        for index, db in enumerate(targets, 1):
            rel = db["rel"]
            out("progress", current=index, total=len(targets), text=rel)
            try:
                key = extractor.keys.get(db["salt"])
                if not key:
                    report.dbs_failed.append("%s（无密钥）" % rel)
                    out("log", text="跳过 %s：没有对应密钥" % rel)
                    continue
                snap = crypto.take_snapshot(db["path"], temp_root)
                plain = os.path.join(temp_root, "plain_" + os.path.basename(rel))
                result = crypto.decrypt_database(snap, plain, key)
                report.dbs_done += 1
                out("log", text="%s  页 %d / WAL %d 帧" %
                    (rel, result.pages, result.wal_frames))

                if rel == "contact/contact.db":
                    report.contacts = ingestor.load_contacts(plain)
                    ingestor.load_group_members(plain)
                    out("count", contacts=report.contacts)
                elif rel == "session/session.db":
                    report.conversations = ingestor.load_sessions(plain)
                    out("count", conversations=report.conversations)
                else:
                    stats = ingestor.load_messages(
                        plain,
                        progress=lambda c, t, name: out(
                            "subprogress", current=c, total=t, text=name))
                    report.messages += stats.messages
                    out("count", messages=report.messages)

                for path in (snap, snap + "-wal", snap + "-shm", plain):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            except Exception as exc:
                report.dbs_failed.append("%s（%s）" % (rel, exc))
                out("log", text="失败 %s：%s" % (rel, exc))
                if os.environ.get("WXARC_DEBUG"):
                    out("log", text=traceback.format_exc()[-800:])

        con.commit()
        summary = schema.stats(con)
        report.messages = summary["messages"] or report.messages
        report.ok = report.dbs_done > 0

        out("stage", key="index", title="建立全文索引")
        con.execute("PRAGMA synchronous = NORMAL")
        indexed = schema.build_index(
            con, progress=lambda d, t: out("subprogress", current=d, total=t, text="索引"))
        out("log", text="新索引 %d 条消息" % indexed)

        con.execute(
            "INSERT INTO sync_log(started, finished, added, status, detail) VALUES(?,?,?,?,?)",
            (int(started), int(time.time()), report.messages,
             "ok" if report.ok else "partial",
             "%d 库成功 / %d 失败" % (report.dbs_done, len(report.dbs_failed))))
        con.commit()
        out("stage", key="done", title="同步完成", detail=json_summary(report))
    except KeyError_ as exc:
        report.error = str(exc)
        out("error", text=str(exc))
    except Exception as exc:
        report.error = "%s: %s" % (type(exc).__name__, exc)
        out("error", text=report.error)
        if os.environ.get("WXARC_DEBUG"):
            out("log", text=traceback.format_exc()[-1200:])
    finally:
        report.elapsed = time.time() - started
        con.close()
        if temp_root:
            shutil.rmtree(temp_root, ignore_errors=True)
    return report


def json_summary(report: SyncReport) -> str:
    return "联系人 %d / 会话 %d / 消息 %d / 用时 %.1fs" % (
        report.contacts, report.conversations, report.messages, report.elapsed)