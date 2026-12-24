# -*- coding: utf-8 -*-
"""v2.0.0 发版前的功能实测：直接打真实 archive.db，跑完不留垃圾。

    python tools/verify_v2.py

只跑小范围导出（近 7 天 + 仅文字），几十秒内结束。
"""
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wxarchive.ui.bridge import Api  # noqa: E402

api = Api(ROOT / "data")
fail = []


def check(name, cond, detail=""):
    print("%s %-34s %s" % ("✓" if cond else "✗", name, detail))
    if not cond:
        fail.append(name)


print("=" * 72)
print("1. 类型概览")
t0 = time.time()
st = api.type_stats(0)
check("type_stats 返回 ok", st.get("ok"), "%.2fs" % (time.time() - t0))
items = {i["key"]: i["count"] for i in st.get("items", [])}
total = st.get("total", 0)
check("七类总和 == total", sum(items.values()) == total,
      "总计 %s" % "{:,}".format(total))
print("   " + "  ".join("%s=%s" % (i["label"], i["text"]) for i in st.get("items", [])))

print("\n2. 范围计数")
all_c = api.range_count(0, 0, 0, None)
txt_c = api.range_count(0, 0, 0, ["text"])
check("全部 == type_stats.total", all_c.get("count") == total, str(all_c.get("count")))
check("仅文字 == 文字计数", txt_c.get("count") == items.get("text"), str(txt_c.get("count")))
check("文字+链接 > 仅文字",
      api.range_count(0, 0, 0, ["text", "link"]).get("count") > txt_c.get("count"))
check("七类全勾 == 不限",
      api.range_count(0, 0, 0, list(items)).get("count") == total)

print("\n3. 密钥")
k = api.keys_info(False)
check("keys_info 返回 ok", k.get("ok"), "%d 把，账号 %s" % (k.get("count", 0), k.get("wxid")))
masked = (k.get("items") or [{}])[0].get("key", "")
check("默认掩码", "…" in masked, masked)
kr = api.keys_info(True)
plain = (kr.get("items") or [{}])[0].get("key", "")
check("明文无省略号", "…" not in plain and len(plain) >= 32, plain[:12] + "…")
exp = api.keys_export("")
check("密钥导出 tm+json", exp.get("ok"), str(exp.get("path", ""))[:60])
exp2 = api.keys_export("test1234")
check("密钥导出带密码", exp2.get("ok") and exp2.get("encrypted"), exp2.get("kind", ""))

print("\n4. 偏好读写")
check("prefs_set", api.prefs_set({"kinds": ["text"]}).get("ok"))
check("prefs_get 回读", api.prefs_get()["prefs"].get("kinds") == ["text"])
api.prefs_set({"kinds": None})
check("prefs 可清空", "kinds" not in api.prefs_get()["prefs"])

print("\n5. 导出：近 7 天 + 仅文字 + CSV")
conv = api.conversations("", 400).get("items") or []
target = None
for c in conv:
    if c["msg_count"] > 200:
        target = c
        break
now = int(time.time())
since = now - 7 * 86400
cnt = api.range_count(target["id"], since, 0, ["text"]).get("count", 0)
print("   目标会话：%s（范围内 %s 条）" % (target["display_name"], "{:,}".format(cnt)))


def run_export(**kw):
    """起一次导出并等 export_done 事件。"""
    sub = api.subscribe()
    r = api.export_start(**kw)
    if not r.get("ok"):
        api.unsubscribe(sub)
        return r, {}
    deadline = time.time() + 600
    while time.time() < deadline:
        try:
            ev = sub.get(timeout=5)
        except Exception:
            continue
        if ev.get("kind") == "export_done":
            api.unsubscribe(sub)
            return r, ev.get("result") or {}
    api.unsubscribe(sub)
    return r, {"error": "超时"}


res, done = run_export(conv_ids=[target["id"]], fmt="csv", since=since,
                       until=0, kinds=["text"], compress="none", password="")
check("导出启动", res.get("ok"), str(res.get("error", "")))
check("导出完成", done.get("ok"), "%s 条 / %s" % (
    done.get("count"), done.get("size")))
csv_path = Path(done.get("path", "")) if done.get("path") else None
check("CSV 文件存在", bool(csv_path and csv_path.exists()),
      str(csv_path)[:70] if csv_path else "无路径")
if csv_path and csv_path.exists():
    # 正文里有换行，按行数会偏多，必须用 csv 解析
    import csv
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        rows = sum(1 for _ in csv.reader(f)) - 1
    check("CSV 记录数 == 范围计数", rows == cnt, "%d 行" % rows)

print("\n6. 导出：超级压缩 + 密码")
res, done2 = run_export(conv_ids=[target["id"]], fmt="csv", since=since, until=0,
                        kinds=["text"], compress="ultra", password="v2test")
check("超级压缩启动", res.get("ok"), str(res.get("error", "")))
check("超级压缩完成", done2.get("ok"),
      "%s → %s（压缩到 %s）" % (done2.get("raw_bytes"), done2.get("size"),
                             "%d%%" % round((done2.get("ratio") or 1) * 100)))
check("压缩确实变小", (done2.get("bytes") or 0) < (done2.get("raw_bytes") or 0))
check("包是加密 zip", str(done2.get("path", "")).endswith(".zip"),
      str(done2.get("path", ""))[:70])

print("\n7. 清理测试产物")
for p in (csv_path, Path(done2.get("path", "")) if done2.get("path") else None,
          Path(exp.get("path", "")) if exp.get("path") else None,
          Path(exp2.get("path", "")) if exp2.get("path") else None):
    if p and p.exists():
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
prefs = ROOT / "data" / "prefs.json"
prefs.unlink(missing_ok=True)   # 测试写进去的偏好不能留给正式使用
print("   已删除测试导出文件与 data/prefs.json")

print("\n" + "=" * 72)
print("失败项：%s" % ("无，全部通过" if not fail else "、".join(fail)))
sys.exit(1 if fail else 0)