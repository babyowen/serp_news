"""Reproducible per-day stratified sampling from the formal scoring batches."""
from collections import Counter, defaultdict, deque
from datetime import timedelta
import json

from batch_config import validate_date
from content_quality import body_rejection_reason
from news_freshness import SEARCH_SOURCES, eligible
from news_dates import BEIJING, reference_time
from scoring_quality.evidence import fingerprint

QUOTA = 25


def yesterday(now=None):
    return (reference_time(now).date() - timedelta(days=1)).isoformat()


def batches(root, day, topics):
    directory = root / validate_date(day)
    if directory.is_symlink():
        raise ValueError("业务日目录不可用")
    records, problems = {}, {}
    for topic in topics:
        path = directory / f"{day}_{topic}_scored.json"
        if path.parent != directory or path.is_symlink():
            problems[topic] = "路径无效"
            continue
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise ValueError()
            records[topic] = rows
        except FileNotFoundError:
            problems[topic] = "未找到评分文件"
        except (ValueError, OSError):
            problems[topic] = "评分文件无法读取"
    return records, problems


def excluded(row, day):
    source = row.get("sourceapi")
    if source == "deepseek_search" and row.get("ds_daily") is not True:
        return "DS 试验"
    if source == "官网抓取":
        return "官网固定赋分"
    if not isinstance(source, str) or source not in SEARCH_SOURCES | {"极致了api"}:
        return "来源无法核实"
    status = row.get("score_status")
    if status == "skipped_context_limit":
        return "上下文超限"
    if status == "failed":
        return "评分失败"
    body = row.get("content")
    if (not isinstance(body, str) or not body.strip() or body_rejection_reason(body, row.get("title"))
            or status in ("empty_content", "invalid_content", "incomplete_content")):
        return "正文无效"
    if row.get("fetchdate") != day or not row.get("link") or not eligible(row):
        return "日期或链接无法核实"
    if status != "ok" or type(row.get("score")) is not int or not 0 <= row["score"] <= 5:
        return "未有效评分"


def sample(day, records):
    """Stable random order within topics, rotate across topics before taking seconds."""
    validate_date(day)
    omitted = Counter()
    groups = {"high": defaultdict(list), "low": defaultdict(list)}
    seen = set()
    for topic, rows in records.items():
        for row in rows:
            reason = excluded(row, day)
            if reason:
                omitted[reason] += 1
                continue
            identity = fingerprint([day, topic, row["link"]])
            if identity in seen:
                omitted["重复记录"] += 1
                continue
            seen.add(identity)
            key = "high" if row["score"] >= 4 else "low"
            groups[key][topic].append(dict(id=identity, topic=topic, row=row))
    result = dict(day=day, excluded=dict(omitted), groups={})
    for key, buckets in groups.items():
        available = {t: len(rows) for t, rows in buckets.items()}
        for rows in buckets.values():
            rows.sort(key=lambda item: item["id"])
        queue = deque(sorted(buckets, key=lambda t: fingerprint([day, key, t])))
        chosen = []
        while queue and len(chosen) < QUOTA:
            topic = queue.popleft()
            chosen.append(buckets[topic].pop())
            if buckets[topic]:
                queue.append(topic)
        result["groups"][key] = dict(available=sum(available.values()), topics=available,
                                     picked=chosen, missing=QUOTA-len(chosen),
                                     by_topic=dict(Counter(c["topic"] for c in chosen)),
                                     threes=sum(c["row"]["score"] == 3 for c in chosen))
    return result
