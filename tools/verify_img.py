# -*- coding: utf-8 -*-
"""图片密钥 + 图片显示的实测：直接打真实 archive.db 和本机微信目录。

    python tools/verify_img.py
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wxarchive.core import imagekey, media  # noqa: E402
from wxarchive.ui.bridge import Api  # noqa: E402

home = ROOT / "data"
api = Api(home)
fail = []


def check(name, cond, detail=""):
    print("%s %-38s %s" % ("✓" if cond else "✗", name, detail))
    if not cond:
        fail.append(name)


print("=" * 72)
print("1. kvcomm 离线派生")
t0 = time.time()
codes = imagekey.kvcomm_codes()
check("找到 kvcomm code", bool(codes), str(codes))
dirs = imagekey.kvcomm_dirs()
check("找到 kvcomm 目录", len(dirs) >= 1, "%d 个" % len(dirs))
info = imagekey.derive(home)
check("derive 成功", bool(info), "%.2fs" % (time.time() - t0))
if info:
    print("   aes=%s xor=%d code=%d wxid=%s 命中 %d/%d"
          % (info["aes_key"], info["xor_key"], info["code"], info["wxid"],
             info["hits"], info["samples"]))
    check("aes_key 是 16 字节 ASCII", len(info["aes_key"]) == 16)
    check("xor_key 0-255", 0 <= info["xor_key"] <= 255)
    check("样本命中 >= 2", info["hits"] >= 2, "%d/%d" % (info["hits"], info["samples"]))
    imagekey.save_key(home, info)
    check("save/load_key 一致", imagekey.load_key(home) == info["aes_key"].encode())
    meta = imagekey.load_meta(home)
    check("load_meta 带 xor_key", meta.get("xor_key") == info["xor_key"])

print("\n2. 解密本地 .dat")
key = imagekey.load_key(home)
meta = imagekey.load_meta(home) or {}
acct = imagekey.account_dir((meta or {}).get("wxid") or "")
check("定位账号目录", acct is not None, str(acct))
ok = tot = 0
samples = []
for f in acct.glob("msg/attach/*/*/Img/*.dat"):
    tot += 1
    r = media.decrypt_dat(f, key, media.thumb_of(f), meta.get("xor_key"))
    if r:
        ok += 1
        if len(samples) < 3:
            samples.append((f, r[1], len(r[0])))
    if tot >= 40:
        break
check("解密成功率 > 90%", tot and ok / tot > 0.9, "%d/%d" % (ok, tot))

print("\n3. 桥接层")
st = api.keygrab_status()
check("keygrab_status 有 key", st.get("has_key"))
check("来源是 kvcomm", st.get("source") == "kvcomm", str(st.get("source")))
check("status 带 code/xor", st.get("code") is not None and st.get("xor_key") is not None,
      "code=%s xor=%s" % (st.get("code"), st.get("xor_key")))
s2 = api.keygrab_start()
check("重复调用不会重抓", s2.get("ok") and (s2.get("already") or s2.get("done")), str(s2)[:70])

con = api._con()
rows = con.execute(
    "SELECT m.id, m.content, c.username FROM message m "
    "JOIN conversation c ON c.id = m.conversation_id "
    "WHERE m.base_type = 3 ORDER BY m.create_time DESC LIMIT 60").fetchall()
con.close()
from wxarchive.core import export as ex  # noqa: E402

picked = None
for mid, content, uname in rows:
    if ex.locate_image(uname or "", content or "", api.self_wxid):
        picked = int(mid)
        break
check("最近 60 条图片消息里找到本地 .dat", picked is not None,
      "%d 条里有 %d 条本地有图" % (len(rows), sum(
          1 for _, c, u in rows if ex.locate_image(u or "", c or "", api.self_wxid))))
if picked:
    t0 = time.time()
    r = api.image_of(picked, 460)
    check("image_of 返回 data URL", bool(r.get("ok")) and str(r.get("src", "")).startswith("data:image/"),
          "%.2fs %s" % (time.time() - t0, str(r.get("error", ""))[:60]))
    if r.get("ok"):
        n = len(r.get("src") or "")
        check("缩略图体积合理", 2000 < n < 900_000, "%d 字符" % n)
    t1 = time.time()
    r2 = api.image_of(picked, 460)
    check("二次命中缓存 < 50ms", (time.time() - t1) < 0.05,
          "%.3fs" % (time.time() - t1))
    big = api.image_of(picked, 1600)
    check("放大图能拿到", big.get("ok") and str(big.get("src", "")).startswith("data:image/"))
    check("缩略图不超过 300KB", len(r.get("src", "")) < 400_000,
          "%d 字符" % len(r.get("src", "")))

print("\n" + "=" * 72)
if fail:
    print("失败 %d 项：%s" % (len(fail), "、".join(fail)))
    sys.exit(1)
print("全部通过")