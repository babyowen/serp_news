"""Keyword-scoped article matching. No persisted scores or articles are changed."""
from collections import defaultdict
from dataclasses import dataclass
import re
import unicodedata

from news_title_key import title_key

THRESHOLD = 0.50
WIDTH = 8


def headline(title):
    text = unicodedata.normalize("NFKC", title or "")
    if re.search(r"[\u3400-\u9fff]", text):
        # Keep boundaries between Latin words and between separate numbers.
        text = re.sub(r"(?<![a-zA-Z0-9])\s+|\s+(?![a-zA-Z0-9])", "", title_key(text))
        text = text.rstrip(".。!?")
    return title_key(text)


def facts(title, content):
    """Only compare explicitly identified facts of the same type on both sides."""
    lead = re.sub(r"\s+", "", unicodedata.normalize("NFKC", content[:1200]))[:500]
    result = {}
    if re.search("公告|决议|担保|股份|理财|现金管理", title):
        match = re.search(r"(?:公告编号:?|编号:|临)(?:临)?(20\d\d)[-—](\d+)", lead)
        if match:
            result["notice"] = match.groups()
    if "债券" in title:
        match = re.search(r"(20\d\d)年无固定期限资本债券\((第[一二三四五六七八九十百\d]+期)\)", lead)
        if match:
            result["bond"] = match.groups()
    if "会议" in title:
        meeting = re.search(r"(\d{1,2})月\d{1,2}日(?:至\d+日)?[,、]?"
                            r"[^。；,]{0,36}会议(?:在.{1,12})?(?:召开|举行)", lead[:200])
        if not meeting:
            meeting = re.search(r"(\d{1,2})月\d+日电.{0,36}会议\d+日至\d+日", lead[:200])
        if meeting:
            result["meeting_month"] = int(meeting[1])
    if "预警" in title:
        match = re.search(r"预计(\d+)月(\d+)日至(?:(\d+)月)?(\d+)日", lead)
        if match:
            result["warning"] = tuple(map(int, (match[1], match[2], match[3] or match[1], match[4])))
    close = re.search(r"截至(20\d\d)年(\d+)月(\d+)日收盘", lead)
    if close:
        result["close"] = tuple(map(int, close.groups()))
    return result


@dataclass
class Body:
    facts: dict
    grams: set
    short: str

    @classmethod
    def build(cls, title, content):
        content = content or ""
        clean = "".join(c for c in unicodedata.normalize("NFKC", content).casefold() if c.isalnum())
        grams = {clean[i:i+WIDTH] for i in range(len(clean)-WIDTH+1)}
        return cls(facts(title, content), grams, "" if grams else clean)

    def similarity(self, other):
        if any(self.facts[k] != other.facts[k] for k in self.facts.keys() & other.facts.keys()):
            return 0.0
        if not self.grams or not other.grams:
            return float(bool(self.short) and self.short == other.short)
        return 2 * len(self.grams & other.grams) / (len(self.grams) + len(other.grams))


def preferred_order(candidates):
    """Prefer a high-scoring source copy over reposts padded with page footers."""
    def rank(pair):
        item, content = pair
        score = item.get("score")
        source = re.sub(r"\s+", "", item.get("source") or "")
        # Match an explicit byline, never an incidental reference in the article.
        edges = re.sub(r"\s+", "", content[:250] + "\n" + content[-350:])
        credited = len(source) >= 3 and bool(re.search(
            r"来源[:：][“「]?" + re.escape(source) + r"(?:官微|办公室)?(?:[”」。，丨|]|$)", edges))
        return (score is not None and score >= 4, score is not None, credited, len(content))

    # Keep the original slots of unrelated headlines and the first URL occurrence.
    groups = defaultdict(list)
    slots = []
    seen = set()
    for pair in candidates:
        item, _ = pair
        url = item.get("link")
        if url and url in seen:
            continue
        seen.add(url)
        key = headline(item.get("title"))
        slots.append(key)
        groups[key].append(pair)
    for group in groups.values():
        group.sort(key=rank, reverse=True)
        group.reverse()
    return [groups[key].pop() for key in slots]


class ArticleIndex:
    """One topic per import. Read only bodies needed by this batch, in ID chunks."""

    def __init__(self, cursor, table, keyword, candidates):
        self.links = defaultdict(list)
        self.groups = defaultdict(list)
        titles = {headline(item.get("title")) for item, _ in candidates}
        urls = {item.get("link") for item, _ in candidates}
        if not candidates:
            return
        cursor.execute(f"SELECT title, link, id FROM {table} WHERE keyword=%s", (keyword,))
        hits = defaultdict(list)
        for title, link, rid in cursor.fetchall():
            if link and link in urls:
                self.links[link].append(title)
            key = headline(title)
            if key and key in titles:
                hits[key].append(rid)
        needed = {headline(item.get("title")) for item, _ in candidates
                  if item.get("link") not in self.links}
        ids = [rid for key in needed for rid in hits.get(key, ())]
        for start in range(0, len(ids), 200):
            chunk = ids[start:start+200]
            markers = ",".join(["%s"] * len(chunk))
            cursor.execute(f"SELECT title, link, content, score FROM {table} "
                           f"WHERE keyword=%s AND id IN ({markers})", (keyword, *chunk))
            for title, link, content, score in cursor.fetchall():
                self.groups[headline(title)].append((title, link, content, score))

    def remember(self, item, content):
        title, link = item.get("title"), item.get("link")
        if link:
            self.links[link].append(title)
        if title:
            self.groups[headline(title)].append((title, link, content, item.get("score")))

    def match(self, title, link, content):
        if link and link in self.links:
            titles = self.links[link]
            return (title if title in titles else titles[0]), link
        key = headline(title)
        if not key or key not in self.groups:
            return None
        body = Body.build(key, content)
        best = None
        rank = ()
        for old_title, old_link, old_content, score in self.groups[key]:
            similarity = body.similarity(Body.build(key, old_content))
            if similarity < THRESHOLD:
                continue
            priority = (score is not None and score >= 4, similarity, len(old_content or ""))
            if priority > rank:
                best, rank = (old_title, old_link), priority
        return best
