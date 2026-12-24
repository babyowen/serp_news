"""Conservative local rejection of known non-article text; no length-only gate."""
import hashlib
import re

VERSION = 3

# Complete static templates, SHA-256 over the entire whitespace-free text.
# Do not match fragments: even one extra sentence can be the actual news.
_STATIC_PAGES = {
    # Shanghai exchange XBRL notice, HK quotes disclaimer, Shanghai Securities News footer
    "be5e530df76402806a7c8c1d709abef5fc3ef6a254cb0a5038ee15b51ce9a8c4": "disclaimer_only",
    "fbedc3449500e9247f781059f9a06b4f4a9bf6648ca3987862f2613fb5d3ee0e": "disclaimer_only",
    "dbbe55b5afc2c1eec99ab75ea6cae2ead0b86d9fa5e240648e589147430e53ee": "disclaimer_only",
    # Cloudflare block, procurement login, maintenance screen, Anhui channel menu
    "1d328921ecd828fe7e340fbaaa2764d8677d0c40d2d79161d7c0381f76e01188": "access_challenge",
    "72a356cfc4df1ad721300c67acf5a5a6b4f8a32e8b7ebce1167a72e0e09c8580": "access_challenge",
    "ec71a17e36143831270e02863a4c996f2ee4ce0196ce08acb4fca269457a0e28": "error_page",
    "380cd8dfe740c5709f4cdebea65962c61ae6cdcbeea423d5d7e7829b1bd35c28": "navigation_only",
}

_STAMP = r"\d{4}-\d{2}-\d{2}\d{2}:\d{2}:\d{2}"
_FUTU = ("以上内容仅用作资讯或教育之目的，不构成与富途相关的任何投资建议。"
         "富途竭力但不能保证上述全部内容的真实性、准确性和原创性。")


def _template_only(flat, title):
    if re.fullmatch(rf"(?:{_STAMP})+", flat):
        return "timestamps_only"
    if len(flat) > 900:
        return None
    known = _STATIC_PAGES.get(hashlib.sha256(flat.encode("utf-8")).hexdigest())
    if known:
        return known
    if flat in {_FUTU, "免责声明：" + _FUTU}:
        return "disclaimer_only"
    if re.fullmatch(
        r"RestrictedAccess(?:Thesecuritypolicyofthiswebsitehasblockedyoufromfurtheraccess\."
        r"ContactthesiteownerandprovidetheRequestIDshownonthispage\."
        rf"RequestID:\w+RequestTime:{_STAMP}UTC[+-]\d{{1,2}}"
        r"Ifyouaretheownerofthiswebsite:RefertotheEdgeOneWebSecurityAnalytics"
        r"documentationforfurtherinstructions\.ProtectedbyTencentCloudEdgeOne)?"
        r"|Thecurrentaccessissuspectedofbeinganattackandhasbeenblockedbythewebsiteadministrator\.",
        flat, re.I,
    ):
        return "access_challenge"
    if re.fullmatch(
        r"(?:关注推荐北京视频财经科技热点国际更多军事体育娱乐历史美食直播旅游懂车帝搜索消息发布登录)?"
        r"(?:抱歉，)?你访问的内容不存在(?:\d+秒后将自动跳转至今日头条首页返回首页登录后内容更精彩)?"
        r"|404(?:您访问的页面不存在或已被移除链接可能已过期，或内容ID有误返回首页\|财1线\|专题)?"
        r"|We'resorrybut[\w.-]{1,48}doesn'tworkproperlywithoutJavaScriptenabled\.Pleaseenableittocontinue\.",
        flat, re.I,
    ):
        return "error_page"
    if re.fullmatch(r"[（(]?(?:信息|文字|图片)?来源[：:][\w·]{1,30}(?:网|报|社|台|网站|局|厅|处|中心)[）)]?", flat):
        return "credits_only"
    if title:
        heading = re.escape("".join(title.split()))
        if re.fullmatch(heading + r"发布日期：\d{4}-\d\d-\d\d\d\d:\d\d信息来源：[\w·]{1,32}"
                        r"阅读量：\d*字号：\[大\]\[中\]\[小\]", flat):
            return "headline_only"
        # Government disclosure page with a search menu, metadata and no article.
        if re.fullmatch(
            r"(?P<agency>[\w·]{2,40})无障碍长者助手我的收藏收藏政府信息公开规章库高级搜索"
            r"(?:搜索位置标题全文排序方式按时间按相关度|搜索位置标题全文|文件状态不限现行有效已失效"
            r"|高级搜索收起搜索以下关键词){1,8}搜索(?P=agency)政府信息公开规章下载文字版下载图片版"
            r"索引号：[\w/-]+分类：发布机构：(?P=agency)成文日期：[\d-]+名称：" + heading
            + r"文号：发布日期：[\d-]+主题词：【打印】【字体：大中小】分享到：" + heading
            + r"发布日期：[\d-]+浏览次数：[-\d]*", flat,
        ):
            return "navigation_only"
    return None


def shell_reason(text, title=""):
    """Only reject identifiable shells. A short official decision is still news."""
    if not text or len(text) > 12000:
        return None
    flat = re.sub(r"\s+", "", text)
    reason = _template_only(flat, title)
    if reason:
        return reason
    if len(flat) <= 600:
        if flat.startswith((
            "环境异常当前环境异常，完成验证后即可继续访问。去验证",
            "火山引擎正在进行安全检测...为保障您的访问安全，系统正在检测当前网络环境",
            "ThispageisunavailableWecan'tgiveyouaccesstothispagerightnow.",
        )) or re.match(
            r"^(?:(?:AccessVerification)?Forbetterexperience,pleaseslidetocompletetheverificationprocessbeforeaccessing"
            r"|YourIPaddresswasblockedduetoasuspectedattack)", flat, re.I
        ):
            return "access_challenge"
        if flat.startswith("对不起，此内容已失效") and "{{detailsSource}}" in flat:
            return "expired_template"
        if title and re.fullmatch(
            re.escape(re.sub(r"\s+", "", title))
            + r"\d{4}年\d{1,2}月\d{1,2}日\d{1,2}:\d{2}来源[：:].{1,32}小中大", flat
        ):
            return "headline_only"
        if re.fullmatch(
            r"(?:文字|图文|图片)?来源[：:][\w·、]{1,40}(?:(?:编审|编辑|审核|责编|校对)[：:][\w·、]{1,30})+",
            flat,
        ):
            return "credits_only"
    if "下载客户端" in flat:
        rest, stamps = re.subn(r"\d{4}-\d\d-\d\d\d\d:\d\d:\d\d", "", flat)
        if stamps >= 2 and re.fullmatch(r"[\w·]{0,16}客户端下载iOS&Android扫码下载客户端", rest, re.I):
            return "download_only"
    if (re.search(r"(?:收跌|收涨|涨幅|跌幅).{0,22}主力净流[入出]", title or "")
            and all(word in text for word in ("成交额", "换手率", "异动分析", "总市值"))):
        return "market_snapshot"
    return None


def body_rejection_reason(text, title=""):
    if not isinstance(text, str) or not text.strip():
        return None  # Empty content retains its existing, distinct status.
    compact = re.sub(r"\s+", " ", text).strip()
    shell = shell_reason(text, title)
    if shell:
        return shell
    if re.fullmatch(r"Was this page helpful\? Yes No Thank you for your feedback!", compact, re.I):
        return "feedback_only"
    if re.match(r"^(?:Operations too frequent\.|Page not found[, .]|Access denied[.\s]|ERROR: ACCESS DENIED|Verify you are human|您访问的页面不存在|页面不存在)", compact, re.I):
        return "error_page"
    # Require an explicit reader-access barrier, not a passing mention of subscriptions.
    if (re.search(r"(?:この記事は(?:有料|会員限定)|本文は会員限定)", compact)
            and re.search(r"(?:残り\s*\d+\s*文字|全文\s*\d+\s*文字)", compact)):
        return "paywall_excerpt"
    if re.search(r"(?:剩余|剩餘)\s*\d+\s*字", compact) and re.search(r"(?:订阅|訂閱|会员|會員).{0,12}(?:阅读全文|閱讀全文|解锁|解鎖)", compact):
        return "paywall_excerpt"
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    navigation = {"首页", "新闻", "财经", "体育", "娱乐", "汽车", "科技", "登录", "注册", "关于我们", "联系我们", "返回首页"}
    if len(lines) >= 3 and all(x in navigation for x in lines):
        return "navigation_only"
    if len(compact) > 50 and re.sub(r"\s+", "", compact) == re.sub(r"\s+", "", title or ""):
        return "headline_only"
    return None


def quality_status(reason):
    return "incomplete" if reason == "paywall_excerpt" else "invalid"


def annotate_content_quality(row):
    reason = body_rejection_reason(row.get("content"), row.get("title"))
    if reason:
        row["content_quality"] = {"version": VERSION, "status": quality_status(reason), "reason": reason}
    else:
        row.pop("content_quality", None)


def content_skipped(row):
    reason = body_rejection_reason(row.get("content"), row.get("title"))
    return bool(reason and row.get("score") is None
                and row.get("score_status") == quality_status(reason) + "_content"
                and row.get("score_error") == reason)
