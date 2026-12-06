# 版本说明

## 未发布 · 外部 Provider 接入

新增可选的外部 Provider 层，并完成 Sub2API 双向联调。

### 外部 Provider

- 新增 `doubao_work2api/providers.py`：读取 `data/providers.json`，支持 `openai`、`anthropic`、`responses`、`auto` 协议、模型通配符、模型映射、`api_key` / `api_key_env`、额外请求头、超时与 30 秒失败冷却。
- `/v1/chat/completions`、`/v1/messages`、`/v1/messages/count_tokens`、`/v1/responses` 在模型不属于豆包目录时转发到匹配的外部 Provider，SSE 原样透传。
- `/v1/models` 合并外部 Provider 的精确模型名；`/admin/providers` 支持查看和保存配置，GET 脱敏。
- 外部 Provider 转发同样执行 API Key 模型白名单、Key 并发/额度预留和请求日志。
- 新增 `gateway_provider_requests_total{provider,status}` 指标。

### 兼容性

- Sub2API 作为前置网关、DoubaoWork2API 作为 Anthropic 上游：`/v1/messages` 非流式/流式、`/v1/chat/completions`、`count_tokens` 均已实测通过，无需修改代码。
- DoubaoWork2API 作为前置网关、Sub2API 作为外部 Provider：Anthropic 与 OpenAI 两条转发路径均已实测通过。
- 文档见 `docs/SUB2API.md`。

### 已知限制

- `/v1/responses` 已接入外部 Provider 透传，但本次未用 Sub2API 实测；测试账号为 Anthropic 平台，Responses 路由需要对应平台账号。
- `/v1/models` 不展开通配符模型名。
- 外部 Provider 流式 usage 未解析，限流按请求体估算。
- Sub2API 聚合可能产生 `U+200B` 零宽字符，客户端需按需过滤。

## v1.1.0 · 2026-12-06

面向生产环境的稳定性与可观测性升级，并新增 Anthropic Messages 兼容层，可直接接入 Claude Code 类客户端。

### Anthropic Messages

- 新增 `POST /v1/messages`（流式/非流式）与 `POST /v1/messages/count_tokens`。
- 角色、system、文本/图片、`tool_use`/`tool_result`、`tools` 与 `tool_choice` 双向转换；工具仍由客户端执行。
- 事件序列遵循 `message_start → content_block_* → message_delta → message_stop`，错误返回 Anthropic `type: error` 结构。
- Claude Code 硬编码的 `claude-*` 模型名自动回落到当前默认模型；其他未知模型仍严格报错。
- 兼容 `x-api-key` 与 `Authorization: Bearer` 两种鉴权；`/v1/messages` 的 429 同样返回 `Retry-After`。
- 剥离 Claude Code 的 `<system-reminder>` 上下文块，避免 deferred tools / ToolSearch 提示与文本桥接冲突。
- 流式接口先发零宽文本块占位，再以非流式上游结果回放 SSE，规避上游大提示下 SSE 无内容。
- 新增 `DOUBAO_WORK_ANTHROPIC_MODEL`（默认回落主模型，建议高速模型）、`DOUBAO_WORK_ANTHROPIC_REASONING=low`、`DOUBAO_WORK_ANTHROPIC_MAX_TOKENS=512`；真实 Claude Code 工具闭环已验证通过。

### 账号调度与可靠性

- 账号满载不再立即失败：按 `queue_timeout_seconds` 有界排队，超时才返回 429；按最少在途请求选择账号，保留粘滞亲和。
- 上游错误分级：429 读取 `Retry-After`，5xx/超时/网络指数退避，空响应短冷却后原账号重试；冷却封顶 900 秒。
- 每个请求最多尝试两个账号、每账号最多两次，避免故障放大。
- 新增 `/livez`、`/readyz`；退出时进入 draining，停止接新请求并在宽限期内等待在途请求排空。

### 限流、指标与面板

- 每 API Key 支持 RPM、TPM、每日 Token 三档额度，0 表示不限；超限返回 429 与对应错误码。
- 日额度按北京时间日界计算，重启后从 SQLite 日志自动回填当日已用 Token。
- 新增 `/metrics`（Prometheus 文本格式，需管理会话或 API Key），覆盖请求量、延迟、Token、限流、错误、账号排队与在途数。
- 所有响应带 `X-Request-ID`；访问日志为 JSON 结构。
- 管理面板 API Key 表单与列表增加三档限流字段和当前限流展示。

### 升级说明

- 设置文件自动从 schema v1 迁移到 v2，旧 Key 的三档限流默认为 0（不限），无需手工迁移。
- 新增环境变量 `DOUBAO_WORK_QUEUE_TIMEOUT`（默认 20 秒）与 `DOUBAO_WORK_SHUTDOWN_GRACE`（默认 25 秒）。
- 新增 `DOUBAO_WORK_ANTHROPIC_MODEL`、`DOUBAO_WORK_ANTHROPIC_REASONING`、`DOUBAO_WORK_ANTHROPIC_MAX_TOKENS`；不设置时分别回落到主模型、`low`、`512`。

## v1.0.0 · 2026-11-14

DoubaoWork2API 首个正式版本：提供可自部署的 OpenAI 兼容网关、账号池与 Web 管理面板。

### 模型与协议

- Chat Completions 与 Responses，支持流式及非流式文本、图片输入和上游可见思考。
- 函数工具定义、调用和结果历史转换，支持工具选择、并行开关及参数校验；工具由调用方执行。
- JSON / JSON Schema 输出提示及校验、输出预算、停止序列和完整轮次上下文裁剪。
- Responses 的响应查询、输入项查询、previous_response_id、加密思考回放和摘要压缩。
- SSE 消息/块级快照与增量去重，区分答案与整次回复结束，异常断流明确报错。
- 常见客户端附加参数兼容；忽略未实现的采样、缓存、服务档位和摘要提示，不伪造对应能力。

### 账号与调度

- 官方扫码、独立 Chrome/Edge 登录、Windows 离线扫描及账号 JSON 批量导入导出。
- 账号搜索、状态/错误码筛选，多选启停、删除、导出、解除冷却和指定账号测试。
- 账号按请求隔离 HTTP 会话、Cookie 容器和上传资源；区分登录失效、人工验证和普通冷却。
- 多 API Key，独立账号/模型白名单、Key 并发与账号并发设置。
- 账号粘滞；原生会话按账号、凭证、API Key、模型、参数和精确历史校验后复用。
- 大请求阈值、每账号滑动窗口预算及分流，均可在设置页调整。

### 面板、用量与自动化

- 总览、账号、用量、自动化、设置、日志六页控制台，支持浅深主题及窄屏布局。
- 总览实时模型目录与逐模型指定账号测试；官方额度按独立窗口展示。
- 有标准字段时透传官方 Token、缓存和思考细项，缺失时显示带标记的本地估算。
- SQLite 请求元数据与 30 天历史统计，支持按模型、账号、API Key 和北京时间日期查询；不保存对话正文。
- 北京时间签到计划、手动执行和官方详情回查，领取前记录提交状态，结果未知时不重复提交。

### 本地数据与交付

- 账号资料使用 AES-256-GCM 加密，旧可读账号文件原子迁移；导入导出保持 JSON 迁移能力。
- 管理密码与模型 API Key 独立，密码及 Key 以哈希保存，管理入口使用 HttpOnly Cookie 会话。
- Python 3.10+，Windows/macOS/Linux；提供 wheel、通用源码包和 Docker 配置，不捆绑账号或运行数据。
- 配置六组跨平台 CI：三种系统 × Python 3.10/3.12，包含测试、前端校验及安装包构建。

### 验证与限制

- 本地自动化测试：588 通过、2 跳过；JavaScript 校验及测试、wheel 构建通过。
- 当前账号两次真实短对话均返回 OK，第二轮确认复用上游会话；重启后历史记录仍保留。
- 独立浏览器真实启动/取消关闭通过；身份验证与导入流程另有隔离模拟测试。
- 远端三系统 CI 结果以 GitHub Actions 实际运行记录为准。
- 官方签到返回 710010702 的账号仍需官方客户端处理后回查；不承诺纯 HTTP 签到全面可用。
- 本次实测上游未提供标准 Token 和逐请求积分账单，仍使用明确标记的估算；不以额度差值推算成本。
- 不提供 Anthropic Messages、生图、生视频、后台 Responses 和内置搜索工具。
