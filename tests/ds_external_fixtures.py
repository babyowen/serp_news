"""Imported as sitecustomize only by the isolated MySQL acceptance subprocesses."""
import json
import os
from pathlib import Path
import socket
import sys
from types import SimpleNamespace

import dotenv
import requests

# Deny everything except this test's ephemeral loopback MySQL port.
connect = socket.socket.connect
resolve = socket.getaddrinfo


def local_only(sock, address):
    if address != ("127.0.0.1", int(os.environ["MYSQL_PORT"])):
        raise AssertionError("Unexpected network request")
    return connect(sock, address)


def names(host, port, *args, **kwargs):
    if host == "media.example":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]
    if host != "127.0.0.1":
        raise AssertionError("Unexpected DNS request")
    return resolve(host, port, *args, **kwargs)


socket.socket.connect = local_only
socket.getaddrinfo = names
dotenv.load_dotenv = lambda *a, **k: False
dotenv.dotenv_values = lambda *a, **k: {}

DAY = os.environ["FIXED_DAY"]
SITE = "https://media.example/"


def reply(data):
    response = requests.Response()
    response.status_code = 200
    response._content = (data if isinstance(data, str) else json.dumps(data)).encode()
    return response


def get(url, **kwargs):
    if url.startswith("https://serpapi.com/"):
        p = kwargs["params"]
        if p["engine"] == "google" and not p.get("start"):
            return reply({"news_results": [dict(title="原渠道发布" + p["q"], source="日报",
                                                date=DAY, link=SITE + "base/" + p["q"])]})
        return reply({})
    assert url.startswith(SITE)
    # One page has no publication date. A separate page explicitly predates the batch.
    stamp = "2026-08-10" if "/old/" in url else DAY
    meta = "" if "/fallback/" in url else f'<meta name="pubdate" content="{stamp}">'
    text = "南京市正式发布住房公积金贷款新规，自今日起上调首套房公积金贷款额度，市民可以通过服务中心办理贷款业务。"
    body = "".join(f"<p>第{i}项措施，{text}</p>" for i in range(12 if "/long/" in url else 4))
    return reply(f"<html><head>{meta}</head><body><article>{body}</article></body></html>")


def post(url, **kwargs):
    assert url == "https://api.deepseek.com/v1/tools/search"
    term = kwargs["json"]["query"].split(" after:")[0]
    with Path("searches.txt").open("a") as f:
        print(term, file=f)
    if os.environ["FIXED_MODE"] == "failure":
        raise requests.Timeout()
    def hit(path, title):
        return dict(title=title, url=SITE + path + "/" + term, site_name="新媒体", date=DAY)
    return reply({"results": [
        hit("base", "同链接换标题" + term), hit("long", "独立报道" + term + "正文标题" * 70),
        hit("fallback", "第三分稿" + term), hit("old", "过期新闻" + term),
        hit("low", "低分稿" + term), hit("history", "历史链接" + term),
    ]})


requests.get = get
requests.post = post


def complete(self, *, messages, model, **kw):
    if model == "fixture-score":
        content = messages[-1]["content"]
        value = "3" if "第三分稿" in content else "1" if "低分稿" in content else "4"
    elif model == "fixture-region":
        value = json.dumps(dict(short_summary="南京住房公积金贷款额度调整。", region="南京",
                                business_types=[dict(level1="贷款", level2="贷款额度调整")]))
    else:
        assert model == "fixture-summary"
        value = "南京市发布贷款新规。"
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=value))])


if Path(sys.argv[0]).name in {"news_scorer.py", "news_item_summarizer.py"}:
    from openai.resources.chat.completions import Completions
    Completions.create = complete
Path("fixtures_active").touch()
