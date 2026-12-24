# -*- coding: utf-8 -*-
"""归档库结构。

设计目标：一次解密之后，所有查询都只碰这个库，不再回头读微信。

表关系：
    account 1─n conversation 1─n message
    account 1─n contact
    conversation n─n contact（群成员）
    message 1─1 message_fts（外部内容全文索引）

三条硬约束：
  * server_id 是跨分片唯一的消息身份，去重只能用它（local_id 只在单表内唯一）
  * create_time 是秒级时间戳，索引用 (conversation_id, create_time)
  * 全文索引用 trigram，中文任意子串可命中；两字以内查询由调用方回退到 LIKE
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1

DDL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS account (
    id          INTEGER PRIMARY KEY,
    wxid        TEXT UNIQUE NOT NULL,
    display_name TEXT,
    avatar      BLOB,
    db_storage  TEXT,
    first_sync  INTEGER,
    last_sync   INTEGER
);

CREATE TABLE IF NOT EXISTS contact (
    id           INTEGER PRIMARY KEY,
    account_id   INTEGER NOT NULL REFERENCES account(id) ON DELETE CASCADE,
    username     TEXT NOT NULL,
    display_name TEXT,      -- 备注优先，其次昵称
    remark       TEXT,
    nickname     TEXT,
    alias        TEXT,
    local_type   INTEGER,
    head_url     TEXT,
    UNIQUE(account_id, username)
);
CREATE INDEX IF NOT EXISTS ix_contact_name ON contact(account_id, display_name);
-- 消息列表要按 sender 回查昵称，没有它就变成每行一次全表扫
CREATE INDEX IF NOT EXISTS ix_contact_username ON contact(account_id, username);

CREATE TABLE IF NOT EXISTS conversation (
    id             INTEGER PRIMARY KEY,
    account_id     INTEGER NOT NULL REFERENCES account(id) ON DELETE CASCADE,
    username       TEXT NOT NULL,
    display_name   TEXT,
    kind           TEXT NOT NULL DEFAULT 'friend',   -- friend|group|official|system
    is_hidden      INTEGER DEFAULT 0,
    last_time      INTEGER DEFAULT 0,
    last_summary   TEXT,
    msg_count      INTEGER DEFAULT 0,
    UNIQUE(account_id, username)
);
CREATE INDEX IF NOT EXISTS ix_conv_time ON conversation(account_id, last_time DESC);

CREATE TABLE IF NOT EXISTS group_member (
    conversation_id INTEGER NOT NULL REFERENCES conversation(id) ON DELETE CASCADE,
    username        TEXT NOT NULL,
    display_name    TEXT,
    PRIMARY KEY(conversation_id, username)
);

CREATE TABLE IF NOT EXISTS message (
    id             INTEGER PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversation(id) ON DELETE CASCADE,
    server_id      TEXT,
    local_id       INTEGER,
    sort_seq       INTEGER,
    create_time    INTEGER NOT NULL,
    base_type      INTEGER NOT NULL,     -- local_type 低 32 位
    sub_type       INTEGER NOT NULL DEFAULT 0,   -- local_type 高 32 位
    sender         TEXT,                 -- 群聊里的实际发送者
    content        TEXT,                 -- 已解压的原始正文
    fts_text       TEXT,                 -- 只放可读文本，供全文索引
    extra          TEXT                  -- 原始字段的 JSON，供后续解析复用
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_msg_server
    ON message(conversation_id, server_id) WHERE server_id IS NOT NULL AND server_id <> '';
CREATE INDEX IF NOT EXISTS ix_msg_time ON message(conversation_id, create_time);
CREATE INDEX IF NOT EXISTS ix_msg_sender ON message(sender);
-- 按数据类型筛选（导出、会话内过滤）要靠它，否则每条筛选都得全表扫
CREATE INDEX IF NOT EXISTS ix_msg_kind
    ON message(conversation_id, base_type, sub_type);

CREATE TABLE IF NOT EXISTS attachment (
    id          INTEGER PRIMARY KEY,
    message_id  INTEGER REFERENCES message(id) ON DELETE CASCADE,
    md5         TEXT,
    kind        TEXT,          -- image|voice|video|file
    local_path  TEXT,          -- 原件路径（索引模式）
    size        INTEGER,
    archived    INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_att_md5 ON attachment(md5);

CREATE TABLE IF NOT EXISTS sync_log (
    id        INTEGER PRIMARY KEY,
    started   INTEGER,
    finished  INTEGER,
    added     INTEGER DEFAULT 0,
    status    TEXT,
    detail    TEXT
);
"""

FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(
    spaced,
    content='',
    tokenize='unicode61'
);
"""

FTS_TRIGGERS = ""  # 索引由 build_index 批量补，不用触发器


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def fts_available(con: sqlite3.Connection) -> str | None:
    """FTS5 是否可用。返回分词方案标识，None 表示不支持。"""
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS __fts_probe USING fts5(x, tokenize='unicode61')")
        con.execute("DROP TABLE __fts_probe")
        return "char-phrase"
    except sqlite3.Error:
        return None


TOKENIZER_TAG = "char-phrase"


def init(con: sqlite3.Connection) -> str:
    con.executescript(DDL)
    tokenizer = fts_available(con)
    old = con.execute("SELECT value FROM meta WHERE key='tokenizer'").fetchone()
    old = old[0] if old else None
    # 分词方案变了就把旧索引丢掉，下次 build_index 会按新方案全量重建
    if tokenizer and old and old != tokenizer:
        con.execute("DROP TABLE IF EXISTS message_fts")
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('fts_upto', '0')")
    if tokenizer:
        con.executescript(FTS_DDL)
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),))
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('tokenizer', ?)",
                (tokenizer or "none",))
    con.commit()
    return tokenizer or "none"


def build_index(con: sqlite3.Connection, batch: int = 20000, progress=None) -> int:
    """把还没进索引的消息补进去，返回本次新索引的条数。

    索引形态：中文逐字切、英文按词切，用空格连起来存进 contentless 的 FTS 表。
    查询时同样切分并加引号构成短语，靠 FTS5 的“相邻匹配”实现任意长度的子串查找。

    为什么不用 trigram：它要求查询至少 3 个字符，"红包""转账"这类两字词只能
    退化成全表 LIKE。实测 58 万条消息上 LIKE 要 1.9 秒，而短语匹配是几十毫秒。
    """
    from .content import spaced

    row = con.execute("SELECT value FROM meta WHERE key='fts_upto'").fetchone()
    upto = int(row[0]) if row and row[0] else 0
    total_new = 0
    try:
        pending = con.execute(
            "SELECT COUNT(*) FROM message WHERE id > ? AND fts_text <> '' AND fts_text IS NOT NULL",
            (upto,)).fetchone()[0]
    except sqlite3.Error:
        return 0
    if not pending:
        return 0
    done = 0
    while done < pending:
        rows = con.execute(
            "SELECT id, fts_text FROM message WHERE id > ? AND fts_text <> '' "
            "AND fts_text IS NOT NULL ORDER BY id LIMIT ?", (upto, batch)).fetchall()
        if not rows:
            break
        payload = [(r[0], spaced(r[1])) for r in rows]
        con.executemany("INSERT INTO message_fts(rowid, spaced) VALUES(?,?)", payload)
        con.commit()
        upto = rows[-1][0]
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('fts_upto', ?)", (str(upto),))
        con.commit()
        done += len(rows)
        total_new += len(rows)
        if progress:
            progress(done, pending)
    return total_new


def drop_index(con: sqlite3.Connection) -> None:
    """清空全文索引，下次 build_index 会全量重建。"""
    con.execute("DROP TABLE IF EXISTS message_fts")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('fts_upto', '0')")
    con.commit()


def stats(con: sqlite3.Connection) -> dict:
    def one(sql: str) -> int:
        try:
            return con.execute(sql).fetchone()[0] or 0
        except sqlite3.Error:
            return 0
    return {
        "contacts": one("SELECT COUNT(*) FROM contact"),
        "conversations": one("SELECT COUNT(*) FROM conversation"),
        "messages": one("SELECT COUNT(*) FROM message"),
        "media": one("SELECT COUNT(*) FROM attachment"),
        "db_bytes": Path(con.execute("PRAGMA database_list").fetchone()[2]).stat().st_size
        if con.execute("PRAGMA database_list").fetchone()[2] else 0,
    }