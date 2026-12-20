"""本地方法索引：按连续词、中文片段和英文标识寻找摘要。"""
from __future__ import annotations

import re

_WORDS = re.compile(r"[\u3400-\u9fff]+|[a-z0-9_]+(?:[.-][a-z0-9_]+)*[+#%]*")
_HAN = re.compile(r"[\u3400-\u9fff]+")
_STOP = frozenset(("一个", "这个", "那个", "怎样", "怎么", "如何", "能否", "请帮", "帮我", "希望",
                   "需要", "方法", "步骤", "一下", "进行", "使用", "可以", "现在", "什么", "关于"))


def terms(query):
    query = " ".join(query.casefold().split())[:400]
    return query, tuple(word for word in _WORDS.findall(query) if word not in _STOP)


def rank(query, words, metadata, method, *, partial=False):
    fields = tuple(value.casefold() for value in metadata)
    if query in fields[0]:
        return 200
    if any(query in value for value in fields[1:]):
        return 150
    if not words:
        return 0
    method = (method or "").casefold()
    method_words = None
    total = 0
    strong = missed = False
    for word in words:
        han = bool(_HAN.fullmatch(word))
        if any(word in field for field in fields):
            total += 32
            strong |= len(word) >= 3 if han else len(word) >= 4 and any(
                word in _WORDS.findall(field) for field in fields)
            continue
        if not han:
            if method_words is None:
                method_words = set(_WORDS.findall(method))
            if word in method_words:
                total += 10
                continue
        # 方法中的短片段可补足组合，但不把粘贴的整个方法正文匹配成摘要。
        elif method.strip() != query and len(word) >= 2 and word in method:
            total += 10
            continue
        elif len(word) >= 4:
            pairs = {word[i:i + 2] for i in range(len(word) - 1)} - _STOP
            hits = sum(any(pair in field for field in fields) for pair in pairs)
            if hits >= 2:
                total += min(hits, 5) * 4
                strong = True
                continue
        if not partial:
            return 0
        missed = True
    # 主动提示允许来源话术或并列要求不匹配，但一个偶然重合的短词不算方法命中。
    if missed:
        return total / (total + 8) if strong else 0  # 部分匹配仍排序，但不压过完整匹配。
    return total
