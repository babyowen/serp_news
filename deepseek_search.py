"""Optional DeepSeek Search provider for the daily keyword batch."""
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import socket
from urllib.parse import urlsplit

import requests

from government_affairs_pipeline import atomic_json
from news_dates import reference_time

ENDPOINT = "https://api.deepseek.com/v1/tools/search"
LIMIT = 50

# Non-article routes encountered in the search trial (including stalled quote pages).
# Applies to URLs, never to a topic, a bank name or a news headline.
DATA_PAGES = {
    "emweb.securities.eastmoney.com": (
        r"/(?:pc_[a-z]*f10/pages/.*|(?:businessanalysis|industryanalysis|capitalstockstructure|"
        r"bonusfinancing|companyprofile|coreconception|financeanalysis|holderresearch)/index/?)"
    ),
    "data.eastmoney.com": r"/(?:stockcalendar|rzrq/detail)/\d+\.html",
    "finance.baidu.com": r"/stock/[a-z]+-\d+/?",
    "q.stock.sohu.com": (
        r"/(?:app2/mpsstrade\.up|cn/\d{6}/(?:(?:index|lshq|gsjj|cwzb|gdgd)\.shtml)?)"
    ),
    "stock.quote.stockstar.com": r"/(?:finance/summary_)?\d+\.shtml",
    "vip.stock.finance.sina.com.cn": (
        r"/(?:moneyflow/?|quotes_service/view/(?:cn_bill|vms_tradedetail)\.php)"
    ),
    "stock.finance.sina.com.cn": r"/hkstock/quotes/\d+\.html",
    "quotes.sina.cn": r"/(?:hs|hk)/company/quotes/view/(?:sh|sz|hk)?\d+/?",
    "stockpage.10jqka.com.cn": r"/(?:hk)?\d+/company/?",
    "quote.eastmoney.com": r"/(?:hk/|sh|sz|bj)\d+\.html",
    "stock.9fzt.com": r"/(?:index|rzrq)/(?:sh|sz|bj)_\d+\.html",
    "stockanalysis.com": r"/quote/[a-z]+/\d+/(?:history|statistics)/?",
}


def publisher(link):
    """Only accept ordinary public article URLs. Reject e.g. credentials and local hosts."""
    if not isinstance(link, str) or re.search(r"[\x00-\x20\\]", link):
        return None
    parsed = urlsplit(link)
    host = (parsed.hostname or "").rstrip(".")
    if (not host or parsed.scheme not in {"https", "http"} or parsed.username is not None
            or parsed.port not in (None, 80, 443)):
        return None
    if host in DATA_PAGES and re.fullmatch(DATA_PAGES[host], parsed.path, flags=re.I):
        return None
    answers = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    if not answers or not all(ipaddress.ip_address(a[4][0]).is_global for a in answers):
        return None
    return host


def search(topic, term, day, filter_rows):
    """Return a source state and normal search rows. Never fail another provider."""
    if os.getenv("ENABLE_DEEPSEEK_SEARCH") != "1":
        return "disabled", []
    key = os.getenv("DEEPSEEK_SEARCH_API_KEY", "").strip()
    query = f"{term} after:{day} before:{day}"
    now = reference_time()
    rows = []
    report = dict(keyword=topic, search_keyword=term, fetchdate=day, observed=now.isoformat(),
                  status="failed", results=[], invalid=0)
    try:
        if not key:
            report["error"] = "missing_key"
        elif len(query) > 128:
            report["error"] = "query_too_long"
        else:
            response = requests.post(
                ENDPOINT, headers={"Authorization": "Bearer " + key},
                json={"query": query, "count": LIMIT, "need_content": False},
                timeout=(5, 20), allow_redirects=False,
            )
            if response.status_code != 200:
                report["error"] = f"http_{response.status_code}"
            else:
                payload = response.json()
                items = payload.get("results") if isinstance(payload, dict) else None
                if not isinstance(items, list) or payload.get("error"):
                    raise ValueError("invalid response")
                report["count"] = len(items)
                for item in items[:LIMIT]:
                    try:
                        row = article(item)
                        report["results"].append(row)
                        # Keep unabridged metadata in the pre-merge record. The existing
                        # news table has 255-character title and publisher columns.
                        candidate = dict(row)
                        for field in ("title", "source"):
                            if len(row[field]) > 255:
                                candidate[field] = row[field][:254] + "…"
                        rows.extend(filter_rows([candidate], "deepseek_search", day, now))
                    except (ValueError, TypeError, OSError, OverflowError):
                        report["invalid"] += 1
                report["status"] = "partial" if report["invalid"] else ("ok" if items else "empty")
    except Exception as exc:
        # Provider errors may contain query text or credentials. Log only their type.
        report["error"] = type(exc).__name__
    report["accepted"] = len(rows)
    name = hashlib.sha256(f"{topic}\0{term}".encode()).hexdigest()[:24]
    path = Path("output") / day / "diagnostics" / "deepseek_search" / f"{name}.json"
    try:
        atomic_json(path, report)
    except (OSError, UnicodeError) as exc:
        print(f"[WARN] DS 搜索记录未保存 {type(exc).__name__}")
    print(f"[DS] {topic}/{term} {report['status']} {report.get('error', '')} "
          f"符合搜索日期 {len(rows)} 条，无效 {report['invalid']} 条")
    return report["status"], rows


def article(item):
    if not isinstance(item, dict):
        raise ValueError()
    link, title, raw = (item.get(field) for field in ("url", "title", "date"))
    if not all(isinstance(x, str) and x.strip() for x in (link, title, raw)) or len(raw) > 128:
        raise ValueError()
    host = publisher(link)
    if not host:
        raise ValueError()
    site = item.get("site_name")
    source = site.strip() if isinstance(site, str) and site.strip() else host
    # Never import provider snippets, arbitrary score fields or publication checks.
    for value in (link, title, raw, source):
        value.encode("utf-8")
    return dict(title=title.strip(), link=link, source=source, date=raw, ds_daily=True)
