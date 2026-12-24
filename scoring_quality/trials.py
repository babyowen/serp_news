"""Offline preparation of matched prompt evaluations. No production writes or network calls."""
from datetime import datetime, timezone
import json
import os

import scoring_policy
from config_schema import ConfigError
from config_store import store_path
from scoring_quality.evidence import fingerprint, rule


def profile_id(profile):
    return fingerprint([profile["base_url"], profile["model"], profile["parameters"]])


def baseline(snapshot, profile):
    doc = snapshot.document
    bindings = {t: rule(doc, t)["key"] for t in doc["settings"]["SEARCH_KEYWORDS"]}
    prompts = {k: doc["prompts"][k]["text"] for k in {*bindings.values(), "NEWS_SCORE_PROMPT"}}
    return dict(version=snapshot.token, sha256=snapshot.sha256, created=snapshot.created_at,
                checked=datetime.now(timezone.utc).isoformat(), bindings=bindings,
                prompts=prompts, policy=scoring_policy.RULE, policy_version=scoring_policy.VERSION,
                model=profile["model"], profile=profile_id(profile))


def pair(base, topic, candidate, row):
    if base["policy"] != scoring_policy.RULE or base["policy_version"] != scoring_policy.VERSION:
        raise ConfigError("公共规则与基准不符，请重新核对")
    if not candidate.strip() or not row["content"].strip() or row.get("main_keyword", topic) != topic:
        raise ConfigError("专题、候选或样本不完整")
    old = base["prompts"][base["bindings"][topic]]
    template = base["prompts"]["NEWS_SCORE_PROMPT"]
    return [scoring_policy.messages(system, template, row["title"], row["content"],
                                    row.get("search_keyword", topic), row, main_keyword=topic)
            for system in (old, candidate)]


def manifest(base, topic, candidate, cases):
    if not cases or len({c["row"]["link"] for c in cases}) != len(cases):
        raise ConfigError("评测需要非空且无重复链接的样本")
    return dict(topic=topic, version=base["version"], config=base["sha256"],
                model=base["model"], profile=base["profile"], candidate=fingerprint(candidate),
                policy=fingerprint([base["policy_version"], base["policy"]]),
                samples=fingerprint(cases),
                requests=[fingerprint(pair(base, topic, candidate, c["row"])) for c in cases])


def classify(case, old, new):
    if any(type(x) is not int or not 0 <= x <= 5 for x in (old, new)):
        return "技术失败"
    expected = case.get("high")
    if expected is None:
        return "待人工确认"
    if type(expected) is not bool:
        raise ConfigError("样本预期须明确是否达到 4 分")
    before, after = (old >= 4) == expected, (new >= 4) == expected
    if before:
        return "均符合" if after else "新增错判"
    return "纠正" if after else "仍未解决"


def summarize(cases, results):
    if len(results) != len(cases):
        raise ConfigError("评测结果不完整")
    details = []
    for case, (old, new) in zip(cases, results):
        row = case["row"]
        status = classify(case, old, new)
        details.append(dict(title=row["title"], url=row["link"], day=row["fetchdate"],
                            source=row.get("sourceapi"), stored=row.get("score"), old=old, new=new,
                            high=case.get("high"), reason=case.get("reason"), status=status,
                            cross=status != "技术失败" and (old >= 4) != (new >= 4)))
    return details


def private_dir():
    directory = os.environ.get("SERP_SCORING_PREVIEW")
    if not directory:
        return None
    path = store_path(directory)
    if not path.is_dir() or path.stat().st_mode & 0o077:
        raise ConfigError("评分对照目录必须位于项目外且只允许所有者访问")
    return path


def load_preview(directory):
    """The browser has no control over file selection or a candidate's lifecycle."""
    if not directory:
        return None, {}
    source = directory / "production.json"
    if not source.exists():
        source = directory / "baseline.json"
    base = json.loads(source.read_text(encoding="utf-8"))
    path = directory / "trials.json"
    reports = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return base, reports


def check_report(base, topic, candidate, cases, report):
    expected = manifest(base, topic, candidate, cases)
    if report.get("manifest") != expected:
        raise ConfigError("评测条件已变化，请重新评测")
    details = summarize(cases, report["results"])
    if report.get("details") != details:
        raise ConfigError("评测明细与原始结果不一致")
    return details


def dedicated(base, topic):
    return base["bindings"].get(topic) not in (None, "NEWS_SCORE_SYSTEM_MSG")


def comparison_page(snapshot, selected):
    directory = private_dir()
    production = bool(directory and (directory / "production.json").is_file())
    base, reports = load_preview(directory)
    if base is None:
        from llm_settings import stage_profile
        base = baseline(snapshot, stage_profile("scoring"))
    cases_path = directory / "cases.json" if directory else None
    prepared = json.loads(cases_path.read_text(encoding="utf-8")) if cases_path and cases_path.exists() else {}
    candidates = {}
    if directory:
        try:
            from scoring_quality.calibration import drafts
        except ModuleNotFoundError as exc:
            if exc.name != "scoring_quality.calibration":
                raise
            raise ConfigError("请先恢复服务器私有评分校准模块和候选文件") from exc
        candidates = {t: prompt for t, prompt, _ in drafts(base)}
    if directory and not production:
        for name, entry in prepared.items():
            if name not in base["bindings"]:
                continue
            original = base["prompts"][base["bindings"][name]]
            if not dedicated(base, name) or entry["candidate"].startswith(original):
                candidates[name] = entry["candidate"]
    topics = list(base["bindings"])
    topic = selected or topics[0]
    if topic not in topics:
        raise KeyError(topic)
    prompt = base["prompts"][base["bindings"][topic]]
    candidate = candidates.get(topic)
    specialized = dedicated(base, topic)
    addition = candidate[len(prompt):].strip() if specialized and candidate and candidate.startswith(prompt) else ""
    details = []
    stale = []
    previous = []
    if topic in reports:
        try:
            entry = prepared[topic]
            rows = check_report(base, topic, entry["candidate"], entry["cases"], reports[topic])
            if entry["candidate"] == candidate:
                details = [dict(item, topic=topic) for item in rows]
            else:
                previous = rows
        except (ValueError, KeyError, TypeError, AttributeError):
            stale.append(topic)
    return dict(base=base, production=production, snapshot_only=bool(directory), topics=topics, selected=topic,
                prompt=prompt, candidate=candidate, specialized=specialized, addition=addition,
                details=details, stale=stale, previous=previous,
                compared=sum(r["status"] != "技术失败" for r in details),
                corrected=sum(r["status"] == "纠正" for r in details),
                regressions=sum(r["status"] == "新增错判" for r in details),
                remaining=sum(r["status"] == "仍未解决" for r in details))
