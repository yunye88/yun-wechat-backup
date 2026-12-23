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
import html
import json
import os
import re
import sqlite3
import time
from pathlib import Path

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


def _squash(text: str, limit: int = 0) -> str:
    """把多行文本压成一行，用于表格和标题。"""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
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


def _iter_messages(con: sqlite3.Connection, conv_id: int):
    """按时间正序取一个会话的全部消息（走 ix_msg_time，不会全表排序）。"""
    cursor = con.execute(
        "SELECT create_time, sender, base_type, sub_type, content, fts_text "
        "FROM message WHERE conversation_id = ? ORDER BY create_time", (conv_id,))
    for row in cursor:
        yield row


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
def _write_csv(path: Path, conv_ids: list[int], con, convs, names, self_wxid, emit):
    total = sum(convs.get(c, {}).get("msg_count") or 0 for c in conv_ids)
    done = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(["会话", "会话类型", "时间", "发送者", "方向", "消息类型", "内容"])
        for cid in conv_ids:
            meta = convs.get(cid) or {}
            conv_name = meta.get("display_name") or meta.get("username") or str(cid)
            conv_kind = CONV_KIND.get(meta.get("kind"), "会话")
            for row in _iter_messages(con, cid):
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
<title>{title}</title>
<style>
  :root {{
    color-scheme: light;
    --ink: #1c1c1e; --ink-2: #6b6b70; --line: #e5e5ea;
    --bg: #fbfbfd; --card: #ffffff; --accent: #4a47bf; --self: #f0f0ff;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 0 0 64px;
    font: 15px/1.65 -apple-system, BlinkMacSystemFont, "Segoe UI",
          "Microsoft YaHei", Roboto, sans-serif;
    color: var(--ink); background: var(--bg);
    -webkit-font-smoothing: antialiased;
  }}
  .page {{ max-width: 860px; margin: 0 auto; padding: 0 20px; }}
  header.top {{
    padding: 56px 0 28px; border-bottom: 1px solid var(--line); margin-bottom: 32px;
  }}
  h1 {{ font-size: 34px; line-height: 1.2; font-weight: 600; margin: 0 0 8px;
        letter-spacing: -0.02em; }}
  .meta {{ color: var(--ink-2); font-size: 13px; }}
  .meta b {{ color: var(--ink); font-weight: 500; }}
  section.conv {{ margin: 0 0 40px; }}
  h2 {{
    font-size: 20px; font-weight: 600; margin: 0 0 4px; letter-spacing: -0.01em;
    position: sticky; top: 0; background: var(--bg); padding: 12px 0 6px; z-index: 2;
  }}
  .conv-sub {{ color: var(--ink-2); font-size: 12px; margin-bottom: 12px; }}
  table {{ width: 100%; border-collapse: collapse; background: var(--card);
           border-radius: 12px; overflow: hidden;
           box-shadow: 0 0 0 1px var(--line); }}
  td {{ padding: 9px 14px; vertical-align: top; font-size: 14px;
        border-top: 1px solid var(--line); }}
  tr:first-child td {{ border-top: 0; }}
  tr.self td {{ background: var(--self); }}
  td.t {{ width: 128px; color: var(--ink-2); font-size: 12px; white-space: nowrap;
          font-variant-numeric: tabular-nums; }}
  td.who {{ width: 132px; color: var(--accent); font-size: 13px; font-weight: 500;
            word-break: break-all; }}
  td.body {{ white-space: pre-wrap; word-break: break-word; }}
  td.body .ph {{ color: var(--ink-2); font-style: normal; }}
  footer {{ margin-top: 48px; padding-top: 20px; border-top: 1px solid var(--line);
            color: var(--ink-2); font-size: 12px; text-align: center; }}
  @media print {{
    body {{ background: #fff; }} h2 {{ position: static; }}
    table {{ box-shadow: 0 0 0 1px #ddd; }}
  }}
</style></head><body><div class="page">
<header class="top">
  <h1>{title}</h1>
  <div class="meta">账号 <b>{account}</b>　·　{nconvs} 个会话　·　{nmsgs} 条消息　·
    导出时间 <b>{stamp}</b></div>
</header>
"""


def _write_html(path: Path, title: str, conv_ids: list[int], con, convs, names,
                self_wxid, account: str, emit):
    total = sum(convs.get(c, {}).get("msg_count") or 0 for c in conv_ids)
    nconvs = len(conv_ids)
    stamp = _fmt_time(time.time())
    done = 0
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(_HTML_HEAD.format(title=html.escape(title), account=html.escape(account or "—"),
                                   nconvs=nconvs, nmsgs=f"{total:,}", stamp=stamp))
        for cid in conv_ids:
            meta = convs.get(cid) or {}
            conv_name = meta.get("display_name") or meta.get("username") or str(cid)
            conv_kind = CONV_KIND.get(meta.get("kind"), "会话")
            count = meta.get("msg_count") or 0
            fh.write('<section class="conv"><h2>%s</h2>'
                     '<div class="conv-sub">%s　·　%s 条消息</div>'
                     '<table><tbody>\n' % (
                         html.escape(conv_name), conv_kind, f"{count:,}"))
            for row in _iter_messages(con, cid):
                m = _shape(row, names, self_wxid)
                cls = ' class="self"' if m["is_self"] else ""
                body = html.escape(m["text"]) or '<span class="ph">（空）</span>'
                if m["kind_name"] != "文字":
                    body = '<span class="ph">%s</span>' % html.escape(m["text"])
                fh.write('<tr%s><td class="t">%s</td><td class="who">%s</td>'
                         '<td class="body">%s</td></tr>\n' % (
                             cls, m["time_text"][5:16], html.escape(m["sender_name"]), body))
                done += 1
                if emit and done % 2000 == 0:
                    emit(done, total)
            fh.write("</tbody></table></section>\n")
        fh.write('<footer>由 %s 导出　·　%s</footer></div></body></html>\n'
                 % (APP_NAME, stamp))
    return done


# ---------------------------------------------------------------- 写 TXT
def _write_txt(path: Path, conv_ids: list[int], con, convs, names, self_wxid,
               account: str, emit):
    total = sum(convs.get(c, {}).get("msg_count") or 0 for c in conv_ids)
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
            fh.write("\n" + "=" * 60 + "\n")
            fh.write("会话：%s\n类型：%s　消息数：%s\n" % (conv_name, conv_kind, f"{count:,}"))
            fh.write("=" * 60 + "\n\n")
            for row in _iter_messages(con, cid):
                m = _shape(row, names, self_wxid)
                fh.write("[%s] %s\n%s\n\n" % (
                    m["time_text"][:16], m["sender_name"], m["text"]))
                done += 1
                if emit and done % 2000 == 0:
                    emit(done, total)
    return done


# ---------------------------------------------------------------- 写 JSON
def _write_json(path: Path, conv_ids: list[int], con, convs, names, self_wxid,
                account: str, emit):
    total = sum(convs.get(c, {}).get("msg_count") or 0 for c in conv_ids)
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
                "count": meta.get("msg_count") or 0,
            }
            if idx:
                fh.write(",\n")
            fh.write(json.dumps(head, ensure_ascii=False)[:-1] + ', "messages": [\n')
            first = True
            for row in _iter_messages(con, cid):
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


# ---------------------------------------------------------------- 加密
def _encrypt(files: list[Path], zip_path: Path, password: str) -> None:
    import pyzipper
    with pyzipper.AESZipFile(zip_path, "w", compression=pyzipper.ZIP_DEFLATED,
                             encryption=pyzipper.WZ_AES) as zf:
        zf.setpassword(password.encode("utf-8"))
        zf.setencryption(pyzipper.WZ_AES, nbits=256)
        for f in files:
            zf.write(f, arcname=f.name)


# ---------------------------------------------------------------- 入口
def run(archive, out_dir, conv_ids=None, fmt="csv", password: str = "",
        emit=None) -> dict:
    """导出一批会话。返回 {ok, path, size, count, encrypted, files}。

    conv_ids 为 None 表示全部会话；单个会话就传 [id]。
    password 非空时输出一个 AES-256 加密的 zip，并删掉中间的明文文件。
    """
    archive = Path(archive)
    if not archive.exists():
        return {"ok": False, "error": "归档库不存在，请先扫描并同步微信"}
    fmt = (fmt or "csv").lower()
    if fmt not in ("csv", "html", "txt", "json"):
        return {"ok": False, "error": "不支持的格式：%s" % fmt}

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

        writers = {"csv": _write_csv, "html": _write_html,
                   "txt": _write_txt, "json": _write_json}
        if fmt == "csv":
            count = _write_csv(plain, wanted, con, convs, names, self_wxid, emit)
        elif fmt == "html":
            count = _write_html(plain, title, wanted, con, convs, names,
                                self_wxid, account, emit)
        elif fmt == "txt":
            count = _write_txt(plain, wanted, con, convs, names, self_wxid,
                               account, emit)
        else:
            count = _write_json(plain, wanted, con, convs, names, self_wxid,
                                account, emit)

        files = [plain]
        encrypted = False
        final = plain
        if password:
            zip_path = out_dir / ("%s.zip" % base)
            _encrypt(files, zip_path, password)
            plain.unlink(missing_ok=True)
            final = zip_path
            encrypted = True

        return {
            "ok": True,
            "path": str(final),
            "dir": str(out_dir),
            "name": final.name,
            "size": _human(final.stat().st_size if final.exists() else 0),
            "count": count,
            "conversations": len(wanted),
            "encrypted": encrypted,
            "format": fmt,
            "files": [str(f) for f in ([final] if encrypted else files)],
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


def conversation_text(archive, conv_id: int, limit: int = 0) -> dict:
    """把一个会话整段取成纯文本，给「复制整段对话」用。"""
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
        lines = ["%s　%s" % (name, CONV_KIND.get(meta.get("kind"), "会话")), ""]
        for row in _iter_messages(con, int(conv_id)):
            m = _shape(row, names, self_wxid)
            lines.append("[%s] %s" % (m["time_text"][:16], m["sender_name"]))
            lines.append(m["text"])
            lines.append("")
        text = "\n".join(lines)
        if limit and len(text) > limit:
            text = text[-limit:]
        return {"ok": True, "text": text, "name": name, "chars": len(text)}
    finally:
        con.close()