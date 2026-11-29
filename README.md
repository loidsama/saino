# Saino 企业体检与研究分析工作台

Saino 是一个面向企业公开披露材料、研究报告与外部补充工具的企业体检分析工作台。系统采用 **LangGraph `StateGraph`** 编排多阶段分析流程，支持作为 **Streamable HTTP MCP 客户端**按需接入只读补充证据，并提供**仅在当前服务进程内存生效**的模型 API 配置界面。

---

## 快速开始

默认采用**界面运行时配置模式（`LLM_CONFIG_MODE=ui`）**，无需在 `.env` 中写入密钥即可启动。

### 1. 安装依赖

要求 Python 3.11+ 与 Node.js 18+。在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
npm.cmd --prefix frontend ci
```

如需自定义端口、数据目录或 MCP 参数，可将根目录 [.env.example](.env.example) 复制为 `.env`（保持 `LLM_CONFIG_MODE=ui` 即可）。

### 2. 启动前后端

界面密钥管理模式仅支持**单进程内存模式（`--workers 1`）**，请勿使用多 worker 启动：

```powershell
# 终端 1：启动后端 API（单进程模式）
.\.venv\Scripts\python -m uvicorn api.server:app --host 127.0.0.1 --port 8000 --workers 1

# 终端 2：启动前端开发工作台
npm.cmd --prefix frontend run dev
```

> 也可以先执行 `npm.cmd --prefix frontend run build` 构建静态产物，随后仅启动后端并直接访问 `http://127.0.0.1:8000/`。

### 3. 配置模型 API、导入资料并生成第一份报告

1. **打开工作台**：在浏览器访问 Vite 输出的工作台地址（默认 `http://localhost:5173/`，托管构建模式为 `http://127.0.0.1:8000/`）。
2. **配置模型 API**：点击左侧栏“模型状态”卡片中的 **`模型 API 配置`** 按钮；弹窗已预填火山方舟官方端点 `https://ark.cn-beijing.volces.com/api/v3` 与默认模型 `doubao-seed-2-0-pro-260215`。在独立密码框填入 API Key 后点击 **`一键配置`**，验证通过后状态显示 **`已验证可用`**，密码框自动清空。
3. **导入资料**：在主面板填写公司代码（例如 `900001`），在“资料上传”区域选择 PDF / TXT / Markdown 文件点击 **`选择并上传文件`** 完成解析入库（也可按 [data/README.md](data/README.md) 放置原始文件后执行 `.\.venv\Scripts\python -m scripts.ingest`）。
4. **生成报告**：输入分析问题（或点击 **`套用当前模板`**），点击 **`生成报告`**，即可查看结构化体检报告并导出 JSON / Markdown / HTML / PDF。

---

## 架构说明

### LangGraph 报告编排流程

`SainoAgent.analyze()`（定义于 [agent/core.py](agent/core.py) 与 [agent/graph.py](agent/graph.py)）基于 `langgraph.graph.StateGraph` 执行有类型图状态（`AnalysisGraphState`）。数据库连接、`LLMClient`、`SainoMCPClient` 与运行时凭据统一通过 `Runtime[AnalysisRuntimeDeps]` 上下文注入，不进入图状态；默认关闭持久化检查点（`checkpointer=None`）与外部追踪。

```mermaid
flowchart TD
    Start(["POST /analyze / SainoAgent.analyze"]) --> RetrieveGlobal["retrieve_global<br/>全局证据检索与行业识别"]
    RetrieveGlobal --> ParsePref["parse_preferences<br/>用户偏好解析（模型可用时增强，否则启发式）"]
    ParsePref --> RoutePlan["route_and_plan<br/>SkillRouter 路由与分主题计划生成"]
    RoutePlan --> HasPlan{"存在待执行主题?"}
    HasPlan -- "是（按计划顺序逐个执行）" --> TopicRetrieve["retrieve_topic_evidence<br/>当前主题本地证据检索"]
    TopicRetrieve --> CheckMCP{"should_call_mcp<br/>MCP 已启用且未熔断?"}
    CheckMCP -- "未启用 / 非目标主题" --> AnalyzeTopic["analyze_topic<br/>按优先级执行本地专题分析 Skills"]
    CheckMCP -- "已启用" --> CallMCP["call_mcp_tool<br/>Streamable HTTP 发现工具 + Schema 校验 + 只读调用"]
    CallMCP -- "返回可引用内容：合并补充证据" --> AnalyzeTopic
    CallMCP -- "超时 / 断连 / 工具报错：记录轨迹并降级" --> AnalyzeTopic
    AnalyzeTopic --> NextTopic{"仍有下一主题?"}
    NextTopic -- "是" --> TopicRetrieve
    NextTopic -- "否" --> FinalizeLoop["finalize_topic_loop<br/>汇总 MCP 调用轨迹"]
    HasPlan -- "否" --> FinalizeLoop
    FinalizeLoop --> Validate["validate_results<br/>证据缺口与一致性校验"]
    Validate --> ScoreDim["score_dimensions<br/>四维规则评分"]
    ScoreDim --> AggregateRisk["aggregate_risk<br/>总分与风险等级汇总"]
    AggregateRisk --> Compose["compose_final_report<br/>统一生成 report_payload 与兼容章节"]
    Compose --> EndNode(["持久化任务结果并返回"])
```

### 核心职责模块

- **四维评分与风险汇总**：
  - [skills/score_dimensions.py](skills/score_dimensions.py) 中的 `BusinessQualityScoreSkill`（经营质量 30 分）、`EarningsQualityScoreSkill`（盈利质量 25 分）、`CashflowHealthScoreSkill`（现金流健康度 25 分）、`IndustryEnvironmentScoreSkill`（行业与外部环境适配度 20 分）基于全局与分主题证据包计算子项得分与正负向因子。
  - [skills/risk_score.py](skills/risk_score.py) 中的 `RiskScoreSkill` 聚合四维得分得到 `total_score` / `risk_score`（0-100）、映射 `risk_level` 并提取主要扣分项。
  - [agent/composer.py](agent/composer.py) 中的 `score_to_judgment_rewriter` 将四维得分重写为用户可读的判断摘要。
- **证据排序与引用格式**：
  - [services/retrieval_service.py](services/retrieval_service.py) 负责本地查询扩展、相关性打分、同页去重与证据包组装。
  - [skills/evidence_ranking.py](skills/evidence_ranking.py) 中的 `select_ranked_evidence`、`to_evidence_ref` 与 `evidence_citation` 负责证据优先级分级（量化数据 > 经营事实 > 管理层表述 > 背景上下文）与引用串生成；**仅当来源具备真实正整数页码（`page_no > 0`）时才生成 `来源 P<页码>`**，无页码的外部补充证据仅展示来源标识而不附加 `P0`。
  - [agent/composer.py](agent/composer.py) 中的 `_all_evidence` 与 `_key_evidence` 统一产出报告与导出共用的证据索引及关键证据摘要。

---

## MCP 外部工具接入与验证

[services/mcp_client.py](services/mcp_client.py) 实现了基于 **Streamable HTTP** 的 `SainoMCPClient`。分析图在分主题检索后按需调用只读工具 `query_company_supplement`，仅向外部工具发送完成查询所需的最小字段（`company_code` 与 `aspect`，调用前按工具返回的 `inputSchema` 执行 JSON Schema 校验）。

### 最小配置示例

在 `.env` 或启动环境变量中设置（详见 [.env.example](.env.example)）：

```env
MCP_ENABLED=true
MCP_SERVER_NAME=local_supplement_mcp
MCP_SERVER_URL=http://127.0.0.1:8765/mcp
MCP_ALLOWED_TOOLS=query_company_supplement
MCP_TIMEOUT_SECONDS=8
MCP_AUTH_TOKEN=replace-with-optional-mcp-token
MCP_TARGET_ASPECTS=overview,financial_health
```

配置说明：

- **服务地址（`MCP_SERVER_URL`）**：远程服务必须使用 `https://`；仅本地开发与测试允许使用 `http://127.0.0.1`、`http://localhost` 或 `http://[::1]` 回环地址。所有请求禁用自动重定向。
- **工具白名单（`MCP_ALLOWED_TOOLS`）**：逗号分隔的允许工具名列表；客户端连接后先执行 `list_tools` 发现工具并校验白名单及只读注解（拒绝 `destructiveHint=true` 或 `readOnlyHint=false` 的工具）。
- **独立认证（`MCP_AUTH_TOKEN`）**：可选。配置后以 `Authorization: Bearer <MCP_AUTH_TOKEN>` 发送给 MCP 服务；**模型 API 密钥绝不会发送给 MCP 服务**。
- **启停与降级**：默认 `MCP_ENABLED=false`（不发起任何外部 MCP 连接，完全使用本地证据）。启用后若连接超时、断连或工具报错，分析流程不会中断，而是自动继续使用本地证据生成报告，并在技能轨迹中记录简明原因。

### 使用本地测试 MCP 服务验证真实调用

仓库内置了仅返回合成数据的本地 Streamable HTTP 测试服务 [scripts/local_mcp_test_server.py](scripts/local_mcp_test_server.py)：

```powershell
# 终端 1：启动本地测试 MCP 服务（监听 http://127.0.0.1:8765/mcp）
.\.venv\Scripts\python -m scripts.local_mcp_test_server --port 8765 --marker SYNTHETIC-MCP-DEMO

# 终端 2：启用 MCP 启动 Saino 后端
$env:MCP_ENABLED="true"
$env:MCP_SERVER_NAME="local_supplement_mcp"
$env:MCP_SERVER_URL="http://127.0.0.1:8765/mcp"
$env:MCP_ALLOWED_TOOLS="query_company_supplement"
.\.venv\Scripts\python -m uvicorn api.server:app --host 127.0.0.1 --port 8000 --workers 1
```

发起一次 `/analyze` 分析后，可从两处核验真实协议调用（而非仅凭工具列表或连通状态）：

1. **技能轨迹（`skill_runs` / 前端“本次分析动用了哪些 Skills”）**：出现 `MCP:local_supplement_mcp/query_company_supplement` 条目，摘要显示已调用的服务名、工具名、覆盖主题及补充的可引用证据条数。
2. **报告来源与正文证据（`evidence` / `report_payload.evidence_layer.key_evidence` 及导出的 Markdown/HTML/PDF）**：包含测试标记 `SYNTHETIC-MCP-DEMO` 以及格式为 `MCP:local_supplement_mcp/query_company_supplement · syn-supp-<公司代码>-<主题>` 的来源引用（无伪造页码）。

---

## 模型 API 配置与隐私说明

### 界面入口与状态表现

- **配置入口**：工作台左侧栏顶部 **`模型状态`** 卡片中的 **`模型 API 配置`** 按钮（侧栏折叠时显示 **`API`** 按钮）。
- **操作按钮**：弹窗内提供 **`一键配置`** 与 **`一键删除`** 两个按钮，并明确提示 **`密钥仅本次服务运行有效`**。
- **录入与验证区分**：
  - 在密码框输入字符但尚未提交验证时，密钥录入状态显示 **`已填写（待验证）`**，服务状态不会提前变为就绪。
  - 点击 **`一键配置`** 后，后端先用候选凭据向模型端点发起真实连通性校验：
    - **验证成功**：当前服务状态切换为 **`已验证可用`**，前端密码输入框立即清空；后续 `GET /settings/model` 与 `GET /health` 仅返回是否就绪（`llm_ready`）、模型名（`model_name`）、端点地址（`ark_base_url`）与配置来源（`config_source` / `config_mode`），**绝不向浏览器回传已有密钥或掩码字符**。
    - **验证失败**：返回脱敏后的错误提示，不显示就绪；若此前已有验证通过的可用配置，**保留原可用配置不被覆盖**。
- **有效期、页面刷新与后端重启**：
  - **密钥有效期**：仅在当前单进程后端（`--workers 1`）运行期间保存在进程内存唯一持有者 `RuntimeCredentialManager` 中，每次发起请求或重试时动态取用。
  - **刷新浏览器页面**：浏览器本地不保存密钥；刷新后会重新查询 `GET /settings/model`——若尚未删除且后端未重启，页面仍显示 **`已验证可用`**（密码框为空）；若已点击 **`一键删除`**，当前页面与刷新后的页面均显示 **`未配置`**。
  - **重启后端服务**：进程内存释放，重启后状态恢复为 **`未配置`**；在默认 `LLM_CONFIG_MODE=ui` 下，**删除配置或重启后端均不会回退读取 `.env` 或系统环境变量中的旧 `ARK_API_KEY`**。

### 三类操作作用范围对比

| 操作名称 | 触发位置 / 接口 | 清除或失效的内容 | 保留不受影响的内容 | 边界说明 |
| :--- | :--- | :--- | :--- | :--- |
| **一键删除模型配置** | 侧栏“模型 API 配置” -> **`一键删除`**（`DELETE /settings/model`） | 当前后端进程持有的模型 API 凭据、关联 HTTP 连接池及最近一次模型错误缓存；删除返回成功后，新请求、排队任务与重试均不再使用旧密钥 | 历史体检报告、已上传原始资料、SQLite 解析/检索数据、前端表单、MCP 配置、用户 `.env` 与系统环境变量 | 应用未持久化界面密钥且不再持有可供后续请求复用的凭据；不承诺 Python 进程物理内存擦除，也不代表已在供应商侧吊销该密钥（删除前已发出的在途网络包无法撤回） |
| **清理系统缓存** | 主面板底部 -> **`清理系统缓存`**（`DELETE /system/cache`） | SQLite 中的历史分析任务、风险结果、技能日志、评测记录、文档解析缓存、证据分块、自定义领域数据集画像，以及前端本地表单缓存 | 当前内存中的模型 API 配置、`data/raw` 下的原始文件、MCP 配置 | 仅清理业务解析与报告缓存，不会删除或重置模型 API 密钥；清理后如需继续分析需重新上传或执行 `python -m scripts.ingest` |
| **在供应商处吊销密钥** | 模型服务商控制台（如火山方舟 API Key 管理页） | 该 API Key 在模型供应商侧的全局调用权限（所有持有该密钥的客户端均立即鉴权失败） | Saino 本地的历史报告、原始资料与数据库记录 | 唯一能使密钥在服务端彻底作废的操作；怀疑密钥泄露时应直接在供应商控制台吊销并轮换 |

### 部署模式选择（`ui` 与 `env`）

通过环境变量 `LLM_CONFIG_MODE` 选择凭据管理模式：

- **`LLM_CONFIG_MODE=ui`（默认）**：由前端 **`模型 API 配置`** 界面管理当前进程内存凭据。界面仅可配置和删除此类运行时内存凭据，绝不读写或修改 `.env` 与系统环境变量。管理写删接口（`POST /settings/model`、`DELETE /settings/model`）除 CORS 外同时校验本机回环来源、`Host` 头、`Origin/Referer` 与 `X-Saino-Manage-Request: 1` 请求头（可选叠加 `SAINO_ADMIN_TOKEN`），并返回 `Cache-Control: no-store`。
- **`LLM_CONFIG_MODE=env`（显式部署环境模式）**：适用于受控服务器部署或独立 CLI 脚本（如评测基线脚本）。显式设置 `LLM_CONFIG_MODE=env` 并提供 `ARK_API_KEY`、`ARK_BASE_URL`、`MODEL_NAME` 后，界面将明确标示 **`由部署环境管理`**，并禁止通过界面覆盖或删除环境变量凭据（接口返回 `409 Conflict`）。

---

## API 接口概览

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /health` | 查看服务状态、模型就绪状态、配置模式/来源、MCP 启用状态及脱敏后的最近一次模型错误（`Cache-Control: no-store`） |
| `GET /settings/model` | 查询模型 API 就绪状态、模型名、端点与配置来源，不返回任何密钥或掩码（`Cache-Control: no-store`） |
| `POST /settings/model` | 验证并在当前服务进程启用模型 API 配置（仅限 `LLM_CONFIG_MODE=ui` 本机受信任管理请求，`Cache-Control: no-store`） |
| `DELETE /settings/model` | 一键删除当前进程内存中的模型 API 配置，支持幂等重复调用（`Cache-Control: no-store`） |
| `POST /analyze` | 通过 LangGraph `StateGraph` 执行完整企业体检分析（按需调用 MCP 补充工具） |
| `POST /ask` | 基于本地检索证据调用当前有效模型凭据回答追问 |
| `GET /documents` / `POST /documents/upload` | 查询或上传并解析公司/研究/行业资料（目录规范见 [data/README.md](data/README.md)） |
| `POST /custom-domain/datasets/upload` / `POST /custom-domain/sql/generate` | 自定义领域数据集画像与只读 SQL 生成（工作流与凭据行为见 [docs/custom-domain-workflow.md](docs/custom-domain-workflow.md)） |
| `GET /reports/recent` / `DELETE /reports/recent` | 获取或清空历史体检报告列表 |
| `GET /reports/{task_id}` | 获取历史报告详情 JSON |
| `GET /reports/{task_id}/markdown` / `/html` / `/pdf` | 导出同一份 `report_payload` 对应的 Markdown、HTML 或 PDF |
| `DELETE /system/cache` | 清空解析缓存、证据分块与历史分析记录（保留原始资料与模型配置） |

---

## 测试与评测

在项目根目录运行自动化测试套件（全部默认测试均使用合成密钥与合成样本数据，不依赖真实外部 API）：

```powershell
.\.venv\Scripts\python -m pytest -q
```

前端类型检查与生产构建验证：

```powershell
npm.cmd --prefix frontend run build
```

测试说明：

- 默认直接运行单元测试、LangGraph 报告回归测试（`tests/test_langgraph_regression.py`）、本地 Streamable HTTP MCP 集成测试（`tests/test_mcp_integration.py`）以及模型凭据生命周期与隐私零残留测试（`tests/test_credential_lifecycle_and_privacy.py`，含无头浏览器 UI E2E 验证）。
- 标记了 `real_llm_required` 的真实外部云端冒烟测试默认跳过；仅在显式配置真实凭据并设置 `RUN_REAL_LLM_TESTS=1` 时执行。
- 命令行基线对比与评测脚本说明见 [baselines/README.md](baselines/README.md)。
#   s a i n o  
 