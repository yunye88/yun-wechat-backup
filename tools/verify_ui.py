# -*- coding: utf-8 -*-
"""界面交互验证：点一遍 v2 新增的控件，看 DOM 状态对不对。

    python tools/verify_ui.py

不起 exe，直接起本地 HTTP 服务 + Edge，跑完自动关。
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from wxarchive.app import StaticServer, resolve_web  # noqa: E402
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


with sync_playwright() as p:
    browser = p.chromium.launch(channel="msedge", headless=True)
    ctx = browser.new_context(viewport={"width": 1360, "height": 880}, color_scheme="dark")
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))

    # ---------------------------------------------------------- 导出页
    pg.goto(base + "/#export", wait_until="domcontentloaded")
    pg.wait_for_selector("#view-export:not(.hidden)", timeout=20000)
    pg.wait_for_timeout(2500)

    chips = pg.eval_on_selector_all("#x-chips .chip", "els => els.map(e => e.dataset.kind)")
    check("导出页七类 chip 齐全", chips == ["text", "image", "file", "link", "av", "sticker", "other"],
          str(chips))

    on_cnt = pg.eval_on_selector_all("#x-chips .chip.is-on", "els => els.length")
    check("默认全选", on_cnt == 7, "%d 个选中" % on_cnt)

    # 只留文字 → 顶部计数应等于文字条数
    for kind in ["image", "file", "link", "av", "sticker", "other"]:
        pg.click("#x-chips .chip[data-kind='%s']" % kind)
    pg.wait_for_timeout(1200)
    hint = pg.inner_text("#x-range-hint")
    check("筛选后计数变化", "条消息" in hint, hint.strip())

    # 再点一次，全部打开
    for kind in ["image", "file", "link", "av", "sticker", "other"]:
        pg.click("#x-chips .chip[data-kind='%s']" % kind)
    pg.wait_for_timeout(1200)
    check("全选后恢复", pg.eval_on_selector_all("#x-chips .chip.is-on", "e => e.length") == 7)

    # 压缩方式
    pg.click("#seg-compress button[data-compress='ultra']")
    pg.wait_for_timeout(300)
    hint_c = pg.inner_text("#compress-hint")
    check("超级压缩提示", "LZMA2" in hint_c or "十分之一" in hint_c, hint_c.strip()[:40])
    check("压缩提示提到加密", "加密" in hint_c, hint_c.strip()[-20:])

    # 文件加密：不加密 / 加密 + 密码框
    enc_btns = pg.eval_on_selector_all("#seg-encrypt button", "e => e.map(x => x.textContent)")
    check("有加密与不加密两个选项", len(enc_btns) == 2 and "不加密" in enc_btns[0], str(enc_btns))
    check("默认密码框收起", pg.eval_on_selector("#pwd-box", "e => e.classList.contains('hidden')"))
    pg.click("#seg-encrypt button[data-enc='1']")
    pg.wait_for_timeout(400)
    check("选加密后出现密码框", not pg.eval_on_selector("#pwd-box",
                                                    "e => e.classList.contains('hidden')"))
    check("加密提示说明要输密码", "密码" in pg.inner_text("#enc-hint"), pg.inner_text("#enc-hint")[:24])
    pg.fill("#pwd", "abc123456")
    pg.fill("#pwd2", "abc123456")
    check("密码输入框可填", pg.eval_on_selector("#pwd", "e => e.value") == "abc123456")
    pg.click("#seg-encrypt button[data-enc='0']")
    pg.wait_for_timeout(300)
    check("切回不加密收起密码框", pg.eval_on_selector("#pwd-box", "e => e.classList.contains('hidden')"))

    # 时间范围：近 7 天 / 自定义
    pg.click("#x-range-chips .chip[data-range='7']")
    pg.wait_for_timeout(1200)
    check("近 7 天生效", pg.eval_on_selector("#x-range-chips .chip[data-range='7']",
                                            "e => e.classList.contains('is-on')"))
    pg.click("#x-range-chips .chip[data-range='custom']")
    pg.wait_for_timeout(400)
    check("自定义显示日期框", not pg.eval_on_selector("#x-date-custom",
                                                    "e => e.classList.contains('hidden')"))

    # 密钥卡
    pg.wait_for_timeout(1500)
    cnt = pg.inner_text("#key-count")
    check("密钥条数显示", cnt.strip() != "", cnt.strip())
    plain_before = pg.inner_text("#key-detail")
    pg.click("#btn-key-reveal")
    pg.wait_for_timeout(900)
    plain_after = pg.inner_text("#key-detail")
    check("显示明文后内容变长", len(plain_after) > len(plain_before),
          "%d → %d 字符" % (len(plain_before), len(plain_after)))
    pg.click("#btn-key-reveal")
    pg.wait_for_timeout(700)
    check("再点收起", len(pg.inner_text("#key-detail")) <= len(plain_before) + 20)

    # ---------------------------------------------------------- 会话页
    pg2 = ctx.new_page()
    pg2.goto(base + "/#chats", wait_until="domcontentloaded")
    pg2.wait_for_selector("#view-chats:not(.hidden)", timeout=20000)
    pg2.wait_for_timeout(2500)
    pg2.evaluate("() => { const c = document.querySelector('.conv'); if (c) c.click(); }")
    pg2.wait_for_timeout(2500)

    check("会话打开", pg2.evaluate("() => document.body.classList.contains('chat-open')"))
    sub_all = pg2.inner_text("#chat-sub")
    check("头部显示总条数", "共" in sub_all or "条" in sub_all, sub_all.strip()[:50])

    pg2.click("#range-chips .chip[data-range='30']")
    # 图片解密会占 CPU，切换范围后计数可能几十秒才回来，这里轮询等而不是死等
    rc = ""
    for _ in range(40):
        pg2.wait_for_timeout(500)
        rc = pg2.inner_text("#range-count")
        if "近 30 天" in rc:
            break
    sub_30 = pg2.inner_text("#chat-sub")
    check("近 30 天计数", "近 30 天" in rc, rc.strip())
    sub_ok = "当前范围" in sub_30
    for _ in range(20):
        if sub_ok:
            break
        pg2.wait_for_timeout(500)
        sub_30 = pg2.inner_text("#chat-sub")
        sub_ok = "当前范围" in sub_30
    check("头部跟着切到当前范围", sub_ok, sub_30.strip()[:60])

    pg2.click("#range-chips .chip[data-range='custom']")
    pg2.wait_for_timeout(600)
    dmin = pg2.eval_on_selector("#d-from", "e => e.min")
    dval = pg2.eval_on_selector("#d-from", "e => e.value")
    check("日期框有上下限与默认值", bool(dmin and dval), "min=%s value=%s" % (dmin, dval))

    pg2.click("#range-chips .chip[data-range='all']")
    pg2.wait_for_timeout(1500)
    check("回到全部", "当前范围" not in pg2.inner_text("#chat-sub"),
          pg2.inner_text("#chat-sub").strip()[:50])

    # ---------------------------------------------------------- 引导页
    pg3 = ctx.new_page()
    pg3.goto(base + "/#onboard", wait_until="domcontentloaded")
    pg3.wait_for_timeout(2500)
    scope = pg3.eval_on_selector_all(".scope .seg-item", "els => els.map(e => e.textContent.trim())")
    check("扫描范围三档", len(scope) >= 3, str(scope))

    browser.close()

server.stop()
print("\n" + "=" * 60)
print("页面 JS 报错：%s" % ("无" if not errs else "; ".join(errs[:3])))
print("失败项：%s" % ("无，全部通过" if not fail and not errs else "、".join(fail) or "有 JS 报错"))
sys.exit(1 if (fail or errs) else 0)

