"""管理路由 — 关键词配置、模型配置、运行监控、重评（需认证）"""
import json
import os
import secrets
import sys
from pathlib import Path
from flask import render_template, request, redirect, url_for, flash, Blueprint, Response, session, abort
from flask_httpauth import HTTPBasicAuth
from werkzeug.security import check_password_hash, generate_password_hash
from config_manager import (read_keywords, edit_keywords, read_model_config,
                            protected_topics, changes_protected_rules)
from config_schema import ConfigError, ConfigConflict, differences
from batch_config import validate_date
from runtime_config import get_snapshot, get_store, child_environment
from run_manager import RunManager
from db_utils import get_connection, get_table_name
from news_business_type_utils import (
    count_secondary_label_uses,
    get_business_type_alias_records,
    get_business_type_dashboard,
    get_business_type_label_stats,
    load_business_type_aliases,
    merge_secondary_labels,
    table_has_business_types_column,
)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")
auth = HTTPBasicAuth()

def configured_users():
    username = os.getenv("ADMIN_USERNAME", "admin")
    password = os.getenv("ADMIN_PASSWORD", "")
    if not username.strip() or not password.strip() or password.strip() == "changeme":
        return {}
    return {username: generate_password_hash(password)}


users = configured_users()


@auth.verify_password
def verify_password(username, password):
    if username in users and check_password_hash(users.get(username), password):
        return username
    return None


@admin_bp.before_request
@auth.login_required
def login_required():
    # The production reverse proxy always adds these headers. With the
    # development password, allow scoring pages only on a direct loopback
    # connection (including a local SSH forward), never through the proxy.
    if (request.endpoint in {"admin.scoring", "admin.scoring_prompts", "admin.scoring_reviews"}
            and not users
            and (request.remote_addr not in ("127.0.0.1", "::1")
                 or any(h in request.headers for h in ("X-Real-IP", "X-Forwarded-For", "X-Forwarded-Proto")))):
        abort(403)
    # Authenticate before accepting or issuing a CSRF token. Protect new unsafe
    # admin endpoints by default instead of maintaining a path allowlist.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        expected = session.get("config_csrf", "")
        supplied = request.form.get("config_csrf", "")
        if not expected or not supplied.isascii() or not secrets.compare_digest(supplied, expected):
            abort(400, "表单已过期，请刷新页面后重新提交")
    session.setdefault("config_csrf", secrets.token_urlsafe(32))


@admin_bp.after_request
def prevent_admin_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


run_mgr = RunManager()


@admin_bp.route("/keywords", methods=["GET", "POST"])
def keywords():
    snapshot = get_snapshot()
    locked = protected_topics(snapshot.document)
    if request.method == "POST":
        try:
            main_kw = request.form.get("main_keyword", "").strip()
            old_kw = request.form.get("old_keyword")
            if request.form.get("config_version") != snapshot.token:
                raise ConfigConflict("配置已被其他操作修改，请刷新并比较差异后重新提交")
            if request.form.get("action") == "edit" and old_kw in locked and main_kw != old_kw:
                return "此专题已绑定评分规则，网页不能移动绑定。仍可编辑检索词。", 403
            terms = [term.strip() for term in request.form.get("search_keywords", "").split(",") if term.strip()]
            edit_keywords(request.form.get("action"), main_kw, terms,
                          request.form.get("config_version"), request.form.get("old_keyword"))
            flash("配置已保存为新版本；新任务使用新配置，已有批次保持原版本。", "success")
            return redirect(url_for("admin.keywords"))
        except ConfigError as exc:
            flash(str(exc), "danger")
            return render_template("admin/keywords.html", keywords=read_keywords(), config_version=snapshot.token,
                                   locked=locked), (409 if isinstance(exc, ConfigConflict) else 400)
    return render_template("admin/keywords.html", keywords=read_keywords(), config_version=snapshot.token,
                           locked=locked)


@admin_bp.route("/scoring")
def scoring():
    from run_manager import OUTPUT_DIR
    from scoring_quality.dashboard import dashboard
    from scoring_quality.sampling import yesterday
    import scoring_policy

    day = request.args.get("day", yesterday())
    snapshot = get_snapshot()
    topic = request.args.get("topic", "")
    if topic and topic not in snapshot.document["settings"]["SEARCH_KEYWORDS"]:
        abort(404)
    try:
        validate_date(day)
    except ConfigError:
        abort(400)
    data = dashboard(Path(OUTPUT_DIR), day, snapshot, get_store(), topic)
    return render_template("admin/scoring.html", policy=scoring_policy.RULE, **data)


@admin_bp.get("/scoring/prompts")
def scoring_prompts():
    from scoring_quality.trials import comparison_page
    from scoring_quality.dashboard import safe_link
    try:
        view = comparison_page(get_snapshot(), request.args.get("topic"))
    except KeyError:
        abort(404)
    return render_template("admin/scoring_prompts.html", safe_link=safe_link, **view)


@admin_bp.route("/scoring/reviews")
def scoring_reviews():
    from scoring_quality.review import comparison, load_day, review_path
    from scoring_quality.sampling import yesterday
    from scoring_quality.dashboard import safe_link

    store = get_store()
    directory = review_path(store, yesterday()).parent
    days = sorted({p.stem for p in directory.glob("????-??-??.*")
                   if p.suffix in {".json", ".waiting"}}, reverse=True)
    day = request.args.get("day", days[0] if days else yesterday())
    try:
        validate_date(day)
    except ConfigError:
        abort(400)
    state = load_day(store, day)
    pending = directory / (day + ".waiting")
    waiting = {}
    if not state:
        try:
            waiting = json.loads(pending.read_text(encoding="utf-8"))["waiting"]
        except FileNotFoundError:
            pass
    calls = [] if not state else [r for r in [*state["results"].values(),
                                            *(h["result"] for h in state["history"])] if r.get("called")]
    tokens = sum(r["tokens"] for r in calls) if all(type(r.get("tokens")) is int for r in calls) else None
    return render_template("admin/scoring_reviews.html", report=comparison(state) if state else {},
                           state=state, day=day, days=days, safe_link=safe_link, waiting=waiting,
                           calls=len(calls), tokens=tokens)


@admin_bp.route("/models")
def models():
    config = read_model_config()
    from config import (
        NEWS_SCORE_SYSTEM_MSG, NEWS_SCORE_PROMPT,
        NEWS_SCORE_SYSTEM_MSG_ELDER_CARE, NEWS_SCORE_SYSTEM_MSG_TOBACCO_SERVICE_BANK,
        NEWS_ITEM_SUMMARY_SYSTEM_PROMPT_500, NEWS_ITEM_SUMMARY_USER_PROMPT_500,
        NEWS_ITEM_SUMMARY_SYSTEM_PROMPT_500_GJJ_REGION, NEWS_ITEM_SUMMARY_USER_PROMPT_500_GJJ_REGION,
        NEWS_ITEM_SHORT_CONTENT_SYSTEM_PROMPT_GJJ_REGION, NEWS_ITEM_SHORT_CONTENT_USER_PROMPT_GJJ_REGION,
        NEWS_BUSINESS_TYPE_SYSTEM_PROMPT_GJJ, NEWS_BUSINESS_TYPE_USER_PROMPT_GJJ,
        NEWS_REGION_SYSTEM_PROMPT_GJJ, NEWS_REGION_USER_PROMPT_GJJ,
    )
    prompt_groups = [
        {
            "group": "新闻评分",
            "prompts": [
                {"name": "通用评分 System Prompt", "var": "NEWS_SCORE_SYSTEM_MSG", "content": NEWS_SCORE_SYSTEM_MSG},
                {"name": "养老专用评分 System Prompt", "var": "NEWS_SCORE_SYSTEM_MSG_ELDER_CARE", "content": NEWS_SCORE_SYSTEM_MSG_ELDER_CARE,
                 "note": "生效关键词: 养老"},
                {"name": "银行专用评分 System Prompt", "var": "NEWS_SCORE_SYSTEM_MSG_TOBACCO_SERVICE_BANK", "content": NEWS_SCORE_SYSTEM_MSG_TOBACCO_SERVICE_BANK,
                 "note": "生效关键词: 烟草服务银行"},
                {"name": "评分 User Prompt", "var": "NEWS_SCORE_PROMPT", "content": NEWS_SCORE_PROMPT},
            ],
        },
        {
            "group": "单条摘要（通用）",
            "prompts": [
                {"name": "摘要 System Prompt", "var": "NEWS_ITEM_SUMMARY_SYSTEM_PROMPT_500", "content": NEWS_ITEM_SUMMARY_SYSTEM_PROMPT_500},
                {"name": "摘要 User Prompt", "var": "NEWS_ITEM_SUMMARY_USER_PROMPT_500", "content": NEWS_ITEM_SUMMARY_USER_PROMPT_500},
            ],
        },
        {
            "group": "单条摘要（公积金 — 摘要+地域+业务类型一步完成）",
            "prompts": [
                {"name": "公积金摘要 System Prompt", "var": "NEWS_ITEM_SUMMARY_SYSTEM_PROMPT_500_GJJ_REGION", "content": NEWS_ITEM_SUMMARY_SYSTEM_PROMPT_500_GJJ_REGION,
                 "note": "news_item_summarizer 中调用"},
                {"name": "公积金摘要 User Prompt", "var": "NEWS_ITEM_SUMMARY_USER_PROMPT_500_GJJ_REGION", "content": NEWS_ITEM_SUMMARY_USER_PROMPT_500_GJJ_REGION},
            ],
        },
        {
            "group": "短正文标注（公积金 — 地域+业务类型一步完成）",
            "prompts": [
                {"name": "短正文标注 System Prompt", "var": "NEWS_ITEM_SHORT_CONTENT_SYSTEM_PROMPT_GJJ_REGION", "content": NEWS_ITEM_SHORT_CONTENT_SYSTEM_PROMPT_GJJ_REGION,
                 "note": "正文不超过 500 字时由 news_item_summarizer 调用，不生成摘要"},
                {"name": "短正文标注 User Prompt", "var": "NEWS_ITEM_SHORT_CONTENT_USER_PROMPT_GJJ_REGION", "content": NEWS_ITEM_SHORT_CONTENT_USER_PROMPT_GJJ_REGION},
            ],
        },
        {
            "group": "业务类型标注（公积金 — 历史补标）",
            "prompts": [
                {"name": "业务类型 System Prompt", "var": "NEWS_BUSINESS_TYPE_SYSTEM_PROMPT_GJJ", "content": NEWS_BUSINESS_TYPE_SYSTEM_PROMPT_GJJ,
                 "note": "news_business_type_analyzer 中调用"},
                {"name": "业务类型 User Prompt", "var": "NEWS_BUSINESS_TYPE_USER_PROMPT_GJJ", "content": NEWS_BUSINESS_TYPE_USER_PROMPT_GJJ},
            ],
        },
        {
            "group": "地域标注（公积金 — 补标已有记录）",
            "prompts": [
                {"name": "地域标注 System Prompt", "var": "NEWS_REGION_SYSTEM_PROMPT_GJJ", "content": NEWS_REGION_SYSTEM_PROMPT_GJJ,
                 "note": "news_region_analyzer 中调用"},
                {"name": "地域标注 User Prompt", "var": "NEWS_REGION_USER_PROMPT_GJJ", "content": NEWS_REGION_USER_PROMPT_GJJ},
            ],
        },
    ]
    snapshot = get_snapshot()
    document = snapshot.document
    shown = {item["var"] for group in prompt_groups for item in group["prompts"]}
    extra = [{"name": name, "var": name, "content": prompt["text"], "note": "归档" if prompt["status"] == "archived" else "现用"}
             for name, prompt in document["prompts"].items() if name not in shown]
    if extra:
        prompt_groups.append({"group": "其他及归档提示词（完整保留）", "prompts": extra})
    for group in prompt_groups:
        for item in group["prompts"]:
            bound = [key for key, prompt_id in document["keyword_prompt_ids"].items() if prompt_id == item["var"]]
            if bound:
                item["note"] = "绑定主关键词: " + "、".join(bound)
    return render_template("admin/models.html", config=config, prompt_groups=prompt_groups, config_version=snapshot.token)


@admin_bp.route("/config-history")
def config_history():
    snapshot = get_snapshot()
    selected = request.args.get("version")
    changes = None
    candidate = None
    if selected:
        candidate = get_store().read(selected)
        changes = differences(snapshot.document, candidate.document)
    return render_template("admin/config_history.html", current=snapshot.summary(),
                           history=get_store().history(at_version=snapshot.token), candidate=candidate.summary() if candidate else None,
                           changes=changes, protected=candidate and changes_protected_rules(
                               snapshot.document, candidate.document))


@admin_bp.route("/config-export")
def config_export():
    bundle = get_store().export(request.args.get("version") or get_snapshot().token)
    return Response(json.dumps(bundle, ensure_ascii=False, indent=2), mimetype="application/json",
                    headers={"Content-Disposition": 'attachment; filename="runtime-config.json"', "Cache-Control": "no-store"})


@admin_bp.route("/config-restore", methods=["POST"])
def config_restore():
    try:
        store = get_store()
        active = get_snapshot()
        if request.form.get("config_version") != active.token:
            raise ConfigConflict("配置已变更，请刷新后重新比较")
        candidate = store.read(request.form.get("version") or "")
        if changes_protected_rules(active.document, candidate.document):
            return "此版本会改变提示词或评分绑定，网页仅支持查看差异。", 403
        store.restore(candidate.token, active.token, request.form.get("note", "恢复历史配置"))
        flash("已恢复为一个新版本，原有历史完整保留。", "success")
        return redirect(url_for("admin.config_history"))
    except ConfigError as exc:
        return str(exc), (409 if isinstance(exc, ConfigConflict) else 400)



def _business_types_context(table, preview=None):
    context = {"table": table, "schema_ready": False, "stats": {}, "aliases": [], "preview": preview}
    conn = get_connection(dict_cursor=False)
    try:
        cursor = conn.cursor()
        context["schema_ready"] = table_has_business_types_column(cursor, table)
        if context["schema_ready"]:
            aliases = load_business_type_aliases(cursor, table)
            context["stats"] = get_business_type_label_stats(cursor, table, aliases)
            context["aliases"] = get_business_type_alias_records(cursor, table)
        cursor.close()
    except Exception as exc:
        context["schema_error"] = str(exc)
    finally:
        conn.close()
    return context


@admin_bp.route("/business-types", methods=["GET", "POST"])
def business_types():
    table = get_table_name()
    if request.method == "POST":
        action = request.form.get("action")
        level1 = request.form.get("level1", "").strip()
        try:
            retired_labels = json.loads(request.form.get("retired_labels", "[]"))
            if not isinstance(retired_labels, list):
                raise ValueError("待合并标签格式无效")
            target_label = request.form.get("target_new", "").strip() or request.form.get("target_existing", "").strip()
            if action == "preview_merge":
                conn = get_connection(dict_cursor=False)
                try:
                    cursor = conn.cursor()
                    aliases = load_business_type_aliases(cursor, table)
                    affected_count = count_secondary_label_uses(cursor, table, level1, retired_labels, aliases)
                    cursor.close()
                finally:
                    conn.close()
                preview = {
                    "level1": level1,
                    "retired_labels": retired_labels,
                    "target_label": target_label,
                    "affected_count": affected_count,
                }
                return render_template("admin/business_types.html", **_business_types_context(table, preview))
            if action == "confirm_merge":
                conn = get_connection(autocommit=False)
                try:
                    updated = merge_secondary_labels(conn, table, level1, retired_labels, target_label)
                finally:
                    conn.close()
                flash(f"合并完成，更新了 {updated} 条新闻记录", "success")
                return redirect(url_for("admin.business_types"))
        except (ValueError, json.JSONDecodeError) as exc:
            flash(str(exc), "danger")
        except Exception as exc:
            flash(f"业务类型操作失败：{exc}", "danger")
    return render_template("admin/business_types.html", **_business_types_context(table))


@admin_bp.route("/business-type-dashboard")
def business_type_dashboard():
    table = get_table_name()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    context = {
        "table": table,
        "date_from": date_from,
        "date_to": date_to,
        "schema_ready": False,
        "all_label_stats": {},
    }
    conn = get_connection(dict_cursor=False)
    try:
        cursor = conn.cursor()
        context["schema_ready"] = table_has_business_types_column(cursor, table)
        if context["schema_ready"]:
            aliases = load_business_type_aliases(cursor, table)
            context["dashboard"] = get_business_type_dashboard(cursor, table, date_from or None, date_to or None)
            context["all_label_stats"] = get_business_type_label_stats(cursor, table, aliases)
        cursor.close()
    except Exception as exc:
        context["schema_error"] = str(exc)
    finally:
        conn.close()
    return render_template("admin/business_type_dashboard.html", **context)


@admin_bp.route("/runs")
def runs():
    status = run_mgr.get_status()
    history = run_mgr.get_run_history(limit=30)

    # 统计最近几天无评分数量
    unscored_stats = []
    conn = get_connection(dict_cursor=True)
    try:
        cursor = conn.cursor()
        table = get_table_name()
        cursor.execute(
            f"SELECT fetchdate, COUNT(*) as cnt FROM {table} "
            "WHERE score IS NULL "
            "AND fetchdate >= DATE_SUB(CURDATE(), INTERVAL 7 DAY) "
            "GROUP BY fetchdate ORDER BY fetchdate DESC"
        )
        for row in cursor.fetchall():
            # 同时查该日总数
            cursor.execute(
                f"SELECT COUNT(*) as total FROM {table} WHERE fetchdate = %s",
                (row["fetchdate"],)
            )
            total = cursor.fetchone()["total"]
            unscored_stats.append({
                "date": row["fetchdate"],
                "unscored": row["cnt"],
                "total": total,
            })
        cursor.close()
    finally:
        conn.close()

    return render_template("admin/runs.html",
                           status=status, history=history,
                           unscored_stats=unscored_stats,
                           project_dir=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           python_path=sys.executable)


@admin_bp.route("/runs/start", methods=["POST"])
def start_run():
    date = request.form.get("date", "").strip()
    result = run_mgr.start_run(date=date if date else None)
    if "error" in result:
        return render_template("admin/runs.html", status=result, history=run_mgr.get_run_history())
    return redirect(url_for("admin.runs"))


@admin_bp.route("/runs/<date>/log")
def run_log(date):
    try:
        validate_date(date)
    except ConfigError:
        abort(404)
    log_lines = run_mgr.get_log(date)
    return render_template("admin/run_log.html", date=date, log_lines=log_lines)


@admin_bp.route("/runs/rescore", methods=["POST"])
def rescore():
    """重新评分：对指定日期无分/0分条目重评并更新数据库"""
    date = request.form.get("date", "").strip()
    if not date:
        return redirect(url_for("admin.runs"))

    try:
        validate_date(date)
    except ConfigError as exc:
        return str(exc), 400
    project = Path(__file__).resolve().parent.parent
    table = get_table_name()
    updated_total = 0
    errors = []
    try:
        snapshot, keywords = get_store().pin_batch(project / "output" / date, scored_only=True)
    except ConfigError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin.runs"))

    for kw in keywords:
        scored_path = str(project / "output" / date / f"{date}_{kw}_scored.json")
        if not os.path.exists(scored_path):
            continue

        # 调用 news_scorer.py --rescore
        import subprocess
        cmd = [sys.executable, "news_scorer.py", kw, date, "--rescore"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300, cwd=str(project), env=child_environment(snapshot))

        if result.returncode != 0:
            errors.append(f"{kw}: 评分失败")
            continue

        # 更新数据库中的分数
        try:
            conn = get_connection(autocommit=False)
            try:
                cursor = conn.cursor()
                import write_to_mysql
                write_to_mysql.conn = conn
                write_to_mysql.cursor = cursor
                write_to_mysql.TABLE_NAME = table
                updated = write_to_mysql.update_scores_from_json(scored_path, kw)
                updated_total += updated
            finally:
                cursor.close()
                conn.close()
        except Exception as e:
            errors.append(f"{kw}: 数据库更新失败 - {e}")

    msg = f"重评完成，更新了 {updated_total} 条记录"
    if errors:
        msg += f"，失败: {', '.join(errors)}"
    return render_template("admin/runs.html",
                           status=run_mgr.get_status(),
                           history=run_mgr.get_run_history(),
                           rescore_msg=msg)
