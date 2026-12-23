# -*- coding: utf-8 -*-
"""探针：确认 Msg_<hash> 分表与会话 id 的对应关系。

微信 4.x 把每个会话的消息放进独立表，表名形如 Msg_<32位hex>。
必须搞清楚这个 hex 是什么的哈希，否则无法把消息归到会话上。
"""
import hashlib
import sqlite3
import sys

out = sys.argv[1] if len(sys.argv) > 1 else "out"

con = sqlite3.connect(out + r"\session\session.db")
users = [r[0] for r in con.execute("SELECT username FROM SessionTable").fetchall()]
con.close()
print("SessionTable 会话数:", len(users))
print("样本:", users[:4])

con = sqlite3.connect(out + r"\message\message_4.db")
tables = [r[0] for r in con.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")]
con.close()
hashes = {t[4:].lower() for t in tables}
print("Msg_ 表数:", len(hashes), " 样本:", list(hashes)[:3])


def md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


trials = {
    "md5(username)": lambda u: md5(u),
    "md5(lower(username))": lambda u: md5(u.lower()),
    "md5(sha256(username))": lambda u: md5(hashlib.sha256(u.encode()).hexdigest()),
    "md5(md5(username))": lambda u: md5(md5(u)),
}
for name, fn in trials.items():
    hit = sum(1 for u in users if fn(u) in hashes)
    print("  %-26s 命中 %d/%d" % (name, hit, len(users)))

matched = [u for u in users if md5(u) in hashes]
print("\nmd5 直接命中示例:", matched[:3])
if matched:
    u = matched[0]
    h = md5(u)
    con = sqlite3.connect(out + r"\message\message_4.db")
    n = con.execute('SELECT COUNT(*) FROM "Msg_%s"' % h).fetchone()[0]
    print("会话 %s -> 表 Msg_%s，%d 行" % (u, h[:10], n))
    print("该表最近 2 条:")
    for row in con.execute(
            'SELECT create_time, local_type, substr(message_content,1,30) '
            'FROM "Msg_%s" ORDER BY create_time DESC LIMIT 2' % h):
        print("   ", row)
    con.close()