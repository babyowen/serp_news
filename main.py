import subprocess
import sys
import datetime
import os
import json
import argparse
import shlex
import concurrent.futures
from contextlib import ExitStack
from contextvars import copy_context
from news_dates import reference_time
from config import DEFAULT_KEYWORDS, SEARCH_KEYWORDS
from runtime_config import value
from batch_config import prepare_batch
from topic_config import TOPIC
from jfdaily_news_content import is_jfdaily_news_url
from msn_news_content import is_msn_news_url
from tencent_news_content import is_tencent_news_url, usable_article_text
from government_affairs_scoring import scored_file_complete
from error_handler import (
    setup_global_exception_handler,
    safe_subprocess_run,
    subprocess_lock_fds,
    with_error_handling,
    log_script_start,
    log_script_complete,
    ErrorHandler
)

STATUS_FILE = os.path.join("output", "run_status.json")

def _update_step(step_name, step_status):
    """更新 run_status.json 中某个步骤的状态"""
    try:
        if os.path.exists(STATUS_FILE):
            with open(STATUS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "steps" in data and step_name in data["steps"]:
                data["steps"][step_name]["status"] = step_status
                with open(STATUS_FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

def _finish_run():
    """标记运行完成"""
    try:
        if os.path.exists(STATUS_FILE):
            with open(STATUS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            data["status"] = "finished"
            with open(STATUS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

# 设置全局异常处理器
setup_global_exception_handler()

def run_step(cmd, step_name, script_name=None, desc=None, keyword=None):
    """安全运行步骤，使用新的错误处理机制"""
    _update_step(step_name, "running")
    try:
        result = safe_subprocess_run(cmd, step_name, keyword=keyword, check=True)
        _update_step(step_name, "success")
        return result
    except Exception as e:
        _update_step(step_name, "failed")
        raise

def all_news_has_content(json_path):
    """检查正文缓存；腾讯、MSN 和上观的标题/模板仍需进入修复阶段。"""
    if not os.path.exists(json_path):
        return False
    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            news_list = json.load(f)
        if not isinstance(news_list, list) or not news_list:
            return False
        from news_freshness import check_current
        if any(not check_current(item) for item in news_list):
            return False
        return all(usable_article_text(item.get('content'), item.get('title'))
                   if is_tencent_news_url(item.get('link')) or is_msn_news_url(item.get('link')) or is_jfdaily_news_url(item.get('link'))
                   else bool(str(item.get('content') or '').strip())
                   for item in news_list)
    except Exception as e:
        error_handler = ErrorHandler()
        error_handler.log_error(
            error_type="FILE_READ_ERROR",
            error_msg=f"检查content时读取失败: {json_path}, 错误: {e}",
            script_name="main.py",
            context={"file_path": json_path, "function": "all_news_has_content"}
        )
        print(f"[WARN] 检查content时读取失败: {json_path}, 错误: {e}")
        return False

def _run_log_path():
    return os.environ.get("RUN_LOG_PATH", os.path.join("output", "run_log.txt"))

def write_skip_log(keyword, reason, file_path):
    """记录跳过信息到日志"""
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_path = _run_log_path()
    skip_log = f"[{now}] [SKIP] {keyword}: {reason}\n"
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(skip_log)
    except Exception:
        pass

@with_error_handling("main.py", "新闻采集阶段")
def execute_news_fetching(date, main_kw, *, collect_wechat=None):
    """执行新闻采集阶段"""
    if main_kw == TOPIC:
        from government_affairs_pipeline import collect
        def run_search(term, output):
            cmd = shlex.join([sys.executable, "fetch_and_filter.py", term, date, "--main_keyword", TOPIC, "--search_keyword", term, "--output", output])
            return safe_subprocess_run(cmd, f"采集新闻-{term}", keyword=term, check=False)
        if collect_wechat is not None:
            return collect(date, SEARCH_KEYWORDS[main_kw], run_search, collect_wechat=collect_wechat)
        return collect(date, SEARCH_KEYWORDS[main_kw], run_search)
    merged_file = f"output/{date}/{date}_{main_kw}.json"
    if os.path.exists(merged_file):
        print(f"[INFO] {merged_file} 已存在，跳过 {main_kw}")
        write_skip_log(main_kw, "已存在，新闻列表已抓取", merged_file)
        return True
    
    print(f"[INFO] [步骤1] 抓取API: {main_kw}")
    all_news = []
    completed_terms = 0
    
    for search_kw in SEARCH_KEYWORDS[main_kw]:
        # 调用采集脚本，采集结果临时存储
        tmp_file = f"output/{date}/tmp_{date}_{main_kw}_{search_kw}.json"
        cmd = shlex.join([sys.executable, "fetch_and_filter.py", search_kw, date, "--main_keyword", main_kw, "--output", tmp_file])
        
        # 使用安全的subprocess调用
        success = safe_subprocess_run(
            cmd, 
            f"采集新闻-{search_kw}", 
            keyword=search_kw,
            check=False  # 不直接抛异常，让程序继续
        )
        
        if not success:
            print(f"[WARN] 采集 {search_kw} 失败，跳过此搜索关键词")
            continue
        
        # 读取采集结果，添加 search_keyword 字段
        if os.path.exists(tmp_file):
            try:
                with open(tmp_file, 'r', encoding='utf-8') as f:
                    news_list = json.load(f)
                for item in news_list:
                    item['search_keyword'] = search_kw
                    item['main_keyword'] = main_kw
                    item['keyword'] = main_kw  # 确保keyword字段为主关键词
                all_news.extend(news_list)
                completed_terms += 1
            except Exception as e:
                error_handler = ErrorHandler()
                error_handler.log_error(
                    error_type="JSON_READ_ERROR",
                    error_msg=f"读取临时采集文件失败: {tmp_file}, 错误: {e}",
                    script_name="main.py",
                    keyword=main_kw,
                    context={"file_path": tmp_file, "search_keyword": search_kw}
                )
                print(f"[WARN] 读取临时采集文件失败: {tmp_file}, 错误: {e}")
            finally:
                # 清理临时文件
                try:
                    if os.path.exists(tmp_file):
                        os.remove(tmp_file)
                except Exception as e:
                    print(f"[WARN] 删除临时文件失败: {tmp_file}, 错误: {e}")
    
    # 合并去重（按 title+link）
    unique = {}
    for item in sorted(all_news, key=lambda row: row.get("sourceapi") == "deepseek_search"):
        key = (item.get('title', '').strip(), item.get('link', '').strip())
        if key not in unique:
            unique[key] = item
    deduped_news = list(unique.values())
    
    # 保存合并结果
    try:
        os.makedirs(f"output/{date}", exist_ok=True)
        with open(merged_file, 'w', encoding='utf-8') as f:
            json.dump(deduped_news, f, ensure_ascii=False, indent=2)
        with open(_run_log_path(), "a", encoding="utf-8") as log:
            log.write("[TOPIC_FETCH] " + json.dumps(dict(
                topic=main_kw, collected=len(deduped_news),
                terms=len(SEARCH_KEYWORDS[main_kw]), completed=completed_terms,
            ), ensure_ascii=False) + "\n")
        print(f"[INFO] 合并去重后已保存: {merged_file}，数量：{len(deduped_news)}")
        return True
    except Exception as e:
        error_handler = ErrorHandler()
        error_handler.log_error(
            error_type="FILE_WRITE_ERROR",
            error_msg=f"保存合并文件失败: {merged_file}, 错误: {e}",
            script_name="main.py",
            keyword=main_kw,
            context={"file_path": merged_file, "news_count": len(deduped_news)}
        )
        print(f"[ERROR] 保存合并文件失败: {merged_file}, 错误: {e}")
        return False

@with_error_handling("main.py", "正文抓取阶段")
def execute_content_fetching(date, kw):
    """执行正文抓取阶段"""
    kw = kw.strip()
    merged_file = f"output/{date}/{date}_{kw}.json"
    
    if not os.path.exists(merged_file):
        print(f"[WARN] {merged_file} 不存在，无法抓正文，跳过 {kw}")
        write_skip_log(kw, "新闻列表文件不存在，无法抓正文", merged_file)
        return False
    
    if all_news_has_content(merged_file):
        print(f"[INFO] {merged_file} 所有新闻正文已抓取，跳过 {kw}")
        write_skip_log(kw, "所有新闻正文已抓取", merged_file)
        return True
    
    print(f"[INFO] [步骤2] 抓正文: {kw}")
    cmd = shlex.join([sys.executable, "fetch_content.py", kw, date])
    
    return safe_subprocess_run(cmd, f"抓取正文-{kw}", keyword=kw, check=False)

@with_error_handling("main.py", "AI评分阶段")
def execute_scoring(date, kw, *, incremental=False):
    """执行AI评分阶段"""
    kw = kw.strip()
    merged_file = f"output/{date}/{date}_{kw}.json"
    scored_file = f"output/{date}/{date}_{kw}_scored.json"
    
    if not os.path.exists(merged_file):
        print(f"[WARN] {merged_file} 不存在，无法评分，跳过 {kw}")
        write_skip_log(kw, "新闻列表文件不存在，无法评分", merged_file)
        return False
    
    if incremental:
        cmd = shlex.join([sys.executable, "news_scorer.py", kw, date, "--incremental"])
        return safe_subprocess_run(cmd, f"AI评分-{kw}", keyword=kw, check=False, retries=1)

    if os.path.exists(scored_file) and not scored_file_complete(scored_file, kw):
        print(f"[ERROR] {kw} 已有评分包含失败项，请显式 --rescore 后再续跑")
        return False
    if os.path.exists(scored_file):
        print(f"[INFO] {scored_file} 已存在，跳过 {kw}")
        write_skip_log(kw, "已存在，已完成打分", scored_file)
        return True
    
    print(f"[INFO] [步骤3] 评分: {kw}")
    cmd = shlex.join([sys.executable, "news_scorer.py", kw, date])
    
    return safe_subprocess_run(cmd, f"AI评分-{kw}", keyword=kw, check=False)

@with_error_handling("main.py", "AI评分并发处理")
def execute_scoring_concurrent(date, keywords, max_workers=3):
    """并发执行AI评分阶段"""
    print(f"[INFO] 开始并发AI评分，最大并发数: {max_workers}")
    
    # 记录开始时间
    start_time = datetime.datetime.now()
    
    # 使用ThreadPoolExecutor进行并发处理
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # 提交所有任务
        future_to_keyword = {
            executor.submit(copy_context().run, execute_scoring, date, kw): kw
            for kw in keywords
        }
        
        # 收集结果
        for future in concurrent.futures.as_completed(future_to_keyword):
            kw = future_to_keyword[future]
            try:
                result = future.result()
                results[kw] = result
                status = "成功" if result else "失败"
                print(f"[INFO] [{kw}] 评分完成: {status}")
            except Exception as e:
                print(f"[ERROR] [{kw}] 评分异常: {str(e)}")
                results[kw] = False
                
                # 记录错误
                error_handler = ErrorHandler()
                error_handler.log_error(
                    error_type="CONCURRENT_SCORING_ERROR",
                    error_msg=f"并发评分时发生异常: {str(e)}",
                    script_name="main.py",
                    keyword=kw,
                    context={"date": date, "stage": "concurrent_scoring"}
                )
    
    # 计算统计信息
    end_time = datetime.datetime.now()
    duration = end_time - start_time
    
    success_count = sum(1 for result in results.values() if result)
    fail_count = len(results) - success_count
    
    print(f"[INFO] 并发AI评分完成，耗时: {duration.total_seconds():.1f}秒")
    print(f"[INFO] 成功: {success_count}，失败: {fail_count}")
    
    # 记录详细结果到日志
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_path = _run_log_path()

    results_summary = ", ".join(f"{kw}={'成功' if r else '失败'}" for kw, r in results.items())
    concurrent_log = f"[{now}] 并发AI评分完成: 成功{success_count}, 失败{fail_count}, 耗时{duration.total_seconds():.0f}秒\n"

    with open(log_path, "a", encoding="utf-8") as f:
        f.write(concurrent_log)
    
    return success_count, fail_count

def get_active_keywords(keyword=None):
    """返回本次流水线处理的主关键词，并校验单关键词参数。"""
    keywords = value("SEARCH_KEYWORDS")
    if keyword is None:
        return list(keywords)
    if keyword not in keywords:
        raise ValueError(f"未知主关键词: {keyword}")
    return [keyword]


@with_error_handling("main.py", "main")
def main(date=None, keyword=None, adopt_existing_config=False, config_revision=None):
    """主函数，控制整个新闻处理流程"""
    global DEFAULT_KEYWORDS, SEARCH_KEYWORDS
    # 记录脚本开始执行
    script_args = [arg for arg in (date, "--keyword" if keyword else None, keyword) if arg]
    log_script_start("main.py", script_args)

    main_success = True
    active_keywords = None
    run = collection = error = None
    resources = ExitStack()
    try:
        # 如果未指定日期，自动赋值为昨天日期
        if not date:
            date = (reference_time().date() - datetime.timedelta(days=1)).isoformat()
        snapshot, active_keywords = prepare_batch(date, keyword, adopt_existing_config, config_revision)
        SEARCH_KEYWORDS = snapshot.document["settings"]["SEARCH_KEYWORDS"]
        DEFAULT_KEYWORDS = list(SEARCH_KEYWORDS)

        if os.environ.get("ENABLE_GOVERNMENT_WECHAT") == "1" and TOPIC in active_keywords:
            from wechat_notifications import start_run, release_run, run_lease_fd
            from wechat_pipeline_run import pipeline_lock, stage_environment, read_stage, write_stage

            day_lock_fd = resources.enter_context(pipeline_lock(date))
            run = start_run(date)
            resources.callback(release_run, run)
            # All active business stages (including parallel scoring) share
            # the locks. Exit this scope before releasing locks/postlude work.
            resources.enter_context(subprocess_lock_fds(day_lock_fd, run_lease_fd(run)))

        def collect_wechat(day):
            from wechat_collector import collect_wechat as collect_source

            nonlocal collection
            collection = collect_source(day)
            return collection

        # 生成批次ID，设置批次日志路径
        run_id = reference_time().strftime("%Y%m%d_%H%M%S_%f") if run else datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        batch_log_path = os.path.join("output", date, f"run_{run_id}.log")
        os.environ["RUN_LOG_PATH"] = batch_log_path
        os.makedirs(os.path.dirname(batch_log_path), exist_ok=True)
        with open(batch_log_path, "w", encoding="utf-8") as f:
            f.write(f"[CONFIG] version={snapshot.token} sha256={snapshot.sha256}\n")
            if not keyword:
                f.write("[SCORING_BATCH] started\n")
        print(f"[INFO] 本次运行批次: {run_id}，日志文件: {batch_log_path}")
        print(f"[INFO] 本次批量处理主关键词: {active_keywords}")
        
        # 输出所有搜索关键词
        all_search_keywords = set()
        for main_kw in active_keywords:
            all_search_keywords.update(SEARCH_KEYWORDS[main_kw])
        print(f"[INFO] 本次所有搜索关键词: {sorted(all_search_keywords)}")
        
        # 统计成功失败情况
        fetch_success = 0
        fetch_failed = 0
        content_success = 0
        content_failed = 0
        score_success = 0
        score_failed = 0
        
        # 步骤1：抓取API
        print(f"\n[步骤1] 开始执行步骤1：新闻采集阶段")
        for main_kw in active_keywords:
            if run and main_kw == TOPIC:
                fetched = execute_news_fetching(date, main_kw, collect_wechat=collect_wechat)
                if not fetched and (not collection or fetched is None):
                    error = "collection_failed"
            else:
                fetched = execute_news_fetching(date, main_kw)
            if fetched:
                fetch_success += 1
            else:
                fetch_failed += 1
        
        print(f"\n[统计] 步骤1完成统计：成功 {fetch_success}，失败 {fetch_failed}")
        
        # 步骤2：抓正文
        print(f"\n[步骤2] 开始执行步骤2：正文抓取阶段")
        content_keywords = [kw for kw in active_keywords if not (run and kw == TOPIC and error == "collection_failed")]
        gov_content_ok = False
        for kw in content_keywords:
            content_ok = execute_content_fetching(date, kw)
            if run and kw == TOPIC:
                gov_content_ok = content_ok
            if content_ok:
                content_success += 1
            else:
                content_failed += 1
        
        print(f"\n[统计] 步骤2完成统计：成功 {content_success}，失败 {content_failed}")
        
        # 步骤3：评分（并发处理）
        print(f"\n[步骤3] 开始执行步骤3：AI评分阶段（并发处理）")
        if run:
            # Keep report variables confined to the relevant child invocation.
            with stage_environment(run):
                gov_scored = gov_content_ok and execute_scoring(date, TOPIC, incremental=True)
            other_keywords = [kw for kw in active_keywords if kw != TOPIC]
            if other_keywords:
                score_success, score_failed = execute_scoring_concurrent(date, other_keywords, max_workers=3)
            score_success += int(bool(gov_scored))
            score_failed += int(not gov_scored)
        else:
            score_success, score_failed = execute_scoring_concurrent(date, active_keywords, max_workers=3)
        
        print(f"\n[统计] 步骤3完成统计：成功 {score_success}，失败 {score_failed}")
        if not keyword:
            with open(batch_log_path, "a", encoding="utf-8") as f:
                f.write(f"[SCORING_BATCH] finished failures={score_failed}\n")
        
        print("[INFO] 全部关键词处理完成。")

        # 步骤4：自动写入数据库
        date_arg = f'--date {shlex.quote(date)}'
        keyword_arg = f' --keyword {shlex.quote(keyword)}' if keyword else ''
        print("\n[步骤4] 开始执行步骤4：数据库写入阶段")
        database_cmd = f'{shlex.quote(sys.executable)} write_to_mysql.py {date_arg}{keyword_arg}'
        if run:
            _update_step("自动写入数据库", "running")
            with stage_environment(run):
                database_success = safe_subprocess_run(database_cmd, '自动写入数据库', check=False, retries=1)
            _update_step("自动写入数据库", "success" if database_success else "failed")
        else:
            database_success = run_step(database_cmd, '自动写入数据库', 'write_to_mysql.py',
                                        '将scored结果写入数据库')

        # 步骤5：单条500字摘要（受环境变量控制）
        enable_item_summarizer = os.getenv("ENABLE_ITEM_SUMMARIZER", "1") == "1"
        if enable_item_summarizer:
            print(f"\n[步骤5] 开始执行步骤5：单条新闻摘要阶段")
            summary_cmd = f'{shlex.quote(sys.executable)} news_item_summarizer.py {shlex.quote(date)}{keyword_arg}'
            if run:
                with stage_environment(run):
                    item_summary_success = safe_subprocess_run(summary_cmd, '单条新闻摘要', keyword='all',
                                                               check=False, retries=1)
            else:
                item_summary_success = safe_subprocess_run(summary_cmd, '单条新闻摘要', keyword='all', check=False)
        else:
            print(f"\n[步骤5] 已通过 ENABLE_ITEM_SUMMARIZER=0 关闭，跳过")
            item_summary_success = True
            if run:
                evidence = read_stage(run, "database")
                counts = {}
                if evidence and not evidence["articles"]:
                    counts = dict.fromkeys(("succeeded", "failed", "already_done", "not_needed", "pending"), 0)
                write_stage(run, "summary", "skipped", counts, [])

        # 步骤6：地域分析 — 已由 news_item_summarizer.py 在生成摘要时一并处理
        # news_region_analyzer.py 保留为独立脚本，可手动运行作为补充/应急
        region_success = True

        # 步骤7：烟草官网爬取（仅中国烟草关键词，条件触发）
        has_tobacco = "中国烟草" in active_keywords
        tobacco_enabled = os.environ.get("ENABLE_TOBACCO_CRAWLER", "1").strip().lower() not in {"0", "false", "no", "off"}
        tobacco_active = has_tobacco and tobacco_enabled
        if tobacco_active:
            print(f"\n[步骤7] 开始执行步骤7：烟草官网爬取阶段")
            _update_step("tobacco", "running")
            try:
                tobacco_success = safe_subprocess_run(
                    f'{shlex.quote(sys.executable)} tobacco_gov_crawler.py --date {date}',
                    '烟草官网爬取',
                    keyword='中国烟草',
                    check=True
                )
            except Exception as e:
                print(f"[WARN] 烟草官网爬取失败: {e}")
                tobacco_success = False
            _update_step("tobacco", "success" if tobacco_success else "failed")
        else:
            print("\n[步骤7] 烟草官网爬取已停用（ENABLE_TOBACCO_CRAWLER=0），由本地 Mac 负责" if not tobacco_enabled
                  else "\n[步骤7] 关键词不含'中国烟草'，跳过")
            _update_step("tobacco", "skipped")
            tobacco_success = True

        # 统计整体执行情况
        total_steps = 7 if tobacco_active else 6
        successful_steps = sum([
            1 if fetch_failed == 0 else 0,
            1 if content_failed == 0 else 0,
            1 if score_failed == 0 else 0,
            1 if database_success else 0,
            1 if item_summary_success else 0,
            1 if region_success else 0,
            1 if tobacco_active and tobacco_success else 0,
        ])

        success_rate = successful_steps / total_steps * 100
        main_success = successful_steps == total_steps

        completion_message = (
            f"总体完成情况：{successful_steps}/{total_steps} 步骤成功 ({success_rate:.1f}%)\n"
            f"新闻采集：{fetch_success}成功/{fetch_failed}失败\n"
            f"正文抓取：{content_success}成功/{content_failed}失败\n"
            f"AI评分：{score_success}成功/{score_failed}失败\n"
            f"数据库写入：{'成功' if database_success else '失败'}\n"
            f"单条摘要：{'成功' if item_summary_success else '失败'}\n"
            f"地域分析：{'成功' if region_success else '跳过'}\n"
            f"烟草爬取：{'已停用/跳过' if not tobacco_active else ('成功' if tobacco_success else '失败')}"
        )
        
        print("\n[完成] 全部流程执行完成！" if main_success else "\n[失败] 流程结束，存在失败步骤。")
        print(f"[统计] {completion_message}")
        
        # 记录脚本完成
        log_script_complete("main.py", success=main_success, message=completion_message)

    except (KeyboardInterrupt, SystemExit) as exc:
        error = "interrupted" if isinstance(exc, KeyboardInterrupt) or exc.code == 130 else "other"
        print(f"\n[INFO] 用户中断程序执行")
        log_script_complete("main.py", success=False, message="用户中断执行")
        if isinstance(exc, SystemExit):
            raise
        sys.exit(130)
    except Exception as e:
        error = error or "other"
        error_msg = f"main函数执行过程中发生异常: {str(e)}"
        print(f"[ERROR] {error_msg}")
        log_script_complete("main.py", success=False, message=error_msg)
        main_success = False
    finally:
        with resources:
            if run:
                from wechat_notifications import finish_run
                from wechat_pipeline_run import build_outcome

                try:
                    report = finish_run(run, build_outcome(run, collection, error))
                    if report["notification"]["state"] != "sent":
                        print("[WARN] 官微结果已保存，等待飞书补发")
                except Exception as exc:
                    print(f"[WARN] 官微结果登记失败: {type(exc).__name__}")
                    main_success = False

    # Review work has its own outcome and must not invalidate today's completed batch.
    if active_keywords:
        try:
            review_cmd = shlex.join([sys.executable, "date_review.py", "--keywords", *active_keywords])
            if not safe_subprocess_run(review_cmd, "日期自动复核", check=False):
                print("[WARN] 日期复核任务异常，详情见 DATE_REVIEW 日志")
        except Exception as exc:
            print(f"[WARN] 日期复核启动失败: {type(exc).__name__}")

    return main_success

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="运行新闻处理流水线")
    parser.add_argument("date", nargs="?", default=None, help="目标日期，格式 YYYY-MM-DD")
    parser.add_argument("--keyword", help="只处理指定主关键词")
    parser.add_argument("--adopt-existing-config", action="store_true", help="确认已有输出与所选配置一致后，显式绑定历史输出")
    parser.add_argument("--config-revision", help="显式使用完整配置版本；不能与已绑定批次不同")
    args = parser.parse_args()
    
    # 执行主函数
    success = main(args.date, keyword=args.keyword, adopt_existing_config=args.adopt_existing_config, config_revision=args.config_revision)
    _finish_run()
    # 根据执行结果设置退出码
    if success:
        sys.exit(0)
    else:
        sys.exit(1)
