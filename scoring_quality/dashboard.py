"""Read-only view of the configured rules and original scored files."""
from functools import lru_cache
from urllib.parse import urlsplit

from scoring_quality.evidence import rule, describe, reconstruct
from scoring_quality.sampling import batches, sample


def safe_link(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return url
    except (ValueError, TypeError, AttributeError):
        pass


def dashboard(root, day, snapshot, store, topic):
    document = snapshot.document
    topics = list(document["settings"]["SEARCH_KEYWORDS"])
    records, problems = batches(root, day, topics)
    plan = sample(day, records)
    picked = {id(c["row"]) for g in plan["groups"].values() for c in g["picked"]}
    read = lru_cache(maxsize=30)(store.read)
    cards = []
    for name in topics:
        current = rule(document, name)
        expected = describe(current)
        rows = records.get(name, [])
        counts = {"相符": 0, "规则有差异": 0, "无法核实": 0}
        articles = []
        for row in rows:
            proof = row.get("score_evidence")
            request = reconstruct(row, name, day, read)
            status = "无法核实"
            if request:
                status = "相符" if all(proof.get(k) == v for k, v in expected.items()) else "规则有差异"
            counts[status] += 1
            if name == topic:
                articles.append(dict(row=row, proof=proof if isinstance(proof, dict) else {},
                                     status=status, request=request, url=safe_link(row.get("link")),
                                     sampled=id(row) in picked))
        cards.append(dict(name=name, current=current, counts=counts, articles=articles,
                          issue=problems.get(name), total=len(rows)))
    return dict(cards=cards, plan=plan, day=day, snapshot=snapshot, topic=topic, problems=problems)
