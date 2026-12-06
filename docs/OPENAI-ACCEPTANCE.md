# OpenAI 协议接入验收与生产力评估

[返回项目首页](../README.md) · [API 与配置](API.md) · [Sub2API 接入](SUB2API.md) · [部署与备份](DEPLOYMENT.md)

> 验收日期：2026-12-06  
> 验收对象：DoubaoWork2API v1.1.0 + 本地提交 `6b93fac`（外部 Provider 层）  
> 验收范围：OpenAI Chat Completions 直连、Sub2API 前置、Sub2API 作为外部 Provider  
> 结论口径：区分“能通”“日常开发够用”“生产级”三种状态，不把联调通过等同于生产可用。

## 1. 结论先行

**直连 `18789` 的 OpenAI Chat Completions 已经达到日常开发生产力要求。**

适合个人或小团队把它作为统一模型入口，接入 IDE、脚本、CLI、Agent 框架和内部工具。文本、流式、多轮、系统提示、工具调用（文本桥接）、图片输入、JSON 输出、Key 配额、日志和指标都有现成实现。

**经过 Sub2API 的 OpenAI 外壳“能通”，但不建议作为生产主链路。**

本次已经验证 `18790 -> 8081 -> 18789` 的 OpenAI 转发返回 `OPENAI_PROVIDER_OK`，但这条链路多一层网关、模型名要分层映射、流式 usage 未解析、Sub2API 可能插入 `U+200B`，而且 `/v1/responses` 没有用 Sub2API 实测。它适合联调、过渡或特定路由，不适合直接承诺“生产级”。

**如果确实需要 Sub2API 的用户、分组、额度、计费和审计能力，优先采用“Sub2API 在前，DoubaoWork2API 作为 Anthropic 上游”的方案。**

这条路线不需要修改 DoubaoWork2API 代码，`/v1/messages` 非流式/流式、`/v1/chat/completions`、`count_tokens` 均已实测通过。代价是要维护 Sub2API 的 PostgreSQL、Redis 和管理端。

### 链路对比

| 链路 | 协议 | 本次结果 | 建议 |
| --- | --- | --- | --- |
| 客户端 → `127.0.0.1:18789/v1` | OpenAI Chat Completions | 200，流式/非流式通过 | **推荐，日常开发主链路** |
| 客户端 → Sub2API `:8081` → `:18789/v1/messages` | Anthropic Messages | 200，流式/非流式、`count_tokens` 通过 | 需要 Sub2API 治理时可用 |
| 客户端 → `:18790`（新代码实例，外部 Provider）→ `:8081` → `:18789` | OpenAI / Anthropic | 200，`OPENAI_PROVIDER_OK` / `PROVIDER_OK` | 仅联调、过渡或特定路由 |
| 客户端 → Sub2API `:8081` → `/v1/responses` | OpenAI Responses | 未用 Sub2API 实测 | **待确认**，不要对外承诺 |
| Claude Code → `:18789/v1/messages` | Anthropic Messages | 已通过真实工具闭环 | 可用，建议高速模型 |

## 2. 推荐拓扑

### 2.1 日常开发：直连

```text
IDE / 脚本 / CLI / Agent 框架
        │  OpenAI Chat Completions
        ▼
DoubaoWork2API :18789
        │
        ▼
豆包官方上游
```

客户端配置：

```text
Base URL: http://127.0.0.1:18789/v1
API Key:  sk-doubao-work-...
Model:    person-deepseek-v4-1-flash-261017
```

这是当前最稳、最少故障点、最容易排障的用法。只要不依赖 `/v1/responses` 的高级回放能力，日常代码生成、文档处理、脚本自动化和工具调用都够用。

### 2.2 需要 Sub2API 治理：Sub2API 在前

```text
Claude Code / OpenAI 客户端
        │
        ▼
Sub2API :8081
        │  Anthropic API Key 账号，base_url 指向 18789
        ▼
DoubaoWork2API :18789
        │
        ▼
豆包官方上游
```

这条路线把用户、分组、余额、额度、审计交给 Sub2API，后端实际使用豆包工作模型。配置步骤见 [SUB2API.md](SUB2API.md) 的“方案 A”。

### 2.3 可选：DoubaoWork2API 在前，Sub2API 作为外部 Provider

```text
客户端
  │
  ▼
DoubaoWork2API :18789
  │  未知模型命中 data/providers.json
  ▼
Sub2API :8081
  │
  ▼
其他上游 / 其他反代
```

这条路线适合“保留一个统一入口，同时把 Sub2API、one-api、new-api、LiteLLM 作为额外上游”。如果只是自己用，没必要多这一层。

## 3. 直连 18789 的 OpenAI 配置

### 3.1 启动

按项目根目录 README 创建虚拟环境并安装依赖，然后设置管理员密码和模型 Key：

```powershell
$env:DOUBAO_WORK_ADMIN_PASSWORD = "your-admin-password"
$env:DOUBAO_WORK_API_KEY = "sk-your-api-key"
python -m doubao_work2api
```

默认监听 `127.0.0.1:18789`，管理面板是 `http://127.0.0.1:18789/`，模型 Base URL 是 `http://127.0.0.1:18789/v1`。

> 验收时发现 `18789` 仍在运行旧进程（PID `71860`），本地提交 `6b93fac` 的外部 Provider 代码尚未加载。  
> 如果只用直连 OpenAI，不依赖 Provider 层，可以先不动；如果要使用 `providers.json` 或 `/admin/providers`，必须按自己的进程管理方式重启 `18789`，并确认新进程加载的是当前代码。  
> 临时验证实例 `18790` 已停止，不要把它当成常驻服务。

### 3.2 最小调用

```bash
curl http://127.0.0.1:18789/v1/chat/completions \
  -H "Authorization: Bearer sk-your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "person-deepseek-v4-1-flash-261017",
    "messages": [{"role": "user", "content": "只回复 OK"}],
    "reasoning_effort": "low"
  }'
```

流式请求加 `"stream": true`，返回标准 SSE，以 `data: [DONE]` 结束。

### 3.3 工具调用

`/v1/chat/completions` 支持 OpenAI `tools`（`type: "function"`）、`tool_choice` 和 `parallel_tool_calls`。工具定义会转换成提示词，模型按约定输出结构化文本，网关校验后返回 `message.tool_calls` 和 `finish_reason: "tool_calls"`。

这不是豆包上游的原生函数调用，而是文本桥接。工具由客户端执行，网关只负责协议转换、参数校验和历史配对。复杂工具、长参数和严格并发场景需要按自己的模型表现做验证。

### 3.4 OpenAI Responses 的边界

`/v1/responses` 是独立端点，支持 `input_text`、`input_image`、函数调用与结果、可见思考和流式事件，也支持 `previous_response_id`、`GET/DELETE /v1/responses/{id}` 和 `/v1/responses/compact`。

但“OpenAI 协议”不能简单等同于“所有 OpenAI 客户端都兼容”：

- 只用 Chat Completions 的客户端，直连 `18789/v1` 即可。
- 依赖 Responses 的客户端，要单独确认其对 `/v1/responses` 的事件序列、`store` 和回放行为的要求。
- 经过 Sub2API 的 Responses 路由本次没有实测，属于**待确认**项。

## 4. Sub2API 作为外部 Provider（OpenAI 协议）

### 4.1 配置 `data/providers.json`

下面是一条最小 OpenAI Provider 配置。`models` 是对外暴露的模型名，`model_map` 把它映射成 Sub2API 认识的模型名：

```json
{
  "providers": [
    {
      "id": "sub2api-openai",
      "display_name": "Sub2API / OpenAI",
      "base_url": "http://127.0.0.1:8081",
      "api_key": "sk-sub2api-...",
      "models": ["gpt-4o", "gpt-4.1*"],
      "model_map": {
        "gpt-4o": "claude-sonnet-4-5"
      },
      "protocol": "openai",
      "auth": "bearer",
      "enabled": true,
      "timeout": 120
    }
  ]
}
```

字段要点：

| 字段 | 说明 |
| --- | --- |
| `id` | 小写字母、数字、`-`、`_`，不能重复 |
| `base_url` | `http`/`https` 地址，不能带查询串或片段 |
| `api_key` / `api_key_env` | 二选一；生产环境优先用环境变量 |
| `models` | 模型名或通配符，例如 `gpt-4.1*` |
| `model_map` | 对外模型名到上游模型名的映射，支持通配符键 |
| `protocol` | 这里填 `openai` |
| `auth` | `bearer` 或 `x-api-key`；按 Sub2API 的要求选择 |
| `timeout` | 读取超时，1–3600 秒 |
| `enabled` | 是否启用 |

也可以通过管理端维护：

```http
GET /admin/providers
PUT /admin/providers
```

`GET` 只返回 `has_api_key`，不返回明文密钥；把 `GET` 结果原样 `PUT` 回去会保留原有密钥。

### 4.2 路由规则

OpenAI 请求走 `/v1/chat/completions`：

1. 模型不在豆包目录中。
2. 匹配 `protocol=openai` 或 `auto`、且 `models` 命中的 Provider。
3. 按 `model_map` 改成上游模型名。
4. 使用 Provider 的密钥和请求头，转发到 `base_url + /v1/chat/completions`。
5. 上游成功时透传状态码、内容类型和 SSE；失败时返回上游错误体和状态码。

连续 3 次连接失败或 5xx 后，该 Provider 冷却 30 秒；成功一次后清零。

### 4.3 本次实测结果

DoubaoWork2API `:18790`（新代码 + Provider 配置）→ Sub2API `:8081` → DoubaoWork2API `:18789`：

| 请求 | 结果 |
| --- | --- |
| `/v1/messages`，`model=claude-sonnet-4-5` | `200`，`PROVIDER_OK` |
| `/v1/messages`，`stream: true` | `200`，完整 Anthropic SSE |
| `/v1/chat/completions`，`model=gpt-4o` | `200`，`OPENAI_PROVIDER_OK` |
| `/admin/providers` GET | `200`，密钥字段为 `has_api_key: true` |

全量测试结果：`618 passed, 2 skipped`。外部 Provider 专项覆盖匹配、模型映射、非法 `base_url`、Anthropic 转发、OpenAI 转发与模型列表、Responses 转发、管理端脱敏、密钥保留和 Key 模型权限。

## 5. 生产力判定

### 5.1 已经达标的项

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| OpenAI Chat Completions | 通过 | 直连 `18789/v1`，流式/非流式均可 |
| 多轮对话 | 通过 | 完整历史转换、上下文裁剪 |
| 系统提示 | 通过 | 按 OpenAI 消息格式处理 |
| 流式输出 | 通过 | SSE 增量返回 |
| 工具调用 | 通过（文本桥接） | 客户端执行工具，网关转换协议 |
| 图片输入 | 通过 | Chat / Responses / Anthropic 共用图片上传 |
| JSON / JSON Schema | 通过 | 提示并校验，不承诺上游原生约束解码 |
| 账号池与调度 | 通过 | 最少在途、排队、429、冷却和重试预算 |
| API Key 权限 | 通过 | 模型白名单、并发、RPM/TPM/日额度 |
| 可观测性 | 通过 | `/livez`、`/readyz`、`/metrics`、请求 ID、JSON 日志 |
| 管理面板 | 通过 | 账号、用量、自动化、设置、日志 |

对日常开发来说，这些能力已经覆盖代码补全、代码解释、脚本生成、文档总结、批量文本处理、简单 Agent 工具闭环等主要场景。

### 5.2 不能直接承诺“生产级”的项

| 项 | 现状 | 影响 |
| --- | --- | --- |
| 经过 Sub2API 的 OpenAI 路径 | 能通 | 多一层网关、多一个故障点，延迟和排障成本上升 |
| 流式 usage | 外部 Provider 未解析 | 限流记账使用请求体估算，不是上游精确值 |
| `U+200B` | Sub2API 聚合可能插入 | 对逐字节比对、严格文本断言有影响 |
| `/v1/responses` + Sub2API | 未实测 | 不能对外承诺 Responses 客户端全兼容 |
| 通配符模型 | `/v1/models` 不展开 | `gpt-4.1*` 不会自动生成模型卡片 |
| 高并发 | 未做生产压测 | 账号池上限、上游限流、队列等待时间需要实测 |
| 18789 旧进程 | 仍运行旧代码 | Provider 层未加载，重启前不要按新功能验收 |

### 5.3 判定口径

- **能通**：请求返回 200，协议形状正确。本次两条 Sub2API 路线都达到。
- **日常开发够用**：直连 `18789` 的 OpenAI Chat Completions，文本、流式、多轮、工具、图片、Key 权限和日志都可用。本次达到。
- **生产级**：还需要高并发压测、故障注入、精确 usage、密钥轮换、备份恢复、监控告警和变更回滚。本次没有全部完成，不能只凭联调结果宣称。

## 6. 验收命令

### 6.1 健康检查

```bash
curl http://127.0.0.1:18789/livez
curl http://127.0.0.1:18789/readyz
```

`/livez` 恒 200；`/readyz` 在至少一个启用且可用账号、且未 draining 时返回 200，否则 503。

### 6.2 直连 OpenAI

```bash
curl http://127.0.0.1:18789/v1/chat/completions \
  -H "Authorization: Bearer sk-your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "person-deepseek-v4-1-flash-261017",
    "messages": [{"role": "user", "content": "只回复 OK"}],
    "stream": false
  }'
```

### 6.3 直连 Anthropic

```bash
curl http://127.0.0.1:18789/v1/messages \
  -H "x-api-key: sk-your-api-key" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 64,
    "messages": [{"role": "user", "content": "只回复 OK"}]
  }'
```

### 6.4 外部 Provider 管理端

```bash
curl http://127.0.0.1:18789/admin/providers \
  -H "Cookie: <管理员会话>"
```

返回中应看到 `has_api_key: true`，不应出现明文密钥。

### 6.5 指标

```bash
curl http://127.0.0.1:18789/metrics \
  -H "Authorization: Bearer sk-your-api-key"
```

关注：

```text
gateway_provider_requests_total{provider="sub2api-openai",status="200"}
gateway_requests_total
gateway_request_duration_seconds
gateway_account_inflight
```

### 6.6 回归测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

本次结果：`618 passed, 2 skipped`。

## 7. 故障排查

| 现象 | 优先检查 |
| --- | --- |
| `401` / `invalid_api_key` | 客户端 Key 是否是 DoubaoWork2API 的模型 Key，不是管理员密码 |
| `403` / 模型无权限 | Key 的模型白名单是否包含精确模型名；通配符不会自动展开 |
| `404` / 模型不存在 | 模型是否在豆包目录，或是否命中 `providers.json` |
| `423 ADMIN_COMPLIANCE_ACK_REQUIRED` | Sub2API 管理端是否完成合规确认 |
| `429` / `account_concurrency_limit` | 账号是否满载，`queue_timeout_seconds` 是否过短 |
| `429` / `key_rpm_limit` 等 | Key 的 RPM/TPM/日额度是否触顶 |
| `502` / `provider_unavailable` | 外部 Provider 地址、端口、Key、网络是否可达 |
| `503` / draining | 进程是否正在退出；`/readyz` 是否 503 |
| 文本前出现不可见字符 | 客户端过滤 `U+200B`，或改用非流式/直连 |
| 流式长时间无内容 | 上游大提示或推理模型延迟；先用非流式确认，再调超时 |

## 8. 运维注意事项

1. **重启 18789 前先确认在途请求**：Provider 层是 `6b93fac` 引入的，旧进程不会自动加载。重启后先用 `/readyz` 和一条最小请求确认。
2. **不要形成环路**：如果 Sub2API 的 Anthropic 账号 `base_url` 指向 `18789`，就不要再在 `18789` 的 `providers.json` 里把同一模型指回 `8081`。
3. **模型名分三层**：客户端公开模型名、Provider `model_map`、豆包实际模型名。建议显式写清，不要依赖隐式回落。
4. **密钥不要进 Git**：`data/providers.json` 手工编辑时是明文；用管理端保存会走本地加密。确认 `.gitignore` 覆盖 `data/` 和 `accounts/`。
5. **Sub2API 独立数据库**：生产环境不要复用旧部署的历史审计库，避免数据混杂。
6. **流式反代关闭缓冲**：Nginx 需要 `proxy_buffering off`、`proxy_cache off`、足够的 `proxy_read_timeout`。
7. **备份三件套**：`accounts/`、`accounts/.account-vault.key`、`data/`。丢失 vault key 后账号无法解密。

## 9. 变更与证据

| 项 | 内容 |
| --- | --- |
| 功能提交 | `6b93fac feat: add external provider routing for sub2api-compatible gateways` |
| 主要实现 | `doubao_work2api/providers.py`、`doubao_work2api/app.py` |
| 接入文档 | [docs/SUB2API.md](SUB2API.md) |
| 回归测试 | `618 passed, 2 skipped` |
| 实测实例 | `18790` 临时验证实例已停止；Sub2API `8081` 仍在运行 |
| 常驻实例 | `18789` 仍为旧进程 PID `71860`，需重启后才会加载 Provider 层 |

## 10. 尚未覆盖

以下项目保持“待确认”，不要在对外说明中写成已完成：

- `/v1/responses` 经过 Sub2API 的实测。
- 外部 Provider 流式 usage 的精确解析和记账。
- `/v1/models` 对通配符模型的展开。
- 高并发下的账号池上限、队列等待和上游 429 行为。
- Sub2API 旧部署历史审计数据的复用策略。
- 多租户计费、密钥轮换、审计留存的完整生产方案。

---

**一句话总结**：OpenAI Chat Completions 直连 `18789` 已经可以作为日常开发主力；Sub2API 的 OpenAI 外壳是“能通、可联调、可过渡”，不是“生产级”。需要 Sub2API 的治理能力时，优先让它做前置网关，把 DoubaoWork2API 当 Anthropic 上游。
