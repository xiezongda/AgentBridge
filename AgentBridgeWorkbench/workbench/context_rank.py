"""Offline retrieval for project context. No network or model calls."""

from datetime import datetime, timezone
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re

# Bilingual concept features provide a small default vocabulary without downloading
# an embedding model. An optional local word-vector table covers other domains.
_GROUPS = (
    "权限 授权 许可 permission permissions authorization",
    "审批 审核 批准 确认 approval approve confirmation",
    "异常 失败 报错 故障 错误 error errors failed failure crash",
    "超时 断线 断开 掉线 timeout disconnected disconnect",
    "重连 恢复 续接 resume reconnect recovery",
    "代理 vpn proxy",
    "接管 交接 切换 handoff takeover switch",
    "会话 对话 聊天 conversation chat session",
    "工作目录 工作区 工作路径 workspace workdir cwd",
    "记忆 上下文 背景资料 memory memories context",
    "历史 记录 归档 history archive",
    "决定 决策 选定 选用 decision decided",
    "进展 进度 现状 当前状态 progress status",
    "计划 待办 下一步 后续 todo plan next",
    "部署 发布 上线 deploy release publish",
    "测试 回归 验证 检验 test tests testing validate regression",
    "来源 证据 引用 出处 evidence citation source",
    "文献 论文 稿件 文章 manuscript paper article literature",
    "摘要 概述 概要 总结 summary abstract summarize",
    "图表 插图 图片 绘图 作图 plot figure chart",
    "中文 汉语 汉字 chinese",
    "英文 英语 english",
    "数据库 数据库文件 database sqlite",
    "预算 开销 花费 成本 budget cost costs",
)
_CONCEPTS = tuple(frozenset(group.split()) for group in _GROUPS)
_WORDS = re.compile(r"[a-z0-9_][a-z0-9_.-]*|[\u3400-\u9fff]+")
_STOP = set("the a an at of to is it in and this for how do i what my on with "
            "请问 我们 帮我 如何 这个 一下 什么 这些 可以 需要 进行 一个 现在 之前".split())


def instant(value, *, end=False):
    if not isinstance(value, str):
        raise ValueError("请使用 ISO 日期或带时区的时间。")
    try:
        dt = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        if end and len(value) == 10:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError("请使用 ISO 日期或带时区的时间。") from exc


def _terms(text):
    terms = set()
    for word in _WORDS.findall(text):
        if word[0].isascii():
            terms.add(word.strip(".-"))
            terms.update(re.split(r"[_\-.]+", word))
        else:
            terms.update(word[i:i+2] for i in range(len(word)-1))
    return terms - _STOP - {""}


def _concepts(text, terms):
    return {i for i, group in enumerate(_CONCEPTS)
            if group & terms or any(w in text for w in group if not w.isascii() and len(w) != 2)}


@lru_cache(maxsize=1)
def _load_vectors(path, mtime):
    vectors = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(vectors, dict) or not vectors:
        raise ValueError
    size = None
    result = {}
    for term, vector in vectors.items():
        if not term or not isinstance(vector, list) or not vector or not all(
                type(x) in (float, int) and math.isfinite(x) for x in vector):
            raise ValueError
        if size is None:
            size = len(vector)
        if len(vector) != size:
            raise ValueError
        norm = math.hypot(*vector)
        if not norm or not math.isfinite(norm):
            raise ValueError
        result[term.casefold()] = tuple(x / norm for x in vector)
    return result


def _vector_table():
    configured = os.getenv("AGENTBRIDGE_CONTEXT_VECTORS")
    if not configured:
        return {}
    try:
        path = Path(configured)
        if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
            raise ValueError
        return _load_vectors(path, path.stat().st_mtime_ns)
    except (ValueError, OSError, OverflowError, RecursionError) as exc:
        raise ValueError("请检查 AGENTBRIDGE_CONTEXT_VECTORS 指定的本地 UTF-8 JSON 词向量表及其维度。") from exc


def _pool(table, terms, text):
    vectors = [table[t] for t in sorted(terms | set(_WORDS.findall(text))) if t in table]
    if not vectors:
        return ()
    sums = tuple(map(sum, zip(*vectors)))
    norm = math.hypot(*sums)
    return tuple(x / norm for x in sums) if norm else ()


class Ranker:
    def __init__(self, query):
        self.query = query.strip().casefold()
        self.terms = _terms(self.query)
        self.concepts = _concepts(self.query, self.terms)
        self.cues = self.terms.union(*(_CONCEPTS[i] for i in self.concepts))
        self.table = _vector_table() if self.query else {}
        self.vector = _pool(self.table, self.terms, self.query) if self.table else ()
        self.now = datetime.now(timezone.utc)

    def rank(self, text, stamp, *, exact=None):
        """Return zero for no content match. Recency can only rerank matching items."""
        if not self.query:
            return 0, "未填写检索词"
        text = text.casefold()
        if exact is None:
            exact = self.query in text
        if not exact and not self.vector and not any(cue in text for cue in self.cues):
            return 0, "无相关内容"
        terms = _terms(text)
        hits = terms & self.terms
        concepts = _concepts(text, terms)
        shared = concepts & self.concepts
        cosine = len(shared) / math.sqrt(len(concepts) * len(self.concepts)) if shared else 0
        dense = 0
        if self.vector:
            vector = _pool(self.table, terms, text)
            dense = sum(x * y for x, y in zip(self.vector, vector))
        reasons = []
        if exact:
            reasons.append("全文短语命中")
        score = 40 if reasons else 0
        if hits:
            score += 30 * len(hits) / len(self.terms)
            reasons.append(f"关键词命中 {len(hits)}/{len(self.terms)}")
        if cosine:
            reasons.append(f"概念相似度 {cosine:.2f}")
        if dense >= 0.65:
            reasons.append(f"本地词向量相似度 {dense:.2f}")
        if not reasons:
            return 0, "无相关内容"
        score += 25 * max(cosine, dense if dense >= 0.65 else 0)
        if stamp:
            try:
                age = max(0, (self.now - instant(stamp)).days)
            except ValueError:
                reasons.append("原文时间未知")
            else:
                score += 5 / (1 + age / 30)
                reasons.append(f"距今 {age} 天")
        return round(score, 2), "，".join(reasons)


def _assertion(text):
    # Restrict automatic mutual exclusion to unambiguous pairs. Other
    # disagreements remain visible and can be explicitly superseded.
    line = re.sub(r"\s+", "", text.casefold().strip("。.!！ "))
    if "\n" in text or "？" in text or "?" in text:
        return None
    pair = re.fullmatch(r"([\w.-]+)[=：:](.+)", line)
    if pair and pair[1] not in ("决定", "决策", "偏好", "要求", "待办", "下一步", "decision", "todo"):
        return pair[1], pair[2]
    if re.fullmatch(r"(?:默认|请|始终|一律|必须|统一|使用|用|以|回复|回答|输出|语言|的|采用)*(?:中文|英文)(?:回答|回复|输出|交流)?", line):
        return "语言", "中文" if "中文" in line else "英文"
    directive = re.fullmatch(r"(?:请)?(必须|允许|禁止|不得|不要|请勿)(.+)", line)
    if directive:
        return directive[2], directive[1] in ("必须", "允许")


def flag_conflicts(rows):
    by_subject = {}
    for row in rows:
        if row["status"] != "active" or row["layer"] == "history":
            continue
        pair = _assertion(row["text"])
        if pair is None:
            continue
        subject, value = pair
        others = by_subject.setdefault(subject, [])
        for other, prior in others:
            if value != prior:
                row["conflicts"].append(other["key"])
                other["conflicts"].append(row["key"])
        others.append((row, value))
