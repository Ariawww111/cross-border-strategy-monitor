# 跨境电商平台策略竞品监测 Agent — 技术设计文档（TDD v0.1）

> [!IMPORTANT]
> 本文档严格对齐 [PRD.md](file:///d:/antigravity/%E8%B7%A8%E5%A2%83%E7%94%B5%E5%95%86%E7%AB%9E%E5%93%81%E7%9B%91%E6%B5%8Bagent/docs/PRD.md) 与 [source_probe_report.md](file:///d:/antigravity/%E8%B7%A8%E5%A2%83%E7%94%B5%E5%95%86%E7%AB%9E%E5%93%81%E7%9B%91%E6%B5%8Bagent/docs/source_probe_report.md) 的人工确认结论，围绕**「核心层零 Windows 依赖、个性化家底可插拔、全配置驱动、事务级防漏报」**四大工程准则设计。确认本设计后即可开通 API Key 并进入分阶段编码实现。

---

## 1. 总体架构与跨平台解耦设计

### 1.1 三层物理隔离架构（支持未来一键迁云 7×24 运行）

为确保后期拔除本地家底模块、迁移至 Linux 云服务器或容器环境时**核心业务代码零改动**，系统按职责划分为物理隔离的三层：

1. **外部调度适配层（`deploy/`）**：
   * 仅负责宿主环境的定时触发、虚拟环境激活与日志标准流重定向。
   * MVP 阶段提供 `deploy/windows/`（PowerShell 启动器 + Windows 计划任务注册脚本，启用**唤醒运行 + 错过补跑**）；未来迁云只需替换为 Linux `crontab` / `systemd` 或 Docker `CMD`，不触碰 `src/`。
2. **核心业务流水线层（`src/strategy_monitor/core/`，100% OS-Agnostic）**：
   * 纯跨平台 Python 标准库（`pathlib`、`sqlite3`、`smtplib`、显式 `encoding="utf-8"`）与跨平台三方库（`httpx`、`feedparser`、`beautifulsoup4`、`pydantic`、`openai`、`jinja2`）。
   * **严禁引入** `pywin32`、Windows 注册表、反斜杠硬编码路径或 `schtasks` 系统调用。
3. **可插拔个性化上下文层（`src/strategy_monitor/context/`）**：
   * 定义抽象协议 `ContextProvider`：开启时挂载 `LocalInventoryProvider`（按白名单提取 `.md`/`.txt` 标题级摘要与其余格式文件名登记）；关闭或迁云时自动挂载 `NullContextProvider`（返回空上下文），核心分析与渲染链路无需任何 `if sys.platform == "win32"` 判断。

```mermaid
flowchart TD
    subgraph Schedulers["1. 调度适配层 (可替换，与业务解耦)"]
        WinTask["Windows 计划任务 (唤醒运行 + 错过补跑)"]
        ManualCLI["手动命令行触发 (调试 / 录屏验收)"]
        CloudCron["Linux Cron / 云端容器 (未来 7x24 迁移)"]
    end

    CLI["统一跨平台入口: python -m strategy_monitor run"]
    WinTask --> CLI
    ManualCLI --> CLI
    CloudCron -.-> CLI

    subgraph Core["2. 核心业务层 (src/strategy_monitor/core - 零 Windows 依赖)"]
        NetGuard["网络就绪探活器 (休眠唤醒阶梯退避重试)"]
        Collector["四层并发采集器 (直连保底 + 代理增强单源降级)"]
        PreFilter["两级本地关键词预筛 (垂直直通 / 综合预筛 / 36氪出海强平台预筛)"]
        DiffEngine["SQLite 状态存储与双轨 Diff (首次建基线 / 新闻指纹 / App三字段Diff)"]
        Analyzer["平台策略分析引擎 (OpenAI 兼容接口 -> 百炼 qwen-plus)"]
        RuleGuard["代码层规则强校验 (L3传闻禁升P0 + 原始URL防幻觉核验)"]
        Renderer["Jinja2 一源双渲染 (HTML 邮件 + Markdown/JSON 本地归档)"]
        Notifier["163 SMTP 邮件送达 & 事务状态提交 / 异常告警兜底"]
    end

    subgraph Plugin["3. 可插拔个性化层 (context/)"]
        LocalInv["LocalInventoryProvider (白名单 MD/TXT 标题级提取)"]
        NullInv["NullContextProvider (关闭或云端部署自动挂载)"]
    end

    CLI --> NetGuard --> Collector --> PreFilter --> DiffEngine
    DiffEngine -->|"首次运行 Baseline"| Renderer
    DiffEngine -->|"常规增量 Incremental"| Analyzer
    LocalInv -.->|"轻量标题摘要燃料 (原文不出本地)"| Analyzer
    NullInv -.-> Analyzer
    Analyzer --> RuleGuard --> Renderer --> Notifier
```

---

## 2. 目录与模块划分

```text
跨境电商竞品监测agent/
├── .env.example                     # 脱敏环境变量模板（.env 真文件被 .gitignore 强隔离）
├── pyproject.toml                   # uv / PEP 621 跨平台依赖声明
├── config/                          # 全配置驱动中心（零硬编码）
│   ├── settings.yaml                # 网络重试、超时、代理策略、LLM 参数、归档与邮件开关
│   ├── taxonomy.yaml                # 5 大平台词典（含正负向词）、8 大策略维度、分级准则
│   ├── sources.yaml                 # 经探针确认的 20 个默认启用信源 + 备选源配置
│   └── inventory.yaml               # 可插拔本地家底开关、白名单路径与隐私排除规则
├── src/
│   └── strategy_monitor/
│       ├── __init__.py
│       ├── __main__.py              # 支持 python -m strategy_monitor
│       ├── cli.py                   # CLI 参数解析 (run / probe / inspect-inventory)
│       ├── config.py                # YAML + .env 加载与 Pydantic v2 强类型校验
│       ├── models.py                # 全局领域模型 (RawItem, AppState, DiffBundle, BriefReport)
│       ├── core/
│       │   ├── network.py           # 休眠唤醒网络探活 + 双通道 HTTP 客户端封装
│       │   ├── collectors/          # 四类采集器 (rss.py, html_shein.py, html_letschuhai.py, itunes.py)
│       │   ├── prefilter.py         # 本地平台与跨境关键词分级预筛器
│       │   ├── storage.py           # SQLite 单文件状态库 (WAL 模式，事务级防漏报)
│       │   ├── diff_engine.py       # 首次建基线判定 + 新闻指纹去重 + L3 App 三字段 Diff
│       │   ├── analyzer.py          # OpenAI 兼容客户端 + 平台三问 Prompt + 代码层分级纠偏
│       │   ├── renderer.py          # Jinja2 渲染器 (HTML 邮件 / 纯文本 / Markdown 简报)
│       │   ├── archiver.py          # 本地 Markdown 简报与 JSON 快照落盘归档
│       │   ├── notifier.py          # 163 邮箱 SMTP_SSL 发送器（正常简报 / 基线确认 / 异常告警）
│       │   └── pipeline.py          # 端到端主流程编排与全局异常捕获兜底
│       ├── context/
│       │   ├── base.py              # ContextProvider 抽象协议
│       │   └── local_inventory.py   # 白名单扫描（仅解析 MD/TXT 标题，严拒密钥与排除项）
│       └── templates/
│           ├── email_brief.html.j2  # 策略简报 HTML 邮件模板（内联样式，多客户端兼容）
│           ├── brief.md.j2          # 本地 Markdown 简报归档模板
│           ├── email_baseline.html.j2 # 首次运行「基线已建立」确认邮件模板
│           └── email_alert.html.j2  # 运行异常告警邮件模板
├── deploy/
│   └── windows/                     # 仅 Windows 本地调度使用（迁云可直接丢弃）
│       ├── run_monitor.ps1          # 计划任务执行包装脚本
│       └── register_task.ps1        # 一键配置计划任务（唤醒运行 + 错过补跑）
├── tools/
│   └── probe_sources.py             # 已交付的前置数据源探针工具
├── tests/                           # pytest 全链路单元与集成测试套件
└── data/                            # 运行时本地数据目录（已入 .gitignore）
    ├── state.sqlite3                # SQLite 单文件状态与历史指纹库
    ├── archives/                    # 按日期归档目录 (YYYY-MM-DD/brief.md, snapshot.json)
    └── logs/                        # 滚动运行日志
```

---

## 3. 已锁定的数据源与两级本地预筛设计

### 3.1 四层 20 个默认启用数据源（对齐探针确认结论）

| 层级 | 默认启用数量 | 已锁定数据源清单 | 网络通道与容错策略 | 默认信源置信度 |
| :--- | :---: | :--- | :--- | :---: |
| **L1 保底主力层** | **6 个** | ① 白鲸出海 RSS<br>② 蓝海亿观网 RSS<br>③ 虎嗅网 RSS<br>④ 钛媒体 RSS<br>⑤ 雷峰网 RSS<br>⑥ **36氪出海 (`/recent` 静态页)** | **原生国内直连**（不依赖代理）；`36氪出海` 列表无发布时间戳，按**首次抓取入库时间**建立基线与增量去重 | `L2 权威媒体` |
| **L1+ 代理增强层** | **5 个** | ⑦ Google News 北美/全球五平台策略源<br>⑧ Google News 东南亚电商策略源<br>⑨ Google News 五平台中文聚合源<br>⑩ Tech in Asia RSS<br>⑪ Marketplace Pulse Atom | 优先走配置代理（或 TUN 通路），**超时/不可达自动单源降级跳过**并记录运行健康度，绝不阻塞主流程 | `L2 权威媒体` |
| **L2 官方补充层** | **2 个** | ⑫ SHEIN Group 官方 Newsroom<br>⑬ TikTok 官方 Newsroom (`site:` 定向 RSS) | 免登录公开源，单源超时自动降级跳过 | **`L1 官方实锤`** |
| **L3 结构化验证层** | **7 个 App** | ⑭ TikTok Shop Seller Center (`US`)<br>⑮ Lazada 消费者主端 (`SG`)<br>⑯ Lazada Seller Center (`SG`)<br>⑰ Temu 消费者主端 (`US`)<br>⑱ SHEIN 消费者主端 (`US`)<br>⑲ Shopee 消费者主端 (`SG`)<br>⑳ Shopee Seller Center (`SG`) | **原生国内直连**（iTunes Lookup JSON 免鉴权），覆盖五大平台消费者端+官方商家端组合 | **`L1 官方实锤`** |

### 3.2 本地两级关键词预筛逻辑（`prefilter.py`）

为解决综合媒体噪音及 **`36氪出海` 混有国内电商与非电商出海内容**的问题，在入库/送大模型前按信源绑定三档预筛规则（词表全部在 `config/taxonomy.yaml` 配置）：

1. **`none`（垂直跨境源全量保留）**：
   * 适用：**白鲸出海、蓝海亿观网**、Google News 定制源、Marketplace Pulse、L2 官方源。
2. **`platform_strict`（强平台与跨境锚定预筛 —— 专用于 `36氪出海`）**：
   * **放行条件**：标题或摘要必须命中 **五大目标跨境平台专属词**（`TikTok Shop` / `TK小店` / `TikTok电商`、`Temu` / `多多跨境` / `拼多多跨境`、`SHEIN` / `希音`、`Shopee` / `虾皮`、`Lazada` / `来赞达`），或同时命中 **跨境限定词 + 电商策略词**（如 `跨境电商`、`全托管`、`半托管`、`小额豁免` / `T86`）。
   * **防混入规则**：单独出现 `"拼多多"`（未伴随 `跨境` / `Temu` / `海外` / `出海`）、或仅提及国内电商（微信小店、淘宝、京东、抖音国内商城）及非电商出海（车企、光伏、短剧、硬件出海）的条目**一律本地拦截丢弃，不入池**。
3. **`platform_or_crossborder`（综合商业科技媒体预筛 —— 用于 `虎嗅 / 钛媒体 / 雷峰网 / Tech in Asia`）**：
   * 在 `platform_strict` 放行规则基础上，额外放行包含 `出海四小龙`、`Amazon Haul`（低价商城对标博弈）等跨境平台竞争专题的稿件，过滤宏观证券、手机汽车、国内餐饮等无关报道。

---

## 4. 状态存储（SQLite）、首次建基线与双轨 Diff 设计

### 4.1 SQLite 单文件数据库表结构（`data/state.sqlite3`）

采用 Python 内置 `sqlite3`（开启 `WAL` 日志模式保障读写稳健），共设计 3 张核心表：

1. **`runs`（运行历史与基线状态表）**：
   * 字段：`run_id` (PK)、`started_at`、`finished_at`、`mode` (`baseline` / `incremental` / `dry_run`)、`status` (`running` / `completed` / `failed`)、`sources_ok`、`sources_degraded`、`new_article_count`、`app_change_count`、`highest_severity`、`email_sent`、`archive_dir`、`error_summary`。
2. **`seen_articles`（新闻/公告历史指纹表）**：
   * 字段：`article_uid` (PK)、`canonical_url` (UNIQUE，剥离 `utm_*`/`spm` 等追踪参数)、`title_hash` (INDEX，归一化标题 SHA-256)、`source_id`、`layer`、`confidence_tier`、`title`、`published_at`、`first_seen_at`、`committed_run_id`。
3. **`app_snapshots`（L3 App 状态基线与变更历史表）**：
   * 字段：`snapshot_id` (PK)、`source_id` (INDEX)、`track_id`、`platform`、`track_name`、`version`、`release_date`、`release_notes`、`is_boilerplate`、`captured_at`、`committed_run_id`。

> [!TIP]
> **事务级防漏报机制（关键可靠性设计）**：新抓到的增量文章与新 App 版本在采集阶段仅存于内存 `DiffBundle`（或 `committed_run_id = NULL` 暂存态）；**只有当大模型分析完成且邮件发送/本地归档成功后**，才在同一 SQLite 事务中写入 `committed_run_id` 并标记 `runs.status = 'completed'`。若中途因网络闪断或 API 欠费失败，已读基线不会推进，修复后重跑绝不漏掉当日重磅动态。

### 4.2 首次运行建基线 vs 常规增量双轨 Diff 流程

```mermaid
flowchart LR
    Start["启动运行"] --> CheckDB{"SQLite 是否存在已完成基线?"}

    CheckDB -->|"否 (首次运行 First-Run)"| BaseSave["全量采集 + 本地预筛 -> 写入初始文章指纹与 7 个 App 基线快照"]
    BaseSave --> BaseArchive["归档首日 JSON/Markdown 基线快照"]
    BaseArchive --> BaseMail["发送 [基线已建立] 确认邮件 (不调大模型轰炸存量旧闻)"]

    CheckDB -->|"是 (第 2 次起 Incremental)"| TrackA["轨道 A (新闻/公告): canonical_url + title_hash 双指纹去重提取新增"]
    CheckDB -->|"是 (第 2 次起 Incremental)"| TrackB["轨道 B (7 个 App): 对比上次快照的 trackName + version + 有效 releaseNotes"]
    TrackA --> Merge["组装当日增量信号池 + 可选家底摘要 -> 送入 qwen-plus 分析"]
    TrackB --> Merge
    Merge --> Deliver["渲染发送策略简报 + 归档 MD/JSON + 事务提交新基线"]
```

### 4.3 L3 App 三字段精细化 Diff 规则

针对锁定的 **7 个核心 App**，对比上次已提交基线快照：

| 变更类型 | 触发条件 | 策略处置方式 |
| :--- | :--- | :--- |
| **高优策略变更** | **`trackName` 发生变化**（如新增 `12.12 Birthday Sale`、`All Shipping On Us`）**或** `version` 更新且 `releaseNotes` **非纯修 Bug 模板** | 标记为**实质变更信号**（置信度 `L1 官方实锤`），送入大模型参与策略打标与重点解读，并在简报第 4 节高亮展示新旧对比 |
| **常规发版折叠** | 仅 `version` 更新，但 `releaseNotes` 命中纯修 Bug/通用套话模板 | **不送大模型做深度长评**，仅在简报第 4 节一行折叠登记版本号跳变（体现发版频率，不制造噪音） |
| **无变化** | `trackName`、`version`、有效 `releaseNotes` 均未变化 | 静默跳过；若当日 7 个 App 均无实质更新，简报第 4 节输出一行极简平稳提示 |

---

## 5. 可插拔本地家底地图设计（严守隐私红线）

1. **白名单与双重排除护栏**：
   * 仅遍历 `config/inventory.yaml` 配置的三个白名单路径（`D:\antigravity\个人资料`、`D:\antigravity` 下项目文件夹、`C:\Users\王琳涵\Documents\ChatGPT`）。
   * **业务排除规则**：路径或文件名命中 `简历`、`resume`、`CV`、`论文`、`thesis`、`作业`（以及本仓库自身的 `.git/`、`.venv/`、`data/`）直接跳过。
   * **代码级安全硬护栏（不可通过配置绕过）**：凡匹配 `.env`、`.env.*`、`*.pem`、`*.key`、`*.pfx`、`*secret*`、`*credential*`、`*token*`、`*password*` 的文件，在调用任何文件打开操作前**强制硬拒绝**。
2. **严格按格式分级的本地提取策略（原文绝不出本地）**：
   * **`.md` / `.markdown`**：流式读取前 N 行（默认上限 300 行），仅正则提取 `#` ~ `###` 标题文本（自动忽略代码块内 `#` 注释），每文件最多保留前 8 个标题，**零正文段落读取**。
   * **`.txt`**：仅流式检查前 50 行，提取首行非空短标题及形如 `一、` / `1.` / `【...】` 的大纲标题行（单行截断 ≤ 60 字），**严禁整段文本读取或拼接**。
   * **其他所有格式（`.xlsx`、`.docx`、`.pdf`、`.pptx`、`.py`、`.csv` 等）**：**绝对不调用 `open()` 读取文件内容**，仅登记 `文件名 + 扩展名类型 + 所属子目录类别`。
3. **透明可审计与可插拔挂载**：
   * 每次盘点结果在本地落盘一份 `data/inventory_map_preview.json`，你随时可以打开肉眼核验“没有任何一句原文正文”。
   * 当 `inventory.enabled: true` 时，本地先按关键词计算当日新增动态与家底条目的轻量相关度，仅将匹配的少量元数据摘要注入大模型以生成第 5 节「结合家底/关注点的延伸提示」；当 `enabled: false` 或云端运行时，第 5 节自动隐藏，前 4 节团队级策略简报 100% 独立完整。

---

## 6. 大模型策略分析引擎与防跑偏控制

### 6.1 统一 OpenAI 兼容接入与 Token 预算控制
* 通过 `.env` 配置 `LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1`、`LLM_MODEL=qwen-plus`、`LLM_API_KEY=...`（可选配置 `LLM_LIGHT_MODEL=qwen-turbo`），底层仅调用官方 `openai` SDK，零厂商绑定。
* **单次输入容量门控**：每条资讯仅向大模型投喂 `标题 + 信源名 + 信源置信度 + 发布时间 + 精简摘要（截断 ≤ 220 字）+ 原始 URL 编号`；若偶发长假补跑导致单次新增超过 45 条，先用 `qwen-turbo`（或分批初筛）筛出策略相关事件，再由 `qwen-plus` 统一归并输出终版简报，将日常单次消耗稳定控制在 PRD 预估的 **1.5 万 Input + 3,000 Output Tokens** 以内。

### 6.2 结构化输出与代码层规则双保险
大模型按 Pydantic JSON Schema 输出结构化简报数据，并在**代码层执行三道硬校验**：
1. **事件归并与置信度取高**：同一事件多篇媒体报道归并为一个策略事件卡片，保留全部原始媒体链接，事件置信度由代码根据绑定信源自动计算 `max(L1 > L2 > L3)`。
2. **`L3 传闻` 禁升 `P0` 硬约束**：若某归并事件的最高信源置信度仅为 `L3 自媒体/传闻`，即使大模型将其重要度判为 `P0`，**代码层强制将其降级修正为 `P1`（并在标签注明 `P1 重要关注·待核实`）**。
3. **“平台策略运营三问”必填与 URL 防幻觉校验**：
   * 每个重点动态卡片强制校验 `platform_intent`（平台意图）、`ecosystem_impact`（商家/达人/用户双边生态影响）、`strategy_implications`（策略运营团队应对/排查选项）三项非空，杜绝退化为“卖家开店攻略”。
   * 代码层核对大模型输出的每一条溯源 URL 必须存在于本次采集输入池中，任何编造链接一律剔除或回退绑定原始信源链接。

---

## 7. 定时调度、邮件送达、归档与容错兜底

1. **休眠唤醒与网络就绪重试（`network.py` + `deploy/windows/`）**：
   * Windows 计划任务配置 `WakeToRun=True`（唤醒计算机运行）+ `StartWhenAvailable=True`（错过计划时间后尽快补跑）。
   * Python 启动后首先执行 `wait_for_network_ready()`：以 `2s → 4s → 8s → 10s → 10s → 10s`（最长约 45s）探测国内直连高可用端点（`itunes.apple.com` / `www.baijing.cn`），确认网卡唤醒连网后再开始正式采集，彻底规避休眠刚唤醒瞬间的假性断网误报。
2. **163 SMTP 邮件送达与动态级别前缀（`notifier.py`）**：
   * 采用 `SMTP_SSL`（`smtp.163.com:465`），发送 `multipart/alternative`（美观内联 CSS HTML 正文 + 纯文本兜底），自动挂载最高异动标签：
     * `[P0异动]` / `[P1关注]` / `[常规平稳]` / `[基线已建立]` / `[运行异常告警]`。
3. **本地双格式归档（`archiver.py`）**：
   * 每次运行在 `data/archives/YYYY-MM-DD/` 下同时生成：
     * `brief_HHMMSS.md`（供直接阅读复盘的完整 Markdown 策略简报）
     * `snapshot_HHMMSS.json`（含原始抓取条目、单源耗时/降级记录、App 快照与结构化分析结果的完整 JSON 快照）
4. **分级容错与禁止静默失败**：
   * **单源失败**：记录告警日志并在简报页脚披露“信源健康度摘要”（如 `今日成功 18/20，2 个海外增强源自动降级跳过`），主流程正常送达。
   * **核心链路失败**（如网络探活超时、全部保底源不可用、大模型重试后仍失败）：**回滚/保留未提交的指纹基线**，记录详细堆栈至 `data/logs/`，并自动发送 `[运行异常告警]` 邮件通知排查；若连 SMTP 本身也发送失败，则写入本地高优错误文件并以非零退出码让计划任务留下明确错误状态码。

---

## 8. 分阶段实施与测试验收计划（对齐 `AGENTS.md`）

为严格执行 *“每次改动必须编写/更新测试并全部通过、每次改动必须创建对应 Git Commit”* 的工程规范，后续开发拆分为 **5 个可独立测试验收的增量提交阶段**：

| 阶段 | 交付模块 | 核心测试验收项（`pytest`） | 对应 Git Commit 粒度 |
| :---: | :--- | :--- | :--- |
| **M1** | 配置中心、领域模型与 `.env.example` 模板 | YAML/环境变量 Pydantic 校验、非法配置拦截、平台/维度枚举完整性测试 | `feat(config): ...` |
| **M2** | 网络探活、四类采集器与两级本地预筛器 | 休眠网络退避重试、单源超时降级、WAF 识别、**36氪出海与综合媒体防国内电商混入预筛测试** | `feat(collector): ...` |
| **M3** | SQLite 状态库、首次建基线与双轨 Diff 引擎 | 首次运行建基线判定、URL/标题双指纹去重、**L3 7 个 App 三字段 Diff 与纯修 Bug 过滤**、失败不推进基线事务测试 | `feat(diff): ...` |
| **M4** | 可插拔本地家底模块与大模型策略分析引擎 | **隐私红线测试（断言禁读 `.env`/排除项/非 MD-TXT 正文）**、可插拔开关、`L3 传闻` 强制封顶 `P1` 与 URL 防幻觉测试 | `feat(analyzer): ...` |
| **M5** | Jinja2 渲染、163 SMTP 通知、本地归档、CLI 与 Windows 计划任务脚本 | HTML/MD/JSON 渲染与归档测试、动态邮件标题与异常告警邮件测试、CLI `--dry-run` / 全链路端到端集成测试 | `feat(delivery): ...` |

---

## 9. 进入开发前的确认事项

1. **设计评审确认**：请审阅以上架构划分、SQLite 表结构、两级预筛与防漏报事务机制是否符合你的预期？
2. **默认定时运行时间**：Windows 计划任务脚本默认每天几点触发比较符合你的看报习惯（例如 **每天早上 `08:00`** 或 **`08:30`**）？
3. **`.env` 凭据准备提示**：设计确认后，我们进入开发与联调前，你只需在项目根目录本地创建 `.env`（我会先提交脱敏模板 `.env.example`），填入阿里云百炼 `qwen-plus` 的 `LLM_API_KEY` 以及 163 邮箱的 `SMTP_USER`、`SMTP_AUTH_CODE`、`MAIL_TO`（遵守安全准则，我全程绝不读取你的 `.env` 文件）。
