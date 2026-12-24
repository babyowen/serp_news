"""Regression coverage for application-level batch deduplication."""

import copy
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import pymysql
import pytest


class BootstrapCursor:
    pass


class BootstrapConnection:
    def cursor(self):
        return BootstrapCursor()


# write_to_mysql currently opens a connection at import time. Keep this unit
# test independent from both production and test database configuration.
with patch("db_utils.get_connection", return_value=BootstrapConnection()):
    import write_to_mysql


class FakeCursor:
    def __init__(self):
        self.executed = []
        self.rows = [("已存在", "https://example.test/existing")]

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.cursor_instance = FakeCursor()

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class BatchDedupTests(unittest.TestCase):
    def test_existing_and_incoming_duplicates_use_one_lookup_per_keyword(self):
        fake_cursor = FakeCursor()
        fake_connection = FakeConnection()
        items = [
            {"title": "已存在", "link": "https://example.test/existing", "content": "正文"},
            {"title": "同标题", "link": "https://example.test/a", "content": "正文"},
            {"title": "同标题", "link": "https://example.test/b", "content": "正文"},
            {"title": "空正文", "link": "https://example.test/empty", "content": ""},
        ]

        for item in items:
            item.update(fetchdate="2026-10-05", keyword="烟草服务银行", publication_check={
                "version":1,"target_date":"2026-10-05","link":item["link"],"status":"accepted",
                "published_date":"2026-10-05","evidence":[{"date":"2026-10-05"}]})

        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8", delete=False) as file:
            json.dump(items, file, ensure_ascii=False)
            path = file.name
        previous_cursor, previous_connection = write_to_mysql.cursor, write_to_mysql.conn
        try:
            write_to_mysql.cursor = fake_cursor
            write_to_mysql.conn = fake_connection
            with patch.object(write_to_mysql, "write_log") as log:
                write_to_mysql.insert_scored_news(path, "烟草服务银行")
            event = json.loads(log.call_args.args[0].split(" ", 1)[1])
            self.assertEqual(event, {"topic":"烟草服务银行","rows":4,"candidates":3,
                                     "scored":0,"duplicates":2,"inserted":1,"failed":0})
        finally:
            write_to_mysql.cursor, write_to_mysql.conn = previous_cursor, previous_connection
            os.unlink(path)

        selects = [sql for sql, _ in fake_cursor.executed if sql.startswith("SELECT title, link")]
        inserts = [sql for sql, _ in fake_cursor.executed if sql.startswith("INSERT INTO")]
        self.assertEqual(len(selects), 1)
        self.assertEqual(len(inserts), 1)
        self.assertEqual(fake_connection.commits, 1)

    def test_connection_loss_reconnects_and_retries_keyword_once(self):
        previous_cursor, previous_connection = write_to_mysql.cursor, write_to_mysql.conn
        failed_cursor = FakeCursor()
        failed_connection = FakeConnection()
        replacement_connection = FakeConnection()
        error = pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query (timed out)")
        reconnected_connection = None
        reconnected_cursor = None
        try:
            write_to_mysql.cursor = failed_cursor
            write_to_mysql.conn = failed_connection
            with patch.object(write_to_mysql, "insert_scored_news", side_effect=[error, None]) as insert_mock, \
                    patch.object(write_to_mysql, "get_connection", return_value=replacement_connection) as connection_mock, \
                    patch.object(write_to_mysql, "write_log"), \
                    patch.object(write_to_mysql, "update_scores_from_json", return_value=0):
                write_to_mysql.import_scored_news_with_retry("output/date/news.json", "养老")
                reconnected_connection = write_to_mysql.conn
                reconnected_cursor = write_to_mysql.cursor
        finally:
            write_to_mysql.cursor, write_to_mysql.conn = previous_cursor, previous_connection

        self.assertEqual(insert_mock.call_count, 2)
        connection_mock.assert_called_once_with(autocommit=False, read_timeout=90)
        self.assertTrue(failed_connection.closed)
        self.assertIs(reconnected_connection, replacement_connection)
        self.assertIs(reconnected_cursor, replacement_connection.cursor_instance)

    def test_connection_retry_wrapper_can_protect_source_metadata_imports(self):
        previous_cursor, previous_connection = write_to_mysql.cursor, write_to_mysql.conn
        failed_connection = FakeConnection()
        replacement_connection = FakeConnection()
        error = pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query (timed out)")
        action_mock = Mock(side_effect=[error, "ok"])
        result = None
        try:
            write_to_mysql.cursor = failed_connection.cursor_instance
            write_to_mysql.conn = failed_connection
            with patch.object(write_to_mysql, "get_connection", return_value=replacement_connection), \
                    patch.object(write_to_mysql, "write_log"):
                result = write_to_mysql.run_with_connection_retry(
                    "导入网站源",
                    action_mock,
                    "output/news_sources.txt",
                )
        finally:
            write_to_mysql.cursor, write_to_mysql.conn = previous_cursor, previous_connection

        self.assertEqual(result, "ok")
        self.assertEqual(action_mock.call_count, 2)
        self.assertTrue(failed_connection.closed)


@pytest.fixture
def import_batch(monkeypatch, tmp_path):
    from test_wechat_pipeline import Database

    database = Database()
    monkeypatch.setattr(write_to_mysql, "cursor", database)
    monkeypatch.setattr(write_to_mysql, "conn", database)
    monkeypatch.setattr(write_to_mysql, "write_log", lambda *_: None)
    path = tmp_path / "scored.json"

    def run(items, keyword):
        path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        original = path.read_bytes()
        result = write_to_mysql.insert_scored_news(path, keyword, report=True)
        assert path.read_bytes() == original
        return result

    return database, run


@pytest.mark.parametrize("stored_title,candidate_title", [
    ("孙中山  诞辰纪念活动", "孙中山 诞辰纪念活动"),
    ("孙中山 诞辰纪念活动", "孙中山  诞辰纪念活动"),
    ("\t孙中山\n诞辰纪念活动\u3000", " 孙中山 诞辰纪念活动 "),
    ("孙中山\u00a0\u3000诞辰纪念活动", "孙中山\t\n诞辰纪念活动"),
])
@pytest.mark.parametrize("keyword", ["江苏机关事务", "养老", "未来关键词"])
def test_whitespace_duplicate_reuses_existing_row_without_rewriting_history(
        import_batch, stored_title, candidate_title, keyword):
    from test_wechat_pipeline import news

    database, run = import_batch
    stored = dict(news(stored_title, "https://example.test/stored", keyword),
                  id=1, score=2, short_summary="保留已有摘要", source="原始来源")
    database.rows.append(stored)
    before = copy.deepcopy(database.rows)
    incoming = dict(news(candidate_title, "https://example.test/incoming", keyword),
                    score=5, content="另一来源自己的正文。", source="候选来源")

    for _ in range(2):
        result = run([incoming], keyword)
        assert result["rows"] == {incoming["link"]: {
            "status": "duplicate", "stored_link": stored["link"]}}
        assert result["completed_links"] == [incoming["link"]]
        assert result["failed_links"] == []
        assert database.rows == before


def test_whitespace_duplicates_within_batch_keep_first_original_and_repeat_idempotently(import_batch):
    from test_wechat_pipeline import news

    database, run = import_batch
    first = dict(news(" 孙中山\u3000 诞辰纪念活动 ", "https://example.test/first"),
                 source="天津机关事务", score=4)
    second = dict(news("孙中山 诞辰纪念活动", "https://example.test/second"),
                  source="宁夏机关事务", content="另一来源自己的正文。", score=5)
    result = run([first, second], first["keyword"])
    assert result["rows"][first["link"]]["status"] == "inserted"
    assert result["rows"][second["link"]] == {"status": "duplicate", "stored_link": first["link"]}
    assert len(database.rows) == 1
    for key in ("title", "content", "source", "score", "link"):
        assert database.rows[0][key] == first[key]
    before = copy.deepcopy(database.rows)
    repeated = run([first, second], first["keyword"])
    assert {row["status"] for row in repeated["rows"].values()} == {"duplicate"}
    assert database.rows == before


def test_title_dedup_preserves_word_boundaries_punctuation_and_case(import_batch):
    from test_wechat_pipeline import news

    database, run = import_batch
    titles = ["AB C", "A BC", "A BC!", "a BC", "ABC"]
    items = [news(title, f"https://example.test/{index}") for index, title in enumerate(titles)]
    result = run(items, items[0]["keyword"])
    assert [row["title"] for row in database.rows] == titles
    assert {row["status"] for row in result["rows"].values()} == {"inserted"}


def test_whitespace_title_dedup_keeps_main_keywords_separate(import_batch):
    from test_wechat_pipeline import news

    database, run = import_batch
    for keyword in ("江苏机关事务", "养老", "未来关键词"):
        item = news("孙中山  诞辰纪念活动", "https://example.test/shared", keyword)
        assert run([item], keyword)["rows"][item["link"]]["status"] == "inserted"
        item["title"] = "孙中山 诞辰纪念活动"
        assert run([item], keyword)["rows"][item["link"]]["status"] == "duplicate"
    assert [row["keyword"] for row in database.rows] == ["江苏机关事务", "养老", "未来关键词"]


def test_existing_whitespace_duplicates_are_preserved_and_exact_link_is_retained(import_batch):
    from test_wechat_pipeline import news

    database, run = import_batch
    database.rows.extend([
        dict(news("孙中山  诞辰纪念活动", "https://example.test/first"), id=1),
        dict(news("孙中山 诞辰纪念活动", "https://example.test/second"), id=2),
    ])
    before = copy.deepcopy(database.rows)
    incoming = news("孙中山\t诞辰纪念活动", "https://example.test/second")
    result = run([incoming], incoming["keyword"])
    assert result["rows"][incoming["link"]] == {"status": "duplicate", "stored_link": incoming["link"]}
    assert database.rows == before


if __name__ == "__main__":
    unittest.main()


def test_recovery_preview_apply_and_repeat(import_batch, monkeypatch, tmp_path):
    from test_wechat_pipeline import news, DAY
    from pathlib import Path

    db, _ = import_batch
    monkeypatch.chdir(tmp_path)
    topic = "政府基金"
    monkeypatch.setattr(write_to_mysql, "DEFAULT_KEYWORDS", [topic])
    pin = Mock()
    monkeypatch.setattr("batch_config.prepare_batch", pin)
    path = Path("output") / DAY / f"{DAY}_{topic}_scored.json"
    path.parent.mkdir(parents=True)
    old = dict(news("旧闻", "https://example.test/a", topic), score=4, score_status="ok")
    new = dict(news("新  闻", "https://example.test/b", topic), score=3, score_status="ok")
    db.rows.append(dict(old, score=1, short_summary="保留原文"))
    path.write_text(json.dumps([old, new, dict(news("新 闻", "https://example.test/c", topic), score=3, score_status="ok")]))
    assert write_to_mysql.recover_topic(DAY, topic)
    pin.assert_not_called()
    assert len(db.rows)==1 and not db.uncommitted
    for _ in range(2):
        assert write_to_mysql.recover_topic(DAY, topic, apply=True)
        assert [row["score"] for row in db.rows]==[1,3]
        assert db.rows[0]["short_summary"]=="保留原文"
    path.write_text(json.dumps([dict(old, keyword="养老")]))
    with pytest.raises(ValueError):
        write_to_mysql.recover_topic(DAY, topic, apply=True)
    with pytest.raises(ValueError):
        write_to_mysql.recover_topic(DAY, "江苏机关事务", apply=True)


def test_no_automatic_replay_when_regular_commit_ack_lost(import_batch, tmp_path):
    from test_wechat_pipeline import news
    db,_ = import_batch
    db.lose_commit_ack = True
    path = tmp_path / "sample.json"
    path.write_text(json.dumps([news("测试", "https://example.test/c", "养老")]))
    with pytest.raises(write_to_mysql.CommitUnconfirmed):
        write_to_mysql.import_scored_news_with_retry(path, "养老")
    assert len(db.rows)==1
