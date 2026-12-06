# 接入 Sub2API 与其他反代网关

[返回项目首页](../README.md) · [API 与配置](API.md) · [部署与备份](DEPLOYMENT.md)

本文记录两种已经实际联调通过的接法。两种接法方向相反，可以单独使用，也可以组合，但不要把两边互相指成环路。

```text
方案 A：Sub2API 在前，DoubaoWork2API 作为它的 Anthropic 上游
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

```text
方案 B：DoubaoWork2API 在前，Sub2API 作为它的外部 Provider
客户端
  │
  ▼
DoubaoWork2API :18789
  │  未知模型命中 providers.json
  ▼
Sub2API :8081
  │
  ▼
其他上游 / 其他反代
```

## 方案 A：Sub2API 作为前置网关

适用场景：需要 Sub2API 的用户、分组、额度、计费、审计和多账号聚合，同时希望后端实际使用豆包工作模型。

这条路线**不需要修改 DoubaoWork2API 代码**。Sub2API 把 DoubaoWork2API 当成一个普通的 Anthropic API Key 上游。

### 1. 部署 Sub2API

Sub2API 仓库：<https://github.com/Wei-Shaw/sub2api>

本次验证版本为 `v0.2.27`（2026-12-02），Windows 包为 `sub2api_0.2.27_windows_amd64.zip`。Sub2API 需要 PostgreSQL 和 Redis；首次启动可设置 `AUTO_SETUP=true` 自动建表。

Windows 下如果 `config.yaml` 写 `timezone: Asia/Shanghai`，Sub2API 可能报 `unknown time zone`，改为 `timezone: UTC` 后可正常启动。该问题属于 Sub2API 的 Windows 时区数据限制，不影响网关转发。

### 2. 完成管理端合规确认

首次创建分组或账号前，Sub2API 会返回 `423 ADMIN_COMPLIANCE_ACK_REQUIRED`。在管理端按提示确认即可；对应的接口是：

```http
POST /api/v1/admin/compliance/accept
Content-Type: application/json

{"phrase": "我已阅读、理解并同意 Sub2API 部署与运营合规承诺", "language": "zh-CN"}
```

确认短语必须与服务端当前版本要求一致。

### 3. 创建 Anthropic 分组和上游账号

在 Sub2API 管理端：

1. 创建平台为 `anthropic` 的分组，例如 `doubao-work`。
2. 创建类型为 `apikey` 的 Anthropic 账号，填写：
   - `base_url`：`http://127.0.0.1:18789`
   - `api_key`：DoubaoWork2API 的 API Key，例如 `sk-doubao-work-...`
   - 绑定到上面的 `doubao-work` 分组。
3. 创建用户 API Key，绑定同一分组。这个 Key 是客户端最终使用的 Key。
4. 给测试用户设置余额；余额不足时 Sub2API 返回 `INSUFFICIENT_BALANCE`。

Sub2API 默认允许 `127.0.0.1` 这类私网上游，并且默认允许 HTTP。如果修改过 `security.url_allowlist` 或 `allow_private_hosts`，需要确认它们仍然允许本机回环地址。

### 4. 客户端配置

Claude Code 直接把 Base URL 指向 Sub2API：

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8081
export ANTHROPIC_AUTH_TOKEN=sk-sub2api-...
export ANTHROPIC_MODEL=claude-sonnet-4-5
```

也可用 OpenAI 兼容客户端调用 Sub2API 的 `/v1/chat/completions`，模型名由 Sub2API 映射到后端。

### 5. 本次实测结果

Sub2API `:8081` → DoubaoWork2API `:18789`：

| 请求 | 结果 |
| --- | --- |
| `POST /v1/messages`，非流式 | `200`，内容 `OK`，响应模型为豆包实际模型 |
| `POST /v1/messages`，`stream: true` | `200`，完整 `message_start` / `content_block_delta` / `message_stop` |
| `POST /v1/chat/completions` | `200`，内容 `OPENAI_OK` |
| `POST /v1/messages/count_tokens` | `200`，返回 `input_tokens` |
| Sub2API 管理端账号测试 | `test_complete success:true` |

已知现象：Sub2API 聚合后可能在最终文本前带一个零宽空格 `U+200B`。这是 Sub2API 的聚合/占位行为，不是豆包返回的可见内容；对大多数客户端无影响，但对逐字节比对或严格文本断言需要注意。

## 方案 B：Sub2API 作为 DoubaoWork2API 的外部 Provider

适用场景：已经有 DoubaoWork2API，想保留一个统一入口，同时把 Sub2API、one-api、new-api、LiteLLM 等 OpenAI/Anthropic 兼容网关作为额外上游。

DoubaoWork2API 新增了可选的外部 Provider 层：

- 模型不在豆包目录中时，按协议匹配 `data/providers.json`。
- 命中后把原始请求转发到外部网关，SSE 原样透传。
- 外部 Provider 支持 `openai`、`anthropic`、`responses`、`auto` 四种协议声明。
- 支持模型映射、API Key 环境变量、额外请求头、超时和连续失败冷却。
- Key 的模型白名单在转发前检查；无权限返回 `403`。
- 管理端 `GET/PUT /admin/providers` 可查看和保存配置，GET 不返回明文密钥。
- 指标新增 `gateway_provider_requests_total{provider,status}`。

### 1. 配置 providers.json

默认路径是 `data/providers.json`，也可以随 `DOUBAO_WORK_DATA_DIR` 改变。示例：

```json
{
  "providers": [
    {
      "id": "sub2api-anthropic",
      "display_name": "Sub2API / Claude",
      "base_url": "http://127.0.0.1:8081",
      "api_key": "sk-sub2api-...",
      "models": ["claude-*"],
      "model_map": {"claude-*": "claude-sonnet-4-5"},
      "protocol": "anthropic",
      "auth": "x-api-key",
      "enabled": true,
      "timeout": 120
    },
    {
      "id": "sub2api-openai",
      "display_name": "Sub2API / OpenAI",
      "base_url": "http://127.0.0.1:8081",
      "api_key": "sk-sub2api-...",
      "models": ["gpt-*"],
      "model_map": {"gpt-*": "claude-sonnet-4-5"},
      "protocol": "openai",
      "auth": "bearer",
      "enabled": true,
      "timeout": 120
    }
  ]
}
```

字段说明：

| 字段 | 说明 |
| --- | --- |
| `id` | 小写字母、数字、`-`、`_`，不能重复 |
| `base_url` | `http`/`https` 地址，不能带查询串或片段 |
| `api_key` | 上游密钥；与 `api_key_env` 二选一 |
| `api_key_env` | 从环境变量读取上游密钥 |
| `models` | 模型名或通配符列表，例如 `claude-*` |
| `model_map` | 公开模型名到上游模型名的映射，支持通配符键 |
| `protocol` | `auto`、`openai`、`anthropic`、`responses` |
| `auth` | `both`、`bearer`、`x-api-key` |
| `headers` | 附加到上游请求的静态请求头 |
| `timeout` | 读取超时，1–3600 秒 |
| `enabled` | 是否启用 |

也可以不手工编辑文件，登录管理端后调用：

```http
GET /admin/providers
PUT /admin/providers
```

`PUT` 的请求体与 `providers.json` 相同，都是 `{"providers": [...]}`。GET 返回 `has_api_key` 而不返回明文；把 GET 结果直接 PUT 回去时会保留原有密钥。

### 2. 路由规则

以 Anthropic 请求为例：

```bash
curl http://127.0.0.1:18789/v1/messages \
  -H "x-api-key: sk-doubao-work-..." \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-sonnet-4-5","max_tokens":64,"messages":[{"role":"user","content":"只回复 OK"}]}'
```

处理顺序：

1. `claude-sonnet-4-5` 不在豆包模型目录中。
2. 匹配 `protocol=anthropic`、`models` 含 `claude-*` 的 Provider。
3. 按 `model_map` 改成上游模型名。
4. 使用 Provider 的密钥和请求头转发到 `base_url + /v1/messages`。
5. 上游成功时把状态码、内容类型和 SSE 原样返回；失败时返回上游错误体和状态码。

OpenAI 请求走 `/v1/chat/completions`，规则相同，但只匹配 `protocol=openai` 或 `auto` 的 Provider。

连续 3 次连接失败或 5xx 后，该 Provider 冷却 30 秒；成功一次后清零。

### 3. 本次实测结果

DoubaoWork2API `:18790`（新代码 + Provider 配置）→ Sub2API `:8081` → DoubaoWork2API `:18789`：

| 请求 | 结果 |
| --- | --- |
| `/v1/messages`，`model=claude-sonnet-4-5` | `200`，`PROVIDER_OK` |
| `/v1/messages`，`stream: true` | `200`，完整 Anthropic SSE |
| `/v1/chat/completions`，`model=gpt-4o` | `200`，`OPENAI_PROVIDER_OK` |
| `/admin/providers` GET | `200`，密钥字段为 `has_api_key: true` |

测试结果：`618 passed, 2 skipped`。其中外部 Provider 专项测试覆盖匹配、模型映射、非法 `base_url`、Anthropic 转发、OpenAI 转发与模型列表、Responses 转发、管理端脱敏、密钥保留和 Key 模型权限。

### 4. 零宽空格与请求头

DoubaoWork2API 的 OpenAI 流式路径在部分情况下会先发一个 `U+200B` 占位块，避免上游大提示下客户端长时间看不到内容。该行为可以用请求头关闭：

```http
x-doubao-no-placeholder: 1
```

但经过 Sub2API 时，这个头不一定会被继续转发到最终上游，因此不能保证消除 Sub2API 自己聚合产生的零宽字符。若客户端对文本字节严格敏感，建议在客户端侧过滤 `U+200B`，或让 Sub2API 直接非流式调用。

## 组合时的注意事项

- **不要形成环路**：如果 A 中 Sub2API 的账号 `base_url` 指向 `18789`，就不要再在 `18789` 的 `providers.json` 里把同一个模型指回 `8081`，否则请求会在两个网关之间循环。
- **模型名要分层**：对外暴露的模型名、Sub2API 的模型映射、豆包实际模型名是三段。建议在 `model_map` 中显式写清，避免依赖隐式回落。
- **Key 权限**：外部 Provider 模型同样受 DoubaoWork2API 的 Key 模型白名单约束；给 Key 添加 `claude-*` 这类通配符不会被展开，建议写精确模型名。
- **密钥存储**：`providers.json` 可通过管理端保存为加密格式；手工编辑时是明文，注意文件权限，不要提交到 Git。
- **网络边界**：`base_url` 允许私网地址是为了本机/内网反代；如果把管理端暴露到公网，应限制管理员访问，避免被配置成 SSRF 跳板。

## 尚未覆盖

- `/v1/responses` 已接入外部 Provider 透传，但本次没有用 Sub2API 实测：测试账号是 Anthropic 平台，Sub2API 的 Responses 路由需要对应的 OpenAI 平台账号或分组。
- `/v1/responses` 的外部 Provider 路径只透传创建请求；上游返回的 `response_id` 不写入本地 `ResponseStore`，后续 `GET/DELETE /v1/responses/{id}` 和跨请求 `previous_response_id` 仍依赖本地记录。
- `/v1/models` 只展开精确模型名，`claude-*` 这类通配符不会自动生成模型卡片。
- 外部 Provider 的流式 usage 未解析，限流记账使用请求体估算值。
- Sub2API 旧部署目录中的历史审计数据是否复用，尚未决定；生产环境建议使用独立数据库。
