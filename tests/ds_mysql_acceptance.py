"""Run the real daily command with fixtures and a disposable MySQL 8.4 container.

Run explicitly with python -B tests/ds_mysql_acceptance.py (Docker required).
No database address, application secrets or existing output are taken from the host.
"""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

import pymysql

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from config_store import ConfigStore, read_document

DAY = "2026-08-14"
KEYWORDS = {"养老": ["养老服务"], "公积金": ["住房公积金"], "江苏机关事务": ["机关事务"],
            "未来新增专题": ["未来服务"]}
TABLE = "scored_news_test"


def docker(*args, env=None):
    return subprocess.check_output(["docker", *args], text=True, env=env).strip()


def rows(database):
    with pymysql.connect(**database, cursorclass=pymysql.cursors.DictCursor) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT keyword, search_keyword, title, link, source, sourceapi, "
                           "date, fetchdate, content, score, short_summary, region, business_types "
                           "FROM scored_news_test ORDER BY keyword, link")
            return cursor.fetchall()


def exercise(folder, mode, database):
    print("Testing", mode, flush=True)
    folder.mkdir()
    for script in ROOT.glob("*.py"):
        (folder / script.name).symlink_to(script)
    shutil.copyfile(ROOT / "tests/ds_external_fixtures.py", folder / "sitecustomize.py")
    # A fresh schema and a historical low score on the very same URL.
    definition = (ROOT / "README.md").read_text().split("CREATE TABLE IF NOT EXISTS `scored_news`", 1)[1]
    schema = definition.split(";", 1)[0]
    with pymysql.connect(**database, autocommit=True) as db:
        with db.cursor() as cursor:
            cursor.execute("CREATE TABLE scored_news_test " + schema)
            cursor.execute("INSERT INTO scored_news_test (keyword, link, title, fetchdate, score) "
                           "VALUES ('养老','https://media.example/history/养老服务','历史链接养老服务','2026-08-13',2)")
    config = read_document(ROOT / "config_defaults.json")
    config["settings"]["SEARCH_KEYWORDS"] = KEYWORDS
    store = ConfigStore(folder.parent / (mode + ".sqlite3"))
    store.initialize(config, {"kind": "integration-test"})
    env = dict(PATH=os.environ["PATH"], HOME=str(folder), PYTHONPATH=os.pathsep.join([str(folder), str(ROOT)]),
               PYTHONDONTWRITEBYTECODE="1", FIXED_DAY=DAY, FIXED_MODE=mode,
               MYSQL_HOST="127.0.0.1", MYSQL_PORT=str(database["port"]), MYSQL_USER=database["user"],
               MYSQL_PASSWORD=database["password"], MYSQL_DB=database["database"], MYSQL_TABLE=TABLE,
               ENABLE_DEEPSEEK_SEARCH="0" if mode == "off" else "1", DEEPSEEK_SEARCH_API_KEY="fixture",
               SERP_CONFIG_STORE=str(store.path), SERPAPI_KEY="fixture", GNEWS_API_KEY="fixture",
               LLM_BASE_URL="https://model.invalid/v1", LLM_API_KEY="fixture",
               LLM_SCORING_MODEL="fixture-score", LLM_ITEM_SUMMARIZER_MODEL="fixture-summary",
               LLM_REGION_MODEL="fixture-region", AUTO_MIGRATE_DEDUP_INDEX="0",
               ENABLE_ITEM_SUMMARIZER="1", ENABLE_GOVERNMENT_WECHAT="0", ENABLE_TOBACCO_CRAWLER="0")

    def run(*args, expect_success=True):
        result = subprocess.run([sys.executable, "-B", *args], cwd=folder, env=env, timeout=160,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if (result.returncode == 0) != expect_success or "Error in sitecustomize" in result.stdout:
            raise AssertionError(result.stdout[-4000:])
        assert (folder / "fixtures_active").exists()
        return result.stdout

    run("news_business_type_schema.py", "--table", TABLE)
    run("main.py", DAY)
    stored = rows(database)
    current = [r for r in stored if str(r["fetchdate"]) == DAY]
    previous = [r for r in stored if str(r["fetchdate"]) != DAY]
    assert len(previous) == 1 and previous[0]["score"] == 2
    original = [r for r in current if r["sourceapi"] == "serp_googlenews"]
    added = [r for r in current if r["sourceapi"] == "deepseek_search"]
    assert len(current) == len(original) + len(added)
    assert len(original) == len(KEYWORDS) and all(r["score"] == 4 and r["short_summary"] for r in original)
    batch = folder / "output" / DAY
    records = [json.loads(p.read_text()) for p in (batch / "diagnostics/deepseek_search").glob("*.json")]
    if mode == "off":
        assert not records and not (folder / "searches.txt").exists()
    else:
        assert len(records) == len(KEYWORDS)
        assert all(r["status"] == ("failed" if mode == "failure" else "ok") for r in records)
    if mode == "normal":
        assert len(added) == 4 * len(KEYWORDS) - 1, [(r["keyword"], r["title"]) for r in added]
        assert all(any(len(hit["title"]) > 255 for hit in rec["results"]) for rec in records)
        for r in added:
            assert r["date"] == DAY and r["search_keyword"] in KEYWORDS[r["keyword"]]
            assert r["source"] == "新媒体" and r["content"] and r["title"]
            if "/long/" in r["link"]:
                assert len(r["title"]) == 255 and r["title"].endswith("…")
                assert r["score"] == 4 and len(r["content"]) > 500 and 0 < len(r["short_summary"]) < 500
            elif "/fallback/" in r["link"]:
                assert r["score"] == 3 and r["short_summary"] == r["content"]
            elif "/low/" in r["link"]:
                assert r["score"] == 1 and not r["short_summary"]
            else:
                assert "/history/" in r["link"] and r["score"] == 4
            if r["keyword"] == "公积金" and r["score"] >= 3:
                assert r["region"] == "南京" and json.loads(r["business_types"])[0]["level1"] == "贷款"
        for topic in KEYWORDS:
            scored = json.loads((batch / f"{DAY}_{topic}_scored.json").read_text())
            assert len(scored) == len({r["link"] for r in scored}) == 5
            prompt = config["keyword_prompt_ids"].get(topic, "NEWS_SCORE_SYSTEM_MSG")
            assert all(r["score_evidence"]["prompt_id"] == prompt for r in scored)
            assert all("/old/" not in r["link"] for r in scored)
            assert any("/history/" in r["link"] and r["score"] == 4 for r in scored)
            assert any("/fallback/" in r["link"] and r["publication_check"]["reason"] == "search_date_fallback"
                       for r in scored)
        run("main.py", DAY)
        assert stored == rows(database), "Repeating the same date changed the database"
    else:
        assert not added
    if mode != "off":
        assert sorted((folder / "searches.txt").read_text().splitlines()) == sorted(x[0] for x in KEYWORDS.values())
    with pymysql.connect(**database, autocommit=True) as db:
        with db.cursor() as cursor:
            cursor.execute(f"RENAME TABLE scored_news_test TO result_{mode}")
    if mode == "normal":
        # Removing the destination from the test schema must not look like a successful import.
        log = run("write_to_mysql.py", "--date", DAY, "--keyword", "养老", expect_success=False)
        assert "1146" in log or "doesn't exist" in log, log[-1200:]
        print("PASS: missing destination table reported as a failed write", flush=True)
    print(f"{mode} original={len(original)} DS={len(added)} summaries={sum(bool(x['short_summary']) for x in current)}", flush=True)
    return original


def main():
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    if not docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}").startswith("unix://") or os.getenv("DOCKER_HOST"):
        raise RuntimeError("Use a local Docker context only")
    password = secrets.token_hex(20)
    cid = docker("run", "--rm", "--detach", "--publish", "127.0.0.1::3306", "--tmpfs", "/var/lib/mysql",
                 "-e", "MYSQL_RANDOM_ROOT_PASSWORD=1", "-e", "MYSQL_DATABASE=ds_acceptance",
                 "-e", "MYSQL_USER=fixture", "-e", "MYSQL_PASSWORD", "mysql:8.4",
                 "--mysql-native-password=ON", "--authentication-policy=mysql_native_password",
                 env=dict(os.environ, MYSQL_PASSWORD=password))
    try:
        port = int(docker("port", cid, "3306/tcp").split(":")[-1])
        database = dict(host="127.0.0.1", port=port, user="fixture", password=password,
                        database="ds_acceptance", charset="utf8mb4", connect_timeout=2, read_timeout=5)
        for cycle in range(60):
            try:
                pymysql.connect(**database).close()
                break
            except pymysql.OperationalError:
                if cycle == 59:
                    raise
                time.sleep(1)
        with tempfile.TemporaryDirectory(prefix="ds-acceptance-") as tmp:
            originals = [exercise(Path(tmp) / mode, mode, database) for mode in ("off", "normal", "failure")]
            assert originals[0] == originals[1] == originals[2]
            print("PASS: original records match across all scenarios, replay is idempotent.")
    finally:
        docker("stop", cid)


if __name__ == "__main__":
    main()
