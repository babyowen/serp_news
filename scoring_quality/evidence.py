"""Keep instructions out of downloadable results. Verify reconstructions against actual requests."""
from datetime import datetime, timezone
from hashlib import sha256
import json

import scoring_policy
from config_schema import ConfigError


def fingerprint(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(data.encode()).hexdigest()


def rule(document, topic):
    key = document["keyword_prompt_ids"].get(topic, "NEWS_SCORE_SYSTEM_MSG")
    return dict(key=key, system=document["prompts"][key]["text"],
                template=document["prompts"]["NEWS_SCORE_PROMPT"]["text"])


def describe(selected, *, policy_version=None):
    version = scoring_policy.VERSION if policy_version is None else policy_version
    return dict(prompt_id=selected["key"], prompt_hash=fingerprint(selected["system"]),
                template_hash=fingerprint(selected["template"]), policy=version,
                policy_hash=fingerprint(scoring_policy.POLICIES[version]))


# Only the fields used to build a request. Reuse may later change the file's metadata.
CONTEXT = ("link", "fetchdate", "sourceapi", "source", "main_keyword", "keyword",
           "wechat_ghid", "wechat_article_id", "publication_check", "search_date_raw",
           "search_fetched_at")


def capture(snapshot, selected, topic, term, context, params, request, endpoint):
    return dict(**describe(selected), version=snapshot.token, topic=topic, term=term,
                at=datetime.now(timezone.utc).isoformat(), model=params.get("model"),
                parameters=fingerprint(params), endpoint=fingerprint(endpoint),
                request_hash=fingerprint(request),
                context={k: context[k] for k in CONTEXT if k in context})


def reconstruct(row, topic, day, read_version):
    """Fail closed when old inputs, contextual rules or the pinned revision are missing."""
    proof = row.get("score_evidence")
    if not isinstance(proof, dict):
        return None
    try:
        context = proof["context"]
        if (proof["topic"] != topic or context["fetchdate"] != day or row.get("fetchdate") != day
                or context["link"] != row["link"] or not proof["version"]):
            return None
        old = read_version(proof["version"])
        selected = rule(old.document, topic)
        policy = proof["policy"]
        if policy not in scoring_policy.POLICIES:
            return None
        if any(proof.get(k) != v for k, v in describe(selected, policy_version=policy).items()):
            return None
        request = scoring_policy.messages(selected["system"], selected["template"],
                                          row["title"], row["content"], proof["term"],
                                          context, main_keyword=topic, policy_version=policy)
        if fingerprint(request) == proof["request_hash"]:
            return request
    except (ConfigError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return None
