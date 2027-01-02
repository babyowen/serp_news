"""Daily source contracts, using the production collector and external fixtures only."""
import json
import sys
from types import SimpleNamespace

import pytest
import requests

import deepseek_search as ds
import fetch_and_filter as fetch
from news_freshness import apply_search_fallback, assess_html, eligible
from scoring_quality.sampling import sample

DAY = "2026-12-30"
URL = "https://media.example/1"
ITEM = dict(title="江苏新增一批服务网点", url=URL, site_name="地方日报",
            date="2026-12-29T19:00:00Z", content="摘要冒充正文", score=5)


@pytest.fixture
def batch(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENABLE_DEEPSEEK_SEARCH", "1")
    monkeypatch.setenv("DEEPSEEK_SEARCH_API_KEY", "fixture-secret")
    monkeypatch.setenv("RUN_LOG_PATH", str(tmp_path / "run.log"))
    monkeypatch.setattr(ds.socket, "getaddrinfo", lambda host, *a, **k: [
        (None, None, None, None, (host if host == "127.0.0.1" else "8.8.8.8", 0))])
    def run(response, topic="江苏机关事务", failed=False):
        path = tmp_path / "data.json"
        def post(url, **kw):
            assert url == ds.ENDPOINT and kw["allow_redirects"] is False
            assert kw["headers"]["Authorization"] == "Bearer fixture-secret"
            assert kw["json"] == dict(query=f"搜索词 after:{DAY} before:{DAY}", count=50, need_content=False)
            assert kw["timeout"]
            if isinstance(response, Exception):
                raise response
            return SimpleNamespace(status_code=response if isinstance(response, int) else 200,
                                   json=lambda: response)
        monkeypatch.setattr(ds.requests, "post", post)
        for name in ("baidu", "duckduckgo", "bing"):
            monkeypatch.setattr(fetch, f"fetch_serpapi_{name}_news", lambda *a, **k: {})
        monkeypatch.setattr(fetch, "fetch_serpapi_google_news", lambda *a, **k:
                            dict(news_results=[dict(title="原站报道", link=URL + "a", date=DAY)],
                                 _fetch_failed=failed))
        monkeypatch.setattr(sys, "argv", ["fetch_and_filter.py", "搜索词", DAY, "--main_keyword",
                                         topic, "--output", str(path)])
        assert fetch.main() is (not (failed and topic == "江苏机关事务"))
        rows = json.loads(path.read_text())
        assert rows[0]["sourceapi"] == "serp_googlenews"
        folder = tmp_path / "output" / DAY / "diagnostics" / "deepseek_search"
        records = [json.loads(f.read_text()) for f in folder.glob("*.json")]
        return rows, records
    return run


@pytest.mark.parametrize("topic", ["江苏机关事务", "公积金", "未来新增专题"])
def test_day_and_review(batch, topic):
    rows, records = batch(dict(results=[ITEM, dict(ITEM, date="2026-12-31")]), topic)
    assert records[0]["keyword"] == topic and len(records[0]["results"]) == 2
    assert len(rows) == 2
    ds_row = rows[1]
    assert ds_row["source"] == "地方日报" and ds_row["sourceapi"] == "deepseek_search"
    assert ds_row["date"] == DAY and ds_row["search_date_raw"] == ITEM["date"]
    assert "content" not in ds_row and "score" not in ds_row
    def check(html):
        decision = apply_search_fallback(assess_html(html, DAY), ds_row, DAY)
        return dict(ds_row, publication_check=dict(decision, link=URL))
    assert eligible(check(f'<meta name="pubdate" content="{DAY}">'))
    assert not eligible(check('<meta name="pubdate" content="2026-12-20">'))
    assert not eligible(check('<meta name="pubdate" content="日期待定">'))
    assert not eligible(check(f'<meta name="pubdate" content="{DAY}"><meta name="pubdate" content="2026-12-20">'))
    row = check("")
    assert eligible(row) and row["publication_check"]["published_date"] is None
    assert not eligible(dict(row, search_date_raw="2026-12-31"))
    row.update(content="全市新增了十二个服务网点，现已对外开放。", score_status="ok", score=4)
    result = sample(DAY, {topic: [row, dict(row, ds_daily=False), dict(row, score=1)]})
    assert result["groups"]["high"]["available"] == 1
    assert result["excluded"] == {"DS 试验": 1, "重复记录": 1}
    assert sample(DAY, {topic: [dict(row, score=3)]})["groups"]["low"]["available"] == 1


@pytest.mark.parametrize("payload,status", [
    (requests.Timeout("fixture-secret"), "failed"), (401, "failed"), (429, "failed"),
    (503, "failed"), ({"error":"fixture-secret", "results":[]}, "failed"),
    ({"results":{}}, "failed"), (None, "failed"), ({"results":[]}, "empty")])
def test_isolated_source_errors(batch, payload, status, tmp_path, capsys):
    rows, records = batch(payload)
    assert len(rows) == 1 and records[0]["status"] == status
    assert f"DS:{status}" in (tmp_path / "run.log").read_text()
    assert "fixture-secret" not in json.dumps(records) + capsys.readouterr().out


def test_switch_and_missing_key(batch, monkeypatch):
    monkeypatch.delenv("ENABLE_DEEPSEEK_SEARCH")
    rows, records = batch(dict(results=[ITEM]))
    assert len(rows) == 1 and not records
    monkeypatch.setenv("ENABLE_DEEPSEEK_SEARCH", "1")
    monkeypatch.delenv("DEEPSEEK_SEARCH_API_KEY")
    rows, records = batch(dict(results=[ITEM]))
    assert len(rows) == 1 and records[0]["error"] == "missing_key"


def test_original_failure_and_partial_ds_are_independent(batch):
    bad = ["http://127.0.0.1/a", "file:///a", "https://example.test:99999",
           "https://q.stock.sohu.com/cn/600001/index.shtml", "https://user:p@example.test/1"]
    rows, records = batch(dict(results=[None, {}, dict(ITEM, title=3), ITEM, ITEM,
                                       *(dict(ITEM, url=link) for link in bad)]), failed=True)
    assert len(rows) == 2 and records[0]["status"] == "partial"
    assert len(records[0]["results"]) == 2
    assert records[0]["invalid"] == len(bad) + 3


@pytest.mark.parametrize("topic", ["未来新增专题", "江苏机关事务"])
def test_original_link_wins_even_if_ds_found_it_under_earlier_term(tmp_path, monkeypatch, topic):
    import shlex
    from pathlib import Path
    import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUN_LOG_PATH", str(tmp_path / "run.log"))
    terms = ["甲", "乙"]
    monkeypatch.setattr(main, "SEARCH_KEYWORDS", {topic: terms})
    calls = []

    def collect(cmd, *args, **kwargs):
        parts = shlex.split(cmd)
        term = parts[2]
        calls.append(term)
        assert parts[parts.index("--main_keyword") + 1] == topic
        output = Path(parts[parts.index("--output") + 1])
        output.parent.mkdir(parents=True, exist_ok=True)
        source = "deepseek_search" if term == "甲" else "serp_bingnews"
        output.write_text(json.dumps([dict(title="同题报道", link=URL, sourceapi=source)]))
        return True

    monkeypatch.setattr(main, "safe_subprocess_run", collect)
    assert main.execute_news_fetching(DAY, topic)
    assert main.execute_news_fetching(DAY, topic)
    rows = json.loads((tmp_path / "output" / DAY / f"{DAY}_{topic}.json").read_text())
    assert calls == terms
    assert len(rows) == 1 and rows[0]["sourceapi"] == "serp_bingnews"
    assert rows[0]["search_keyword"] == "乙"
