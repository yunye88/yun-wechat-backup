# -*- coding: utf-8 -*-
"""命令行入口。界面版做的每件事，这里都能单独跑，便于排查问题。

    python -m wxarchive scan                 # 列出账号与数据目录
    python -m wxarchive keys                 # 只取密钥，看能否成功
    python -m wxarchive sync                 # 全流程同步
    python -m wxarchive sync --full          # 忽略缓存，强制重新取钥
    python -m wxarchive chats                # 列会话
    python -m wxarchive search 关键词         # 全文搜索
    python -m wxarchive show <会话> [条数]     # 看某个会话的消息
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from . import APP_NAME, __version__
from .core import crypto, schema
from .core.locate import find_storages, human_size, pick_account
from .core.sync import sync

DEFAULT_ROOT = Path(os.environ.get("WXARC_HOME") or Path.cwd() / "data")


def _paths(args) -> tuple[Path, Path]:
    root = Path(args.home) if args.home else DEFAULT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    return root / "archive.db", root / "keys.dat"


def _print_event(event: dict) -> None:
    kind = event.get("kind")
    if kind == "stage":
        title = event.get("title", "")
        detail = event.get("detail", "")
        print("\n▶ %s%s" % (title, ("  " + detail) if detail else ""))
    elif kind == "log":
        print("   " + event.get("text", ""))
    elif kind == "progress":
        cur, total = event.get("current", 0), event.get("total", 0)
        pct = int(cur * 100 / total) if total else 0
        print("   [%3d%%] %d/%d  %s" % (pct, cur, total, event.get("text", "")))
    elif kind == "count":
        bits = ["%s %d" % (k, v) for k, v in event.items() if k not in ("kind", "ts")]
        print("   合计：" + " / ".join(bits))
    elif kind == "error":
        print("   ✗ " + event.get("text", ""))


def cmd_scan(args) -> int:
    storages = find_storages(deep=not args.fast)
    if not storages:
        print("没有找到 xwechat_files 目录。请确认微信 4.x 已安装并登录过。")
        return 1
    for storage in storages:
        print("\n数据目录：%s" % storage.root)
        for acc in storage.accounts:
            print("  账号 %-24s 库 %2d 个 / %8s  媒体 %s" % (
                acc.wxid, acc.db_count, human_size(acc.db_bytes),
                human_size(acc.media_bytes) if acc.media_bytes else "未统计"))
    return 0


def _pick(args):
    storages = find_storages(deep=True)
    accounts = [a for s in storages for a in s.accounts if a.ready]
    if not accounts:
        print("没有可用账号。请先启动微信。")
        return None
    if args.account:
        for acc in accounts:
            if acc.wxid == args.account:
                return acc
        print("没有找到账号 %s" % args.account)
        return None
    return pick_account(accounts)


def cmd_keys(args) -> int:
    from .core.keyring import KeyExtractor
    acc = _pick(args)
    if not acc:
        return 1
    print("账号：%s\n目录：%s" % (acc.wxid, acc.db_storage))
    started = time.time()
    extractor = KeyExtractor(str(acc.db_storage), log=lambda m: print("  " + m))
    try:
        extractor.extract()
    except Exception as exc:
        print("失败：%s" % exc)
        for stat in extractor.stats:
            print("  PID %d（%d MB）：%s" % (stat.pid, stat.mem_mb, stat.explain()))
        return 2
    found, total = extractor.coverage()
    print("\n密钥 %d/%d，用时 %.1fs" % (found, total, time.time() - started))
    for stat in extractor.stats:
        print("  PID %d（%d MB）needle=%d 引用=%d 对象=%d 候选=%d 命中=%d  %s" % (
            stat.pid, stat.mem_mb, stat.needles, stat.references,
            stat.config_objects, stat.candidates, stat.hits, stat.explain()))
    return 0 if found else 2


def cmd_sync(args) -> int:
    acc = _pick(args)
    if not acc:
        return 1
    archive, keyfile = _paths(args)
    print("账号 %s → %s" % (acc.wxid, archive))
    report = sync(acc, str(archive), str(keyfile), emit=_print_event,
                  reprobe_keys=args.full)
    print("\n结果：%s" % ("成功" if report.ok else "未完成"))
    print("  密钥 %d/%d，解密 %d 个库" % (report.keys_found, report.keys_total, report.dbs_done))
    print("  联系人 %d / 会话 %d / 消息 %d" % (
        report.contacts, report.conversations, report.messages))
    if report.dbs_failed:
        print("  失败：%s" % ", ".join(report.dbs_failed))
    if report.error:
        print("  错误：%s" % report.error)
    return 0 if report.ok else 2


def cmd_chats(args) -> int:
    archive, _ = _paths(args)
    if not archive.exists():
        print("归档库不存在，先跑 sync")
        return 1
    con = schema.connect(archive)
    rows = con.execute(
        "SELECT c.id, c.username, c.display_name, c.kind, c.last_time, c.msg_count, "
        "c.last_summary FROM conversation c WHERE c.msg_count > 0 "
        "ORDER BY c.last_time DESC LIMIT ?", (args.limit,)).fetchall()
    print("%-4s %-22s %-16s %-6s %-16s %s" % ("id", "会话", "显示名", "类型", "最后时间", "消息数"))
    for row in rows:
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["last_time"])) if row["last_time"] else "-"
        name = (row["display_name"] or "")[:14]
        print("%-4d %-22s %-16s %-6s %-16s %d  %s" % (
            row["id"], row["username"][:20], name, row["kind"], ts,
            row["msg_count"], (row["last_summary"] or "")[:30]))
    print("\n共 %d 个有消息的会话" % len(rows))
    con.close()
    return 0


def cmd_search(args) -> int:
    archive, _ = _paths(args)
    con = schema.connect(archive)
    tokenizer = con.execute(
        "SELECT value FROM meta WHERE key='tokenizer'").fetchone()
    tokenizer = tokenizer[0] if tokenizer else "none"
    query = args.text
    started = time.time()
    try:
        if tokenizer == "trigram" and len(query) >= 3:
            rows = con.execute(
                "SELECT m.id, m.create_time, m.content, c.display_name, c.username "
                "FROM message_fts f JOIN message m ON m.id = f.rowid "
                "JOIN conversation c ON c.id = m.conversation_id "
                "WHERE message_fts MATCH ? ORDER BY m.create_time DESC LIMIT ?",
                ('"%s"' % query.replace('"', '""'), args.limit)).fetchall()
        else:
            rows = con.execute(
                "SELECT m.id, m.create_time, m.content, c.display_name, c.username "
                "FROM message m JOIN conversation c ON c.id = m.conversation_id "
                "WHERE m.content LIKE ? ORDER BY m.create_time DESC LIMIT ?",
                ("%" + query + "%", args.limit)).fetchall()
    except Exception as exc:
        print("搜索失败：%s" % exc)
        con.close()
        return 2
    elapsed = (time.time() - started) * 1000
    for row in rows:
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["create_time"]))
        print("%s  [%s]  %s" % (ts, row["display_name"] or row["username"],
                                (row["content"] or "").replace("\n", " ")[:70]))
    print("\n命中 %d 条，用时 %.0f ms" % (len(rows), elapsed))
    con.close()
    return 0


def cmd_show(args) -> int:
    archive, _ = _paths(args)
    con = schema.connect(archive)
    key = args.conversation
    conv = con.execute(
        "SELECT id, display_name, username FROM conversation "
        "WHERE id = ? OR username = ? OR display_name = ? ORDER BY msg_count DESC LIMIT 1",
        (int(key) if key.isdigit() else -1, key, key)).fetchone()
    if not conv:
        print("没有找到会话 %s" % key)
        con.close()
        return 1
    rows = con.execute(
        "SELECT create_time, sender, base_type, content FROM message "
        "WHERE conversation_id = ? ORDER BY create_time DESC LIMIT ?",
        (conv["id"], args.limit)).fetchall()
    print("会话：%s（%s），最近 %d 条\n" % (conv["display_name"], conv["username"], len(rows)))
    for row in reversed(rows):
        ts = time.strftime("%m-%d %H:%M", time.localtime(row["create_time"]))
        who = (row["sender"] or "")[-12:]
        text = (row["content"] or "").replace("\n", " ")
        print("%s %-12s %s" % (ts, who, text[:100]))
    con.close()
    return 0


def cmd_reindex(args) -> int:
    """只重建全文索引，不重新解密。"""
    archive, _ = _paths(args)
    if not archive.exists():
        print("归档库不存在，先跑 sync")
        return 1
    con = schema.connect(archive)
    con.execute("PRAGMA synchronous = OFF")
    print("丢弃旧索引…")
    schema.drop_index(con)
    schema.init(con)
    started = time.time()
    print("重建中…")

    def progress(done, total):
        pct = int(done * 100 / total) if total else 100
        print("\r   [%3d%%] %d/%d" % (pct, done, total), end="", flush=True)

    n = schema.build_index(con, progress=progress)
    con.execute("PRAGMA optimize")
    con.commit()
    con.close()
    print("\n完成：索引 %d 条，用时 %.1fs，库 %s" % (
        n, time.time() - started, human_size(archive.stat().st_size)))
    return 0


def cmd_backup(args) -> int:
    """给计划任务用的静默增量同步：少输出、失败也要留下原因。"""
    acc = _pick(args)
    if not acc:
        print("[%s] 没有可用账号（微信可能没在运行）" % _stamp())
        return 1
    archive, keyfile = _paths(args)
    print("[%s] 开始同步 %s" % (_stamp(), acc.wxid))
    try:
        report = sync(acc, str(archive), str(keyfile), emit=None,
                      reprobe_keys=False)
    except Exception as exc:
        print("[%s] 同步异常：%s: %s" % (_stamp(), type(exc).__name__, exc))
        return 2
    print("[%s] %s 消息 %d / 会话 %d / 联系人 %d 用时 %.1fs%s" % (
        _stamp(), "完成" if report.ok else "未完成",
        report.messages, report.conversations, report.contacts, report.elapsed,
        ("  错误：" + report.error) if report.error else ""))
    return 0 if report.ok else 2


def cmd_schedule(args) -> int:
    from .core import schedule as sched

    root = Path(args.home) if args.home else DEFAULT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    if args.off:
        res = sched.remove()
        print("已关闭定时备份" if res.get("ok") else "关闭失败：%s" % res.get("error"))
        return 0 if res.get("ok") else 2
    if args.status:
        info = sched.query(root)
        print("任务名：%s" % info.get("task_name"))
        print("状态：%s" % ("已启用" if info.get("enabled") else "未启用"))
        for key, label in (("interval_hours", "间隔(小时)"), ("next_run", "下次运行"),
                           ("last_run", "上次运行"), ("last_result", "上次结果")):
            if info.get(key):
                print("%s：%s" % (label, info[key]))
        if info.get("log"):
            print("\n最近日志：\n" + info["log"])
        return 0
    res = sched.create(root, args.interval or 6)
    if res.get("ok"):
        print("已启用定时备份：每 %d 小时一次" % (args.interval or 6))
        print("下次运行：%s" % res.get("next_run", "—"))
        print("脚本：%s" % res.get("bat", ""))
        return 0
    print("创建失败：%s" % res.get("error"))
    return 2


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wxarchive", description="%s %s" % (APP_NAME, __version__))
    p.add_argument("--home", help="数据目录（默认 ./data）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="列出微信账号与数据目录")
    s.add_argument("--fast", action="store_true", help="只扫已知位置")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("keys", help="只取密钥并报告诊断信息")
    s.add_argument("--account")
    s.set_defaults(func=cmd_keys)

    s = sub.add_parser("sync", help="完整同步")
    s.add_argument("--account")
    s.add_argument("--full", action="store_true", help="忽略缓存密钥，强制重扫内存")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("chats", help="列会话")
    s.add_argument("--limit", type=int, default=40)
    s.set_defaults(func=cmd_chats)

    s = sub.add_parser("reindex", help="只重建全文索引")
    s.set_defaults(func=cmd_reindex)

    s = sub.add_parser("search", help="全文搜索")
    s.add_argument("text")
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("show", help="查看某会话消息")
    s.add_argument("conversation")
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("backup", help="静默增量同步（供计划任务调用）")
    s.add_argument("--account")
    s.set_defaults(func=cmd_backup)

    s = sub.add_parser("schedule", help="配置定时备份（Windows 计划任务）")
    s.add_argument("--interval", type=int, default=6, help="每 N 小时，默认 6")
    s.add_argument("--off", action="store_true", help="关闭定时备份")
    s.add_argument("--status", action="store_true", help="只看当前状态")
    s.set_defaults(func=cmd_schedule)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n已中断")
        return 130


if __name__ == "__main__":
    sys.exit(main())