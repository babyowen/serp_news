"""Offline acceptance scenarios for scoring provenance, sampling and review."""
from datetime import datetime, timezone
import json
import os
import sys
from types import ModuleType
from pathlib import Path
from unittest.mock import Mock

import pytest
from config_store import ConfigStore, read_document
from scoring_quality.evidence import reconstruct, fingerprint
from scoring_quality.sampling import sample, yesterday, batches

DAY = "2026-12-14"
ROOT = Path(__file__).resolve().parent


def article(i, score=4, **overrides):
    url = f"https://example.test/{i}"
    return dict(dict(link=url, title=f"新政策 {i}", content="昨日公布新规，下月起生效。",
                     search_keyword="护理", sourceapi="serp_googlenews", fetchdate=DAY,
                     score_status="ok", score=score,
                     publication_check=dict(version=1, status="accepted", target_date=DAY,
                                            link=url, published_date=DAY, evidence=[dict(date=DAY)])), **overrides)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path / "config.sqlite3")
    store.initialize(read_document(ROOT / "config_defaults.json"), {"kind": "test"})
    monkeypatch.setenv("SERP_CONFIG_STORE", str(store.path))
    monkeypatch.setenv("SERP_CONFIG_REVISION", "")
    monkeypatch.setenv("RUN_LOG_PATH", str(tmp_path / "run.log"))
    monkeypatch.setattr("run_manager.OUTPUT_DIR", str(tmp_path))
    return store


def scored(monkeypatch, topic="养老", item=None):
    import news_scorer
    client = Mock()
    client.with_options.return_value = client
    call = client.chat.completions.create
    call.return_value.choices = [Mock(message=Mock(content="4"))]
    call.return_value.usage = None
    monkeypatch.setattr(news_scorer._scoring_client_pool, "get_client", lambda *a, **kw: client)
    row = news_scorer._score_row(item or article(1), topic)
    return row, call.call_args.kwargs["messages"]


@pytest.mark.parametrize("topic", ["养老", "公积金", "未来专题"])
def test_actual_request_and_cache(isolated, monkeypatch, topic):
    import news_scorer
    row, request = scored(monkeypatch, topic)
    proof = row["score_evidence"]
    assert proof["request_hash"] == fingerprint(request)
    assert proof["version"] == isolated.read().token
    assert "评分以正文实际提供的事实为依据" in request[0]["content"]
    assert "不因字数少" in request[0]["content"]
    assert request[0]["content"] not in json.dumps(row, ensure_ascii=False)
    reused = news_scorer._reuse_score(row, article(1, search_keyword="变更后的检索词"))
    assert reused["score_reused"] and reused["score_evidence"]["term"] == "护理"
    assert reconstruct(reused, topic, DAY, isolated.read) == request
    assert reconstruct({**row, "content":"另一篇新闻"}, topic, DAY, isolated.read) is None
    assert reconstruct(article(1), topic, DAY, isolated.read) is None


def test_read_only_reconstruction_preserves_previous_policy(isolated, monkeypatch):
    import scoring_policy
    row, request = scored(monkeypatch)
    old = [dict(m) for m in request]
    old[0]["content"] = old[0]["content"].replace(scoring_policy.RULE, scoring_policy.RULE_V2)
    proof = row["score_evidence"]
    proof.update(policy="platform-timeliness-v2", policy_hash=fingerprint(scoring_policy.RULE_V2),
                 request_hash=fingerprint(old))
    assert reconstruct(row, "养老", DAY, isolated.read) == old
    proof.update(policy="unknown")
    assert reconstruct(row, "养老", DAY, isolated.read) is None
    proof.update(policy="platform-timeliness-v2", policy_hash=fingerprint(scoring_policy.RULE))
    assert reconstruct(row, "养老", DAY, isolated.read) is None


def test_administrator_sees_historical_request(isolated, tmp_path, monkeypatch):
    from app import app
    row, original = scored(monkeypatch)
    current = isolated.read()
    doc = current.document
    doc["prompts"][doc["keyword_prompt_ids"]["养老"]]["text"] = "新的专题规则"
    isolated.save(doc, current.token, "修改养老")
    directory = tmp_path / DAY
    directory.mkdir()
    (directory / f"{DAY}_养老_scored.json").write_text(json.dumps([row, article(2, title="<script>BAD</script>")]))
    client = app.test_client()
    path = "/admin/scoring"
    auth = os.environ["ADMIN_USERNAME"], os.environ["ADMIN_PASSWORD"]
    assert client.get(path).status_code == 401
    assert client.get(path+"?day=../",auth=auth).status_code == 400
    response = client.get(path, query_string=dict(day=DAY,topic="养老"), auth=auth)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    html = response.get_data(as_text=True)
    assert all(x in html for x in ("规则有差异", "新的专题规则", "无法核实", current.token,
                                    "核对实际送评指令与正文", row["score_evidence"]["request_hash"]))
    assert "<script>BAD" not in html


def test_sample_quota_date_and_coverage():
    records = {"养老":[article(i,i%6) for i in range(120)],
               "江苏机关事务":[article(201, 0, sourceapi="极致了api"), article(202, 5)],
               "未来专题":[article(203, 4),article(204,3)]}
    result = sample(DAY, records)
    assert yesterday(datetime(2026,12,14,22,tzinfo=timezone.utc)) == DAY
    assert result == sample(DAY,{t:list(reversed(rows)) for t,rows in records.items()})
    for key, group in result["groups"].items():
        assert group["missing"] == 0 and len(group["picked"]) == 25
        assert set(group["by_topic"]) == set(records)
        assert all((c["row"]["score"] >= 4) == (key == "high") for c in group["picked"])


def test_shortage_no_replacement(tmp_path):
    rows = [article(i,5) for i in range(40)] + [article(41,0), article(41,0),
        article(42, sourceapi="deepseek_search"), article(43, sourceapi="官网抓取"),
        article(44, None, score_status="failed"), article(45, content=""),
        article(46, None),article(47, None, score_status="skipped_context_limit")]
    plan = sample(DAY, {"养老":rows})
    assert plan["groups"]["low"]["missing"] == 24
    assert plan["groups"]["low"]["picked"][0]["row"]["score"] == 0
    assert len(plan["excluded"]) == 7
    assert batches(tmp_path, DAY, ["养老"])[1] == {"养老":"未找到评分文件"}


def test_calibration_examples_cover_topics_and_score_boundaries():
    examples = json.loads((ROOT / "tests/fixtures/scoring_calibration.json").read_text(encoding="utf-8"))
    assert len(examples) == 7
    assert {entry["topic"] for entry in examples} == {
        "养老", "公积金", "数字政务", "政府基金", "江苏机关事务", "中国烟草", "烟草服务银行"}
    disputes = []
    for entry in examples:
        cases = entry["samples"]
        assert {case["expected"] for case in cases} == set(range(6))
        assert all(type(case["expected"]) is int and case["title"] and case["content"]
                   and case["reason"] for case in cases)
        disputes.extend(case for case in cases if case.get("disputed"))
    assert len(disputes) == 8 and all(case["expected"] < 4 for case in disputes)


def write_day(store, root, rows):
    directory = root / DAY
    directory.mkdir(exist_ok=True)
    for topic in store.read().document["settings"]["SEARCH_KEYWORDS"]:
        data = rows if topic == "养老" else []
        (directory / f"{DAY}_{topic}_scored.json").write_text(json.dumps(data))


def test_blind_review_daily_history_and_retry(isolated, tmp_path, monkeypatch):
    from app import app
    from runtime_config import model_arguments
    from scoring_quality.review import comparison, run_day
    from types import SimpleNamespace
    params = model_arguments("scoring")
    pairs = [scored(monkeypatch, item=article(i)) for i in range(3)]
    rows = [r for r, _ in pairs]
    rows[0].update(score=3, score_reason="SECRET_REASON", group="HIDDEN_GROUP")
    answers = iter([TimeoutError(), 3, 4, 3])
    calls = []

    def complete(**kwargs):
        calls.append(kwargs)
        text = json.dumps(kwargs["messages"])
        assert "SECRET_REASON" not in text and "HIDDEN_GROUP" not in text
        assert kwargs["messages"][1] in [original[1] for _, original in pairs]
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        raw = json.dumps(dict(score=answer, reason="有明确新进展", evidence="昨日公布新规"))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=raw))])

    args = (tmp_path, isolated, DAY, params, complete)
    assert "waiting" in run_day(*args) and not calls
    write_day(isolated, tmp_path, rows)
    initial = run_day(*args)
    assert len(calls) == 3
    assert comparison(initial)["high"]["counts"]["技术失败"] == 1
    assert run_day(*args) == initial and len(calls) == 3
    report = comparison(run_day(*args, retry=True))
    assert len(calls) == 4
    assert all(c["model"] == params["model"] for c in calls)
    assert report["high"]["counts"]["疑似误收"] == 2
    assert report["low"]["counts"]["疑似漏选"] == 1
    assert batches(tmp_path, DAY, ["养老"])[0]["养老"] == rows
    client = app.test_client()
    url = "/admin/scoring/reviews"
    assert client.get(url).status_code == 401
    response = client.get(url, auth=(os.environ["ADMIN_USERNAME"], os.environ["ADMIN_PASSWORD"]))
    assert response.status_code == 200
    assert all(x in response.get_data(as_text=True) for x in (DAY, "2/2", "1/1", "昨日公布新规", "有明确新进展"))


def test_mismatched_model_and_bad_output_are_not_scores(isolated, monkeypatch):
    from runtime_config import model_arguments
    from scoring_quality.review import judge
    row, _ = scored(monkeypatch)
    item = dict(row=row, topic="养老")
    complete = Mock()
    assert judge(item, DAY, isolated, {"model":"other"}, complete)["status"] == "unknown"
    complete.assert_not_called()
    complete.return_value.choices = [Mock(message=Mock(content='{"score":5,"reason":"新闻","evidence":"编造的引文"}'))]
    assert judge(item, DAY, isolated, model_arguments("scoring"), complete)["status"] == "failed"


def test_review_format_and_transport_wait(isolated, monkeypatch):
    from runtime_config import model_arguments
    from scoring_quality.review import judge
    row, _ = scored(monkeypatch, item=article(1, content="昨日公布\n新规，下月起生效。"))
    params = model_arguments("scoring")
    before = params.copy()
    complete = Mock()
    reply = json.dumps(dict(score=4, reason="新规发布", evidence="昨日公布新规"))
    complete.return_value.choices = [Mock(message=Mock(content="```json\n" + reply + "\n```"))]
    result = judge(dict(row=row, topic="养老"), DAY, isolated, params, complete)
    assert result["status"] == "ok" and result["evidence"] == "昨日公布\n新规"
    assert complete.call_count == 1 and params == before
    assert complete.call_args.kwargs["timeout"] >= 120
    assert "只输出一个 0 到 5 的 ASCII 数字。" not in complete.call_args.kwargs["messages"][0]["content"]


@pytest.mark.parametrize("raw,reason", [
    ("", "为空"), ("4", "字段"), ("{}{}", "JSON"),
    ('{"score":true,"reason":"事实","evidence":"新闻"}', "分数"),
    ('{"score":2,"score":3,"reason":"事实","evidence":"新闻"}', "重复"),
    ('{"score":4,"reason":"事实","evidence":""}', "缺少"),
    ('{"score":4,"reason":"事实","evidence":"昨日…新规"}', "不符"),
])
def test_invalid_review_keeps_distinct_diagnostics(raw, reason):
    from scoring_quality.review import parse_review, ReviewFormatError
    with pytest.raises(ReviewFormatError, match=reason):
        parse_review(raw, "昨日公布新规")
    assert parse_review('{"score":null,"reason":"缺少证据","evidence":""}', "")["score"] is None


def test_review_denominators():
    from scoring_quality.review import comparison
    state = sample(DAY, {"养老":[article(i) for i in range(25)]})
    state["results"] = {entry["id"]:dict(status="unknown" if i<2 else "ok",score=3 if i<5 else 5)
                        for i,entry in enumerate(state["groups"]["high"]["picked"])}
    counts = comparison(state)["high"]["counts"]
    assert (counts["cross"], counts["valid"], counts["同侧分差"]) == (3,23,20)


def test_scheduled_run_waits_resumes_after_midnight_and_uses_pinned_topics(isolated, tmp_path, monkeypatch):
    from app import app
    from runtime_config import model_arguments
    from scoring_quality.review import run_day, scheduled_days, load_day
    now = datetime(2026, 12, 15, 6)
    assert scheduled_days(isolated, now.replace(hour=5, minute=59)) == []
    assert scheduled_days(isolated, now) == [DAY]
    assert scheduled_days(isolated, now, since="2026-12-15") == []
    assert scheduled_days(isolated, now, since=DAY) == [DAY]
    row, _ = scored(monkeypatch)
    write_day(isolated, tmp_path, [row])
    version = isolated.read()
    log = tmp_path / DAY / "run_20261215_040000.log"
    log.write_text(f"[CONFIG] version={version.token} sha256={version.sha256}\n[SCORING_BATCH] started\n")
    complete = Mock()
    args = (tmp_path, isolated, DAY, model_arguments("scoring"), complete)
    assert "waiting" in run_day(*args, scheduled=True)
    complete.assert_not_called()
    client = app.test_client()
    response = client.get("/admin/scoring/reviews", auth=(os.environ["ADMIN_USERNAME"], os.environ["ADMIN_PASSWORD"]))
    assert "等待上游全站评分结束" in response.get_data(as_text=True)
    later = datetime(2026, 12, 16, 1, 30)
    assert scheduled_days(isolated, later) == [DAY]
    doc = version.document
    doc["settings"]["SEARCH_KEYWORDS"]["未来专题"] = ["未来"]
    isolated.save(doc, version.token, "增加未来专题")
    with log.open("a") as handle:
        handle.write("[SCORING_BATCH] finished failures=0\n")
    complete.return_value.choices = [Mock(message=Mock(content='{"score":3,"reason":"范围小","evidence":"昨日公布新规"}'))]
    complete.return_value.usage = None
    state = run_day(*args, scheduled=True)
    assert state["version"] == version.token and state["trigger"] == "定时"
    assert state["ended"] and load_day(isolated,DAY) == state
    assert scheduled_days(isolated, later) == []
    assert scheduled_days(isolated, now) == []
    assert scheduled_days(isolated, later.replace(hour=6)) == ["2026-12-15"]
    assert run_day(*args, scheduled=True) == state
    assert complete.call_count == 1


def test_verified_wechat_request_keeps_context(isolated, monkeypatch):
    from test_wechat_source_context import article as official_article
    from topic_config import TOPIC
    row, request = scored(monkeypatch, TOPIC, official_article())
    assert "官微来源上下文" in request[1]["content"]
    assert reconstruct(row, TOPIC, row["fetchdate"], isolated.read) == request


def test_endpoint_change_and_interrupted_day(isolated, tmp_path, monkeypatch):
    from runtime_config import model_arguments
    from scoring_quality.review import judge, run_day, load_day
    rows = [scored(monkeypatch, item=article(i))[0] for i in range(2)]
    params = model_arguments("scoring")
    complete = Mock()
    with monkeypatch.context() as changed:
        changed.setenv("LLM_SCORING_BASE_URL", "https://changed.example.test/v1")
        assert judge(dict(row=rows[0],topic="养老"), DAY, isolated, params, complete)["status"] == "unknown"
        complete.assert_not_called()
    write_day(isolated, tmp_path, rows)
    result = Mock(usage=None, choices=[Mock(message=Mock(content='{"score":4,"reason":"可复用","evidence":"昨日公布新规"}'))])
    complete.side_effect = [result, KeyboardInterrupt(), result]
    with pytest.raises(KeyboardInterrupt):
        run_day(tmp_path, isolated, DAY, params, complete)
    partial = load_day(isolated, DAY)
    assert len(partial["results"]) == 1 and "ended" not in partial
    finished = run_day(tmp_path, isolated, DAY, params, complete)
    assert len(finished["results"]) == 2 and complete.call_count == 3
    assert complete.call_args_list[0] != complete.call_args_list[1]
    assert complete.call_args_list[1] == complete.call_args_list[2]


@pytest.fixture
def trial_drafts(monkeypatch):
    """Only the explicit operator suite loads real local drafts and private examples."""
    if os.getenv("SERP_TEST_PRIVATE_SCORING") == "1":
        from scoring_quality import calibration
        return calibration

    # comparison_page imports the optional provider lazily. Substitute only that
    # dependency so validation, request construction, rendering and publishing run normally.
    from scoring_quality.trials import dedicated
    provider = ModuleType("scoring_quality.calibration")
    provider.ELDER_NOTE = "养老离线测试补充条款"

    def drafts(base):
        for topic, key in base["bindings"].items():
            note = provider.ELDER_NOTE if topic == "养老" else f"{topic}离线测试补充条款"
            original = base["prompts"][key] if dedicated(base, topic) else ""
            yield topic, (original + "\n\n" if original else "") + note, []

    provider.drafts = drafts
    monkeypatch.setitem(sys.modules, provider.__name__, provider)
    return provider


def evaluation_packet(store, provider, topic="公积金"):
    from scoring_quality.trials import baseline, manifest, summarize
    profile = dict(model="offline", base_url="https://example.test", parameters={"temperature":0.1})
    source = baseline(store.read(), profile)
    candidate = next(p for t,p,_ in provider.drafts(source) if t == topic)
    cases = [dict(row=article(23), high=False),dict(row=article(24),high=True)]
    evidence = manifest(source, topic, candidate, cases)
    results = [[5,2],[3,4]]
    return (source, profile, dict(candidate=candidate, cases=cases, manifest=evidence),
            dict(manifest=evidence, results=results, details=summarize(cases, results)))


def test_shortened_dedicated_rule_is_history_only(isolated, trial_drafts, monkeypatch, tmp_path):
    from config_schema import ConfigConflict
    from scoring_quality.trials import comparison_page, manifest
    from scoring_quality.release import prepare
    base, profile, entry, report = evaluation_packet(isolated, trial_drafts, "养老")
    entry["candidate"] = "旧版精简稿"
    report["manifest"] = entry["manifest"] = manifest(base, "养老", entry["candidate"], entry["cases"])
    with pytest.raises(ConfigConflict, match="专属"):
        prepare(isolated.read(), profile, "养老", entry, report)
    preview = tmp_path / "private"
    preview.mkdir(mode=0o700)
    monkeypatch.setenv("SERP_SCORING_PREVIEW", str(preview))
    for name, data in [("production", base), ("cases", {"养老": entry}), ("trials", {"养老": report})]:
        (preview / (name + ".json")).write_text(json.dumps(data))
    page = comparison_page(isolated.read(), "养老")
    assert page["candidate"] == page["prompt"] + "\n\n" + trial_drafts.ELDER_NOTE
    assert page["previous"] == report["details"] and page["compared"] == 0
    assert not page["details"] and not page["stale"]
    assert not comparison_page(isolated.read(), "公积金")["previous"]


@pytest.mark.parametrize("password", ["", "changeme"])
def test_scoring_pages_reject_unconfigured_admin(isolated, monkeypatch, password):
    from app import app
    from routes import admin

    client = app.test_client()
    # The admin module builds the credential map at startup. Rebuild it for this
    # configuration instead of patching the removed module-level password.
    monkeypatch.setenv("ADMIN_PASSWORD", password)
    monkeypatch.setattr(admin, "users", admin.configured_users())
    auth = os.environ["ADMIN_USERNAME"], password
    for path in ("/admin/scoring", "/admin/scoring/prompts", "/admin/scoring/reviews"):
        assert client.get(path, auth=auth, headers={"X-Real-IP": "127.0.0.1"}).status_code == 401
        assert client.get(path, auth=auth, environ_overrides={"REMOTE_ADDR": "192.0.2.5"}).status_code == 401
        assert client.get(path, auth=auth).status_code == 401


def test_live_prompt_view_only_shows_the_bound_rule(isolated, monkeypatch):
    from app import app
    monkeypatch.delenv("SERP_SCORING_PREVIEW", raising=False)
    monkeypatch.setenv("LLM_SCORING_MODEL", "active-model")
    auth = os.environ["ADMIN_USERNAME"], os.environ["ADMIN_PASSWORD"]
    for topic in ("养老", "公积金"):
        page = app.test_client().get("/admin/scoring/prompts?topic=" + topic, auth=auth)
        html = page.get_data(as_text=True)
        assert page.status_code == 200 and "当前生效" in html and "active-model" in html
        assert "未发布" not in html and "拟补充内容" not in html


def test_read_only_comparison_and_stale_report(isolated, trial_drafts, monkeypatch, tmp_path):
    from app import app
    base, _, entry, report = evaluation_packet(isolated, trial_drafts)
    preview = tmp_path / "private"
    preview.mkdir(mode=0o700)
    monkeypatch.setenv("SERP_SCORING_PREVIEW", str(preview))
    for name, data in [("production",base), ("cases",{"公积金":entry}), ("trials",{"公积金":report})]:
        (preview / (name + ".json")).write_text(json.dumps(data))
    client = app.test_client()
    auth = os.environ["ADMIN_USERNAME"], os.environ["ADMIN_PASSWORD"]
    path = "/admin/scoring/prompts?topic=公积金"
    assert client.get(path).status_code == 401
    response = client.get(path, auth=auth)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    html = response.get_data(as_text=True)
    assert all(s in html for s in ("生产快照", "只读", "新政策 23", "纠正", "候选提示词"))
    assert "<form" not in html and "textarea" not in html
    with client.session_transaction() as session:
        token = session["config_csrf"]
    for method in ("POST","PUT","DELETE","PATCH"):
        assert client.open(path, method=method, auth=auth, data={"config_csrf":token}).status_code == 405
    entry["cases"][0]["row"]["content"] = "变更后的正文"
    (preview / "cases.json").write_text(json.dumps({"公积金":entry}))
    stale = client.get(path,auth=auth).get_data(as_text=True)
    assert "已隐藏过期结果" in stale and "新政策 23" not in stale
    assert isolated.read().token == base["version"]


@pytest.mark.parametrize("topic", ["养老", "公积金", "数字政务", "政府基金", "中国烟草", "烟草服务银行"])
def test_cli_release_is_explicit_isolated_and_versioned(isolated, trial_drafts, tmp_path, topic):
    from scoring_quality.release import prepare, publish
    from config_schema import ConfigError
    base, profile, entry, report = evaluation_packet(isolated, trial_drafts, topic)
    before = isolated.read()
    candidate, approval = prepare(before, profile, topic, entry, report)
    backup = tmp_path / "before.sqlite3"
    with pytest.raises(ConfigError):
        publish(isolated, profile, topic, entry, report, "wrong", backup, "审核")
    assert not backup.exists() and isolated.read().token == before.token
    with pytest.raises(ConfigError):
        prepare(before, dict(profile, model="other"), topic, entry, report)
    with pytest.raises(ConfigError):
        prepare(before, profile, topic, dict(entry, candidate="另一版"), report)
    saved = publish(isolated, profile, topic, entry, report, approval, backup, "单专题评测审核")
    assert ConfigStore(backup).read().token == base["version"]
    assert isolated.read(before.token).document == before.document
    assert saved.document == candidate
    expected = before.document
    key = candidate["keyword_prompt_ids"][topic]
    expected["keyword_prompt_ids"][topic] = key
    expected["prompts"][key] = {"text":entry["candidate"],"status":"active"}
    assert expected == candidate and key != "NEWS_SCORE_SYSTEM_MSG"
    with pytest.raises(ConfigError):
        prepare(saved, profile, topic, entry, report)


def test_web_cannot_restore_bindings_or_templates(isolated):
    from app import app
    client = app.test_client()
    auth = os.environ["ADMIN_USERNAME"], os.environ["ADMIN_PASSWORD"]
    first = isolated.read()
    resp = client.get("/admin/keywords", auth=auth)
    assert resp.status_code == 200
    with client.session_transaction() as s:
        token = s["config_csrf"]
    for key in ("mapping","template","summary"):
        doc = first.document
        if key == "mapping":
            doc["keyword_prompt_ids"]["公积金"] = doc["keyword_prompt_ids"]["养老"]
        else:
            name = "NEWS_SCORE_PROMPT" if key == "template" else "NEWS_ITEM_SUMMARY_SYSTEM_PROMPT_500"
            doc["prompts"][name]["text"] += "新规则"
        active = isolated.save(doc, isolated.read().token, "模拟非网页更新")
        form = dict(version=first.token, config_version=active.token, config_csrf=token, note="恢复")
        assert client.post("/admin/config-restore",auth=auth,data=form).status_code == 403
        assert isolated.read().token == active.token
    edit = dict(config_version=active.token, config_csrf=token, action="edit", main_keyword="养老",
                old_keyword="养老", search_keywords="老年照护")
    assert client.post("/admin/keywords",auth=auth,data=edit).status_code == 302
    assert isolated.read().document["prompts"] == active.document["prompts"]
    assert isolated.read().document["keyword_prompt_ids"] == active.document["keyword_prompt_ids"]


def test_historical_pair_budget_and_invalid_answer(isolated, trial_drafts, tmp_path):
    from scoring_quality.evaluate import evaluate, select_cases
    from scoring_quality.release import prepare
    from config_schema import ConfigError
    base, profile, entry, _ = evaluation_packet(isolated, trial_drafts)
    rows = [c["row"] for c in entry["cases"]]
    folder = tmp_path / DAY
    folder.mkdir()
    path = folder / f"{DAY}_公积金_scored.json"
    original = json.dumps(rows)
    path.write_text(original)
    assert len(select_cases(tmp_path, DAY, "公积金", {rows[1]["link"]:True})) == 1
    complete = Mock(side_effect=["4","2","5分","5"])
    with pytest.raises(ConfigError):
        evaluate(base, "公积金", entry, complete, 3)
    complete.assert_not_called()
    report = evaluate(base, "公积金", entry, complete, 4)
    assert complete.call_count == 4
    assert complete.call_args_list[0].args[0][1] == complete.call_args_list[1].args[0][1]
    assert [r["status"] for r in report["details"]] == ["纠正","技术失败"]
    with pytest.raises(ConfigError):
        prepare(isolated.read(), profile, "公积金", entry, report)
    assert path.read_text() == original
