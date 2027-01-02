"""Explicit offline acceptance for operator-managed drafts. Run with --private-scoring."""
import re

import pytest

from scoring_quality.evidence import fingerprint
from test_scoring_quality import article, isolated  # pytest fixture shared with the public suite


def test_seven_drafts_are_offline_and_reviewable(isolated):
    from scoring_quality.calibration import drafts, SUPPLEMENTS, review_document
    from scoring_quality.evidence import rule
    from topic_config import build_topic_candidate
    before = isolated.read()
    doc = build_topic_candidate(before.document)["document"]
    base = {"bindings": {t: rule(doc, t)["key"] for t in doc["settings"]["SEARCH_KEYWORDS"]},
            "prompts": {k: p["text"] for k, p in doc["prompts"].items()}}
    candidates = list(drafts(base))
    assert {topic for topic, _, _ in candidates} == {
        "养老", "公积金", "数字政务", "政府基金", "江苏机关事务", "中国烟草", "烟草服务银行"}
    disputes = []
    for topic, prompt, cases in candidates:
        assert topic in prompt
        assert {c["expected"] for c in cases} == set(range(6))
        assert all(re.search(rf"{n}\s*分", prompt) for n in range(6))
        if topic in {"养老", "烟草服务银行", "江苏机关事务"}:
            original = base["prompts"][base["bindings"][topic]]
            assert prompt == original + "\n\n" + SUPPLEMENTS[topic]
            assert SUPPLEMENTS[topic] in review_document()
            assert original not in review_document()
        disputes.extend(c for c in cases if c.get("disputed"))
    assert len(disputes) == 8 and all(c["expected"] < 4 for c in disputes)
    assert isolated.read().token == before.token


def test_digital_government_freshness_preserves_the_bound_version():
    from scoring_quality.calibration import CANDIDATES, drafts
    topic = "数字政务"
    text = CANDIDATES[topic].read_text(encoding="utf-8")
    original, marker, note = text.partition("\n【成果展示的时效性与新闻价值】")
    assert marker and fingerprint(original) == "eaf7c658ff9371e8e54aba31666ec3cfaf3f9cdff5892932d649c230690e7fe8"
    assert all(word in note for word in ("采集基准日", "7 天", "首次", "首次披露", "巡展"))
    base = dict(bindings={topic:"private"}, prompts={"private":original})
    _, proposed, samples = next(drafts(base))
    assert proposed == text
    assert [s["expected"] for s in samples if s.get("fetchdate") == "2026-12-15"] == [4, 2, 4, 2]
    for current in (text, original + "手动修改", original.replace("政务", "业务")):
        base["prompts"]["private"] = current
        assert next(drafts(base))[1] == current


def test_drafts_follow_custom_bindings_and_never_duplicate_notes():
    from scoring_quality.calibration import ELDER_NOTE, drafts
    base = dict(bindings={"养老": "private1", "公积金": "private2", "未来专题": "private3"},
                prompts={"private1": "自定义原文\n\n" + ELDER_NOTE,
                         "private2": "人工维护的公积金细则", "private3": "其他专属细则"})
    assert {t: p for t, p, _ in drafts(base)} == {
        t: base["prompts"][k] for t, k in base["bindings"].items()}


@pytest.mark.parametrize("topic,terms", [
    ("养老", ("预计获批", "资金风险")),
    ("烟草服务银行", ("任职资格", "一般拜会")),
    ("江苏机关事务", ("会议保障", "公车改革")),
])
def test_existing_specialized_notes_are_appended_once(topic, terms):
    from scoring_quality.calibration import drafts
    original = "原有人工规则\n逐字保留。"
    source = dict(bindings={topic:"private"}, prompts={"private":original})
    first = next(drafts(source))[1]
    assert first.startswith(original)
    assert all(term in first for term in terms)
    source["prompts"]["private"] = first
    assert next(drafts(source))[1] == first


@pytest.mark.parametrize("topic,terms", [
    ("公积金", ("住房公积金", "资本公积金", "盈余公积", "转增股本", "商转公", "责令限期纠正", "跨境直付")),
    ("数字政务", ("跨部门", "政银合作", "签约", "试运行", "电子证照", "真实放款")),
    ("政府基金", ("政府引导基金", "母基金", "认缴", "实缴", "托管", "政府性基金预算", "遴选对象")),
    ("中国烟草", ("专卖", "零售户", "江苏", "结算", "监管", "股权投资", "任免", "跨境执法")),
])
def test_independent_topic_prompt_used_in_trial_without_examples(isolated, monkeypatch, tmp_path, topic, terms):
    from scoring_quality import calibration
    from scoring_quality.trials import baseline, pair
    from scoring_policy import RULE
    base = baseline(isolated.read(), dict(model="offline", base_url="", parameters={}))
    text = calibration.CANDIDATES[topic].read_text(encoding="utf-8")
    assert all(term in text for term in terms)
    assert text in calibration.review_document()
    monkeypatch.setattr(calibration, "FIXTURE", tmp_path / "absent.json")
    prompt = dict((t,p) for t,p,_ in calibration.drafts(base))[topic]
    assert prompt == text
    old, new = pair(base, topic, prompt, article(1, main_keyword=topic, search_keyword=topic))
    assert old[0]["content"] == base["prompts"]["NEWS_SCORE_SYSTEM_MSG"] + "\n\n" + RULE
    assert new[0]["content"] == text + "\n\n" + RULE
    assert old[1] == new[1]


def test_affairs_trial_separates_new_progress_from_repeated_awards():
    from scoring_quality.calibration import BASE_NOTES, FOLLOW_UP, drafts
    from scoring_quality.trials import pair
    from scoring_policy import RULE, VERSION
    topic = "江苏机关事务"
    original = "保留已有的业务和地域要求。\n\n" + BASE_NOTES[topic]
    base = dict(bindings={topic:"private"}, prompts={"private":original,
                "NEWS_SCORE_PROMPT":"{keyword} {title} {content}"}, policy=RULE, policy_version=VERSION)
    _, candidate, samples = next(drafts(base))
    assert candidate == original + "\n\n" + FOLLOW_UP[topic]
    assert all(term in FOLLOW_UP[topic] for term in ("年度目标", "本年实际新增量", "访谈", "获评", "最高 2 分"))
    examples = [s for s in samples if s.get("fetchdate") == "2026-12-16"]
    assert [s["expected"] for s in examples] == [4, 2, 4]
    for case in examples:
        before, after = pair(base, topic, candidate, case)
        assert before[1] == after[1]
        assert after[0]["content"] == candidate + "\n\n" + RULE
        assert case["content"] not in after[0]["content"]
    assert "5923" not in candidate and "杭州" not in candidate


def test_approved_local_priority_and_no_repeated_private_additions():
    from scoring_quality.calibration import CANDIDATES, BASE_NOTES, FOLLOW_UP, drafts
    for topic, marker, expected in (
        ("政府基金", "江苏本地基金的收录标准", "b7107df86136ab3f2644ac73fe6b39c70af212a2c039a273f8aa622418946fb0"),
        ("公积金", "核实 5 分对应的本次新事实", "ca6015ad15c10b946ff1f951eab10df937377926fb4038e0a600dc5994343bd0"),
    ):
        text = CANDIDATES[topic].read_text()
        original, sep, extra = text.partition("\n【" + marker + "】")
        assert sep and fingerprint(original) == expected
        if topic == "政府基金":
            assert all(k in extra for k in ("无锡市", "正式揭牌", "拟设意向", "4 分", "实缴"))
        base = dict(bindings={topic:"own"}, prompts={"own":original})
        assert next(drafts(base))[1] == text
    for topic, note in FOLLOW_UP.items():
        old = "保留自定义规则\n\n" + BASE_NOTES[topic]
        base = dict(bindings={topic:"own"}, prompts={"own":old})
        assert next(drafts(base))[1] == old + "\n\n" + note
