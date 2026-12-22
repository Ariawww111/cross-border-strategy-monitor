# 跨境电商平台策略竞品监测 Agent（Cross-Border Strategy Monitor Agent）

面向跨境电商战略与平台策略运营团队的自动化竞品监测 Agent：每日自动采集 **TikTok Shop、Lazada、Temu、SHEIN、Shopee** 五大平台的多层公开信源与 iOS App 版本变更，经双轨去重、大模型策略博弈拆解与代码级防幻觉校验后，自动生成带分级标签（`P0`/`P1`/`常规`）的 HTML 策略简报并推送至邮箱。

---

## 核心亮点

- **全配置驱动监测体系（5 大平台 × 8 大策略维度）**：覆盖补贴与价格政策、商家佣金与扶持、流量与达人佣金、托管模式、类目扩张、物流时效、大促玩法、美国与东南亚合规；所有平台词典、信源清单、阈值规则由 `config/*.yaml` 驱动，零硬编码。
- **四层免费公开信源 + 弹性降级采集（20 个探针实测启用源）**：
  - `L1` 国内跨境/科技媒体直连 RSS & HTML（无代理保底主力）
  - `L1+` 定制 Google News RSS（海外视角增强，代理不可用时自动单源降级跳过）
  - `L2` 官方 Newsroom / 定向公告源（含娱乐噪声黑名单预筛与审计日志）
  - `L3` iTunes Lookup API（监测 5 大平台 7 个核心 App 商店标题、版本号与更新说明，自动折叠常规 Bugfix）
- **双轨增量 Diff & 事务级防漏报（SQLite WAL）**：
  - 首次运行仅建基线并发送「基线已建立」确认邮件，避免存量旧闻轰炸；
  - 新闻类采用 URL 规范化 + 标题指纹双轨去重，App 类采用三字段结构化 Diff；
  - 仅在分析、归档、发信全链路成功后才提交 SQLite 已读基线，异常失败时自动发告警邮件且不丢增量信号。
- **平台策略分析引擎 + 代码级强校验防幻觉（Rule Guard）**：
  - 采用 OpenAI 兼容协议接入（默认百炼 `qwen3.8-flash`），零厂商绑定；大批量积压（>45 条）自动先由轻量模型初筛控成本；
  - 强制每张重点事件卡片回答**「平台策略运营三问」**（平台意图 / 双边生态影响 / 策略启示与应对选项）；
  - 硬规则护栏：同事件多源归并取最高置信度（`L1 > L2 > L3`）、`L3` 自媒体传闻严禁升为 `P0`、自动剔除模型编造的幻觉 URL 并回绑真实输入溯源链接；
  - 容错机制：JSON 语法/截断异常自动纠偏重试 1 次；单张卡片校验失败先重试 1 次，仍失败则丢弃该卡并记日志，不阻塞其余卡片生成简报。
- **三层物理隔离 & 可插拔隐私上下文**：
  - 核心业务层（`src/strategy_monitor/core/`）100% 跨平台、零 Windows 依赖；
  - 本地知识库上下文（`context/`）支持一键插拔，仅提取白名单 `.md`/`.txt` 标题大纲，严禁读取 `.env`、密钥、简历、论文及正文内容。
- **无人值守交付闭环**：Windows 计划任务（唤醒运行 + 错过补跑）+ 网络就绪阶梯退避探活 + Jinja2 一源双渲染（HTML 邮件 & Markdown/JSON 本地归档）+ 163 SMTP 自动端口回退（465 → 994）。

---

## 系统架构

```mermaid
flowchart TD
    Scheduler["定时调度 / 手动 CLI\n(Windows Task Scheduler / Cron / CLI)"] --> NetProbe["网络就绪探活\n(休眠唤醒阶梯退避)"]
    NetProbe --> Collector["四层并发采集 + 两级本地预筛\n(L1直连 / L1+海外降级 / L2官方 / L3 App)"]
    Collector --> Diff["SQLite WAL 双轨 Diff\n(首次建基线 / URL+标题指纹 / App三字段Diff)"]
    Diff -->|"Baseline 首次运行"| RenderBase["基线确认邮件 + 本地归档"]
    Diff -->|"Incremental 增量"| Context["可选可插拔上下文\n(仅白名单文件名与标题大纲)"]
    Context --> Analyzer["LLM 平台策略分析引擎\n(大批量初筛 + 三问拆解 + JSON/卡片容错重试)"]
    Analyzer --> Guard["代码级 Rule Guard\n(L3禁升P0 / URL防幻觉 / 多源置信度取高)"]
    Guard --> Deliver["Jinja2 HTML+MD 双渲染\nSMTP 邮件推送 + 本地归档 + 事务提交"]
```

---

## 快速开始

### 1. 环境安装（推荐使用 `uv`）

```bash
uv sync
```

或使用标准 `venv` + `pip`：

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -e .
```

### 2. 配置环境变量

复制 `.env.example` 为 `.env` 并填入真实密钥与邮箱授权码（`.env` 已被 `.gitignore` 严格排除）：

```bash
copy .env.example .env
```

必填项：`LLM_API_KEY`、`SMTP_USER`、`SMTP_AUTH_CODE`、`MAIL_TO`（网易 163 邮箱建议直接配置 `SMTP_PORT=994`）。

### 3. 常用命令

```bash
# 查看已启用信源并进行连通性探针测试
python -m strategy_monitor probe

# 演练模式（不推进 SQLite 基线、不发邮件，仅生成本地归档）
python -m strategy_monitor run --dry-run

# 正式运行一次完整监测并推送邮件
python -m strategy_monitor run

# 注册 Windows 每日定时任务（默认 00:00，启用唤醒运行与错过补跑）
powershell -ExecutionPolicy Bypass -File deploy\windows\register_task.ps1 -RunTime "00:00"
```

---

## 项目结构与测试

```text
├── config/                    # 全配置驱动中心（settings / sources / taxonomy / inventory）
├── deploy/windows/            # Windows 计划任务注册与 PowerShell 执行包装器
├── docs/                      # PRD、技术设计文档（TDD）与数据源探针实测报告
├── src/strategy_monitor/
│   ├── core/                  # 跨平台核心流水线（采集/预筛/Diff/分析/护栏/渲染/归档/SMTP）
│   ├── context/               # 可插拔本地上下文层（LocalInventoryProvider / NullContextProvider）
│   └── templates/             # Jinja2 HTML 邮件与 Markdown 简报模板
├── tools/                     # 独立数据源可达性与反爬探针工具
└── tests/                     # 63 项单元与端到端集成测试（隐私红线/护栏/容错/流水线全覆盖）
```

运行完整测试套件：

```bash
pytest -v
```

详细产品与技术文档参见 [PRD.md](docs/PRD.md)、[technical_design.md](docs/technical_design.md) 与 [source_probe_report.md](docs/source_probe_report.md)。
