# 运维手册

本文档面向运行生产环境的管理员。代码由 Git 更新，`.env` 由服务器本地维护；提示词和运行配置保存在 `SERP_CONFIG_STORE` 指向的部署目录外文件中。

**Issue #18 首次上线必须先按 [配置迁移说明](configuration.md) 从旧生产文件初始化并验证，再执行下面的代码更新。不能先覆盖旧 `config.py` 再用默认值初始化。**

## 代码更新

更新前先检查 `git status --short --untracked-files=all`。如有本地改动或同名未跟踪源码，先在站点外备份并逐文件对比目标提交，保留线上差异。不要强制检出、清空目录或使用带删除选项的镜像同步。

评分对照使用服务器私有的 `scoring_quality/calibration.py` 和 `scoring_quality/candidates/`。它们与 `.env` 一样不入库。更换部署目录时须从受限备份恢复，启用 `SERP_SCORING_PREVIEW` 前核对候选文件。保留站点代理对 `/output` 和子路径的访问限制。管理员未设置独立密码或沿用示例密码时，后台拒绝登录。

工作树核对无误后，在服务器的项目目录执行：

```bash
git fetch origin
git switch main
git pull --ff-only origin main
```

确认当前配置包含银行监测主题：

```bash
.venv/bin/python -c "from config import SEARCH_KEYWORDS; print(SEARCH_KEYWORDS['烟草服务银行'])"
```

项目的 Web 前端由 Flask 的 `app.py` 提供，不需要额外构建前端静态资源。代码更新后，按服务器现有的 systemd、supervisor 或进程管理方式重启 Flask 服务。更新代码不会替换生效配置；可用 `python config_cli.py --store /srv/serp-news-state/runtime.sqlite3 status` 核对版本。

## 环境变量

`.env` 被 Git 忽略，不会随 `git pull` 更新。生产服务器的实际运行目录中必须存在：

```ini
MYSQL_TABLE=scored_news
AUTO_MIGRATE_DEDUP_INDEX=0
SERP_CONFIG_STORE=/srv/serp-news-state/runtime.sqlite3
```

AI 阶段模型来自 `.env` 的 `LLM_*` 变量（必填：`LLM_BASE_URL`、`LLM_API_KEY`、各阶段 `LLM_<阶段>_MODEL`；可选参数如 `LLM_SCORING_TEMPERATURE=1`、`LLM_REGION_TEMPERATURE=0.2`）。修改这些变量后先 `python config_cli.py check-model` 验证连通，再重启常驻 Web 服务；只改动 LLM_* 不需要动 `SERP_CONFIG_STORE` 或恢复配置存储。

`AUTO_MIGRATE_DEDUP_INDEX=0` 是日常生产批次的安全默认值：数据库写入使用应用层查重，不会执行索引或其他表结构变更。仅在已确认历史数据且安排维护窗口时，才可临时设为 `1` 执行迁移；完成后立即恢复为 `0`。

修改 `.env` 后，重新启动读取该文件的常驻 Web 服务。定时任务每次启动 `main.py` 时会读取 `.env`；无需因为该变量单独重建定时任务。

## 公积金业务类型初始化（Issue #10）

业务类型字段不会由日常流水线自动创建。先在测试表验证：

```bash
MYSQL_TABLE=scored_news_test .venv/bin/python news_business_type_schema.py --table scored_news_test
MYSQL_TABLE=scored_news_test .venv/bin/python news_business_type_analyzer.py --limit 20
```

确认管理端“业务类型管理”页面的标签、合并预览和补标结果后，再在维护窗口执行生产初始化：

```bash
.venv/bin/python news_business_type_schema.py --table scored_news
```

**部署顺序不可颠倒：**先完成上述 schema 初始化并确认成功，再部署包含公积金业务类型功能的代码，最后恢复或执行日常流水线。以 `--keyword 公积金` 运行摘要器时，缺少 `business_types` 字段会明确报错；未指定关键词的全量运行会继续处理其它关键词，但会跳过公积金的地域和业务类型标注。

随后可分批执行历史补标；默认仅处理 `business_types IS NULL` 的高分公积金新闻，不会覆盖已有标签：

```bash
.venv/bin/python news_business_type_analyzer.py --date-from YYYY-MM-DD --date-to YYYY-MM-DD --limit 100
```

仅在人工核验后需要重标已有结果时，才附加 `--force`。不要在未完成测试表验证前对生产库执行全量补标。

## 江苏机关事务首次上线

按[专题验收与启用说明](government-affairs-acceptance.md)完成候选评测、业务复核和一次性增量启用。通用部署及服务启动不自动补默认配置，不覆盖生产修改；后续部署不重复安装。该专题无需新增数据库字段。

## 每日任务

定时任务应从项目根目录使用项目虚拟环境执行：

```bash
cd /path/to/serp_news && .venv/bin/python main.py
```

不传日期时，主流程处理前一日新闻。若只补跑银行监测主题，使用：

```bash
.venv/bin/python main.py YYYY-MM-DD --keyword 烟草服务银行
```

该主关键词会依次检索工商银行、农业银行、中国银行、建设银行、交通银行、中信银行、浦发银行和南京银行，并写入生产表 `scored_news`。

## 每日分工与渠道统计

以下时间均为北京时间。主任务默认处理昨天的业务数据。检查时按计划批次绑定的配置读取专题与搜索词。若同日有手工补跑，单独核对计划批次日志及其对应的写库回执。

| 时间 | 设备 | 执行内容 |
|---|---|---|
| 00:30 | 新加坡服务器 | 启动主任务，原有搜索与 DS 共用日批，启用时合并机关事务官微。保留原有官微结果通知。 |
| 01:00 | iMac | launchd 独立执行 `tobacco_gov_crawler.py`。服务器保持 `ENABLE_TOBACCO_CRAWLER=0`，不影响常规烟草检索。 |
| 06:00 起 | 新加坡服务器 | [独立复检](../scoring_quality/README.md#复检入口)等待完整评分批次。每五分钟检查队列，完成后沿用当天已存结果。 |
| 08:30 | Mac mini | `agent-jobs/jobs/serp-news-monitor` 承担巡检。评分质量和 DS 统计按统一汇报方案在该项目验收。 |
| 09:00 | 新加坡服务器 | 单独检查官微漏跑、中断与待发消息。早于此时的巡检不能证明这次补发是否完成。 |

旧版新闻量预警、iMac 上的早报及 DS 独立对比任务均已停用。保留历史记录。安装此仓库不会启用 Mac mini 的任务，也不应在 Linux 上复制 iMac 的调度。

**核对 DS 入库量**

1. 确定 `output/<业务日>/run_*.log` 中的计划批次、配置版本与 `[TOPIC_IMPORT]` 写库证据，逐词核对 `diagnostics/deepseek_search/` 的状态。区分空结果、部分有效、失败和未执行。
2. 在只读事务中按 `scored_news.fetchdate` 查实际记录。全站总量包含 DS。用 `sourceapi='deepseek_search'` 获取该渠道记录，以同日同专题的链接匹配 `*_scored.json` 中的 `ds_daily=true`。历史补录和未匹配记录单列。
3. 每个专题列入库总数、4 分、5 分和高分合计。转载按实际保留记录计数，不能推算独有事件。缺少检索或入库证据时说明缺口和已确认部分。只有证据齐全时才能确认零篇。巡检不触发补采、补评或补录。
4. 核对复检时区分技术失败、无法判断、跨过 4 分线的分歧与核读后确认的误收漏选。另列高分稿的入库遗漏和正常去重。查看近七日趋势，避免用分层样本推算全站准确率。

## 运行后核验

Issue #18 / PR #21 部署当天及后两天的完整验收，按 [上线检查方案](post-deployment-verification.md) 执行；部署前先填写运行记录并留存基线，明后天可直接让 AI 按该文档只读检查。

1. 检查批次日志 `output/YYYY-MM-DD/run_*.log` 是否显示全部步骤成功。
2. 在前端按日期和主关键词 `烟草服务银行` 筛选，检查新闻、分数和摘要是否可见。
3. 数据库核验时确认写入表为 `scored_news`，并以 `fetchdate` 和 `keyword='烟草服务银行'` 过滤。


## 平台日期自动复核

每日 `main.py` 收尾执行到期日期复核，无需新增定时任务。复核保持原采集日期和配置绑定，成功后增量评分入库；达到次数上限后保留证据归档，不要求每日人工核查。查看 `output/date_reviews/last_run.report`、批次原始 JSON 的 `date_review` 及 `DATE_REVIEW` 日志。详情与手动命令见 [平台日期复核与评分时效](platform-date-review.md)。

## 机关事务官微与飞书结果

原00:30主任务处理已启用的「江苏机关事务」专题时，会采集[清单中的官微](government-affairs-wechat-sources.md)。开关默认关闭。部署后在实际运行目录的 `.env` 显式配置以下变量。

```ini
ENABLE_GOVERNMENT_WECHAT=1
WECHAT_API_KEY=填入现有极致了账户密钥
WECHAT_API_VERIFYCODE=
WECHAT_API_BASE_URL=https://www.dajiala.com
```

`WECHAT_API_KEY` 必填。现有账户已验证 `WECHAT_API_VERIFYCODE` 可留空。`WECHAT_API_BASE_URL` 留空时使用 `https://www.dajiala.com`。服务器通过已有 `FEISHU_USER_ID`、`FEISHU_APP_ID` 和 `FEISHU_APP_SECRET` 发送结果卡片。原国资官微任务保持停用。

如以后停用「江苏机关事务」专题，同时设置`ENABLE_GOVERNMENT_WECHAT=0`；独立检查会明确跳过，避免仍对已停用业务报漏跑。

主任务默认处理北京时间昨天。补跑时把 `YYYY-MM-DD` 换成业务日。续跑使用同日成功检查点，每次运行单独记录结果。

```bash
cd /www/wwwroot/serp_news || exit 1
/www/wwwroot/serp_news/.venv/bin/python -B main.py YYYY-MM-DD --keyword 江苏机关事务
```

### 每天09:00独立检查

每天09:00由生产服务器上的宝塔计划任务独立触发 Shell 检查（cron 表达式 `0 9 * * *`）。宝塔使用服务器调度时区。Asia/Shanghai 对应09:00，UTC 对应01:00。命令中的 `TZ` 只设置进程时区，不改变宝塔触发时间。

```bash
cd /www/wwwroot/serp_news || exit 1
TZ=Asia/Shanghai /www/wwwroot/serp_news/.venv/bin/python -B wechat_notifications.py --check-missing
```

2026-11-14只读核对时，00:30任务使用项目 `.venv/bin/python`，服务器时区为 Asia/Shanghai。检查任务需独立于主任务触发，这样主任务未启动时仍有提醒。检查任务和主任务共用项目运行目录，运行用户需有读写权限，文件系统需支持 `flock`。

启用时记录首个生效的北京时间00:30运行日期及对应业务日（前一天），在该次主任务计划触发后的09:00开始检查。独立检查读取 `output/wechat_runs/`，识别业务批次未启动、已中断、仍运行及待发送结果。每条待发结果每个北京时间检查日尝试一次。已确认发送的结果和同一检查日的漏跑提醒均去重。

2026-11-14 发布时确认主任务 ID 8 和独立检查 ID 10 已配置，首个计划处理业务日为2026-11-14，由次日00:30主任务采集，09:00检查。首轮00:30采集与飞书已于2026-11-15完成；09:00检查截至08:37尚未触发。实际宝塔任务表在 `/www/server/panel/data/db/crontab.db`。发布、回填与首轮运行证据见[验证记录](government-affairs-wechat-verification.md)。

### 诊断与恢复

- `output/YYYY-MM-DD/diagnostics/wechat_collection.json` 保存逐账号采集状态、文章和费用。同目录的 `wechat_collection_state.json` 是续跑缓存，两者一起保留。同日主流程可恢复失败来源，正常零篇单独标记。
- 每个账号只查历史列表首页，默认采集北京时间昨天的文章。扫描整页后按文章身份和日期筛选，置顶、乱序和游标变化本身不触发翻页或告警。续跑时丢弃旧翻页游标，复用已核验的正文和费用记录。首页以外的文章不在采集范围内。
- 若接口显示仍有后续页且首页没有可核验的更早日期，保留已确认的目标日文章并提示覆盖未确认。重试仍只读首页。身份、日期和接口错误通过 `history_diagnostics` 和账号错误字段定位。
- 同一篇官微文章的发布日期冲突时，暂停采用该文章和同一业务日的对应搜索结果。后续首页未再出现该文也不解除冲突，待目标日期得到一致验证后再恢复。飞书通知仅展示预设的原因文案，原有台账保留兼容分类。
- `output/wechat_runs/YYYY-MM-DD/` 保存各次运行和通知状态，`stages/<run_id>/` 保存评分、入库和摘要的阶段报告。主任务收尾最多尝试发送三次，失败记录进入待发送状态，由独立检查处理。
- 同日主流程与采集阶段都有互斥保护。主流程异常退出后，仍在工作的业务子进程继续持有同日锁和运行租约，直到最后一个子进程退出；父进程消失不代表可以立即续跑。不要删除锁文件或缓存来强制并行；先确认已有进程是否结束。
- 这些目录需由任务运行用户读写，并随运行数据备份。清理记录会丢失续跑缓存和通知去重依据。

飞书结果分别显示新增入库、重复和失败，缺少证据的阶段显示未知。图片或视频因文字不足跳过评分时保留诊断。正常零篇、部分失败及异常终止也会记录结果。

采集数按官微文章统计，新增入库只计已提交的新数据库记录。同一主关键词内比较标题时折叠连续空白并忽略首尾空白，保留原始标题、正文与来源。摘要成功数按实际更新的保留行统计，阶段报告记录候选文章与保留行的对应关系。

评分与模型摘要使用发布账号的辖区和层级作为上下文，事件地域仍依据文章内容。符合原有直存条件的短正文继续直接保存为摘要。当天试采快照留在测试目录，次日正式任务应重新拉取业务日列表，以覆盖试采结束后发布的内容。

修复飞书配置后可运行以下命令，逐条补发尚未确认送达的终态结果。

```bash
cd /www/wwwroot/serp_news || exit 1
/www/wwwroot/serp_news/.venv/bin/python -B wechat_notifications.py --retry-pending
```

## 新闻入库去重

- 每个主关键词独立判重。链接完全相同的候选沿用已有记录，同批同链接保留首次有效候选。链接被发布方复用于新文章时需要人工复核。
- 不同链接先比较规范化标题。标题相符时，对正文去除标点和空白，按连续 8 个字母、数字或汉字的片段集合计算 Dice 相似度，达到 0.50 才合并。短于 8 个字符的正文要求规范化后非空且完全一致。
- 若双方均识别出同类事实且值冲突，分别保留。当前检查公告编号、债券期次、会议月份、预警区间和收盘日期。没有提取出事实不代表实际内容一致。
- 同批同标题候选优先处理评分达到 4 分的稿件，再看是否有评分、正文是否明确标注该来源及正文长度。4 分和 5 分属于同一优先级。去重操作不覆盖原文、分数和摘要。
- 官微入库回执用 `stored_link` 标识实际保留的链接。标题在折叠空白后仍不同的，另存 `stored_title` 供摘要定位。旧回执继续使用候选标题。
