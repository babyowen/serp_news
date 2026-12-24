"""New topic collection/summary integration without live services."""
import importlib
import json
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
import main
import news_item_summarizer as summary
from topic_config import TOPIC

def test_partial_collection_stays_failed_on_resume(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "SEARCH_KEYWORDS", {TOPIC:["机关事务管理","碳普惠","公物仓"]})
    monkeypatch.setattr("runtime_config.get_snapshot",lambda:SimpleNamespace(token="test:1"))
    calls=[]
    def fetch(command,*a,**k):
        argv=shlex.split(command); term=argv[2]; calls.append(term)
        assert argv[argv.index("--main_keyword")+1] == TOPIC
        if term=="碳普惠": return False
        output=Path(argv[argv.index("--output")+1]); output.parent.mkdir(parents=True,exist_ok=True)
        output.write_text(json.dumps([{"title":"同一新闻","link":"https://test/1"}]))
        return True
    monkeypatch.setattr(main,"safe_subprocess_run",fetch)
    assert main.execute_news_fetching("2099-01-01",TOPIC) is False
    rows=json.loads(Path(f"output/2099-01-01/2099-01-01_{TOPIC}.json").read_text())
    assert len(rows)==1 and rows[0]["search_keyword"]=="机关事务管理" and rows[0]["keyword"]==TOPIC
    diagnostic=Path("output/2099-01-01/diagnostics/government_affairs_fetch.json")
    assert diagnostic.is_file()
    record=json.loads(diagnostic.read_text())
    assert [r["status"] for r in record["searches"]]==["ok","failed","ok"]
    assert main.execute_news_fetching("2099-01-01",TOPIC) is False
    assert len(calls)==3

def test_empty_success_is_not_search_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main,"SEARCH_KEYWORDS",{TOPIC:["公物仓"]})
    monkeypatch.setattr("runtime_config.get_snapshot",lambda:SimpleNamespace(token="test:1"))
    def fetch(command,*a,**kw):
        argv=shlex.split(command); path=Path(argv[-1]); path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text("[]"); return True
    monkeypatch.setattr(main,"safe_subprocess_run",fetch)
    assert main.execute_news_fetching("2099-01-01",TOPIC) is True
    assert main.execute_news_fetching("2099-01-01",TOPIC) is True
    diagnostic=json.loads(Path("output/2099-01-01/diagnostics/government_affairs_fetch.json").read_text())
    assert diagnostic["searches"][0]["status"]=="empty"

class SummaryCursor:
    def __init__(self, text):
        self.rows=[(1,"标题",text,TOPIC,"测试来源","https://example.test/article","api")]
        self.queries=[]; self.written=[]
    def execute(self,sql,params=None):
        self.queries.append((sql,params))
        if sql.startswith("UPDATE"):
            self.written.append(params[0]); self.rows=[]
    def fetchall(self): return self.rows
    def close(self): pass

@pytest.mark.parametrize("length,answers,want", [(500,[],True),(501,[None,None,None],False),(501,[None,"忠实摘要"],True)])
def test_summary_final_failure_and_short_content(tmp_path,monkeypatch,length,answers,want):
    monkeypatch.chdir(tmp_path); Path("output").mkdir()
    cursor=SummaryCursor("文"*length)
    conn=Mock(); conn.cursor.return_value=cursor
    monkeypatch.setattr(summary,"get_conn",lambda:conn)
    monkeypatch.setattr(summary,"prepare_batch",lambda *a,**k:(None,[TOPIC]))
    monkeypatch.setattr(summary,"table_has_region_column",lambda *a:False)
    monkeypatch.setattr(summary,"table_has_business_types_column",lambda *a:False)
    monkeypatch.setattr(summary.time,"sleep",lambda _:None)
    queue=iter(answers)
    monkeypatch.setattr(summary,"call_llm",lambda *a,**k:next(queue))
    monkeypatch.setattr(sys,"argv",["news_item_summarizer.py","2099-01-01","--keyword",TOPIC])
    assert summary.main() is want
    assert (len(cursor.written)==1) is want
    if length==500: assert cursor.written==["文"*500]
    assert "score>=3" in cursor.queries[0][0] and cursor.queries[0][1][-1]==TOPIC


@pytest.mark.parametrize("answers, expected", [
    ([None, None, None], False), ([None, None, "第三次成功"], True),
    (["   ", None, None], False),
])
def test_regular_summary_persisted_result(tmp_path, monkeypatch, answers, expected):
    monkeypatch.chdir(tmp_path)
    Path("output").mkdir()
    cursor = SummaryCursor("文"*501)
    cursor.rows = [(42, "标题", "文"*501, "烟草服务银行", "来源", "url", "api")]
    conn = Mock()
    conn.cursor.return_value = cursor
    monkeypatch.setattr(summary, "get_conn", lambda: conn)
    monkeypatch.setattr(summary, "prepare_batch", lambda *a: (None, [TOPIC, "烟草服务银行"]))
    monkeypatch.setattr(summary, "table_has_region_column", lambda *a: False)
    monkeypatch.setattr(summary, "table_has_business_types_column", lambda *a: False)
    monkeypatch.setattr(summary.time, "sleep", lambda _: None)
    queue = iter(answers)
    monkeypatch.setattr(summary, "call_llm", lambda *a, **k: next(queue))
    monkeypatch.setattr(sys, "argv", ["news_item_summarizer.py", "2099-01-01"])
    assert summary.main() is expected
    assert cursor.written == (["第三次成功"] if expected else [])


def test_search_log_distinguishes_empty_from_failed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUN_LOG_PATH", str(tmp_path / "run.log"))
    monkeypatch.setattr(main,"SEARCH_KEYWORDS",{"政府基金":["一","二"]})
    def fetch(cmd, *args, **kwargs):
        argv = shlex.split(cmd)
        if argv[2]=="一":
            return False
        Path(argv[-1]).write_text("[]")
        return True
    Path("output/2099-01-01").mkdir(parents=True)
    monkeypatch.setattr(main, "safe_subprocess_run", fetch)
    main.execute_news_fetching("2099-01-01","政府基金")
    event = json.loads(Path("run.log").read_text().split(" ",1)[1])
    assert event == dict(topic="政府基金", collected=0, terms=2, completed=1)
