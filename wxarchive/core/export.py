# -*- coding: utf-8 -*-
"""导出：把归档库里的消息写成可读的明文文件，可选 AES-256 加密。

四种明文格式：
    csv   Excel / WPS / Numbers 直接打开（写 UTF-8 BOM，中文不乱码）
    html  单文件，带样式，双击就能看，也适合打印存档
    txt   纯文本，适合 grep、粘贴进任何编辑器
    json  结构化，适合二次处理或导入别的系统

加密：用 pyzipper 写 AES-256 的 zip。Python 标准库 zipfile 只能写传统的
ZipCrypto，那种加密有已知的明文攻击，不适合放聊天记录。

设计取向是「流式」：58 万条消息几百万字，一次性读进内存会撑爆，所以所有
写盘都走生成器 + 逐行写，内存占用和消息总数无关。
"""
from __future__ import annotations

import csv
import hashlib
import html
import json
import os
import re
import sqlite3
import time
from pathlib import Path

from . import media
from .content import kind_of

APP_NAME = "云微信备份"

# 非文本消息在导出文件里显示成什么样
KIND_LABEL = {
    "text": "文字", "image": "图片", "voice": "语音", "video": "视频",
    "file": "文件", "link": "链接", "forward": "合并转发", "quote": "引用",
    "sticker": "表情", "location": "位置", "card": "名片", "voip": "通话",
    "transfer": "转账", "redpacket": "红包", "miniapp": "小程序",
    "system": "系统消息", "friend_request": "好友申请", "app": "应用消息",
    "other": "消息",
}
KIND_SHORT = {
    "image": "[图片]", "voice": "[语音]", "video": "[视频]", "file": "[文件]",
    "link": "[链接]", "forward": "[合并转发]", "quote": "[引用]",
    "sticker": "[表情]", "location": "[位置]", "card": "[名片]",
    "voip": "[通话]", "transfer": "[转账]", "redpacket": "[红包]",
    "miniapp": "[小程序]", "app": "[应用消息]", "other": "[消息]",
}
CONV_KIND = {"group": "群聊", "official": "公众号", "system": "系统", "friend": "好友"}


# ---------------------------------------------------------------- 小工具
def _fmt_time(ts) -> str:
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
    except (ValueError, OSError):
        return ""


def _sanitize(name: str, limit: int = 40) -> str:
    """文件名里不能有 \\ / : * ? \" < > | 和换行，另外结尾的点和空格也要去掉。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or "").strip())
    name = name.strip(" .")
    return (name or "未命名")[:limit]


_LINK_TAG = re.compile(r"<_{0,2}wc_custom_link_{0,2}\b([^>]*)>(.*?)</_{0,2}wc_custom_link_{0,2}>",
                       re.S | re.I)
_HREF_ATTR = re.compile(r'href\s*=\s*"([^"]*)"', re.I)
_ANY_TAG = re.compile(r"</?[_A-Za-z][^<>]{0,400}/?>")


def _xml_text(text: str) -> str:
    """把微信 content 里的内部标签转成人话，避免导出后看见一堆尖括号。

    <wc_custom_link href="URL">查看服务须知</wc_custom_link>
      -> 查看服务须知（URL）
    其余标签直接抹掉。
    """
    s = str(text or "")
    if "<" not in s and "&lt;" not in s:
        return s
    # 微信有些系统消息里标签本身是转义过的，先还原成尖括号再处理
    s = (s.replace("&lt;", "<").replace("&gt;", ">")
          .replace("&quot;", '"').replace("&apos;", "'"))

    def _repl(m):
        href = _HREF_ATTR.search(m.group(1))
        label = _ANY_TAG.sub("", m.group(2)).strip()
        if href:
            url = href.group(1).strip()
            return "%s（%s）" % (label, url) if label else url
        return label

    s = _LINK_TAG.sub(_repl, s)
    s = _ANY_TAG.sub(" ", s)
    return s.replace("&amp;", "&")


def _squash(text: str, limit: int = 0) -> str:
    """把多行文本压成一行，用于表格和标题。"""
    text = re.sub(r"\s+", " ", _xml_text(text)).strip()
    if limit and len(text) > limit:
        text = text[:limit] + "…"
    return text


def _desc(base: int, sub: int, content: str, fts_text: str) -> tuple[str, str]:
    """返回 (消息类型名, 可读正文)。

    文本消息直接用正文；其余消息的 content 是 XML 或二进制，只输出占位符
    加上索引里那点人话（文件名、链接标题之类），避免把一堆尖括号灌进表格。
    """
    local_type = (sub << 32) | base
    kind = kind_of(local_type)
    if kind == "text" or base == 1:
        body = content or fts_text or ""
        return "文字", body
    label = KIND_SHORT.get(kind, "[%s]" % KIND_LABEL.get(kind, "消息"))
    extra = _squash(fts_text or "", 300)
    if extra:
        return KIND_LABEL.get(kind, "消息"), "%s %s" % (label, extra)
    return KIND_LABEL.get(kind, "消息"), label


# ---------------------------------------------------------------- 取数
def _load_context(con: sqlite3.Connection):
    acc = con.execute(
        "SELECT wxid, display_name FROM account LIMIT 1").fetchone()
    convs = {}
    for row in con.execute(
            "SELECT id, username, display_name, kind, msg_count, last_time "
            "FROM conversation"):
        convs[row["id"]] = dict(row)
    names = {}
    for row in con.execute(
            "SELECT username, display_name, remark, nickname FROM contact"):
        names[row["username"]] = (
            row["display_name"] or row["remark"] or row["nickname"] or "")
    return (dict(acc) if acc else {}), convs, names


# 数据类型的 SQL 片段。界面上的勾选项直接翻成 WHERE 条件，
# 而不是把几十万行读进 Python 再过滤——快照库有 ix_msg_time 可用。
GROUP_SQL = {
    "text": "(base_type = 1 OR (base_type = 49 AND sub_type = 57))",
    "image": "(base_type = 3)",
    "file": "(base_type = 49 AND sub_type = 6)",
    "link": "(base_type = 49 AND sub_type = 5)",
    "av": "(base_type IN (34, 43))",
    "sticker": "(base_type = 47 OR (base_type = 49 AND sub_type = 8))",
}
GROUP_LABEL = {
    "text": "文字", "image": "图片", "file": "文件", "link": "链接",
    "av": "语音视频", "sticker": "表情", "other": "其他",
}
GROUP_ORDER = ("text", "image", "file", "link", "av", "sticker", "other")

_OTHER_SQL = "NOT (%s)" % " OR ".join(GROUP_SQL[k] for k in GROUP_SQL)


def group_of(base_type: int, sub_type: int) -> str:
    """单条消息 → 类型组。必须和上面的 GROUP_SQL 保持一个字不差的对齐。"""
    b, s = int(base_type or 0), int(sub_type or 0)
    if b == 1 or (b == 49 and s == 57):
        return "text"
    if b == 3:
        return "image"
    if b == 49 and s == 6:
        return "file"
    if b == 49 and s == 5:
        return "link"
    if b in (34, 43):
        return "av"
    if b == 47 or (b == 49 and s == 8):
        return "sticker"
    return "other"


def kinds_clause(kinds) -> str:
    """勾选的类型组 → SQL 条件。未勾选或全选都返回空串（=不限）。"""
    if not kinds:
        return ""
    picked = [k for k in kinds if k in GROUP_SQL or k == "other"]
    if not picked or len(set(picked)) >= len(GROUP_SQL) + 1:
        return ""
    parts = [_OTHER_SQL if k == "other" else GROUP_SQL[k] for k in picked]
    return "(" + " OR ".join(parts) + ")"


def _where(flt) -> tuple[str, list]:
    """把过滤条件翻成 (SQL 片段, 参数)。flt 支持 since / until / kinds。"""
    if not flt:
        return "", []
    sql, args = "", []
    since = int(flt.get("since") or 0)
    until = int(flt.get("until") or 0)
    if since:
        sql += " AND create_time >= ?"
        args.append(since)
    if until:
        sql += " AND create_time <= ?"
        args.append(until)
    clause = kinds_clause(flt.get("kinds"))
    if clause:
        sql += " AND " + clause
    return sql, args


def _iter_messages(con: sqlite3.Connection, conv_id: int, flt=None):
    """按时间正序取一个会话的消息（走 ix_msg_time，不会全表排序）。"""
    where, args = _where(flt)
    cursor = con.execute(
        "SELECT create_time, sender, base_type, sub_type, content, fts_text "
        "FROM message WHERE conversation_id = ?" + where + " ORDER BY create_time",
        [conv_id] + args)
    for row in cursor:
        yield row


def count_messages(con: sqlite3.Connection, conv_ids=None, flt=None) -> int:
    """按同一套过滤条件数一共多少条，用于进度条分母。"""
    where, args = _where(flt)
    sql = "SELECT COUNT(*) FROM message WHERE 1 = 1" + where
    params = list(args)
    if conv_ids:
        sql += " AND conversation_id IN (%s)" % ",".join("?" * len(conv_ids))
        params += [int(c) for c in conv_ids]
    try:
        row = con.execute(sql, params).fetchone()
        return int(row[0] if row else 0)
    except sqlite3.Error:
        return 0


def _shape(row, names: dict, self_wxid: str) -> dict:
    sender = row["sender"] or ""
    is_self = bool(self_wxid and sender and
                   (sender == self_wxid or sender.startswith(self_wxid)))
    kind_name, body = _desc(row["base_type"], row["sub_type"],
                            row["content"], row["fts_text"])
    return {
        "time": row["create_time"],
        "time_text": _fmt_time(row["create_time"]),
        "sender": sender,
        "sender_name": "我" if is_self else (names.get(sender) or sender or "未知"),
        "is_self": is_self,
        "kind_name": kind_name,
        "text": body,
    }


# ---------------------------------------------------------------- 写 CSV
def _write_csv(path: Path, conv_ids: list[int], con, convs, names, self_wxid, emit,
               flt=None):
    total = count_messages(con, conv_ids, flt) or sum(
        convs.get(c, {}).get("msg_count") or 0 for c in conv_ids)
    done = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(["会话", "会话类型", "时间", "发送者", "方向", "消息类型", "内容"])
        for cid in conv_ids:
            meta = convs.get(cid) or {}
            conv_name = meta.get("display_name") or meta.get("username") or str(cid)
            conv_kind = CONV_KIND.get(meta.get("kind"), "会话")
            for row in _iter_messages(con, cid, flt):
                m = _shape(row, names, self_wxid)
                writer.writerow([conv_name, conv_kind, m["time_text"],
                                 m["sender_name"], "我" if m["is_self"] else "对方",
                                 m["kind_name"], m["text"]])
                done += 1
                if emit and done % 2000 == 0:
                    emit(done, total)
    return done


# ---------------------------------------------------------------- 写 HTML
_HTML_HEAD = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
  * { box-sizing: border-box; }
  html { -webkit-text-size-adjust: 100%; }
  body {
    margin: 0; background: #f5f5f5; color: #191919;
    font: 15px/1.6 "Microsoft YaHei", "PingFang SC", -apple-system,
          BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
  }
  /* ---------- 顶栏 ---------- */
  .topbar {
    position: sticky; top: 0; z-index: 20;
    background: rgba(245,245,245,.94);
    -webkit-backdrop-filter: blur(14px); backdrop-filter: blur(14px);
    border-bottom: 1px solid #e4e4e4;
    padding: 13px 20px 12px;
  }
  .topbar h1 { margin: 0 0 3px; font-size: 17px; font-weight: 600; letter-spacing: -.01em; }
  .topbar .meta { font-size: 12px; color: #8c8c8c; }
  .topbar .meta b { color: #4a4a4a; font-weight: 500; }

  .wrap { max-width: 840px; margin: 0 auto; padding: 6px 0 90px; }

  .convhead {
    display: flex; align-items: baseline; gap: 10px;
    padding: 26px 20px 8px;
  }
  .convhead b { font-size: 15px; font-weight: 600; }
  .convhead span { font-size: 12px; color: #9a9a9a; }

  /* ---------- 日期 / 时间分隔 ---------- */
  .day { text-align: center; margin: 26px 0 12px; }
  .day span {
    display: inline-block; background: #d8d8d8; color: #fff;
    font-size: 12px; line-height: 1; padding: 5px 9px; border-radius: 4px;
  }
  .time { text-align: center; margin: 16px 0 10px; }
  .time span { font-size: 12px; color: #b4b4b4; }

  /* ---------- 消息行 ---------- */
  .msg {
    display: flex; gap: 10px; padding: 4px 20px;
    align-items: flex-start;
  }
  .msg.me { flex-direction: row-reverse; }
  .msg.cont { padding-top: 1px; }

  .ava {
    flex: 0 0 38px; width: 38px; height: 38px; border-radius: 5px;
    display: flex; align-items: center; justify-content: center;
    color: #fff; font-size: 16px; font-weight: 600; line-height: 1;
    user-select: none; overflow: hidden;
  }
  .msg.cont .ava { visibility: hidden; }

  .col { max-width: min(74%, 560px); display: flex; flex-direction: column; }
  .msg.me .col { align-items: flex-end; }

  .nick { font-size: 12px; color: #8f8f8f; margin: 1px 0 4px 2px; }
  .msg.cont .nick { visibility: hidden; height: 0; margin: 0; overflow: hidden; }

  .bubble {
    position: relative; background: #fff; border-radius: 6px;
    padding: 8px 12px; font-size: 15px; line-height: 1.58;
    white-space: pre-wrap; word-break: break-word;
    box-shadow: 0 1px 2px rgba(0,0,0,.045);
  }
  .bubble::before {
    content: ""; position: absolute; top: 11px; left: -4px;
    width: 9px; height: 9px; background: inherit;
    transform: rotate(45deg); border-radius: 2px;
  }
  .msg.me .bubble { background: #95ec69; }
  .msg.me .bubble::before { left: auto; right: -4px; }
  .msg.cont .bubble::before { display: none; }

  /* ---------- 系统提示 ---------- */
  .sys { text-align: center; margin: 14px 20px; }
  .sys span {
    display: inline-block; background: #e3e3e3; color: #8f8f8f;
    font-size: 12px; padding: 4px 10px; border-radius: 4px;
  }

  /* ---------- 图片 / 视频 ---------- */
  .photo { line-height: 0; }
  .photo img {
    max-width: 260px; height: auto; border-radius: 6px; display: block;
    box-shadow: 0 1px 3px rgba(0,0,0,.12); cursor: zoom-in;
  }
  .photo img:active { transform: scale(.99); }
  .imgcard, .vidcard {
    position: relative; background: #e6e6e6; border-radius: 6px;
    display: flex; align-items: center; justify-content: center;
    flex-direction: column; gap: 6px; color: #a2a2a2;
    font-size: 12px; overflow: hidden;
    box-shadow: 0 1px 2px rgba(0,0,0,.05);
  }
  .imgcard svg, .vidcard svg { width: 30px; height: 30px; opacity: .75; }
  .vidcard .dur {
    position: absolute; right: 6px; bottom: 6px;
    background: rgba(0,0,0,.45); color: #fff; font-size: 11px;
    padding: 1px 5px; border-radius: 3px;
  }
  .playbtn {
    position: absolute; width: 44px; height: 44px; border-radius: 50%;
    background: rgba(0,0,0,.35); display: flex;
    align-items: center; justify-content: center;
  }
  .playbtn svg { width: 20px; height: 20px; opacity: 1; color: #fff; }

  /* ---------- 语音 ---------- */
  .bubble.voice {
    display: flex; align-items: center; gap: 8px;
    min-width: 84px; padding: 9px 12px;
  }
  .bubble.voice svg { width: 17px; height: 17px; color: #5b5b5b; flex: none; }
  .msg.me .bubble.voice svg { transform: scaleX(-1); }
  .bubble.voice i { font-style: normal; font-size: 13px; color: inherit; opacity: .62; }
  .bubble.voip { display: flex; align-items: center; gap: 8px; }
  .bubble.voip svg { width: 18px; height: 18px; color: #5b5b5b; flex: none; }
  .bubble.voip span { font-size: 14px; }

  /* ---------- 文件 / 链接 / 卡片 ---------- */
  .card {
    background: #fff; border-radius: 6px; padding: 12px 13px;
    width: 268px; max-width: 100%;
    box-shadow: 0 1px 2px rgba(0,0,0,.05);
    display: flex; gap: 11px; align-items: flex-start;
  }
  .msg.me .card { background: #fff; }
  .ficon {
    flex: 0 0 38px; width: 38px; height: 46px; border-radius: 3px;
    background: #eef1f6; color: #4a6fa5; display: flex;
    align-items: center; justify-content: center;
    font-size: 9px; font-weight: 700; letter-spacing: -.02em;
  }
  .fmeta { min-width: 0; }
  .fname {
    font-size: 14px; line-height: 1.35; margin-bottom: 3px;
    overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2;
    -webkit-box-orient: vertical; word-break: break-all;
  }
  .fsize { font-size: 12px; color: #a0a0a0; }

  .linkcard {
    background: #fff; border-radius: 6px; width: 288px; max-width: 100%;
    padding: 12px 13px; box-shadow: 0 1px 2px rgba(0,0,0,.05);
  }
  .linkcard .lt { font-size: 14px; line-height: 1.4; margin-bottom: 5px; }
  .linkcard .ld {
    font-size: 12px; color: #9a9a9a; line-height: 1.45;
    margin-bottom: 8px; overflow: hidden; display: -webkit-box;
    -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  }
  .linkcard .ls {
    font-size: 11px; color: #b0b0b0; padding-top: 7px;
    border-top: 1px solid #f0f0f0;
  }

  .minicard {
    background: #fff; border-radius: 6px; width: 232px; max-width: 100%;
    padding: 11px 12px; box-shadow: 0 1px 2px rgba(0,0,0,.05);
    display: flex; gap: 10px; align-items: center;
  }
  .minicard .mt { font-size: 13px; line-height: 1.35; }
  .minicard .ms { font-size: 11px; color: #a0a0a0; margin-top: 2px; }
  .minicard .mico {
    flex: 0 0 34px; width: 34px; height: 34px; border-radius: 7px;
    background: #f2f2f4; display: flex; align-items: center;
    justify-content: center; color: #8e8e93;
  }
  .minicard .mico svg { width: 19px; height: 19px; }

  /* 红包 / 转账 */
  .paycard {
    width: 232px; max-width: 100%; border-radius: 6px; overflow: hidden;
    background: #fff; box-shadow: 0 1px 2px rgba(0,0,0,.05);
  }
  .paycard .phead {
    padding: 14px 13px 12px; display: flex; gap: 11px; align-items: center;
  }
  .paycard .pico {
    flex: 0 0 34px; width: 34px; height: 34px; border-radius: 7px;
    display: flex; align-items: center; justify-content: center;
    color: #fff; font-size: 17px;
  }
  .paycard .pico.rp { background: #e2503e; }
  .paycard .pico.tf { background: #f0a02a; }
  .paycard .ptxt { min-width: 0; }
  .paycard .p1 { font-size: 14px; }
  .paycard .p2 { font-size: 11px; color: #a0a0a0; margin-top: 2px; }
  .paycard .pfoot {
    border-top: 1px solid #f2f2f2; padding: 8px 13px;
    font-size: 11px; color: #b0b0b0;
  }

  /* 表情 */
  .sticker {
    width: 100px; height: 100px; border-radius: 6px; background: #ececec;
    display: flex; align-items: center; justify-content: center;
    color: #a8a8a8; font-size: 12px; flex-direction: column; gap: 4px;
  }
  .sticker svg { width: 28px; height: 28px; }

  /* 引用 */
  .quote { font-size: 14px; }
  .quote .qbox {
    background: rgba(0,0,0,.045); border-radius: 4px;
    padding: 7px 9px; margin-bottom: 6px; font-size: 13px; color: #6e6e6e;
  }
  .msg.me .quote .qbox { background: rgba(0,0,0,.05); }

  /* 转发 */
  .fwd { font-size: 14px; }
  .fwd .ft { margin-bottom: 5px; }
  .fwd .fl { font-size: 12px; color: #8f8f8f; padding-top: 6px; border-top: 1px solid #eee; }

  /* 位置 */
  .loc { font-size: 14px; }
  .loc .la { font-size: 12px; color: #8f8f8f; margin-top: 4px; }

  .placeholder { color: #9a9a9a; font-size: 14px; }

  footer {
    margin: 40px 20px 0; padding-top: 16px; border-top: 1px solid #e2e2e2;
    text-align: center; font-size: 12px; color: #a8a8a8;
  }

  /* 大文件渲染优化：只用 paint containment，避免高度估算造成空隙 */
  .msg, .day, .time, .sys { contain: paint; }

  /* ---------- 深色 ---------- */
  @media (prefers-color-scheme: dark) {
    body { background: #111; color: #e6e6e6; }
    .topbar { background: rgba(17,17,17,.94); border-bottom-color: #262626; }
    .topbar .meta { color: #7d7d7d; }
    .topbar .meta b { color: #b9b9b9; }
    .convhead span, .time span, .nick { color: #6e6e6e; }
    .day span { background: #2f2f2f; color: #b9b9b9; }
    .sys span { background: #232323; color: #8a8a8a; }
    .bubble { background: #2c2c2e; box-shadow: none; }
    .msg.me .bubble { background: #3eb575; color: #07240f; }
    .imgcard, .vidcard, .sticker { background: #232325; color: #6e6e6e; }
    .card, .linkcard, .minicard, .paycard { background: #1e1e20; box-shadow: none; }
    .msg.me .card { background: #1e1e20; }
    .linkcard .ls { border-top-color: #2a2a2c; }
    .paycard .pfoot { border-top-color: #2a2a2c; }
    .fname, .linkcard .lt { color: #e6e6e6; }
    .ficon { background: #26282c; color: #7f9dc4; }
    .minicard .mico { background: #26262a; color: #8a8a8e; }
    .quote .qbox { background: rgba(255,255,255,.07); color: #9d9d9d; }
    footer { border-top-color: #242424; color: #6e6e6e; }
  }

  @media print {
    body { background: #fff; }
    .topbar { position: static; background: #fff; }
    .msg, .day, .time, .sys { content-visibility: visible; }
    .ava { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
    .bubble, .msg.me .bubble { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  }
  @media (max-width: 560px) {
    .col { max-width: calc(100% - 96px); }
    .msg { padding: 4px 12px; }
    .card, .linkcard { width: 100%; }
  }
</style></head><body>
<div class="topbar">
  <h1>__TITLE__</h1>
  <div class="meta">账号 <b>__ACCOUNT__</b> · __NCONV__ 个会话 · __NMSG__ 条消息 · 导出于 <b>__STAMP__</b></div>
</div>
<div class="wrap">
"""



# ---------------------------------------------------------------- 写 HTML（微信风格）
_WD = "一二三四五六日"

_AVA_COLORS = ["#5b8def", "#7c6cf0", "#e0699b", "#e08a3c",
               "#3fa97a", "#3f9fb2", "#9a6fd6", "#c2673f"]

_ICON = {
    "image": '<path d="M4 5h16v14H4z" fill="none" stroke="currentColor" stroke-width="1.7"/>'
             '<circle cx="9" cy="10" r="1.7" fill="currentColor"/>'
             '<path d="M5 17l4.5-4.5 3 3L16 12l4 4" fill="none" stroke="currentColor" '
             'stroke-width="1.7" stroke-linejoin="round"/>',
    "video": '<path d="M5 6h14v12H5z" fill="none" stroke="currentColor" stroke-width="1.7"/>'
             '<path d="M10 9.5l5 2.5-5 2.5z" fill="currentColor"/>',
    "play": '<path d="M8 5.5l11 6.5-11 6.5z" fill="currentColor"/>',
    "mic": '<path d="M12 4a2.6 2.6 0 0 1 2.6 2.6v5a2.6 2.6 0 0 1-5.2 0v-5A2.6 2.6 0 0 1 12 4z" '
           'fill="currentColor"/><path d="M6.5 11.5a5.5 5.5 0 0 0 11 0" fill="none" '
           'stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>'
           '<path d="M12 17v3" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>',
    "sticker": '<circle cx="12" cy="12" r="8.2" fill="none" stroke="currentColor" stroke-width="1.6"/>'
               '<circle cx="9.2" cy="10.4" r="1" fill="currentColor"/>'
               '<circle cx="14.8" cy="10.4" r="1" fill="currentColor"/>'
               '<path d="M8.6 14.2a4 4 0 0 0 6.8 0" fill="none" stroke="currentColor" '
               'stroke-width="1.6" stroke-linecap="round"/>',
    "link": '<path d="M10.5 13.5l3-3" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>'
            '<path d="M9 15l-1 1a3.2 3.2 0 0 1-4.5-4.5l2.4-2.4A3.2 3.2 0 0 1 10.4 9" fill="none" '
            'stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>'
            '<path d="M15 9l1-1a3.2 3.2 0 0 1 4.5 4.5l-2.4 2.4A3.2 3.2 0 0 1 13.6 15" fill="none" '
            'stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>',
    "mini": '<rect x="4.5" y="4.5" width="15" height="15" rx="3.4" fill="none" '
            'stroke="currentColor" stroke-width="1.6"/>'
            '<path d="M8.5 12h7M12 8.5v7" stroke="currentColor" stroke-width="1.6" '
            'stroke-linecap="round"/>',
    "loc": '<path d="M12 21s6.4-6.1 6.4-10.4A6.4 6.4 0 0 0 5.6 10.6C5.6 14.9 12 21 12 21z" '
           'fill="none" stroke="currentColor" stroke-width="1.7"/>'
           '<circle cx="12" cy="10.4" r="2.3" fill="none" stroke="currentColor" stroke-width="1.7"/>',
    "forward": '<path d="M6 8.5h9.5M12.5 4.5l4 4-4 4" fill="none" stroke="currentColor" '
               'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>'
               '<path d="M18 15.5H8.5M11.5 19.5l-4-4 4-4" fill="none" stroke="currentColor" '
               'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>',
    "phone": '<path d="M6.3 4.8h3l1.4 3.5-2 1.4a10.5 10.5 0 0 0 5.6 5.6l1.4-2 3.5 1.4v3a1.7 1.7 0 0 1-1.9 1.7C10.6 18.7 5.3 13.4 4.6 6.7a1.7 1.7 0 0 1 1.7-1.9z" '
             'fill="currentColor"/>',
}

_MEDIA_LABEL = {
    "image": "图片", "video": "视频", "voice": "语音", "file": "文件",
    "link": "链接", "sticker": "表情", "location": "位置", "forward": "聊天记录",
    "miniapp": "小程序", "app": "应用消息", "voip": "通话", "card": "名片",
}


def _svg(key: str, cls: str = "") -> str:
    body = _ICON.get(key, "")
    if not body:
        return ""
    c = ' class="%s"' % cls if cls else ""
    return ('<svg%s viewBox="0 0 24 24" aria-hidden="true">%s</svg>' % (c, body))


def _attr(content: str, name: str) -> str:
    m = re.search(r'\b%s="([^"]*)"' % name, content or "")
    return m.group(1) if m else ""


def _tagtext(content: str, tag: str) -> str:
    m = re.search(r"<%s>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</%s>" % (tag, tag),
                  content or "", re.S)
    return (m.group(1).strip() if m else "")


def _day_label(ts: int) -> str:
    try:
        lt = time.localtime(int(ts))
    except (ValueError, OSError):
        return ""
    return "%d年%d月%d日 星期%s" % (lt.tm_year, lt.tm_mon, lt.tm_mday, _WD[lt.tm_wday])


def _ava_html(name: str) -> str:
    ch = (name or "?").strip()[:1] or "?"
    color = _AVA_COLORS[sum(ord(c) for c in (name or "x")) % len(_AVA_COLORS)]
    return '<div class="ava" style="background:%s">%s</div>' % (
        color, html.escape(ch.upper() if ch.isascii() else ch))


def _fit(w, h, maxw=210, maxh=280):
    try:
        w = int(w); h = int(h)
    except (TypeError, ValueError):
        return (180, 136)
    if w <= 0 or h <= 0:
        return (180, 136)
    r = min(maxw / w, maxh / h, 1.35)
    return (max(72, int(w * r)), max(56, int(h * r)))


def _dur_text(ms) -> str:
    try:
        s = int(ms) / 1000.0
    except (TypeError, ValueError):
        return ""
    if s <= 0:
        return ""
    if s < 60:
        return "%d\"" % round(s)
    return "%d'%02d\"" % (int(s // 60), int(s % 60))


_ATTACH_ROOT: dict[str, Path] = {}
_DIR_INDEX: dict[str, dict[int, list[Path]]] = {}
_IMG_DONE: dict[str, str] = {}


def _load_image_meta(archive: Path) -> tuple[bytes | None, int | None]:
    """读 data/image_key.json（或老 txt）：返回 (AES key, XOR key)。"""
    from . import imagekey

    home = Path(archive).parent
    info = imagekey.load_meta(home)
    if info:
        try:
            k = bytes.fromhex(info["aes_key"]) if len(info.get("aes_key", "")) == 32 \
                else str(info.get("aes_key", "")).encode("ascii", "ignore")
        except ValueError:
            k = str(info.get("aes_key", "")).encode("ascii", "ignore")
        xk = info.get("xor_key")
        return (k if len(k) == 16 else None), (int(xk) if isinstance(xk, int) else None)
    p = home / "image_key.txt"
    try:
        s = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None, None
    if len(s) == 16:
        return s.encode("ascii", "ignore"), None
    if len(s) == 32:
        try:
            return bytes.fromhex(s), None
        except ValueError:
            return None, None
    return None, None


def _load_image_key(archive: Path) -> bytes | None:
    """只要 AES key 时的简便入口。"""
    return _load_image_meta(archive)[0]


def _attach_root(wxid: str):
    """定位 <xwechat_files>/<账号>/msg/attach。找不到返回 None。

    机器上可能留着好几个账号目录（老号、备份号），所以优先按 wxid 前缀匹配，
    匹配不上就挑最近有写入的那个，别顺手拿字母序第一个（那是错的账号）。
    """
    ck = wxid or ""
    if ck in _ATTACH_ROOT:
        return _ATTACH_ROOT[ck] or None
    bases = [Path(drive) / "xwechat_files" for drive in ("C:", "D:", "E:", "F:")]
    bases.append(Path.home() / "Documents" / "xwechat_files")
    best = None
    for base in bases:
        if not base.is_dir():
            continue
        try:
            subs = list(base.iterdir())
        except OSError:
            continue
        for sub in subs:
            if not sub.is_dir() or sub.name in ("all_users", "Backup", "old_backup"):
                continue
            if wxid and not sub.name.startswith(wxid):
                continue
            att = sub / "msg" / "attach"
            if not att.is_dir():
                continue
            try:
                mt = att.stat().st_mtime
            except OSError:
                mt = 0
            if best is None or mt > best[0]:
                best = (mt, att)
    found = best[1] if best else None
    _ATTACH_ROOT[ck] = found if found else Path()
    return found


def _dir_index(conv_dir: Path) -> dict[int, list[Path]]:
    key = str(conv_dir)
    idx = _DIR_INDEX.get(key)
    if idx is not None:
        return idx
    idx = {}
    if conv_dir.is_dir():
        for month in conv_dir.iterdir():
            img = month / "Img"
            if not img.is_dir():
                continue
            try:
                for f in img.iterdir():
                    if f.suffix.lower() != ".dat":
                        continue
                    stem = f.stem
                    if stem.endswith("_t") or stem.endswith("_h"):
                        continue
                    try:
                        sz = f.stat().st_size
                    except OSError:
                        continue
                    idx.setdefault(sz, []).append(f)
            except OSError:
                continue
    _DIR_INDEX[key] = idx
    return idx


def locate_image(conv_username: str, content: str, wxid: str) -> list[Path]:
    """按图片消息 XML 在本地找 .dat，按可信度排好序返回。

    先按 md5 精确找 <md5>.dat（微信就是用 md5 命名文件），
    找不到再退回老办法：V2 容器比原图大 31 字节（15 头 + 1024 AES + 16 尾）。
    """
    if not conv_username:
        return []
    att = _attach_root(wxid)
    if not att:
        return []
    conv_dir = att / hashlib.md5(conv_username.encode()).hexdigest()
    cands: list[Path] = []

    m_md5 = re.search(r'\smd5="([0-9a-fA-F]{32})"', content or "")
    if m_md5:
        md5 = m_md5.group(1).lower()
        try:
            cands.extend(sorted(conv_dir.glob("*/Img/%s.dat" % md5), reverse=True))
        except OSError:
            pass

    m = re.search(r'\slength="(\d+)"', content or "")
    if m:
        L = int(m.group(1))
        idx = _dir_index(conv_dir)
        for f in idx.get(L + 31) or idx.get(L) or []:
            if f not in cands:
                cands.append(f)
    return cands


def _resolve_image(conv_username: str, content: str, assets: Path,
                   wxid: str, image_key: bytes | None,
                   xor_key: int | None = None) -> str:
    """把图片消息对应到本地 .dat，解密后写进 assets，返回相对路径。"""
    cands = locate_image(conv_username, content, wxid)
    if not cands:
        return ""
    assets.mkdir(parents=True, exist_ok=True)
    for f in cands:
        cached = _IMG_DONE.get(str(f))
        if cached is not None:
            if cached:
                return "assets/img/" + f.stem + cached
            continue
        r = media.decrypt_dat(f, image_key, media.thumb_of(f), xor_key)
        if not r:
            _IMG_DONE[str(f)] = ""
            continue
        data, ext = r
        out = assets / (f.stem + ext)
        try:
            out.write_bytes(data)
        except OSError:
            _IMG_DONE[str(f)] = ""
            continue
        _IMG_DONE[str(f)] = ext
        return "assets/img/" + f.stem + ext
    return ""


def _bubble_inner(kind: str, content: str, text: str, img_src: str = "") -> str:
    """按消息类型产出气泡内的 HTML。text 是可读摘要（含 [图片] 这类占位）。"""
    c = content or ""
    if kind == "image":
        w, h = _fit(_attr(c, "cdnthumbwidth"), _attr(c, "cdnthumbheight"))
        if img_src:
            return ('<div class="photo"><img src="%s" width="%d" height="%d" '
                    'loading="lazy" alt=""></div>') % (html.escape(img_src), w, h)
        return ('<div class="imgcard" style="width:%dpx;height:%dpx">%s'
                '<span>%s</span></div>') % (
                    w, h, _svg("image"),
                    html.escape(_squash(text.replace("[图片]", "").strip(), 40) or "图片"))

    if kind == "video":
        w, h = _fit(_attr(c, "cdnthumbwidth"), _attr(c, "cdnthumbheight"))
        dur = _dur_text(_attr(c, "playlength"))
        return ('<div class="vidcard" style="width:%dpx;height:%dpx">%s'
                '<div class="playbtn">%s</div>%s</div>') % (
                    w, h, _svg("video"), _svg("play"),
                    '<span class="dur">%s</span>' % html.escape(dur) if dur else "")

    if kind == "voice":
        dur = _dur_text(_attr(c, "voicelength") or _attr(c, "length"))
        secs = 0
        try:
            secs = int((_attr(c, "voicelength") or "0")) / 1000.0
        except ValueError:
            secs = 0
        wpx = int(min(200, max(84, 84 + secs * 4.2)))
        return ('<div class="bubble voice" style="width:%dpx">%s<i>%s</i></div>') % (
            wpx, _svg("mic"), html.escape(dur or "语音"))

    if kind == "sticker":
        return '<div class="sticker">%s<span>表情</span></div>' % _svg("sticker")

    if kind == "file":
        fname = _tagtext(c, "title") or _attr(c, "title") or "文件"
        size_raw = _attr(c, "totallen")
        size = _human(size_raw) if size_raw else ""
        ext = (os.path.splitext(fname)[1].lstrip(".") or "FILE").upper()[:4]
        return ('<div class="card"><div class="ficon">%s</div>'
                '<div class="fmeta"><div class="fname">%s</div>'
                '<div class="fsize">%s</div></div></div>') % (
                    html.escape(ext), html.escape(fname), html.escape(size))

    if kind == "link":
        title = _tagtext(c, "title")
        des = _tagtext(c, "des")
        url = _tagtext(c, "url")
        if not title and not url:
            return '<div class="placeholder">[链接] %s</div>' % html.escape(_squash(text, 160))
        return ('<div class="linkcard"><div class="lt">%s</div>%s'
                '<div class="ls">%s</div></div>') % (
                    html.escape(_squash(title or url, 120)),
                    '<div class="ld">%s</div>' % html.escape(_squash(des, 200)) if des else "",
                    html.escape(_squash(url, 120)))

    if kind == "miniapp":
        title = _tagtext(c, "title") or _squash(text, 60)
        src = _tagtext(c, "sourcedisplayname")
        return ('<div class="minicard"><div class="mico">%s</div>'
                '<div><div class="mt">%s</div><div class="ms">小程序%s</div></div></div>') % (
                    _svg("mini"), html.escape(title),
                    (" · " + html.escape(src)) if src else "")

    if kind == "redpacket":
        title = _tagtext(c, "sendertitle") or _tagtext(c, "receivertitle") or "红包"
        des = _tagtext(c, "des") or _tagtext(c, "receivertitle")
        return ('<div class="paycard"><div class="phead">'
                '<div class="pico rp">¥</div><div class="ptxt">'
                '<div class="p1">%s</div><div class="p2">%s</div></div></div>'
                '<div class="pfoot">微信红包</div></div>') % (
                    html.escape(title), html.escape(_squash(des, 60)))

    if kind == "transfer":
        memo = _tagtext(c, "pay_memo") or _tagtext(c, "feedesc") or "转账"
        amt = _tagtext(c, "feedesc")
        return ('<div class="paycard"><div class="phead">'
                '<div class="pico tf">¥</div><div class="ptxt">'
                '<div class="p1">%s</div><div class="p2">%s</div></div></div>'
                '<div class="pfoot">微信转账</div></div>') % (
                    html.escape(amt or memo), html.escape(_squash(memo, 60)))

    if kind == "location":
        name = _tagtext(c, "poiname") or _tagtext(c, "label")
        addr = _tagtext(c, "label") or _attr(c, "label")
        return ('<div class="bubble loc"><div>%s %s</div>%s</div>') % (
            _svg("loc"),
            html.escape(_squash(name, 60) or "位置"),
            '<div class="la">%s</div>' % html.escape(_squash(addr, 80)) if addr and addr != name else "")

    if kind == "forward":
        title = _tagtext(c, "title") or "聊天记录"
        desc = _tagtext(c, "des") or ""
        return ('<div class="bubble fwd"><div class="ft">%s</div>'
                '<div class="fl">%s</div></div>') % (
                    html.escape(_squash(title, 80)),
                    html.escape(_squash(desc, 120) or "查看转发内容"))

    if kind == "quote":
        ref = _tagtext(c, "refermsg")
        ref = re.sub(r"<[^>]+>", " ", ref)
        body = _tagtext(c, "title") or _squash(text, 400)
        return ('<div class="bubble quote">%s<div>%s</div></div>') % (
            '<div class="qbox">%s</div>' % html.escape(_squash(ref, 120)) if ref.strip() else "",
            html.escape(body))

    if kind == "voip":
        d = _squash(text.replace("[通话]", "").strip(), 40)
        return '<div class="bubble voip">%s<span>通话%s</span></div>' % (
            _svg("phone"), html.escape(" " + d if d and d != "—" else ""))

    # 兜底：应用消息、名片、其它类型统一走气泡，只有占位符时也留个壳
    body = _squash(text, 400) or "[消息]"
    return '<div class="bubble">%s</div>' % html.escape(body)


def _write_html(path: Path, title: str, conv_ids: list[int], con, convs, names,
                self_wxid, account: str, emit, image_key: bytes | None = None,
                flt=None, image_xor: int | None = None):
    total = count_messages(con, conv_ids, flt) or sum(
        convs.get(c, {}).get("msg_count") or 0 for c in conv_ids)
    stamp = _fmt_time(time.time())
    done = 0
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(_HTML_HEAD
                 .replace("__TITLE__", html.escape(title))
                 .replace("__ACCOUNT__", html.escape(account or "—"))
                 .replace("__NCONV__", str(len(conv_ids)))
                 .replace("__NMSG__", "{:,}".format(total))
                 .replace("__STAMP__", stamp))

        for cid in conv_ids:
            meta = convs.get(cid) or {}
            conv_name = meta.get("display_name") or meta.get("username") or str(cid)
            conv_kind = CONV_KIND.get(meta.get("kind"), "会话")
            is_group = (meta.get("kind") == "group")
            fh.write('<div class="convhead"><b>%s</b><span>%s · %s 条</span></div>\n'
                     % (html.escape(conv_name), conv_kind,
                        "{:,}".format(meta.get("msg_count") or 0)))

            prev_day = ""
            prev_time = 0
            prev_sender = None
            for row in _iter_messages(con, cid, flt):
                m = _shape(row, names, self_wxid)
                ts = m["time"] or 0
                local_type = ((row["sub_type"] or 0) << 32) | (row["base_type"] or 0)
                kind = kind_of(local_type)
                day = m["time_text"][:10]

                # 日期 / 时间分隔
                if day != prev_day:
                    fh.write('<div class="day"><span>%s</span></div>\n' % html.escape(_day_label(ts)))
                    prev_day = day
                    prev_time = 0
                    prev_sender = None
                elif ts - prev_time > 300:
                    fh.write('<div class="time"><span>%s</span></div>\n'
                             % html.escape(m["time_text"][11:16]))
                    prev_sender = None

                # 系统消息
                if kind == "system" or row["base_type"] in (10000, 10002):
                    fh.write('<div class="sys"><span>%s</span></div>\n'
                             % html.escape(_squash(m["text"], 300)))
                    prev_time = ts
                    prev_sender = None
                    done += 1
                    if emit and done % 2000 == 0:
                        emit(done, total)
                    continue

                cont = (m["sender"] == prev_sender and ts - prev_time <= 300)
                cls = "msg me" if m["is_self"] else "msg"
                if cont:
                    cls += " cont"

                raw = row["content"] or ""
                img_src = ""
                if kind == "image":
                    img_src = _resolve_image(meta.get("username") or "", raw,
                                             path.parent / (path.stem + "_assets") / "img",
                                             self_wxid, image_key, image_xor)
                    if img_src:
                        # 图片目录跟着本次导出走，多次导出互不覆盖
                        img_src = path.stem + "_assets/" + img_src.split("assets/", 1)[-1]
                if kind == "text" or (row["base_type"] == 1):
                    inner = '<div class="bubble">%s</div>' % (
                        html.escape(m["text"]) or '<div class="placeholder">（空）</div>')
                else:
                    inner = _bubble_inner(kind, raw, m["text"], img_src)

                nick = ""
                if is_group and not m["is_self"] and not cont:
                    nick = '<div class="nick">%s</div>' % html.escape(m["sender_name"])

                if m["is_self"]:
                    fh.write('<div class="%s"><div class="col">%s%s</div>%s</div>\n'
                             % (cls, nick, inner, _ava_html(m["sender_name"])))
                else:
                    fh.write('<div class="%s">%s<div class="col">%s%s</div></div>\n'
                             % (cls, _ava_html(m["sender_name"]), nick, inner))

                prev_time = ts
                prev_sender = m["sender"]
                done += 1
                if emit and done % 2000 == 0:
                    emit(done, total)

        fh.write('<footer>由 %s 导出 · %s</footer>\n</div></body></html>\n'
                 % (APP_NAME, stamp))
    return done



# ---------------------------------------------------------------- 写 TXT
def _write_txt(path: Path, conv_ids: list[int], con, convs, names, self_wxid,
               account: str, emit, flt=None):
    total = count_messages(con, conv_ids, flt) or sum(
        convs.get(c, {}).get("msg_count") or 0 for c in conv_ids)
    done = 0
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("%s · 聊天记录导出\n" % APP_NAME)
        fh.write("账号：%s\n导出时间：%s\n共 %d 个会话 · %s 条消息\n"
                 % (account or "—", _fmt_time(time.time()), len(conv_ids), f"{total:,}"))
        for cid in conv_ids:
            meta = convs.get(cid) or {}
            conv_name = meta.get("display_name") or meta.get("username") or str(cid)
            conv_kind = CONV_KIND.get(meta.get("kind"), "会话")
            count = meta.get("msg_count") or 0
            if flt:
                count = count_messages(con, [cid], flt)
            fh.write("\n" + "=" * 60 + "\n")
            fh.write("会话：%s\n类型：%s　消息数：%s\n" % (conv_name, conv_kind, f"{count:,}"))
            fh.write("=" * 60 + "\n\n")
            for row in _iter_messages(con, cid, flt):
                m = _shape(row, names, self_wxid)
                fh.write("[%s] %s\n%s\n\n" % (
                    m["time_text"][:16], m["sender_name"], m["text"]))
                done += 1
                if emit and done % 2000 == 0:
                    emit(done, total)
    return done


# ---------------------------------------------------------------- 写 JSON
def _write_json(path: Path, conv_ids: list[int], con, convs, names, self_wxid,
                account: str, emit, flt=None):
    total = count_messages(con, conv_ids, flt) or sum(
        convs.get(c, {}).get("msg_count") or 0 for c in conv_ids)
    done = 0
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write('{"app": %s, "exported_at": %s, "account": %s, "conversations": [\n'
                 % (json.dumps(APP_NAME, ensure_ascii=False),
                    json.dumps(_fmt_time(time.time()), ensure_ascii=False),
                    json.dumps(account or "", ensure_ascii=False)))
        for idx, cid in enumerate(conv_ids):
            meta = convs.get(cid) or {}
            conv_name = meta.get("display_name") or meta.get("username") or str(cid)
            head = {
                "id": cid, "name": conv_name,
                "kind": CONV_KIND.get(meta.get("kind"), "会话"),
                "count": count_messages(con, [cid], flt) if flt
                         else (meta.get("msg_count") or 0),
            }
            if idx:
                fh.write(",\n")
            fh.write(json.dumps(head, ensure_ascii=False)[:-1] + ', "messages": [\n')
            first = True
            for row in _iter_messages(con, cid, flt):
                m = _shape(row, names, self_wxid)
                if not first:
                    fh.write(",\n")
                first = False
                fh.write("  " + json.dumps(m, ensure_ascii=False))
                done += 1
                if emit and done % 2000 == 0:
                    emit(done, total)
            fh.write("\n]}")
        fh.write("\n]}\n")
    return done


# ---------------------------------------------------------------- 入口
def run(archive, out_dir, conv_ids=None, fmt="csv", password: str = "",
        emit=None, since=0, until=0, kinds=None, compress: str = "none") -> dict:
    """导出一批会话。返回 {ok, path, size, count, encrypted, compress, files}。

    conv_ids  为 None 表示全部会话；单个会话就传 [id]。
    since/until  秒级时间戳，限定聊天记录的时间段（0 表示不限）。
    kinds     要包含的数据类型组（text/image/file/link/av/sticker/other），
              空或全选表示不限。
    compress  none（只打包）/ zip（标准压缩）/ ultra（LZMA2 超级压缩）。
    password  非空时 AES-256 加密，并删掉中间的明文文件。
    """
    archive = Path(archive)
    if not archive.exists():
        return {"ok": False, "error": "归档库不存在，请先扫描并同步微信"}
    fmt = (fmt or "csv").lower()
    if fmt not in ("csv", "html", "txt", "json"):
        return {"ok": False, "error": "不支持的格式：%s" % fmt}
    compress = (compress or "none").lower()
    if compress not in ("none", "zip", "ultra"):
        compress = "none"

    flt = {}
    if int(since or 0):
        flt["since"] = int(since)
    if int(until or 0):
        flt["until"] = int(until)
    picked = [k for k in (kinds or []) if k in GROUP_SQL or k == "other"]
    if picked and len(picked) < len(GROUP_LABEL):
        flt["kinds"] = picked
    if not flt:
        flt = None

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    con = sqlite3.connect(str(archive), timeout=30)
    con.row_factory = sqlite3.Row
    try:
        acc, convs, names = _load_context(con)
        self_wxid = acc.get("wxid") or ""
        account = acc.get("display_name") or acc.get("wxid") or ""

        if conv_ids:
            wanted = [int(c) for c in conv_ids if int(c) in convs]
            # 单会话导出也要有固定顺序，按会话最近活跃时间
            wanted.sort(key=lambda c: convs[c].get("last_time") or 0, reverse=True)
        else:
            wanted = sorted((c for c in convs if (convs[c].get("msg_count") or 0) > 0),
                            key=lambda c: convs[c].get("last_time") or 0, reverse=True)
        if not wanted:
            return {"ok": False, "error": "没有可导出的会话"}

        if len(wanted) == 1:
            meta = convs[wanted[0]]
            label = _sanitize(meta.get("display_name") or meta.get("username") or "会话")
            title = meta.get("display_name") or meta.get("username") or "会话"
        else:
            label = "全部会话"
            title = "全部聊天记录"

        stamp = time.strftime("%Y%m%d-%H%M")
        base = "%s-%s-%s" % (APP_NAME, label, stamp)
        plain = out_dir / ("%s.%s" % (base, fmt))

        if flt:
            # 过滤后可能一条都不剩，早点说清楚，别生成空文件
            hit = count_messages(con, wanted, flt)
            if not hit:
                return {"ok": False,
                        "error": "所选时间段与数据类型里没有消息，换个范围再试"}

        if fmt == "csv":
            count = _write_csv(plain, wanted, con, convs, names, self_wxid, emit, flt)
        elif fmt == "html":
            key, xk = _load_image_meta(archive)
            count = _write_html(plain, title, wanted, con, convs, names,
                                self_wxid, account, emit,
                                image_key=key, flt=flt, image_xor=xk)
        elif fmt == "txt":
            count = _write_txt(plain, wanted, con, convs, names, self_wxid,
                               account, emit, flt)
        else:
            count = _write_json(plain, wanted, con, convs, names, self_wxid,
                                account, emit, flt)

        # HTML 会把解出来的图片写进 <文件名>_assets/img，打包时要一起带走
        targets = [plain]
        assets = out_dir / (plain.stem + "_assets")
        if assets.is_dir():
            targets.append(assets)

        from . import pack as pack_mod
        if compress == "none" and not password:
            final = plain
            bundle = {"ok": True, "path": str(plain), "kind": "plain",
                      "bytes": plain.stat().st_size, "raw_bytes": plain.stat().st_size,
                      "ratio": 1.0}
        else:
            suffix = ".tar.xz" if (compress == "ultra" and not password) else ".zip"
            dest = out_dir / (base + suffix)
            bundle = pack_mod.pack(out_dir, targets, dest, compress, password,
                                   emit=emit)
            if not bundle.get("ok", False):
                return {"ok": False, "error": bundle.get("error") or "打包失败"}
            final = Path(bundle["path"])
            # 明文只在打包时用一下，装进包里就该消失
            for item in targets:
                try:
                    if item.is_file():
                        item.unlink()
                    elif item.is_dir():
                        import shutil
                        shutil.rmtree(item, ignore_errors=True)
                except OSError:
                    pass

        return {
            "ok": True,
            "path": str(final),
            "dir": str(out_dir),
            "name": final.name,
            "size": _human(final.stat().st_size if final.exists() else 0),
            "bytes": bundle.get("bytes", 0),
            "raw_bytes": bundle.get("raw_bytes", 0),
            "ratio": round(bundle.get("ratio", 1.0), 3),
            "count": count,
            "conversations": len(wanted),
            "encrypted": bool(password),
            "compress": compress,
            "kind": bundle.get("kind", "plain"),
            "format": fmt,
            "files": [str(final)],
        }
    finally:
        con.close()


def _human(n: int) -> str:
    step = 1024.0
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < step or unit == "TB":
            return ("%.0f %s" % (value, unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= step
    return "%.1f TB" % value


def conversation_text(archive, conv_id: int, limit: int = 0,
                      since: int = 0, until: int = 0, kinds=None) -> dict:
    """把一个会话整段取成纯文本，给「复制整段对话」用。

    since / until / kinds 与导出用同一套过滤，方便「只复制这段时间」。
    """
    archive = Path(archive)
    if not archive.exists():
        return {"ok": False, "error": "归档库不存在"}
    con = sqlite3.connect(str(archive), timeout=30)
    con.row_factory = sqlite3.Row
    try:
        acc, convs, names = _load_context(con)
        self_wxid = acc.get("wxid") or ""
        meta = convs.get(int(conv_id))
        if not meta:
            return {"ok": False, "error": "会话不存在"}
        name = meta.get("display_name") or meta.get("username") or "会话"
        flt = {}
        if int(since or 0):
            flt["since"] = int(since)
        if int(until or 0):
            flt["until"] = int(until)
        picked = [k for k in (kinds or []) if k in GROUP_SQL or k == "other"]
        if picked and len(picked) < len(GROUP_LABEL):
            flt["kinds"] = picked
        flt = flt or None
        lines = ["%s　%s" % (name, CONV_KIND.get(meta.get("kind"), "会话")), ""]
        total = 0
        for row in _iter_messages(con, int(conv_id), flt):
            m = _shape(row, names, self_wxid)
            lines.append("[%s] %s" % (m["time_text"][:16], m["sender_name"]))
            lines.append(m["text"])
            lines.append("")
            total += 1
        text = "\n".join(lines)
        if limit and len(text) > limit:
            text = text[-limit:]
        return {"ok": True, "text": text, "name": name, "chars": len(text),
                "count": total}
    finally:
        con.close()


def count_in_range(archive, conv_id: int = 0, since: int = 0, until: int = 0,
                   kinds=None) -> dict:
    """按范围数一下有多少条，界面拿来显示「这一范围有 N 条」。"""
    archive = Path(archive)
    if not archive.exists():
        return {"ok": True, "count": 0}
    con = sqlite3.connect(str(archive), timeout=30)
    try:
        flt = {}
        if int(since or 0):
            flt["since"] = int(since)
        if int(until or 0):
            flt["until"] = int(until)
        picked = [k for k in (kinds or []) if k in GROUP_SQL or k == "other"]
        if picked and len(picked) < len(GROUP_LABEL):
            flt["kinds"] = picked
        ids = [int(conv_id)] if conv_id else None
        return {"ok": True, "count": count_messages(con, ids, flt or None)}
    finally:
        con.close()