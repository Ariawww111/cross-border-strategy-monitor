# 跨境电商平台策略竞品监测 Agent — 前置抓取探针实测报告（v0.1）

> [!NOTE]
> **探测执行时间**：`2026-12-11 05:45:50 UTC`（本地时间 `2026-12-10 23:45`）  
> **探测脚本与配置**：[probe_sources.py](file:///d:/antigravity/跨境电商竞品监测agent/tools/probe_sources.py) / [probe_candidates.yaml](file:///d:/antigravity/跨境电商竞品监测agent/config/probe_candidates.yaml)  
> **实测规模**：共探测 **27 个** 四层候选信源（含 4 个典型反爬/低信噪比淘汰对照组），其中 **24 个技术可达**，最终推荐锁定 **19 个主力/增强信源 + 4 个可插拔备选源**。

---

## 1. 主机网络环境诊断与重要发现

在实测过程中，探针对当前主机同时执行了 `direct`（`trust_env=False`，不走显式 HTTP 代理）与 `proxy`（显式指定 `http://127.0.0.1:7897`）双通道对比，并完成了只读 DNS 诊断：

1. **当前主机网络特征**：本地代理端口 `127.0.0.1:7897` 处于监听状态，且开启了 **TUN 虚拟网卡分流模式**（海外域名解析返回 `198.18.0.0/15` Fake-IP，因此 `trust_env=False` 下海外源同样经由网卡层透明分流可达）。
2. **休眠唤醒/云端迁移的工程启示**：
   * 若电脑从休眠被计划任务唤醒时代理客户端尚未就绪，或未来迁移至无海外代理的国内云主机，`L1+` 与海外 `L2` 信源将超时，而 **原生国内直连源（ICP 备案国内媒体 + Apple iTunes 国内 CDN）仍 100% 可达**。
   * 因此下表严格区分了 **「原生国内直连」** 与 **「依赖代理增强（失败自动降级跳过）」**，确保无代理极端环境下核心链路绝不阻塞。

---

## 2. 四层数据源实测明细总表

### 2.1 L1 保底主力层（原生国内直连，无代理保底）

| 信源名称 | 实测状态 & 耗时（直连 / 代理） | 返回格式 | 单次条数 | 最新内容时间 (UTC) | 实测更新频率 | 策略词命中 | 实测样本标题 | 建议结论 |
| :--- | :--- | :--- | :---: | :--- | :--- | :---: | :--- | :--- |
| **白鲸出海 RSS** | `200 OK` (2.7s / 2.9s) | `RSS 2.0` | 20 | `2026-12-11 05:37` | 实时日更 (~18.4篇/天) | **6/20** | *TikTok Shop 美国站达人邀约回复率不到 5%，素材本地化到底差在哪？* | **推荐锁定** |
| **蓝海亿观网 RSS** | `200 OK` (3.5s / 3.5s) | `RSS 2.0` | 10 | `2026-12-11 02:39` | 日更 (~3.3篇/天) | **7/10** | *俄罗斯跨境网购新税推动外国卖家海外仓与物流服务需求翻倍* | **推荐锁定** |
| **虎嗅网 RSS** | `200 OK` (3.0s / 3.2s) | `RSS 2.0` | 66 | `2026-12-11 05:35` | 实时日更 (~116篇/天) | 0/66 (综合商业) | *蜜雪冰城开始卖现磨咖啡，瑞幸开始卖珍珠奶茶…*（覆盖大厂出海深度稿） | **推荐锁定** |
| **钛媒体 RSS** | `200 OK` (3.6s / 4.1s) | `RSS 2.0` | 18 | `2026-12-11 05:09` | 实时日更 (~125篇/天) | 0/18 (科技全球化) | *「年度全球化公司」榜单正式揭晓 \| 2026 EDGE AWARDS* | **推荐锁定** |
| **雷峰网 RSS** | `200 OK` (6.1s / 6.6s) | `RSS 2.0` | 20 | `2026-12-11 03:18` | 实时日更 (~18.3篇/天) | **2/20** | *独家丨AI 服装平台 CREABRA 启动新一轮融资…*（常有跨境大厂独家） | **推荐锁定** |
| **36氪出海 (`/recent`)** | `200 OK` (2.3s / 2.3s) | `SSR HTML` | 10 | 列表页无时间戳 | 日更级（首次见时间建基线） | **8/10** | *“申诉优赔”单日补偿商家超千万元，拼多多如何当好平台守门员和裁判员？* | **备选可插拔** |
| **界面新闻 RSS** | `200 OK` (2.6s / 2.1s) | `RSS 2.0` | 30 | `2026-12-11 05:13` | 极高频 (~580篇/天) | 0/30 | 宏观/证券快讯占比极高，跨境信噪比偏低 | **备选（默认关）** |
| **36氪主站 `/feed`** | `200` **WAF 拦截** | `JS WAF HTML` | 0 | - | - | - | 阿里云动态 JS WAF (`acw_sc__v2`) 返回 HTML 验证页，非 XML | **淘汰** |
| **雨果跨境 `/feed`** | `HTTP 404` | `HTML 404` | 0 | - | - | - | 无公开原生 RSS（亿恩网/AMZ123/DNY123 实测同为 404） | **淘汰** |

> [!TIP]
> **L1 层过滤策略建议**：对于**虎嗅、钛媒体、雷峰网**这类综合科技商业 RSS，采集入库前在代码层先过一道**「5 大平台名 + 跨境核心词」本地轻量预筛**，只将命中跨境电商相关条目送入大模型，可大幅节省 Token 并提升简报纯度。

---

### 2.2 L1+ 增强层（海外一手媒体与定制搜索 RSS，不可达自动降级）

| 信源名称 | 实测状态 & 耗时（直连 / 代理） | 返回格式 | 单次条数 | 最新内容时间 (UTC) | 实测更新频率 | 策略词命中 | 实测样本标题 | 建议结论 |
| :--- | :--- | :--- | :---: | :--- | :--- | :---: | :--- | :--- |
| **Google News（北美/全球五平台策略源）** | `200 OK` (2.2s / 2.2s) | `RSS 2.0` | 58 | `2026-12-11 04:04` | 实时日更 (~8.3篇/天) | **47/58** | *Cross-Border D2C, Temu-Shein Pivot, Suburbia: Week in E-Commerce* | **推荐锁定** |
| **Google News（东南亚电商策略源）** | `200 OK` (2.1s / 2.1s) | `RSS 2.0` | 51 | `2026-12-11 04:04` | 日更 (~7.3篇/天) | **46/51** | *TikTok Shop to launch in South Korea next year - Inside Retail Asia* | **推荐锁定** |
| **Google News（五平台中文聚合源）** | `200 OK` (2.0s / 2.0s) | `RSS 2.0` | 64 | `2026-12-11 05:39` | 实时日更 (~9.0篇/天) | **58/64** | *希音SHEIN盈利能力分析：最新业绩、经营效率与增长动力 - 凤凰网财经* | **推荐锁定** |
| **Tech in Asia RSS** | `200 OK` (2.2s / 2.1s) | `RSS 2.0` | 36 | `2026-12-11 04:00` | 实时日更 (~32篇/天) | **4/36** | *Shopee, Tokopedia enter healthtech’s turf but face tough odds* | **推荐锁定** |
| **Marketplace Pulse Atom** | `200 OK` (1.8s / 1.8s) | `Atom 1.0` | 20 | `2026-12-10 15:30` | 深度精更 (~12天/篇) | **18/20** | *Marketplace Pulse Launches Seller Intelligence Platform* | **推荐锁定** |
| **Momentum Works RSS** | `200 OK` (3.3s / 2.9s) | `RSS 2.0` | 10 | `2026-11-27 03:52` | 周更级 (~2.3天/篇) | **6/10** | *Why Chinese retailers fail to copy Sam’s Club* | **备选可插拔** |

---

### 2.3 L2 官方补充层（免登录公开官方源，信源置信度直标 `L1 官方实锤`）

| 信源名称 | 实测状态 & 耗时 | 返回格式 | 单次条数 | 最新内容时间 (UTC) | 实测更新频率 | 实测发现与技术说明 | 建议结论 |
| :--- | :--- | :--- | :---: | :--- | :--- | :--- | :--- |
| **SHEIN Group 官方 Newsroom** (`sheingroup.com/newsroom/`) | `200 OK` (1.9s) | `SSR HTML` | 127 | `2026-12-04` | 官方发稿 (~14天/篇) | 免登录、无反爬，卡片直接带精确日期与分类，含大量**平台化卖家合规培训、物流合作**官方公告 | **推荐锁定** |
| **TikTok 官方 Newsroom 定向源** (`Google News site:newsroom.tiktok.com`) | `200 OK` (2.0s) | `RSS 2.0` | 100 | `2026-12-09` | 官方发稿 | 实测 `newsroom.tiktok.com` 原生列表 API 存在 `403` 签名拦截；改用 `site:newsroom.tiktok.com` RSS 完美绕过限制，100% 官方域名溯源 | **推荐锁定** |
| **PDD Holdings IR RSS** (`investor.pddholdings.com`) | `HTTP 403` | `403 拦截` | 0 | - | - | 官方 IR 网关直接拦截脚本请求 | **淘汰** |
| **Shopee SG 官方 Blog RSS** (`shopee.sg/blog/feed/`) | `200 OK` (1.9s) | `RSS 2.0` | 10 | `2026-12-05` | 日更 (~1篇/天) | 技术可达，但内容全为 *“空气净化器对比、年货饼干推荐”* 等消费者导购软文，零策略价值 | **淘汰** |

---

### 2.4 L3 结构化验证层（iTunes Lookup API，国内直连免鉴权 JSON）

实测发现：除 `version` 与 `releaseNotes` 外，各平台在 App Store 的 **`trackName`（应用商店标题）本身就是极强的策略风向标**（例如直接把免运补贴心智或大促节点写进应用名），且商家端（Seller Center）比消费者端包含更多后台工具迭代信号！

| 平台 | 监测 App 端点 (国家区) | 耗时 | 当前实测 `trackName` 与版本 | 最近发版时间 (UTC) | 纯修 Bug 模板检测 | 实测 `releaseNotes` 摘要 | 建议结论 |
| :--- | :--- | :---: | :--- | :--- | :---: | :--- | :--- |
| **TikTok Shop** | **TikTok Shop Seller Center** (`US`, `1591003012`) | 1.5s | `TikTok Shop Seller Center` **v12.0.0** | `2026-11-20` (21天前) | 是（通用模板） | *We're frequently updating the app in order to give you the best experience...* | **推荐锁定** |
| **TikTok Shop** | **TikTok 主端** (`US`, `835599320`) | 1.5s | `TikTok - Videos, Shop & LIVE` **v48.1.0** | `2026-12-07` (3.3天前) | 是（通用话术） | *Sharing your favorite TikTok content with friends is now a lot easier.* | **备选可插拔** |
| **Lazada** | **Lazada 消费者主端** (`SG`, `785385147`) | 1.7s | `Lazada \| All Shipping On Us` **v8.12.0** | `2026-11-27` (14天前) | **否（实质策略）** | *Don't miss out — Lazada 12.12 Sale... Limited-time price drops on LazFlash...* | **推荐锁定** |
| **Lazada** | **Lazada Seller Center** (`SG`, `1315605408`) | 1.6s | `Lazada Seller Center` **v3.58.1** | `2026-12-04` (6.9天前) | 是（纯修 Bug） | *Bug fixes, performance optimization, and improved user experience* | **推荐锁定** |
| **Temu** | **Temu 消费者主端** (`US`, `1641486558`) | 1.4s | `Temu: Shop Like a Billionaire` **v5.3.0** | `2026-12-07` (3.9天前) | 是（通用模板） | *We're committed to providing you with the best shopping experience!* | **推荐锁定** |
| **SHEIN** | **SHEIN 消费者主端** (`US`, `878577184`) | 1.4s | `SHEIN - Shopping Online` **v15.7.8** | `2026-12-07` (4.1天前) | **否（多条说明）** | *1. We've fixed some issues... 2. More surprises are waiting for you to explore!* | **推荐锁定** |
| **Shopee** | **Shopee 消费者主端** (`SG`, `959840394`) | 1.4s | `Shopee 12.12 Birthday Sale` **v3.87.12** | `2026-12-04` (6.8天前) | **否（功能更新）** | *- Image search improvements and bugs fixes...* | **推荐锁定** |
| **Shopee** | **Shopee Seller Center** (`SG`, `6749287561`) | 1.4s | `Shopee Seller Center` **v3.62.76** | `2026-12-03` (7.7天前) | **否（卖家工具）** | *- Improved communication channels between sellers and customers. - Enhanced bulk...* | **推荐锁定** |

---

## 3. 基于探针实测的 3 项技术微调建议（待你拍板后写入技术设计）

1. **L3 App Diff 增加 `trackName`（商店标题）变更监测 + 双端覆盖**：
   * 探针实测表明 Lazada (`All Shipping On Us`) 和 Shopee (`12.12 Birthday Sale`) 会通过修改 App 标题直接透出补贴与大促心智，且 TikTok Shop / Lazada / Shopee 均有官方 **Seller Center App**。建议将上述 **7 个核心 App（5 平台主端/商家端组合）** 全部纳入 `L3`，同时 Diff `trackName`、`version` 和过滤纯修 Bug 模板后的 `releaseNotes`。
2. **L1 综合商业源增加「本地关键词预筛门槛」**：
   * **白鲸出海、蓝海亿观网**属于垂直源可全量入池；**虎嗅、钛媒体、雷峰网**日发文量大，建议在采集落库前先匹配五大平台及跨境关键词，未命中条目直接丢弃，既防噪音又省大模型 Token。
3. **L1 是否开启 `36氪出海 (letschuhai.com/recent)` 静态页补充**：
   * 因 36氪主站 `/feed` 有阿里云 JS WAF 拦截，而独立的 `36氪出海` 静态页无反爬且垂直度极高（实测 8/10 命中出海/拼多多商家政策），唯一小瑕疵是列表页不含精确发布时间戳（可按首次抓取时间建基线去重）。你看是否一并开启作为 L1 默认源，还是只保留纯标准 RSS？
