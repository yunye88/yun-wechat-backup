# -*- coding: utf-8 -*-
"""消息正文解码与类型解析。

两个必须处理对的细节：

1. **正文几乎总是 zstd 压缩的**（连纯文本也是），头部 `28 b5 2f fd`。
   不解压就会把整条消息当成二进制丢掉，而且不报错。

2. **`local_type` 是位域**，不是枚举：
       高 32 位 = 子类型，低 32 位 = 基础类型
   例如 244813135921 = (57 << 32) | 49，即「基础类型 49 + 子类型 57」，
   实际含义是引用回复。直接按 local_type 做分类会把这类消息全部漏掉。
"""
from __future__ import annotations

import json
import re

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
MAX_DECODED = 4 * 1024 * 1024     # 单条正文解压上限，防炸弹
SENDER_PREFIX = re.compile(r"^([A-Za-z0-9_@\-\.]{2,64}):\n")


# --------------------------------------------------------------------------
# 解压
# --------------------------------------------------------------------------
def decode_text(value) -> str:
    """把库里的 message_content 还原成字符串。任何异常都退化成空串。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        raw = bytes(value)
    except (TypeError, ValueError):
        return ""
    if not raw:
        return ""
    if raw[:4] == ZSTD_MAGIC:
        try:
            import zstandard
            size = zstandard.frame_content_size(raw)
            if size is not None and size > MAX_DECODED:
                return ""
            return zstandard.ZstdDecompressor().decompress(
                raw, max_output_size=MAX_DECODED).decode("utf-8", "ignore")
        except Exception:
            return raw.decode("utf-8", "ignore")
    return raw.decode("utf-8", "ignore")


# --------------------------------------------------------------------------
# 类型
# --------------------------------------------------------------------------
def split_type(local_type: int | None) -> tuple[int, int]:
    """拆出 (基础类型, 子类型)。"""
    if not local_type:
        return 0, 0
    lt = int(local_type)
    return lt & 0xFFFFFFFF, lt >> 32


BASE_KIND = {
    1: "text",
    3: "image",
    34: "voice",
    37: "friend_request",
    42: "card",
    43: "video",
    47: "sticker",
    48: "location",
    49: "app",
    50: "voip",
    10000: "system",
    10002: "system",
    10003: "system",
}

# 基础类型 49（应用/复合消息）的子类型
SUB_KIND = {
    5: "link",
    6: "file",
    8: "sticker",
    19: "forward",
    33: "miniapp",
    36: "miniapp",
    57: "quote",
    2000: "transfer",
    2001: "redpacket",
    2003: "redpacket",
}


def kind_of(local_type: int | None) -> str:
    base, sub = split_type(local_type)
    if base == 49:
        return SUB_KIND.get(sub, "app")
    return BASE_KIND.get(base, "other")


KIND_LABEL = {
    "text": "", "image": "[图片]", "voice": "[语音]", "video": "[视频]",
    "file": "[文件]", "link": "[链接]", "forward": "[合并转发]",
    "quote": "[引用]", "sticker": "[表情]", "location": "[位置]",
    "card": "[名片]", "voip": "[通话]", "transfer": "[转账]",
    "redpacket": "[红包]", "miniapp": "[小程序]", "system": "[系统消息]",
    "friend_request": "[好友申请]", "app": "[应用消息]", "other": "[未知消息]",
}


# --------------------------------------------------------------------------
# 会话内显示
# --------------------------------------------------------------------------
def strip_sender(text: str) -> tuple[str | None, str]:
    """群消息正文常以 `发送者:\\n` 开头，剥掉它并返回发送者。"""
    if not text:
        return None, text
    match = SENDER_PREFIX.match(text)
    if not match:
        return None, text
    rest = text[match.end():]
    if not rest:
        return None, text
    return match.group(1), rest


def summary(text: str, kind: str, limit: int = 60) -> str:
    """会话列表用的一行摘要。"""
    label = KIND_LABEL.get(kind, "")
    body = (text or "").replace("\n", " ").strip()
    if kind == "text":
        out = body
    elif kind in ("file", "link") and body:
        out = "%s %s" % (label, body)
    elif kind in ("quote", "forward") and body:
        out = "%s %s" % (label, body)
    else:
        out = label or body
    if len(out) > limit:
        out = out[:limit] + "…"
    return out


def parse_extra(row: dict) -> str:
    """保留原始字段，后续要做附件/引用解析时不用再解密一遍。"""
    keys = ("local_id", "server_id", "sort_seq", "real_sender_id", "status",
            "server_seq", "origin_source", "packed_info_data", "compress_content")
    out = {}
    for key in keys:
        if key not in row:
            continue
        value = row[key]
        if isinstance(value, (bytes, bytearray)):
            if len(value) <= 4096:
                out[key] = bytes(value).hex()
        elif isinstance(value, (int, float, str)):
            out[key] = value
    return json.dumps(out, ensure_ascii=False, separators=(",", ":")) if out else ""


def extract_md5(*candidates) -> str | None:
    """从若干 blob/字符串里捞出 32 位十六进制 md5，用于关联媒体文件。"""
    pattern = re.compile(rb"(?<![0-9a-fA-F])([0-9a-f]{32})(?![0-9a-fA-F])")
    for item in candidates:
        if not item:
            continue
        raw = item.encode("utf-8", "ignore") if isinstance(item, str) else bytes(item)
        found = pattern.search(raw)
        if found:
            return found.group(1).decode()
    return None


# --------------------------------------------------------------------------
# 可搜索文本
# --------------------------------------------------------------------------
TAG_RE = re.compile(
    r"<(title|descr|filename|nickname|displayname|sourcename)>"
    r"(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</\1>", re.S)
NO_INDEX_TYPES = {3, 34, 43, 47, 48, 50}       # 图片/语音/视频/表情/位置/通话


def readable(text: str, base_type: int, sub_type: int = 0) -> str:
    """给全文索引挑出真正值得搜的文字。

    图片和卡片的正文是几百字节的 XML，里面有 aeskey、cdnurl、thumburl，
    把它们切进三元组索引只会让索引膨胀几倍，永远也不会有人去搜这些串。
    这里只留下标题、描述、文件名这类人看得懂的部分。
    """
    if not text:
        return ""
    if base_type == 1:
        return text
    if base_type in NO_INDEX_TYPES:
        return ""
    stripped = text.lstrip()
    if stripped.startswith("<"):
        parts = [v.strip() for _, v in TAG_RE.findall(text) if v and v.strip()]
        return " ".join(parts)[:1000]
    return text[:1000]


# --------------------------------------------------------------------------
# 分词：中文逐字、英文按词
# --------------------------------------------------------------------------
_SEG = re.compile(
    r"[A-Za-z0-9_]+"
    r"|[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]"
)


def spaced(text: str) -> str:
    """把文本切成"空格分隔的原子"，写进 FTS 索引。

    "微信转账" → "微 信 转 账"，"wxid_abc" → "wxid_abc"。
    这样任意长度的查询都能用短语相邻匹配命中，不必依赖 trigram 的最短三字符限制。
    """
    if not text:
        return ""
    return " ".join(_SEG.findall(text))


def phrase(query: str) -> str:
    """把用户输入转成 FTS5 短语查询。"""
    tokens = _SEG.findall(query)
    if not tokens:
        return ""
    return '"%s"' % " ".join(tokens)