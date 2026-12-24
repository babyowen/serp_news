"""Operator-only prompt review and explicit single-topic publication. Never called from HTTP."""
import argparse
from datetime import datetime, timezone
import getpass
import json

from config_schema import ConfigConflict, ConfigError, validate
from config_store import ConfigStore, store_path
from scoring_quality.evidence import fingerprint
from scoring_quality.trials import baseline, check_report, dedicated


def prepare(snapshot, profile, topic, entry, report):
    base = baseline(snapshot, profile)
    if topic not in base["bindings"] or entry["manifest"] != report["manifest"]:
        raise ConfigConflict("专题或报告与候选不匹配")
    if entry["manifest"]["version"] != snapshot.token:
        raise ConfigConflict("生效版本已变更，需基于最新版本复核")
    candidate = entry["candidate"]
    original = base["prompts"][base["bindings"][topic]]
    if dedicated(base, topic) and not candidate.startswith(original):
        raise ConfigConflict("专属规则的原文未完整保留，请基于现行版本补充后重新评测")
    details = check_report(base, topic, candidate, entry["cases"], report)
    if any(row["status"] == "技术失败" for row in details):
        raise ConfigError("评测含技术失败，请补齐后审核")
    if not any(row["high"] is not None for row in details):
        raise ConfigError("缺少已确认的样本预期")
    document = snapshot.document
    bindings = document["keyword_prompt_ids"]
    prompts = document["prompts"]
    key = bindings.get(topic, "")
    if not key.startswith("NEWS_SCORE_SYSTEM_MSG_") or list(bindings.values()).count(key) != 1:
        key = "NEWS_SCORE_SYSTEM_MSG_TOPIC_" + fingerprint(topic)[:16].upper()
        if key in prompts:
            raise ConfigConflict("候选提示词标识已被占用，请核对配置")
    if candidate == base["prompts"][base["bindings"][topic]]:
        raise ConfigError("评分提示词未变化")
    prompts[key] = {"text": candidate, "status": "active"}
    bindings[topic] = key
    validate(document)
    approval = fingerprint([topic, snapshot.token, report, document])
    return document, approval


def publish(store, profile, topic, entry, report, approval, backup, note):
    active = store.read()
    document, expected = prepare(active, profile, topic, entry, report)
    if approval != expected or not note or not note.strip():
        raise ConfigError("需确认本次评测摘要并填写审核说明")
    if not backup:
        raise ConfigError("必须提供独立备份路径")
    store.backup(backup)
    if ConfigStore(backup).read().summary() != active.summary():
        raise ConfigConflict("备份与审核版本不一致")
    source = dict(kind="scoring-review", topic=topic, actor=getpass.getuser(),
                  at=datetime.now(timezone.utc).isoformat(), approval=approval,
                  base=active.token, manifest=report["manifest"], results=report["results"])
    return store.save(document, active.token, note, source)


def main():
    from runtime_config import get_store
    from llm_settings import stage_profile
    parser = argparse.ArgumentParser(description="审核单个专题的评分提示词，默认仅核对")
    parser.add_argument("--directory", required=True)
    parser.add_argument("--topic", required=True)
    parser.add_argument("--approve", help="明确确认的完整评测摘要")
    parser.add_argument("--backup")
    parser.add_argument("--note")
    args = parser.parse_args()
    directory = store_path(args.directory)
    entry = json.loads((directory / "cases.json").read_text(encoding="utf-8"))[args.topic]
    report = json.loads((directory / "trials.json").read_text(encoding="utf-8"))[args.topic]
    store = get_store()
    profile = stage_profile("scoring")
    if args.approve is None:
        snapshot = store.read()
        _, approval = prepare(snapshot, profile, args.topic, entry, report)
        print(json.dumps(dict(topic=args.topic, version=snapshot.token,
                              candidate=entry["candidate"], details=report["details"],
                              approval=approval), ensure_ascii=False, indent=2))
        return
    saved = publish(store, profile, args.topic, entry, report, args.approve, args.backup, args.note)
    print(saved.token)


if __name__ == "__main__":
    main()
