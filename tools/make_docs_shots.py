# -*- coding: utf-8 -*-
"""重出 README 用的 docs/screenshot-*.png。

真机截图会带上真实群名、联系人和聊天内容，不能进公开仓库。这里把
`/api/*` 全部拦截成本文件里的虚构数据（会话、联系人、消息、账号全是
编的），界面渲染路径与线上完全一致，出图后不含任何真实微信信息。

    python tools/make_docs_shots.py

两张分辨率细节：2 倍像素渲染后降采样回 1360×880，小字不重影、体积不涨。
改了界面或加了新视图，重跑一次即可刷新 README 里的图。
"""
import base64
import datetime
import io
import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wxarchive.app import StaticServer, resolve_home, resolve_web  # noqa: E402
from wxarchive.ui.bridge import Api  # noqa: E402
from wxarchive.version import REPO_URL, __version__  # noqa: E402

DOCS = ROOT / "docs"
SELF = "wxid_demo0001"
NOW = datetime.datetime.now()


def ts(days, h, m):
    d = (NOW - datetime.timedelta(days=days)).replace(hour=h, minute=m, second=0, microsecond=0)
    return int(d.timestamp())


def tt(days, h, m):
    if days == 0:
        return "%02d:%02d" % (h, m)
    if days == 1:
        return "昨天 %02d:%02d" % (h, m)
    d = NOW - datetime.timedelta(days=days)
    return "%02d-%02d %02d:%02d" % (d.month, d.day, h, m)


CONVS = [
    (1, "产品设计组", "group", 3562, "新版原型已经传到共享盘了，大家有空看一下", 0, 10, 36),
    (2, "陈工", "friend", 486, "周五的评审会改到下午三点", 0, 9, 58),
    (3, "家庭群", "group", 1204, "[图片]", 1, 20, 14),
    (4, "服务通知", "official", 87, "您的工单已受理，预计 1 个工作日内回复", 1, 17, 2),
    (5, "读书会·周三", "group", 642, "本周共读第三章，记得带书", 1, 15, 30),
    (6, "王敏", "friend", 913, "合同附件我签好发你了", 1, 11, 20),
    (7, "羽毛球局", "group", 388, "周六上午九点，老地方", 1, 9, 5),
    (8, "李工", "friend", 271, "[文件] 设备清单.xlsx", 2, 17, 42),
    (9, "项目周会", "group", 1042, "会议纪要已整理，见附件", 2, 14, 10),
    (10, "云备份用户群", "group", 2860, "新版本装上了，扫描很快", 3, 20, 8),
]
KIND_LABEL = {"group": "群聊", "official": "公众号", "system": "系统", "friend": "好友"}

MSGS = [
    ("demo_wang", "王敏", 1, 18, 40, "text", "明天的评审我拉个会议室"),
    ("demo_chen", "陈工", 0, 9, 2, "text", "早，原型第二版我改完了，主要动了会话列表的密度"),
    ("demo_wang", "王敏", 0, 9, 5, "text", "密度这块按屏幕高度自适应吗？"),
    ("demo_chen", "陈工", 0, 9, 6, "text", "先按 44 的行高做，窄屏再收一档"),
    (SELF, "我", 0, 9, 12, "text", "我试了下 44，一屏能放 12 条，比之前多两条"),
    (SELF, "我", 0, 9, 13, "image", "[图片]"),
    ("demo_wang", "王敏", 0, 9, 20, "text", "这个看着舒服多了"),
    ("demo_chen", "陈工", 0, 10, 31, "text", "导出页的按钮组我也统一成胶囊了"),
    ("demo_chen", "陈工", 0, 10, 36, "text", "新版原型已经传到共享盘了，大家有空看一下"),
]


def convs():
    out = []
    for cid, name, kind, count, summary, d, h, m in CONVS:
        out.append({"id": cid, "username": "demo_%d" % cid, "display_name": name,
                    "kind": kind, "last_time": ts(d, h, m), "msg_count": count,
                    "last_summary": summary, "is_hidden": 0, "members": 0,
                    "time_text": tt(d, h, m), "kind_label": KIND_LABEL.get(kind, "")})
    return out


def messages():
    out = []
    for i, (sender, sname, d, h, m, kind, text) in enumerate(MSGS, start=1):
        out.append({"id": i, "time": ts(d, h, m), "time_text": tt(d, h, m),
                    "sender": sender, "sender_name": sname,
                    "is_self": sender == SELF, "kind": kind,
                    "base_type": 3 if kind == "image" else 1, "sub_type": 0,
                    "text": text, "raw_len": len(text)})
    return out


_DEMO_IMG = None


def demo_image_data_url(w=460, h=290):
    """造一张假的「原型截图」当聊天里的图片，README 出图时才不显示占位。"""
    im = Image.new("RGB", (w, h), (40, 40, 42))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, w, 40], fill=(52, 52, 54))
    d.ellipse([14, 13, 26, 25], fill=(255, 95, 86))
    d.ellipse([32, 13, 44, 25], fill=(255, 189, 46))
    d.ellipse([50, 13, 62, 25], fill=(39, 201, 63))
    d.text((76, 15), "chat-prototype-v2.png", fill=(158, 158, 163))
    y = 66
    for blk in (150, 220, 190, 240):
        d.rounded_rectangle([20, y, 20 + blk, y + 30], radius=10, fill=(58, 58, 62))
        d.rounded_rectangle([w - 20 - blk // 2, y + 6, w - 20, y + 36], radius=10,
                            fill=(72, 92, 150))
        y += 54
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def payload(path, empty=False):
    global _DEMO_IMG
    if path == "about":
        return {"ok": True, "version": __version__, "author": "雲晔",
                "license": "MIT", "repo": REPO_URL, "wxid": "" if empty else SELF}
    if path == "image_of":
        if empty:
            return {"ok": False, "error": "没有图片"}
        if not _DEMO_IMG:
            _DEMO_IMG = demo_image_data_url()
        return {"ok": True, "src": _DEMO_IMG}
    if path == "stats":
        if empty:
            return {"ok": True, "messages": 0, "conversations": 0, "contacts": 0,
                    "wxid": "", "account_name": "", "last_sync": 0,
                    "archive_size": "0 B", "tokenizer": "none"}
        return {"ok": True, "messages": 42680, "conversations": 128, "contacts": 1246,
                "wxid": SELF, "account_name": "演示账号",
                "last_sync": ts(0, 10, 40), "archive_size": "38.6 MB",
                "tokenizer": "trigram"}
    if path == "conversations":
        return {"ok": True, "items": [] if empty else convs()}
    if path == "messages":
        return {"ok": True, "items": [] if empty else messages()}
    if path == "conversation_head":
        return {"ok": True, "item": {"id": 1, "username": "demo_1", "display_name": "产品设计组",
                                     "kind": "group", "msg_count": 3562,
                                     "first_time": ts(30, 8, 0), "last_time": ts(0, 10, 36),
                                     "kind_label": "群聊",
                                     "range_text": "%02d-%02d 至 %s" % (
                                         (NOW - datetime.timedelta(days=30)).month,
                                         (NOW - datetime.timedelta(days=30)).day,
                                         tt(0, 10, 36))}}
    if path == "schedule_status":
        return {"ok": True, "enabled": True, "interval_hours": 6,
                "next_run": "今天 18:00", "last_run": "今天 12:00", "last_result": "成功"}
    if path == "cache_info":
        return {"ok": True, "total": 13002342, "total_text": "12.4 MB"}
    if path == "export_dir":
        return {"ok": True, "dir": r"C:\Users\演示\Documents\云微信备份\exports"}
    if path == "keygrab_status":
        return {"ok": True, "has_key": True, "running": False, "lines": [],
                "source": "kvcomm", "code": 984936740, "xor_key": 36,
                "kvcomm": True}
    if path == "last_report":
        return {"ok": True, "report": None}
    if path == "prefs_get":
        return {"ok": True, "prefs": {}}
    if path == "prefs_set":
        return {"ok": True, "prefs": {}}
    if path == "type_stats":
        # 合计必须等于 stats.messages，否则页面上两处数字对不上
        items = [("text", "文字", 31204), ("image", "图片", 6830), ("file", "文件", 412),
                 ("link", "链接", 268), ("av", "语音视频", 1204), ("sticker", "表情", 1860),
                 ("other", "其他", 902)]
        return {"ok": True, "total": 42680,
                "items": [{"key": k, "label": lb, "count": n,
                           "text": "{:,}".format(n)} for k, lb, n in items]}
    if path == "range_count":
        return {"ok": True, "count": 0 if empty else 42680}
    if path == "keys_info":
        demo = [("db_storage/message/message_0.db", "9f2c4b7d1e6a8f30c5d2e7b19a4f6c38…4e1a",
                 "9f2c4b7d1e6a"),
                ("db_storage/session/session.db", "3b8e1d7a5c09f24e6a8d3b71c9e5f02d…7b6c",
                 "3b8e1d7a5c09"),
                ("db_storage/contact/contact.db", "c14a6f290de83b51a7c2f4896d0b3e57…9d20",
                 "c14a6f290de8")]
        return {"ok": True, "count": 0 if empty else len(demo),
                "wxid": "" if empty else SELF, "db_storage": r"D:\xwechat_files\demo\db_storage",
                "saved_at": ts(0, 10, 40), "revealed": False,
                "items": [] if empty else [
                    {"rel": rel, "key": key, "fingerprint": fp, "len": 64}
                    for rel, key, fp in demo]}
    if path == "keys_export":
        return {"ok": True, "path": r"C:\Users\演示\Documents\云微信备份\exports\密钥备份.zip",
                "kind": "zip", "bytes": 4096, "encrypted": True}
    if path == "conversation_text":
        return {"ok": True, "text": "（演示数据，这里放整段会话的纯文本）", "chars": 2864}
    if path == "export_start":
        return {"ok": True}
    return {"ok": True}


api = Api(resolve_home())
api.bind(None)
srv = StaticServer(resolve_web(), api)
base = srv.start().replace("index.html", "")

from playwright.sync_api import sync_playwright  # noqa: E402

SHOTS = [
    ("screenshot-boot.png", "#onboard", True, None),
    ("screenshot-chats.png", "#chats", False, None),
    ("screenshot-chat.png", "#conv=1", False, None),
    ("screenshot-export.png", "#export", False, None),
    ("screenshot-onboard-done.png", "#onboard", False, "done"),
    ("screenshot-keys.png", "#export", False, "keys"),
    ("screenshot-export-enc.png", "#export", False, "enc"),
    ("screenshot-settings.png", "#settings", False, None),
]

# 扫描完成那一屏平时要点完扫描才出现，这里直接把它摆出来，
# 类型勾选按 renderTypeChips 生成的同一种结构手写一份。
PREP_DONE = """
() => {
  document.querySelectorAll('.view').forEach(v => v.classList.add('hidden'));
  document.querySelector('#view-onboard').classList.remove('hidden');
  document.querySelectorAll('#view-onboard .stage').forEach(s => s.classList.add('hidden'));
  const d = document.querySelector('#ob-done');
  if (d) { d.classList.remove('hidden'); d.style.display = ''; }
  const box = document.querySelector('#ob-chips');
  const items = [['文字','31,204'],['图片','6,830'],['文件','412'],['链接','268'],
                 ['语音视频','1,204'],['表情','1,860'],['其他','902']];
  if (box) box.innerHTML = items.map(([k, n]) =>
    `<button type="button" class="chip is-on" aria-pressed="true">${k}<span class="n">${n}</span></button>`
  ).join('');
  const done = document.querySelector('#ob-done');
  if (done) done.scrollIntoView({block: 'end'});
}
"""

PREP_KEYS = """
() => {
  const card = document.querySelector('.key-card');
  if (card) card.scrollIntoView({block: 'center'});
}
"""

PREP_ENC = """
() => {
  const btn = document.querySelector("#seg-encrypt button[data-enc='1']");
  if (btn) btn.click();
  const box = document.querySelector('#seg-encrypt');
  if (box) box.scrollIntoView({block: 'center'});
}
"""

PREPS = {"done": PREP_DONE, "keys": PREP_KEYS, "enc": PREP_ENC}

with sync_playwright() as p:
    b = p.chromium.launch(channel="msedge", headless=True)
    for name, hash_, empty, prep in SHOTS:
        ctx = b.new_context(viewport={"width": 1360, "height": 880},
                            device_scale_factor=2,
                            color_scheme="dark", locale="zh-CN")

        def make_handler(empty_flag):
            def _h(route):
                path = route.request.url.split("/api/")[-1].split("?")[0]
                if path == "events":      # SSE 让它走真后端，避免 EventSource 报错
                    return route.continue_()
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps(payload(path, empty_flag), ensure_ascii=False))
            return _h

        pg = ctx.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/**", make_handler(empty))
        pg.goto(base + "index.html" + hash_, wait_until="load")
        pg.wait_for_selector("#app:not(.hidden)", timeout=15000)
        pg.wait_for_timeout(1400)
        if prep and PREPS.get(prep):
            pg.evaluate(PREPS[prep])
            pg.wait_for_timeout(900)
        # 2 倍像素截图后降采样回 1360 宽：消掉小字重影，体积不涨
        shot = Image.open(io.BytesIO(pg.screenshot()))
        if shot.size != (1360, 880):
            shot = shot.resize((1360, 880), Image.LANCZOS)
        shot.save(DOCS / name)
        print("%-24s %s" % (name, "JS 报错: " + "; ".join(errs) if errs else "ok"))
        ctx.close()
    b.close()

srv.stop()
print("完成")