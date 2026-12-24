"""Compare a reviewed candidate on historical inputs. No HTTP route, no in-place rescore."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from batch_config import validate_date
from config_schema import ConfigError
from config_store import store_path, write_export
from government_affairs_scoring import parse_government_affairs_score, error_code
from scoring_policy import cap_score
from scoring_quality.sampling import batches, excluded
from scoring_quality.trials import baseline, manifest, pair, summarize


def select_cases(root, day, topic, labels):
    records, missing = batches(root, day, [topic])
    if missing:
        raise ConfigError(missing[topic])
    cases = []
    for row in records[topic]:
        if excluded(row, day) or (labels and row["link"] not in labels):
            continue
        expected = labels.get(row["link"])
        if expected is not None and type(expected) is not bool:
            raise ConfigError("样本预期仅接受 true、false 或 null")
        cases.append(dict(row=row, high=expected, reason="待人工确认" if expected is None else "人工标注"))
    if labels and {c["row"]["link"] for c in cases} != set(labels):
        raise ConfigError("部分指定链接缺失或不具备有效评分")
    if not cases:
        raise ConfigError("无可用历史样本")
    return cases


def evaluate(base, topic, entry, complete, limit):
    cases = entry["cases"]
    if limit < len(cases)*2:
        raise ConfigError("所需请求超过本次限额")
    if manifest(base, topic, entry["candidate"], cases) != entry["manifest"]:
        raise ConfigError("样本或评测条件已改变")
    results, failures = [], []
    for index, case in enumerate(cases):
        row = case["row"]
        values = []
        for side, messages in enumerate(pair(base, topic, entry["candidate"], row)):
            try:
                raw = complete(messages)
                score = cap_score(parse_government_affairs_score(raw), row)
            except Exception as exc:
                failures.append(dict(index=index, side=side, reason=error_code(exc)))
                score = None
            values.append(score)
        results.append(values)
    return dict(manifest=entry["manifest"], results=results, failures=failures,
                details=summarize(cases, results), at=datetime.now(timezone.utc).isoformat())


def main():
    from runtime_config import get_store
    from llm_settings import stage_profile
    from llm_client_pool import get_pool
    parser = argparse.ArgumentParser(description="独立试评，不改变原分或配置")
    parser.add_argument("--day", type=validate_date, required=True)
    parser.add_argument("--topic", required=True)
    parser.add_argument("--root", type=Path, default=Path("output"))
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--labels", type=Path, help="指定链接及其人工预期，未判定的值为 null")
    parser.add_argument("--directory", required=True)
    parser.add_argument("--execute", action="store_true", help="显式允许收费模型调用")
    parser.add_argument("--max-calls", type=int, default=0)
    args = parser.parse_args()
    store = get_store()
    profile = stage_profile("scoring")
    base = baseline(store.read(), profile)
    topic = args.topic
    if topic not in base["bindings"]:
        raise ConfigError("无此专题")
    labels = json.loads(args.labels.read_text(encoding="utf-8")) if args.labels else {}
    if args.labels and (not isinstance(labels, dict) or not labels):
        raise ConfigError("指定的样本清单为空或格式错误")
    cases = select_cases(args.root, args.day, topic, labels)
    candidate = args.candidate.read_text(encoding="utf-8")
    entry = dict(manifest=manifest(base, topic, candidate, cases), candidate=candidate, cases=cases)
    print(f"{args.day}　{topic}　共 {len(cases)} 篇，需 {len(cases)*2} 次调用")
    if not args.execute:
        return
    if args.max_calls < len(cases)*2 or not profile["api_key"]:
        raise ConfigError("缺少模型配置或调用额度不足")
    directory = store_path(args.directory)
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    write_export(directory / "cases.json", json.dumps({topic:entry}, ensure_ascii=False))
    write_export(directory / "baseline.json", json.dumps(base, ensure_ascii=False))

    def complete(messages):
        client = get_pool().get_client(profile["api_key"], profile["base_url"]).with_options(max_retries=0)
        result = client.chat.completions.create(model=profile["model"], messages=messages,
                                                **profile["parameters"])
        return result.choices[0].message.content

    try:
        report = evaluate(base, topic, entry, complete, args.max_calls)
        write_export(directory / "trials.json", json.dumps({topic:report}, ensure_ascii=False))
        if report["failures"]:
            raise ConfigError("部分试评失败，已保留结果，禁止发布")
    finally:
        get_pool().close_all()


if __name__ == "__main__":
    main()
