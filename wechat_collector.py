"""Collect verified government WeChat articles for one Beijing business day."""
import argparse
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import requests

from content_quality import body_rejection_reason
from government_affairs_pipeline import atomic_json
from news_freshness import assess_html, assess_publication_evidence
from topic_config import TOPIC

REGISTRY = Path(__file__).resolve().parent / "topic_packages" / "government_affairs_wechat.json"
BEIJING = ZoneInfo("Asia/Shanghai")
API_PREFIX = "/fbmain/monitor/v3"
DEFAULT_API_BASE = "https://www.dajiala.com"
MAX_PROVIDER_ATTEMPTS = 3
TIMEOUT = (5, 25)
WECHAT_HOST = "mp.weixin.qq.com"
BODY_DONE = {"ok", "insufficient"}
PROVIDER_ERRORS = {
    -1: "极致了请求频繁",
    101: "文章已删除、账号被封或已迁移",
    104: "公众号原始 ID 不存在",
    105: "文章解析失败",
    106: "文章解析失败",
    107: "文章解析失败",
    110: "历史页无文章，未确认列表完整",
    2003: "极致了系统资源请求出错",
    2005: "极致了系统错误",
    10002: "极致了鉴权失败",
    20001: "极致了余额不足",
    50000: "极致了内部服务器错误",
}
RETRY_DELAY_BY_CODE = {-1: 5, 103: 2, 105: 2, 106: 2, 107: 2, 2003: 2, 2005: 2, 50000: 2}
RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}
PUBLICATION_CONFLICT = "conflicting_publication_dates"


class CollectionError(Exception):
    """A fixed diagnostic safe to persist in the collection report."""

    def __init__(self, message, *, retry_after=None, cost_money=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.cost_money = cost_money


def _registry_bytes(path):
    return Path(path or REGISTRY).read_bytes()


def _parse_registry(raw):
    registry = json.loads(raw)
    if (not isinstance(registry, dict) or registry.get("version") != 1
            or registry.get("keyword") != TOPIC or not isinstance(registry.get("accounts"), list)):
        raise ValueError("无效的官微来源注册表")
    ghids, businesses = set(), set()
    for account in registry["accounts"]:
        if not isinstance(account, dict) or type(account.get("enabled")) is not bool:
            raise ValueError("无效的官微启用状态")
        if not account["enabled"]:
            continue
        ghid, biz, name = (account.get(field) for field in ("ghid", "biz", "name"))
        if (not isinstance(ghid, str) or not re.fullmatch(r"gh_[a-zA-Z0-9]+", ghid)
                or not isinstance(biz, str) or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", biz)
                or not isinstance(name, str) or not name.strip()):
            raise ValueError("启用的官微缺少可用的 ghid、biz 或名称")
        if ghid in ghids or biz in businesses:
            raise ValueError("启用的官微存在重复 ghid 或 biz")
        ghids.add(ghid)
        businesses.add(biz)
    return registry


def load_registry(path=None):
    return _parse_registry(_registry_bytes(path))


class _WechatClient:
    def __init__(self, session):
        self.session = session
        self.key = os.environ.get("WECHAT_API_KEY", "").strip()
        self.verifycode = os.environ.get("WECHAT_API_VERIFYCODE", "").strip()
        self.base_url = os.environ.get("WECHAT_API_BASE_URL", "").strip().rstrip("/") or DEFAULT_API_BASE
        self.last_provider_request = None

    def configuration_error(self):
        if not self.key:
            return "缺少 WECHAT_API_KEY"
        try:
            base = urlsplit(self.base_url)
            valid = base.scheme == "https" and base.hostname and not (
                base.username or base.password or base.query or base.fragment
            )
        except ValueError:
            valid = False
        return None if valid else "WECHAT_API_BASE_URL 必须为有效的 HTTPS 地址"

    def _provider(self, method, endpoint, *, fields):
        if self.last_provider_request is not None:
            time.sleep(max(0, 0.35 - (time.monotonic() - self.last_provider_request)))
        self.last_provider_request = time.monotonic()
        payload = {**fields, "key": self.key, "verifycode": self.verifycode}
        try:
            response = self.session.request(
                method, self.base_url + API_PREFIX + endpoint, timeout=TIMEOUT, allow_redirects=False,
                **({"json": payload} if method == "POST" else {"params": payload}),
            )
        except requests.RequestException:
            # Exception text can contain the entire request URL, including credentials.
            raise CollectionError("极致了网络请求失败", retry_after=2) from None
        try:
            data = response.json()
        except ValueError:
            data = None
        status = response.status_code
        if status == 200:
            return data
        data = data if isinstance(data, dict) else {}
        cost, code = data.get("cost_money"), data.get("code")
        if status not in RETRYABLE_HTTP:
            raise CollectionError(f"极致了 HTTP {status}", cost_money=cost)
        if type(code) is int and code != 0:
            raise _provider_code_error(code, cost_money=cost)
        raise CollectionError(f"极致了 HTTP {status}", retry_after=2, cost_money=cost)

    def post_history(self, ghid, offset):
        return self._provider("POST", "/post_history", fields={
            "ghid": ghid, "url": "", "nickname": "", "offset": offset,
        })

    def article_detail(self, url):
        return self._provider("GET", "/article_detail", fields={"url": url, "mode": 2})

    def fetch_body_html(self, url):
        parts = urlsplit(url)
        secure_url = urlunsplit(("https", WECHAT_HOST, parts.path, parts.query, ""))
        try:
            response = self.session.request("GET", secure_url, timeout=TIMEOUT, allow_redirects=False)
            if response.status_code != 200:
                raise CollectionError(f"微信正文 HTTP {response.status_code}")
            return response.text
        except requests.RequestException:
            raise CollectionError("微信正文网络请求失败") from None


def _cost(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0:
            return amount
    except InvalidOperation:
        pass
    return Decimal(0)


def _check_provider_response(response):
    if not isinstance(response, dict):
        raise CollectionError("极致了响应格式异常", retry_after=2)
    code = response.get("code")
    if type(code) is not int:
        raise CollectionError("极致了响应缺少有效状态码", retry_after=2)
    if code != 0:
        raise _provider_code_error(code)


def _provider_code_error(code, *, cost_money=None):
    message = PROVIDER_ERRORS.get(code, "极致了请求失败")
    return CollectionError(f"{message}（{code}）", retry_after=RETRY_DELAY_BY_CODE.get(code), cost_money=cost_money)


def _parse_identity(url):
    """Return only a verified identity or a fixed diagnostic, never a raw URL fragment."""
    if not isinstance(url, str) or not url.strip():
        return None, "missing_url"
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"}:
            return None, "scheme"
        if parsed.netloc.lower() != WECHAT_HOST:
            return None, "host"
        if parsed.path != "/s":
            return None, "short_path" if parsed.path.startswith("/s/") else "path"
        # A literal "+" in the WeChat biz must not become a space.
        params = parse_qs(parsed.query.replace("+", "%2B"), keep_blank_values=True)
    except ValueError:
        return None, "malformed"
    identity = []
    for key in ("__biz", "mid", "idx"):
        values = params.get(key, [])
        field = key.lstrip("_")
        if len(values) > 1:
            return None, "duplicate_" + field
        if not values or not values[0]:
            return None, "missing_" + field
        pattern = r"[A-Za-z0-9+/]+={0,2}" if key == "__biz" else r"[1-9][0-9]*"
        if not re.fullmatch(pattern, values[0]):
            return None, "invalid_" + field
        identity.append(values[0])
    return tuple(identity), None


def _article_identity(url):
    return _parse_identity(url)[0]


def _day_identity(target_date, article_id):
    """Join only a verified biz/mid/idx within this business day, without storing its URL."""
    return hashlib.sha256(f"{target_date}:{article_id}".encode("utf-8")).hexdigest()


def _published_at(value):
    if isinstance(value, bool):
        return None
    raw = str(value or "").strip()
    try:
        if re.fullmatch(r"[0-9]{10,13}", raw) and len(raw) in (10, 13):
            epoch = int(raw) / (1000 if len(raw) == 13 else 1)
            return datetime.fromtimestamp(epoch, BEIJING)
        parsed = datetime.fromisoformat(raw)
        return parsed.astimezone(BEIJING) if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)
    except (ValueError, OverflowError, OSError):
        return None


def _publication(fields, keys, label):
    evidence = []
    for key in keys:
        value = fields.get(key)
        if value is None or value == "":
            continue
        instant = _published_at(value)
        if instant is None:
            raise CollectionError(f"{label}发布时间无法解析")
        evidence.append({"source": f"{label}:{key}", "raw": str(value), "date": instant.date().isoformat()})
    if not evidence:
        raise CollectionError(f"{label}缺少发布时间")
    return evidence


def _check(evidence, target_date, link):
    return {**assess_publication_evidence(evidence, target_date), "link": link}


class _RejectedArticle(CollectionError):
    def __init__(self, message, reason, link_problem=None):
        super().__init__(message)
        self.reason = reason
        self.link_problem = link_problem


def _rejection_detail(position, item, exc, target_date):
    # Rejected dates are hints for diagnostics only. Never use them for paging or acceptance.
    detail = {"position": position, "reason": getattr(exc, "reason", "date"),
              "date": None, "date_relation": "unknown"}
    if getattr(exc, "link_problem", None):
        detail["link_problem"] = exc.link_problem
    if isinstance(item, dict):
        try:
            evidence = _publication(item, ("post_time", "post_time_str"), "wechat_history")
        except CollectionError:
            return detail
        dates = {entry["date"] for entry in evidence}
        if len(dates) == 1:
            day = dates.pop()
            detail["date"] = day
            detail["date_relation"] = "target" if day == target_date else "older" if day < target_date else "newer"
    return detail


def _history_article(item, account, target_date):
    if not isinstance(item, dict):
        raise _RejectedArticle("历史列表条目格式异常", "entry")
    link, title = item.get("url"), item.get("title")
    identity, problem = _parse_identity(link)
    if not identity:
        raise _RejectedArticle("历史列表文章身份与注册账号不符（链接标识缺失或格式异常）", "link", problem)
    if identity[0] != account["biz"]:
        raise _RejectedArticle("历史列表文章身份与注册账号不符", "account_biz")
    for key, identifier in zip(("biz", "appmsgid", "position"), identity):
        if key in item and str(item[key]) != identifier:
            raise _RejectedArticle(f"历史列表文章身份与注册账号不符（{key}与链接冲突）", key)
    if not isinstance(title, str) or not title.strip():
        raise _RejectedArticle("历史列表文章缺少标题", "title")
    evidence = _publication(item, ("post_time", "post_time_str"), "wechat_history")
    check = _check(evidence, target_date, link)
    # Keep conflicting dates attached to their verified identity until the
    # group is checked, so a second copy cannot bypass the rejection.
    row = {
        "keyword": TOPIC, "main_keyword": TOPIC, "search_keyword": account["name"], "source": account["name"],
        "sourceapi": "极致了api", "date": check["published_date"], "fetchdate": target_date,
        "title": title.strip(), "link": link, "content": "", "wordcount": 0,
        "wechat_ghid": account["ghid"], "wechat_article_id": "/".join(identity),
        "wechat_content_status": "failed", "wechat_content_error": "正文待采集",
        "publication_check": check,
    }
    return row


def _read_page(response, account, state, target_date):
    """Scan the whole first page, irrespective of publication order."""
    if response.get("ghid") != account["ghid"]:
        raise CollectionError("历史列表原始 ID 与注册账号不符")
    entries, end = response.get("data"), response.get("is_end")
    if (response.get("error_msg") or not isinstance(entries, list)
            or type(end) not in (int, bool) or end not in (0, 1) or (not entries and not end)):
        raise CollectionError("历史列表页格式异常")
    groups, rejected = {}, Counter()
    seen_older = False
    duplicates = 0
    rejected_items = []
    for position, item in enumerate(entries, 1):
        try:
            row = _history_article(item, account, target_date)
        except CollectionError as exc:
            rejected[str(exc)] += 1
            rejected_items.append(_rejection_detail(position, item, exc, target_date))
            continue
        groups.setdefault(row["wechat_article_id"], []).append((position, row))

    # A later copy may contradict the first one. Resolve the whole identity
    # before using any of its dates for admission or coverage.
    articles = state["articles"]
    held = state.setdefault("held_articles", {})
    conflicts = set(state.get("date_conflicts", []))
    conflicts.update(_day_identity(target_date, key) for key in held)
    for article_id, copies in groups.items():
        fingerprint = _day_identity(target_date, article_id)
        duplicates += len(copies) - 1
        days = {row["date"] for _, row in copies}
        if article_id in articles:
            days.add(articles[article_id]["row"]["date"])
        if None in days or len(days) > 1:
            conflicts.add(fingerprint)
            if article_id in articles:
                held[article_id] = articles.pop(article_id)
            if len(copies) > 1 or article_id in held:
                conflict = _RejectedArticle("同一文章发布时间存在冲突", "duplicate_date")
            else:
                conflict = _RejectedArticle("历史列表发布时间存在冲突", "date")
            rejected[str(conflict)] += len(copies)
            for position, _ in copies:
                rejected_items.append(_rejection_detail(position, entries[position - 1], conflict, target_date))
            continue
        row = copies[0][1]
        if row["date"] < target_date and fingerprint not in conflicts:
            seen_older = True
        if row["date"] == target_date:
            conflicts.discard(fingerprint)
            if article_id in held:
                articles[article_id] = held.pop(article_id)
            articles.setdefault(article_id, {
                "history_evidence": row["publication_check"]["evidence"], "row": row,
            })

    if rejected or duplicates:
        state["history_diagnostics"]["1"] = {
            "page": 1, "out_of_order": False, "rejected_items": rejected_items,
            "duplicates": duplicates, "rejected": dict(rejected),
        }
    # No cursor is followed, even on a retry. Only verified dates can
    # distinguish a quiet day from a first page filled by newer articles.
    state["visited_offsets"] = [""]
    # An absent row (or a failed request) does not resolve an earlier conflict.
    state["date_conflicts"] = sorted(conflicts)
    state["list_done"] = not conflicts and not rejected and (bool(end) or seen_older)
    state["list_error"] = None if end or seen_older else "仅查首页，历史列表目标日覆盖未确认"


def _text(element):
    for hidden in element.select("script, style, template, noscript"):
        hidden.decompose()
    return element.get_text("\n", strip=True)


def _blocked_body(text):
    return bool(re.match(
        r"^(?:环境异常|访问环境异常|访问频繁|请完成验证|请在微信客户端打开|"
        r"此内容因违规无法查看|该内容已被发布者删除|该公众号已迁移)",
        (text or "").strip(),
    ))


def _direct_body(html, row):
    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one("#js_content")
    if (body is None or soup.select_one("#js_verify, #js_verify_page")
            or _blocked_body(soup.title.get_text(strip=True) if soup.title else "")):
        raise CollectionError("微信正文不可直接读取")
    text = _text(body)
    if _blocked_body(text) or body_rejection_reason(text, row["title"]) == "error_page":
        raise CollectionError("微信正文遇到验证或错误页面")
    check = assess_html(html, row["fetchdate"])
    direct, unparsed = [], False
    for observation in check["evidence"] + check.get("unparsed_evidence", []):
        instant = _published_at(observation["raw"])
        if instant is not None:
            direct.append({**observation, "date": instant.date().isoformat()})
        elif observation.get("date"):
            direct.append(observation)
        else:
            unparsed = True
    # WeChat article pages also expose their publication epoch in an inline variable.
    epochs = re.findall(r'\b(?:var |window\.)ct\s*=\s*["\']?(\d{10,13})\b', html)
    for value in dict.fromkeys(epochs):
        parsed = _publication({"ct": value}, ("ct",), "wechat_http")
        direct.extend(parsed)
    return (None if unparsed else text), direct


def _detail_body(response, row, evidence):
    identity = _article_identity(row["link"])
    returned_identity = _article_identity(response.get("url"))
    if (returned_identity != identity
            or any(str(response[key]) != identifier for key, identifier in
                   zip(("biz", "mid", "idx"), identity) if key in response)
            or any(response[key] != row["wechat_ghid"] for key in
                   ("user_name", "ghid", "gh_id") if key in response)):
        raise CollectionError("极致了正文文章身份与列表不符")
    detail_evidence = _publication(response, ("pubtime", "post_time", "post_time_str"), "wechat_detail")
    check = _check(evidence + detail_evidence, row["fetchdate"], row["link"])
    if check["status"] != "accepted":
        return "", check
    text = response.get("content")
    markup = response.get("content_multi_text")
    if not isinstance(text, str) and not isinstance(markup, str):
        raise CollectionError("极致了正文响应缺少正文字段")
    text = text.strip() if isinstance(text, str) else ""
    if not text and isinstance(markup, str):
        text = _text(BeautifulSoup(markup, "html.parser"))
    return text, check


def _store_body(row, text, check, method):
    row["publication_check"] = check
    row["wechat_content_method"] = method
    if check["status"] != "accepted":
        raise CollectionError("正文发布时间与列表不符")
    reason = body_rejection_reason(text, row["title"])
    if not text or reason or _blocked_body(text) or text.strip() == row["title"]:
        row.update(wechat_content_status="insufficient", wechat_content_error=reason or "正文无有效文字")
        return
    row.update(content=text, wordcount=len(text), wechat_content_status="ok")
    row.pop("wechat_content_error", None)


class _CollectionState:
    """Checkpoint list status, article bodies and provider charges under the daily lock."""

    def __init__(self, path, target_date):
        self.path = path
        self.accounts = {}
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("version") != 1 or saved.get("date") != target_date:
                raise ValueError("官微采集检查点与业务日不符")
            self.accounts = saved["accounts"]
        self.target_date = target_date
        self.initial_cost = self.total_cost()
        self.initial = {
            key: (_cost(record["total_api_cost"]), set(record["articles"]).union(record.get("held_articles", {})))
            for key, record in self.accounts.items()
        }

    def account(self, account):
        key = f"{account['ghid']}/{account['biz']}"
        return key, self.accounts.setdefault(key, {
            "offset": "", "visited_offsets": [], "oldest_time": None, "boundary_ids": [],
            "list_done": False, "list_error": "历史列表待采集", "articles": {}, "total_api_cost": 0,
        })

    def total_cost(self):
        return sum((_cost(record["total_api_cost"]) for record in self.accounts.values()), Decimal(0))

    def save(self):
        atomic_json(self.path, {"version": 1, "date": self.target_date, "accounts": self.accounts})

    def request(self, account_state, fetch, *args):
        for attempt in range(MAX_PROVIDER_ATTEMPTS):
            try:
                response = fetch(*args)
                if isinstance(response, dict):
                    self._record_cost(account_state, response.get("cost_money"))
                _check_provider_response(response)
                return response
            except CollectionError as exc:
                self._record_cost(account_state, exc.cost_money)
                if exc.retry_after is None or attempt == MAX_PROVIDER_ATTEMPTS - 1:
                    raise
                self.save()
                time.sleep(exc.retry_after)

    @staticmethod
    def _record_cost(account_state, amount):
        total = _cost(account_state["total_api_cost"]) + _cost(amount)
        account_state["total_api_cost"] = str(total)


def _collect_account(client, journal, account):
    key, state = journal.account(account)
    if not state["list_done"]:
        # Discard legacy pagination state, retaining verified articles and costs.
        state.update(offset="", visited_offsets=[], oldest_time=None, boundary_ids=[],
                     last_page_ids=[], history_diagnostics={}, confirm_history_boundary=False,
                     restart_history=False, list_error="历史列表待采集")
        try:
            page = journal.request(state, client.post_history, account["ghid"], "")
            _read_page(page, account, state, journal.target_date)
        except CollectionError as exc:
            state["list_error"] = str(exc)
        journal.save()

    for article in state["articles"].values():
        row = article["row"]
        if (row["wechat_content_status"] in BODY_DONE
                or row["publication_check"]["reason"] == PUBLICATION_CONFLICT):
            continue
        direct = article.get("direct_evidence", []).copy()
        link = row["link"]
        text = None
        try:
            html = client.fetch_body_html(link)
            text, observed = _direct_body(html, row)
        except CollectionError:
            observed = []
        new_evidence = [item for item in observed if item not in direct]
        direct.extend(new_evidence)
        evidence = article["history_evidence"] + direct
        check = _check(evidence, journal.target_date, link)
        row["publication_check"] = check
        if new_evidence:
            article["direct_evidence"] = direct
        try:
            method = "http"
            if text is None and check["reason"] != PUBLICATION_CONFLICT:
                if new_evidence:
                    journal.save()
                detail = journal.request(state, client.article_detail, link)
                text, check = _detail_body(detail, row, evidence)
                method = "article_detail"
            _store_body(row, text or "", check, method)
        except CollectionError as exc:
            row["wechat_content_error"] = str(exc)
        journal.save()
    return _account_report(account, journal, key, state)


def _account_report(account, journal, key, state):
    previous_cost, previous_ids = journal.initial.get(key, (Decimal(0), set()))
    articles = [{**record["row"], "source": account["name"], "search_keyword": account["name"]}
                for record in state["articles"].values()]
    failures = sum(row["wechat_content_status"] == "failed" for row in articles)
    history_diagnostics = list(state.get("history_diagnostics", {}).values())
    rejections = Counter()
    for page in history_diagnostics:
        rejections.update(page["rejected"])
    errors = [state["list_error"]] if state["list_error"] else []
    if rejections:
        errors.extend(f"{count} 条未通过：{reason}" for reason, count in rejections.items())
    if state.get("date_conflicts") and not any("发布时间存在冲突" in reason for reason in rejections):
        errors.append("同一文章发布时间存在冲突，尚未重新核实")
    if failures:
        first_error = next(row["wechat_content_error"] for row in articles if row["wechat_content_status"] == "failed")
        errors.append(f"{failures} 篇正文未通过：{first_error}")
    costs = _cost(state["total_api_cost"])
    reused = len(previous_ids & state["articles"].keys())
    status = "failed" if errors else ("ok" if articles else "empty")
    report = {
        "ghid": account["ghid"], "name": account["name"], "status": status, "error": "；".join(errors) or None,
        "pages_read": len(state["visited_offsets"]), "list_error": state["list_error"],
        "count": len(articles), "collected_count": len(articles) - reused, "reused_count": reused,
        "api_cost": float(costs - previous_cost), "total_api_cost": float(costs),
    }
    if state.get("date_conflicts"):
        report["date_conflicts"] = state["date_conflicts"]
    if history_diagnostics:
        report["history_diagnostics"] = history_diagnostics
    return report, articles


def _collect_locked(target_date, registry, registry_sha256, client, directory, configuration_error=None,
                    *, retry_failed=False):
    journal = _CollectionState(directory / "wechat_collection_state.json", target_date)
    retry_ids = None
    if retry_failed:
        original = json.loads((directory / "wechat_collection.json").read_text(encoding="utf-8"))
        enabled = [a for a in registry["accounts"] if a["enabled"]]
        saved = {a["ghid"]: a for a in original["accounts"]}
        if (original["date"] != target_date or original["registry_sha256"] != registry_sha256
                or len(saved) != len(original["accounts"]) or set(saved) != {a["ghid"] for a in enabled}):
            raise ValueError("补采前必须核对原始账号清单")
        retry_ids = set()
        for account in enabled:
            key = f"{account['ghid']}/{account['biz']}"
            state = journal.accounts.get(key)
            prev = saved[account["ghid"]]
            if not state or len(state["articles"]) != prev["count"]:
                raise ValueError("官微检查点与原报告不一致，停止补采")
            if prev["status"] == "failed":
                retry_ids.add(account["ghid"])
            elif prev["status"] not in {"ok", "empty"} or not state["list_done"]:
                raise ValueError("原报告与已完成账号不一致")
        if not retry_ids:
            return original
    accounts, articles = [], []
    for account in registry["accounts"]:
        if not account["enabled"]:
            continue
        if retry_ids is not None and account["ghid"] not in retry_ids:
            key, state = journal.account(account)
            summary, rows = _account_report(account, journal, key, state)
        elif configuration_error is None:
            summary, rows = _collect_account(client, journal, account)
        else:
            key, state = journal.account(account)
            summary, rows = _account_report(account, journal, key, state)
            if summary["status"] == "failed":
                summary["error"] = configuration_error
        accounts.append(summary)
        articles.extend(rows)
    total_cost = journal.total_cost()
    report = {
        "date": target_date, "registry_sha256": registry_sha256, "accounts": accounts, "articles": articles,
        "complete": configuration_error is None and all(account["status"] in {"ok", "empty"} for account in accounts),
        "error": configuration_error,
        "collected_count": sum(account["collected_count"] for account in accounts),
        "reused_count": sum(account["reused_count"] for account in accounts),
        "api_cost": float(total_cost - journal.initial_cost), "total_api_cost": float(total_cost),
    }
    atomic_json(directory / "wechat_collection.json", report)
    return report


def collect_wechat(target_date, *, registry_path=None, client=None, output_root="output", retry_failed=False):
    """Return the daily report. An injected client implements post_history, fetch_body_html and article_detail."""
    if date.fromisoformat(target_date).isoformat() != target_date:
        raise ValueError("业务日须为 YYYY-MM-DD")
    raw_registry = _registry_bytes(registry_path)
    registry = _parse_registry(raw_registry)
    registry_sha256 = hashlib.sha256(raw_registry).hexdigest()
    directory = Path(output_root) / target_date / "diagnostics"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".wechat_collection.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if client is not None:
            return _collect_locked(target_date, registry, registry_sha256, client, directory, retry_failed=retry_failed)
        with requests.Session() as session:
            client = _WechatClient(session)
            return _collect_locked(target_date, registry, registry_sha256, client, directory,
                                   configuration_error=client.configuration_error(), retry_failed=retry_failed)


def main():
    from runtime_config import load_environment

    parser = argparse.ArgumentParser(description="采集指定北京时间业务日的机关事务官微文章")
    parser.add_argument("date", metavar="YYYY-MM-DD")
    parser.add_argument("--retry-failed", action="store_true", help="只补采原报告中的失败账号")
    args = parser.parse_args()
    try:
        load_environment()
        report = collect_wechat(args.date, retry_failed=True) if args.retry_failed else collect_wechat(args.date)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"官微采集失败：{exc}\n")
    summary = {key: report[key] for key in ("date", "complete", "collected_count", "reused_count",
                                           "api_cost", "total_api_cost")}
    if report.get("error"):
        summary["error"] = report["error"]
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
