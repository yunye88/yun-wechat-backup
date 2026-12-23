# -*- coding: utf-8 -*-
"""把解密后的微信库读进归档库。

数据来源与去向：

    contact.db   → contact / group_member
    session.db   → conversation
    message_N.db → message + attachment

幂等：所有写入都是 upsert 或 INSERT OR IGNORE，同一份快照重复跑结果不变，
所以增量同步只需要"再跑一遍"，不需要维护断点。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .content import decode_text, extract_md5, kind_of, parse_extra, split_type, strip_sender
from .content import readable as make_readable
from .content import summary as make_summary

MSG_TABLE_RE = re.compile(r"^Msg_[0-9a-fA-F]{32}$")


def _quote(name: str) -> str:
    """安全地把表名拼进 SQL；表名不能用占位符。"""
    if not MSG_TABLE_RE.match(name):
        raise ValueError("非法的消息表名: %s" % name)
    return '"%s"' % name


def classify(username: str) -> str:
    if not username:
        return "system"
    if username.endswith("@chatroom"):
        return "group"
    if username.startswith("gh_"):
        return "official"
    if username in ("filehelper", "medianote", "floatbottle", "weixin", "qqmail",
                    "fmessage", "newsapp", "notifymessage", "weibo"):
        return "system"
    return "friend"


@dataclass
class IngestStats:
    contacts: int = 0
    conversations: int = 0
    messages: int = 0
    attachments: int = 0
    skipped: int = 0


class Ingestor:
    def __init__(self, con: sqlite3.Connection, wxid: str, log=None):
        self.con = con
        self.wxid = wxid
        self.log = log or (lambda msg: None)
        self.account_id = 0
        self._conv_cache: dict[str, int] = {}
        self._name_cache: dict[str, str] = {}
        self._sender_index: dict[int, str] = {}

    # -- 账号 ---------------------------------------------------------
    def ensure_account(self, db_storage: str, display_name: str = "") -> int:
        now = int(time.time())
        row = self.con.execute("SELECT id FROM account WHERE wxid = ?", (self.wxid,)).fetchone()
        if row:
            self.account_id = row[0]
            self.con.execute(
                "UPDATE account SET last_sync = ?, db_storage = ?, "
                "display_name = COALESCE(NULLIF(?, ''), display_name) WHERE id = ?",
                (now, db_storage, display_name, self.account_id))
        else:
            cur = self.con.execute(
                "INSERT INTO account(wxid, display_name, db_storage, first_sync, last_sync) "
                "VALUES(?,?,?,?,?)",
                (self.wxid, display_name, db_storage, now, now))
            self.account_id = cur.lastrowid
        self.con.commit()
        return self.account_id

    # -- 联系人 -------------------------------------------------------
    def load_contacts(self, contact_db: str) -> int:
        con = sqlite3.connect(contact_db)
        con.row_factory = sqlite3.Row
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(contact)")}
            wanted = [c for c in ("username", "remark", "nick_name", "alias",
                                  "local_type", "small_head_url", "big_head_url") if c in cols]
            if "username" not in wanted:
                return 0
            sql = "SELECT %s FROM contact" % ", ".join('"%s"' % c for c in wanted)
            rows = con.execute(sql).fetchall()
            batch = []
            for row in rows:
                item = dict(row)
                username = item.get("username") or ""
                if not username:
                    continue
                remark = (item.get("remark") or "").strip()
                nick = (item.get("nick_name") or "").strip()
                display = remark or nick or username
                head = item.get("small_head_url") or item.get("big_head_url") or ""
                self._name_cache[username] = display
                batch.append((self.account_id, username, display, remark, nick,
                              item.get("alias") or "", item.get("local_type") or 0, head))
            self.con.executemany(
                "INSERT INTO contact(account_id, username, display_name, remark, nickname, "
                "alias, local_type, head_url) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id, username) DO UPDATE SET "
                "display_name=excluded.display_name, remark=excluded.remark, "
                "nickname=excluded.nickname, alias=excluded.alias, "
                "local_type=excluded.local_type, head_url=excluded.head_url",
                batch)
            self.con.commit()
            self.log("联系人 %d" % len(batch))
            return len(batch)
        finally:
            con.close()

    def load_group_members(self, contact_db: str) -> int:
        """群成员表在不同版本列名会变，按可用列尽量加载。"""
        con = sqlite3.connect(contact_db)
        try:
            try:
                cols = {r[1] for r in con.execute("PRAGMA table_info(chatroom_member)")}
            except sqlite3.Error:
                return 0
            if not cols:
                return 0
            cid_col = next((c for c in ("chatroom_id", "chat_room_id", "room_id") if c in cols), None)
            mem_col = next((c for c in ("member_id", "username", "member_name") if c in cols), None)
            if not cid_col or not mem_col:
                self.log("群成员表列名未识别，跳过（不影响消息）")
                return 0
            names = {}
            for row in con.execute('SELECT "%s", "%s" FROM chatroom_member'
                                   % (cid_col, mem_col)):
                names.setdefault(row[0], []).append(row[1])
            total = 0
            for room, members in names.items():
                conv_id = self._conv_cache.get(str(room))
                if not conv_id:
                    continue
                self.con.executemany(
                    "INSERT OR REPLACE INTO group_member(conversation_id, username, display_name) "
                    "VALUES(?,?,?)",
                    [(conv_id, m, self._name_cache.get(m, m)) for m in members])
                total += len(members)
            self.con.commit()
            return total
        finally:
            con.close()

    # -- 会话 ---------------------------------------------------------
    def load_sessions(self, session_db: str) -> int:
        con = sqlite3.connect(session_db)
        con.row_factory = sqlite3.Row
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(SessionTable)")}
            if "username" not in cols:
                return 0
            wanted = [c for c in ("username", "last_timestamp", "summary",
                                  "is_hidden", "unread_count") if c in cols]
            rows = con.execute(
                "SELECT %s FROM SessionTable" % ", ".join('"%s"' % c for c in wanted)).fetchall()
            batch = []
            for row in rows:
                item = dict(row)
                username = item["username"]
                display = self._name_cache.get(username, username)
                batch.append((
                    self.account_id, username, display, classify(username),
                    int(item.get("is_hidden") or 0),
                    int(item.get("last_timestamp") or 0),
                    (item.get("summary") or "")[:200],
                ))
            self.con.executemany(
                "INSERT INTO conversation(account_id, username, display_name, kind, "
                "is_hidden, last_time, last_summary) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id, username) DO UPDATE SET "
                "display_name=excluded.display_name, kind=excluded.kind, "
                "is_hidden=excluded.is_hidden, last_time=MAX(conversation.last_time, excluded.last_time), "
                "last_summary=CASE WHEN excluded.last_summary <> '' "
                "THEN excluded.last_summary ELSE conversation.last_summary END",
                batch)
            self.con.commit()
            self._refresh_conv_cache()
            self.log("会话 %d" % len(batch))
            return len(batch)
        finally:
            con.close()

    def _refresh_conv_cache(self) -> None:
        self._conv_cache = {
            row[0]: row[1] for row in self.con.execute(
                "SELECT username, id FROM conversation WHERE account_id = ?", (self.account_id,))
        }

    def _ensure_conversation(self, username: str) -> int:
        conv_id = self._conv_cache.get(username)
        if conv_id:
            return conv_id
        display = self._name_cache.get(username, username)
        cur = self.con.execute(
            "INSERT INTO conversation(account_id, username, display_name, kind) "
            "VALUES(?,?,?,?) ON CONFLICT(account_id, username) DO NOTHING",
            (self.account_id, username, display, classify(username)))
        if cur.rowcount:
            conv_id = cur.lastrowid
        else:
            conv_id = self.con.execute(
                "SELECT id FROM conversation WHERE account_id = ? AND username = ?",
                (self.account_id, username)).fetchone()[0]
        self._conv_cache[username] = conv_id
        return conv_id

    # -- 消息 ---------------------------------------------------------
    def _load_sender_index(self, con: sqlite3.Connection) -> None:
        try:
            for rowid, name in con.execute("SELECT rowid, user_name FROM Name2Id"):
                self._sender_index[int(rowid)] = name
        except sqlite3.Error:
            pass

    def load_messages(self, message_db: str, progress=None) -> IngestStats:
        """读一个消息分片。"""
        stats = IngestStats()
        con = sqlite3.connect(message_db)
        con.row_factory = sqlite3.Row
        try:
            self._load_sender_index(con)
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\'")]
            tables = [t for t in tables if MSG_TABLE_RE.match(t)]
            # 表名 = Msg_<md5(username)>，用已知 username 反查
            by_hash = {__import__("hashlib").md5(u.encode()).hexdigest(): u
                       for u in self._name_cache}
            # session 里出现但 contact 里没有的，也要能落库
            for name, _cid in list(self._conv_cache.items()):
                by_hash.setdefault(__import__("hashlib").md5(name.encode()).hexdigest(), name)
            if not by_hash:
                self.log("没有可用的会话名，先加载联系人/会话再读消息")
                return stats

            total_tables = len(tables)
            for index, table in enumerate(tables, 1):
                if progress:
                    progress(index, total_tables, table)
                digest = table[4:].lower()
                username = by_hash.get(digest)
                if not username:
                    stats.skipped += 1
                    continue
                conv_id = self._ensure_conversation(username)
                stats.messages += self._read_table(con, table, conv_id, username, stats)
                self.con.commit()
            return stats
        finally:
            con.close()

    def _read_table(self, con: sqlite3.Connection, table: str, conv_id: int,
                    username: str, stats: IngestStats) -> int:
        sql = ('SELECT local_id, server_id, local_type, sort_seq, real_sender_id, '
               'create_time, message_content, compress_content, packed_info_data, source '
               'FROM %s' % _quote(table))
        try:
            cursor = con.execute(sql)
        except sqlite3.Error:
            # 老版本分片可能缺列，退化成只取必要字段
            try:
                cursor = con.execute(
                    "SELECT local_id, server_id, local_type, create_time, message_content "
                    "FROM %s" % _quote(table))
            except sqlite3.Error:
                return 0

        rows = []
        newest = 0
        last_summary = ""
        for row in cursor:
            item = dict(row)
            raw = item.get("message_content")
            text = decode_text(raw)
            if item.get("compress_content"):
                extra_text = decode_text(item["compress_content"])
                if extra_text and not text:
                    text = extra_text

            sender, body = strip_sender(text)
            if not sender and item.get("real_sender_id"):
                sender = self._sender_index.get(int(item["real_sender_id"]))
            # 单聊里 sender 就是对方
            if not sender:
                sender = username if not username.endswith("@chatroom") else None

            local_type = int(item.get("local_type") or 0)
            base_type, sub_type = split_type(local_type)
            kind = kind_of(local_type)

            server_id = item.get("server_id")
            server_id = str(server_id) if server_id not in (None, 0, "", "0") else ""
            if not server_id:
                # 没有服务端 id 的消息用会话+本地序号合成稳定键，保证幂等
                server_id = "L%d" % int(item.get("local_id") or 0)

            created = int(item.get("create_time") or 0)
            rows.append((conv_id, server_id, int(item.get("local_id") or 0),
                         int(item.get("sort_seq") or 0), created, base_type, sub_type,
                         sender, body, make_readable(body, base_type, sub_type),
                         parse_extra(item)))
            if created > newest:
                newest = created
                last_summary = make_summary(body, kind)

        if not rows:
            return 0

        cur = self.con.executemany(
            "INSERT OR IGNORE INTO message(conversation_id, server_id, local_id, sort_seq, "
            "create_time, base_type, sub_type, sender, content, fts_text, extra) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
        added = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

        if newest:
            self.con.execute(
                "UPDATE conversation SET last_time = MAX(last_time, ?), "
                "msg_count = (SELECT COUNT(*) FROM message WHERE conversation_id = ?) "
                "WHERE id = ?", (newest, conv_id, conv_id))
            if last_summary:
                self.con.execute(
                    "UPDATE conversation SET last_summary = ? "
                    "WHERE id = ? AND last_time <= ? AND last_summary = ''",
                    (last_summary, conv_id, newest))
        return max(added, len(rows))