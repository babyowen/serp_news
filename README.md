# 新闻采集与AI分析自动化系统

新闻系统通过 SerpAPI、DeepSeek Search、机关事务官微和中国烟草官网汇集新闻，按专题筛选高价值报道，为周报和知识库提供素材。

[需求与流程图](REQUIREMENTS.md) · [运行与巡检分工](docs/operations.md#每日分工与渠道统计) · [评分复检与发布](scoring_quality/README.md) · [问题档案](ISSUES.md)

所有关键词使用同一套平台处理规则，关键词之间仅保留业务配置差异。日期核验、有限自动复核和“明确旧事件最高 2 分”规则见 [平台日期复核与评分时效](docs/platform-date-review.md)。

Bing 新闻的请求参数、来源异常日志及生产诊断见 [Bing 渠道修复说明](docs/bing-source-recovery.md)。

## 核心特性

- **生产日批**　检索与官微采集 → 正文提取 → 专题评分 → 数据库写入 → 单条摘要及地域标注。烟草官网在 iMac 独立运行。
- **多源采集**　日批使用 Google News、百度新闻、Bing News、DuckDuckGo News，另可启用 DeepSeek Search。
- **多级兜底正文提取**：MSN 公开详情/腾讯内嵌正文/定制规则 → trafilatura → newspaper3k → Playwright → Selenium
- **AI智能评分**：0-5分量化评估，支持关键词专属评分标准，3线程并发
- **单条500字摘要**：对3分及以上新闻生成精炼摘要
- **地域标注**：公积金等主题自动标注城市级地域标签
- **公积金业务类型**：高分公积金新闻支持最多两个可治理的一级/二级业务标签
- **机关事务专题**：全国采集供江苏参考，专属业务评分标准与完整摘要；首次按[评测与增量启用流程](docs/government-affairs-acceptance.md)启用，保留生产配置调整。
- **机关事务官微**：38 个已核验账号各查历史列表首页，后页文章可能遗漏。目标日文章并入现有专题，支持断点续采、完整处理后的飞书结果及每天北京时间09:00独立漏跑检查。默认关闭，配置见[运维说明](docs/operations.md#机关事务官微与飞书结果)，账号见[来源清单](docs/government-affairs-wechat-sources.md)，验证见[开发及首轮生产记录](docs/government-affairs-wechat-verification.md)。2026-11-15首轮已运行，新增为0是因为文章已在一周补跑中入库；内容质量和去重评分仍有待办。
- **银行新闻监测**：`烟草服务银行`主题覆盖8家指定银行，优先筛选江苏省内重要动态
- **烟草官网爬取**：中国烟草官网五个栏目定向采集，正文有效的稿件固定 4 分
- **Bootstrap管理前端**：关键词配置、模型查看、运行监控及公积金标注覆盖率看板

## 快速开始

### 环境要求

- Python 3.10+
- MySQL 5.7+
- Chrome浏览器（用于 Playwright 正文提取）

### 安装

```bash
pip install -r requirements.txt
playwright install
cp .env.example .env   # 填入API密钥和MySQL连接信息
```

### 配置环境变量

在项目根目录创建 `.env` 文件：

```ini
# API配置
SERPAPI_KEY=your_serpapi_key

# LLM 配置（agent-router 网关，OpenAI 兼容；模型 ID 以 GET /v1/models 为准）
LLM_BASE_URL=http://api.agent-router.cn/v1
LLM_API_KEY=your_agent_router_api_key
LLM_SCORING_MODEL=your_model_id
LLM_ITEM_SUMMARIZER_MODEL=your_model_id
LLM_REGION_MODEL=your_model_id

# 数据库配置
MYSQL_HOST=localhost
MYSQL_PORT=3306
MYSQL_USER=your_username
MYSQL_PASSWORD=your_password
MYSQL_DB=serp_news

# 可选：切换到测试表（开发用）
# MYSQL_TABLE=scored_news_test

# 单条摘要开关，公积金地域和业务类型在摘要阶段处理
# ENABLE_ITEM_SUMMARIZER=1
# 官网已由 iMac 负责时，主任务关闭独立官网步骤
# ENABLE_TOBACCO_CRAWLER=0
# 日常生产批次默认不执行表结构变更；仅维护窗口显式设为 1
AUTO_MIGRATE_DEDUP_INDEX=0
```

### 初始化提示词与运行配置

首次生产升级请先阅读 [配置迁移与恢复说明](docs/configuration.md)：**在覆盖旧生产文件前，先从旧文件显式迁移。** 已有配置不会自动替换为仓库默认值。

全新本地开发环境可显式初始化：

```bash
export SERP_CONFIG_STORE="$HOME/.local/share/serp-news-dev/runtime.sqlite3"
python config_cli.py --store "$SERP_CONFIG_STORE" init --defaults
```

将该绝对路径写入本地 `.env` 的 `SERP_CONFIG_STORE`。运行配置文件必须在部署目录之外；Web 和定时任务读取同一配置路径。初次未初始化、文件损坏或版本不兼容时程序会明确报错。

### DeepSeek Search 日常采集

生产已在 2027-01-02 启用此渠道，首个目标业务日为 2027-01-02。原独立采集与评估已停用，历史记录保留。新环境按下列开关配置。

[需求与验收范围 #66](https://github.com/babyowen/serp_news/issues/66) 与 [隔离验收脚本](tests/ds_mysql_acceptance.py)。

- 默认关闭。正式切换时先停用独立试验的定时采集与重复评分，保留历史归档。仅在日批运行环境提供 `DEEPSEEK_SEARCH_API_KEY` 并设 `ENABLE_DEEPSEEK_SEARCH=1`。不改搜索关键词、模型、提示词或数据库结构。外置配置沿用批次绑定。请从新业务日开始，已有采集结果仍按现有续跑规则复用。
- 每个启用的搜索词按北京时间目标日单次请求最多 50 条，复用搜索日期过滤、原文核验和正文抓取。仅在原文无日期证据且无冲突时允许经复验的搜索日期兜底。搜索摘要不进入评分。原渠道在同专题同链接时优先。保留原有评分与入库去重。评分前不额外查历史库，入库时同专题同链接优先判重，同题异链按正文相似度和关键事实判断。不同媒体的报道按实际入库条数统计。
- 每词日志记录 `DS:ok`、`DS:empty`、`DS:partial` 或 `DS:failed`。关闭时维持原日志。异常不使原搜索或官微阶段失败。核对 `output/<业务日>/diagnostics/deepseek_search/` 中的专题、检索词、有效结果和时间证据。每个检索词保留本次去重前的可用搜索结果，超出 255 字符的标题和媒体名在进入主流程时缩短，完整值保存在诊断记录中。此记录不代表最终入库数量或完整的媒体转载数。
- `sourceapi=deepseek_search` 标识 DS，`source` 是原媒体。正式评分文件另带 `ds_daily=true`，可参与日常复检。历史试验稿保持隔离。核对新增、重复、历史分数及摘要时要直接查库，不以作业结束代替数据验收。
- 回退时在下个新批次前设 `ENABLE_DEEPSEEK_SEARCH=0`。已生成的批次、原有摘要与历史入库数据均保留。进行中的批次不要切换开关。
- 运行 `python -B run_config_tests.py` 做离线回归。另用 `python -B tests/ds_mysql_acceptance.py` 做真实写库验收。此命令需要本机 Docker，使用一次性 MySQL 8.4 容器、回环端口及合成样本，模拟搜索、网页和模型，不读取正式服务配置。分别核对关闭、正常、超时，复跑同日并模拟写库失败。真实官微和官网不开启，其分支用既有独立回归覆盖。

### 创建数据库表

下列 SQL 提供新闻、来源和统计三张表。公积金分类还依赖别名表，新环境须按 [初始化脚本](news_business_type_schema.py) 核对目标表后单独初始化。旧浏览页查询的历史日报表 `summary_news` 不在本节建表范围，详见 [GOV-004](ISSUES.md#gov-004)。

```sql
CREATE TABLE IF NOT EXISTS `scored_news` (
  `id` int NOT NULL AUTO_INCREMENT,
  `date` varchar(64) DEFAULT NULL,
  `title` varchar(255) DEFAULT NULL,
  `link` text,
  `source` varchar(255) DEFAULT NULL,
  `fetchdate` date DEFAULT NULL,
  `sourceapi` varchar(255) DEFAULT NULL,
  `thumbnail` text,
  `keyword` varchar(255) DEFAULT NULL,
  `content` longtext,
  `wordcount` int DEFAULT NULL,
  `custom_grab` tinyint(1) DEFAULT NULL,
  `score` int DEFAULT NULL,
  `import_batch_id` varchar(50) DEFAULT NULL,
  `content_hash` varchar(32) DEFAULT NULL,
  `search_keyword` varchar(255) DEFAULT NULL,
  `short_summary` text,
  `region` varchar(255) DEFAULT NULL,
  `business_types` json DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `keyword_title_link` (`keyword`(100),`title`,`link`(255))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS `news_source_stats` (
  `id` int NOT NULL AUTO_INCREMENT,
  `date` date NOT NULL,
  `keyword` varchar(50) NOT NULL,
  `domain` varchar(100) NOT NULL,
  `count` int NOT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS `news_websites` (
  `id` int NOT NULL AUTO_INCREMENT,
  `website` varchar(255) DEFAULT NULL,
  `name` varchar(255) DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `website` (`website`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

### 运行

> `write_to_mysql.py` 日常默认使用应用层查重，不会修改表结构。仅在维护窗口显式设置 `AUTO_MIGRATE_DEDUP_INDEX=1` 时，才会将旧的全局 `title_link` 唯一索引迁移为主关键词级 `keyword_title_link` 唯一索引。迁移前应先确认历史数据不存在冲突；相同新闻可分别保留在不同主关键词分组中。

```bash
# 运行完整流水线（默认处理昨天新闻，7步）
python main.py
python main.py YYYY-MM-DD          # 指定日期
python main.py YYYY-MM-DD --keyword 烟草服务银行  # 仅补跑一个主关键词

# 启动Web管理界面（端口5001）
python app.py
```

### 烟草服务银行监测

主关键词 `烟草服务银行` 用于前端分类、数据归档和专属评分；实际检索以下8家银行名称：工商银行、农业银行、中国银行、建设银行、交通银行、中信银行、浦发银行、南京银行。

- 银行总行重大事项优先评为5分。
- 江苏省内重要银行新闻，以及同时涉及银行和烟草的新闻，原则上评为4分。
- 以这8家银行为主体的品牌宣传、服务纪实或企业形象稿固定评为3分。
- 新闻主体不是这8家银行时直接评为1分。

该主题会出现在首页的主关键词筛选和管理端关键词列表中。单独补跑时使用 `python main.py YYYY-MM-DD --keyword 烟草服务银行`。

### 生产更新

Issue #18 首次上线须先完成 [旧配置迁移](docs/configuration.md)，再更新生产代码。部署前和每次代码更新后的检查步骤见 [运维手册](docs/operations.md)。其中 `.env` 被 Git 忽略，服务器需要手动保留或添加：

```ini
AUTO_MIGRATE_DEDUP_INDEX=0
```

## 单独模块执行

```bash
python fetch_and_filter.py "养老" YYYY-MM-DD                              # 新闻采集
python fetch_content.py "养老" YYYY-MM-DD                                 # 正文提取
python fetch_content.py "测试" YYYY-MM-DD --url="https://example.com"     # 单URL调试
python news_scorer.py "养老" YYYY-MM-DD                                   # AI评分
python news_item_summarizer.py YYYY-MM-DD                                 # 单条摘要
python news_region_analyzer.py --keyword 公积金 --date YYYY-MM-DD         # 地域分析
python news_business_type_schema.py --table scored_news_test               # 初始化业务类型测试表
python news_business_type_analyzer.py --date-from YYYY-MM-DD --date-to YYYY-MM-DD  # 公积金业务类型补标
python tobacco_gov_crawler.py                                             # 烟草爬虫
python write_to_mysql.py --date YYYY-MM-DD                                # 数据入库
python write_to_mysql.py --date YYYY-MM-DD --keyword 烟草服务银行          # 仅导入一个主关键词
AUTO_MIGRATE_DEDUP_INDEX=1 python write_to_mysql.py --date YYYY-MM-DD     # 仅维护窗口执行历史表索引迁移
```

## 架构

`main.py` 通过 `subprocess` 依次调用各模块（使用 `sys.executable` 确保环境一致）。每个步骤是独立进程，单个失败不阻断流水线。支持断点续跑。

| 步骤 | 脚本 | 说明 | 控制 |
|------|------|------|------|
| 1 | `fetch_and_filter.py` → `news_fetcher.py` | 四个原搜索引擎与可选 [DeepSeek Search](deepseek_search.py) 合并 | `ENABLE_DEEPSEEK_SEARCH` |
| 2 | `fetch_content.py` | 5级兜底正文提取 | - |
| 3 | `news_scorer.py` | AI评分0-5分，3线程并发 | - |
| 4 | `write_to_mysql.py` | MySQL持久化 | - |
| 5 | `news_item_summarizer.py` | 单条500字摘要；公积金同时标注地域和业务类型 | `ENABLE_ITEM_SUMMARIZER` |
| 6 | 地域分析 | 公积金地域在步骤 5 一并处理，`news_region_analyzer.py` 仅作手动补充 | 无独立日批调用 |
| 7 | `tobacco_gov_crawler.py` | 烟草官网五个栏目 | 需含中国烟草且未关闭 `ENABLE_TOBACCO_CRAWLER`，生产服务器关闭此步 |

### 日批正文抓取的等待上限

日期检查后仍缺正文的普通网页，由 `body_worker.py` 在独立进程中抓取。首轮每页最多等待 35 秒，空结果、超时或进程异常的页面排到本专题末尾补抓一次。补抓最多再试两次，共用 55 秒。等待上限包含进程启动、浏览器渲染和重试间隔，同站请求间隔与前置日期检查另计。补抓结束后再评分，保持原顺序，失败仍记空正文。运行日志分别记录首轮和补抓结果及耗时。

此上限适用于各专题的原搜索渠道和 DeepSeek Search。它不改变已有有效正文、官微、烟草官网、MSN 和上观新闻的专项处理流程。单链接调试仍可用于直接检查提取器，不能用作日批限时验收。

### 腾讯新闻正文抓取

腾讯新闻的站点提取器位于 `tencent_news_content.py`，由共用 `fetch_content.py` 调用。它按新闻链接识别站点，与关键词和评分提示词无关；管理端以后新增的关键词也自动使用同一流程，无需单独配置。

- 支持 `news.qq.com/rain/a/…`、`view.inews.qq.com/a/…` 及 `new.qq.com/omn/日期/….html` 等文章入口；查询参数不影响文章 ID 校验。
- 优先从公开页面的 `window.DATA.originContent.text` 读取正文，只解析 JSON，不执行页面脚本。成功时只需一次 HTTP 请求；所有关键词的正文与日期检查复用同一份 HTML。
- 内嵌正文缺失、格式异常或文章 ID 不匹配时，继续使用现有提取兜底。付费内嵌内容不作为公开正文读取。
- 主程序与抓取器均允许腾讯空正文或只有标题的缓存续跑重试；同一文件中腾讯及其他网站已有的有效正文保持不变。所有关键词统一排除旧文，并将日期缺失或冲突的文章留待核验；修复已通过日期检查的腾讯标题缓存时会重新核验日期。

此改动只影响后续正文抓取；已有评分文件和数据库中的历史评分不会自动重算。站点改版、访问限制或没有公开文字正文的页面仍可能无法提取。

### MSN 正文抓取

`msn_news_content.py` 接入共用正文入口，支持 `msn.cn`、`msn.com` 的 `/{语言地区}/…/ar-{文章ID}` 链接。所有现有及以后新增的关键词自动使用，无需浏览器、登录或新增密钥。

- 从页面使用的公开详情入口读取 `body`，校验文章 ID、语言地区、文章类型和访问限制；摘要、标题、视频或受限制内容不作为完整正文。
- 正常情况一次 HTTP 请求同时取得正文与发布日期；网络或 JSON 错误使用有上限的重试，不回退到空壳页面的浏览器抓取。超时分别为连接 5 秒、读取 15 秒。
- 保留发布者、来源链接和 `publishedDateTime` 供检查。所有关键词优先使用明确的发布时间，换算为北京时间；创建时间、更新时间不替代发布时间，旧文排除，日期不明或未来日期继续隔离。
- 主程序与正文阶段允许空正文、只有标题的 MSN 缓存续抓，已有有效正文保持不变。旧的 MSN 待核验日期会按新方法重新检查，最终日期诊断与保存结果一致。

此改动只影响正文抓取及上述日期检查；已有评分文件和数据库中的历史评分不会自动重算。公开接口改版、文章下架或没有足够文字正文时仍可能抓取失败。

### 上观新闻正文抓取

`jfdaily_news_content.py` 接入共享正文入口，支持 `jfdaily.com`、`jfdaily.com.cn`、`shobserver.cn` 的新闻详情链接及静态详情页。现有和以后新增的关键词自动使用同一读取流程。

- 优先读取网页使用的公开 `/news/getNewsDetail?id=…` 接口，校验文章 ID、普通文字文章类型和会员限制；从 `detail` 提取纯文本，摘要、标题、网页模板和错误页均不能代替正文。正常情况一次请求，无需浏览器、登录或新增密钥。
- 连接/读取超时为 5/15 秒；网络和 JSON 错误按调用方设置有限重试。文章 ID 无效、非文字文章或会员内容不回退到模板页面。
- 发表日期只使用接口的 `publishtime` 毫秒时间戳，并换算为北京时间；编辑时间、创建时间和正文提到的活动日期不参与日期通过判定。所有关键词统一隔离旧文并自动有限复核日期待核验的文章。
- 上观空正文、标题和模板缓存可续跑修复，已有有效正文和评分保持不变。已有评分文件和数据库不会自动重评。

共享抓取流程也会记录失败的提取方法，继续尝试后续方法，并在定制抓取和渲染结束时释放浏览器；通用渲染前先尝试普通 HTTP 提取。HTTP 错误响应、未渲染模板及已识别的错误正文不作为抓取成功结果。

### 共享工具模块

- **`db_utils.py`** — 统一数据库连接（含3次重试）+ `MYSQL_TABLE` 环境变量切换测试表
- **`llm_client_pool.py`** — 统一LLM客户端池，按(api_key, base_url)复用
- **`config_manager.py`** — 对关键词修改做版本检查，供管理页面调用
- **`run_manager.py`** — 运行状态管理

### 关键配置文件

- **`config.py`** — 外部配置的兼容读取入口
- **`config_defaults.json`** — 显式初始化用的默认模板（22 段现用/归档提示词）
- **`SERP_CONFIG_STORE`** — 部署目录外的配置文件，保存生效版本、完整历史与批次绑定
- **`config_grab_rules.py`** — 站点专属抓取规则
- **`.env`** — API密钥、MySQL连接、流程开关

### 数据库表

- **scored_news** — 新闻主表（含评分、短摘要、地域、业务类型）
- **summary_news** — 日报摘要（已废弃）
- **news_source_stats** — 源域名统计
- **news_websites** — 网站元数据

管理端的 `/admin/business-type-dashboard` 提供公积金高分新闻的业务类型标注覆盖率、一级/二级标签分布和最近标注记录；可按 `fetchdate` 筛选，且仅做只读统计。

### Flask管理前端

- **公开路由**：`/`（新闻看板）、`/date/<date>`（单日浏览）、`/database`（数据库查看）
- **管理路由**（需Basic Auth）：`/admin/keywords`、`/admin/models`、`/admin/runs`、`/admin/business-type-dashboard`（公积金标注看板）、`/admin/business-types`（二级标签合并）

- **评分只读页**　`/admin/scoring` 核对原请求，`/admin/scoring/prompts` 查看规则，`/admin/scoring/reviews` 查看每日复检。规则变更遵循[网页外评测与发布流程](scoring_quality/README.md#在网页外评测与发布)。

## 测试

首页慢查询、日期索引维护及分页验收见 [首页性能说明](docs/home-performance.md)。

生产上线后的运行、数据和功能检查见 [部署当天及后两天检查方案](docs/post-deployment-verification.md)。请在更新服务器前填写部署记录并保存运行基线。

配置改造及相关业务的离线回归（隔离配置和工作目录、阻止网络连接）：

```bash
pip install -r requirements-dev.txt
python run_config_tests.py
```

默认回归包含评分质量测试，干净检出即可运行。仅在已有受限校准材料的开发环境运行[私有候选验收](scoring_quality/README.md#离线核验)。下列整批试跑会访问真实外部服务，切换数据表不能隔离这些服务。

```bash
# 开发测试：用 scored_news_test 表
MYSQL_TABLE=scored_news_test python main.py YYYY-MM-DD

# 验证模块加载
python -c "from config import SEARCH_KEYWORDS; print(SEARCH_KEYWORDS)"

# 指定业务范围的隔离回归（另会执行日志系统回归）
python run_config_tests.py -k 'bank or historical or dedup or business'
```

上面的模块加载与开发试跑命令需要先按 `docs/configuration.md` 初始化本地配置并设置 `SERP_CONFIG_STORE`；开发试跑会访问所配置的真实服务。离线回归统一使用 `run_config_tests.py`，由它准备临时配置并隔离外部服务。

## 注意事项

- 现用 AI 阶段（评分/摘要/地域）模型及请求参数从 `.env` 的 `LLM_*` 变量读取；换模型 = 改 .env → `python config_cli.py check-model` → 重启常驻服务，详见 `docs/configuration.md`
- `tobacco_gov_crawler.py` 通过 macOS launchd 每日凌晨 1:00 自动运行
- `.env` 中 `MYSQL_TABLE` 会影响定时任务的写入目标表，开发后注意恢复
- 内容提取含防屏蔽：User-Agent伪装、SSL忽略、同站点1-4秒间隔
- `msn.cn`/`msn.com` 读取公开详情、`tv.cctv.com` 跳过、`people.com.cn` 强制HTTP
- Flask 默认端口 5001（macOS AirPlay 占用 5000）
- `output/` 目录已 gitignore

---
*该文档最后更新于：2026-08-15*
