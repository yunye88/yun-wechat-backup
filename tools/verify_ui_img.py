# -*- coding: utf-8 -*-
"""图片显示验证：打开一个含本地图片的会话，确认缩略图渲染出来、灯箱能开。

    python tools/verify_ui_img.py
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from wxarchive.app import StaticServer, resolve_web  # noqa: E402
from wxarchive.core import export as ex  # noqa: E402
from wxarchive.ui.bridge import Api  # noqa: E402

api = Api(ROOT / "data")
api.bind()
server = StaticServer(resolve_web(), api)
base = server.start().replace("/index.html", "")
fail = []


def check(name, cond, detail=""):
    print("%s %-40s %s" % ("✓" if cond else "✗", name, detail))
    if not cond:
        fail.append(name)


# 找一个本地确实有图的会话
con = api._con()
rows = con.execute(
    "SELECT m.conversation_id, m.content, c.username FROM message m "
    "JOIN conversation c ON c.id = m.conversation_id "
    "WHERE m.base_type = 3 ORDER BY m.create_time DESC LIMIT 200").fetchall()
con.close()
conv_id = None
for cid, content, uname in rows:
    if ex.locate_image(uname or "", content or "", api.self_wxid):
        conv_id = int(cid)
        break
check("找到含本地图片的会话", conv_id is not None, str(conv_id))

with sync_playwright() as p:
    browser = p.chromium.launch(channel="msedge", headless=True)
    ctx = browser.new_context(viewport={"width": 1360, "height": 880}, color_scheme="dark")
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))

    pg.goto(base + "/#chats", wait_until="domcontentloaded")
    pg.wait_for_selector("#view-chats:not(.hidden)", timeout=20000)
    pg.wait_for_timeout(2500)

    api.keygrab_status()
    # 挨个点会话，找到第一个真的渲染出图片气泡的
    clicked = pg.eval_on_selector_all("#conv-list .conv", "els => els.length")
    check("会话列表有内容", clicked > 0, "%d 个" % clicked)
    for i in range(min(clicked, 8)):
        pg.evaluate("""(i) => {
            const it = document.querySelectorAll('#conv-list .conv')[i];
            if (it) it.click();
        }""", i)
        pg.wait_for_timeout(2200)
        n = pg.eval_on_selector_all("#msg-list img.msg-img", "els => els.length")
        if n:
            break
    pg.wait_for_timeout(1500)

    total = pg.eval_on_selector_all("#msg-list .msg", "els => els.length")
    check("消息渲染出来了", total > 0, "%d 条" % total)

    # 滚到出现图片的消息
    imgs = pg.eval_on_selector_all("#msg-list img.msg-img", "els => els.length")
    check("出现图片气泡", imgs > 0, "%d 个" % imgs)

    if imgs:
        pg.evaluate("""() => {
            const el = document.querySelector('#msg-list img.msg-img');
            el.scrollIntoView({block: 'center'});
        }""")
        pg.wait_for_timeout(2500)
        shown = 0
        for _ in range(24):          # 并发队列一次放 3 张，等它们陆续出图
            pg.wait_for_timeout(500)
            shown = pg.eval_on_selector_all(
                "#msg-list img.msg-img:not([hidden])", "els => els.length")
            if shown >= 3:
                break
        check("至少一张图解码显示", shown > 0, "%d 张" % shown)

        # 逐个把图片气泡滚进视口：懒加载要保证每张最终都有结论（出图或说明原因），
        # 不能永远停在「图片」占位上
        bars = pg.eval_on_selector_all("#msg-list .bubble.img-b", "els => els.length")
        for i in range(bars):
            pg.evaluate("""(i) => {
                const b = document.querySelectorAll('#msg-list .bubble.img-b')[i];
                if (b) b.scrollIntoView({block: 'center'});
            }""", i)
            pg.wait_for_timeout(1800)
        pending = pg.evaluate("""() => [...document.querySelectorAll('#msg-list .bubble.img-b')]
            .filter(b => { const p = b.querySelector('.img-ph');
                           return p && p.textContent.trim() === '图片'; }).length""")
        check("滚过之后没有卡在占位", pending == 0, "剩 %d 个" % pending)
        src = pg.eval_on_selector("#msg-list img.msg-img:not([hidden])", "e => (e.src || '').slice(0, 22)")
        check("src 是 data:image/", str(src).startswith("data:image/"), str(src))
        h = pg.eval_on_selector("#msg-list img.msg-img:not([hidden])", "e => e.naturalHeight")
        check("图片真实解码（naturalHeight>0）", (h or 0) > 0, "h=%s" % h)

        pg.screenshot(path=str(ROOT / "data" / "_ui_img.png"), full_page=False)

        pg.click("#msg-list img.msg-img:not([hidden])")
        pg.wait_for_timeout(1200)
        on = pg.eval_on_selector("#lightbox", "e => e.classList.contains('on')")
        check("点开灯箱", bool(on))
        pg.screenshot(path=str(ROOT / "data" / "_ui_lightbox.png"), full_page=False)
    check("无 JS 报错", not errs, "; ".join(errs[:2]))

    browser.close()

server.stop() if hasattr(server, "stop") else None
print("\n" + "=" * 72)
if fail:
    print("失败 %d 项：%s" % (len(fail), "、".join(fail)))
    sys.exit(1)
print("全部通过")