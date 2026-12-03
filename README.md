# QuickAPI

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-16A34A?style=flat-square)](LICENSE)
[![Protocols](https://img.shields.io/badge/API-OpenAI%20Responses%20%7C%20Chat%20%7C%20Anthropic-0F766E?style=flat-square)](#api-参考)
[![OpenAPI 3.1](https://img.shields.io/badge/Spec-OpenAPI%203.1-0284C7?style=flat-square)](#api-参考)

将已登录的 **Amazon Quick** 桌面会话桥接为标准的 **OpenAI Responses**、**OpenAI Chat Completions** 与 **Anthropic Messages** 本机 HTTP API 服务。支持 Codex CLI、各类编辑器与 SDK 无缝接入，并内置本机 Web 管理控制台、精确型号核验、客户端密钥管理与调用量统计。

[核心特性](#核心特性) · [工作原理](#工作原理) · [快速开始](#快速开始) · [客户端接入](#客户端接入) · [模型选择](#模型选择与精确型号核验) · [Web 控制台](#web-管理控制台) · [API 参考](#api-参考) · [配置与命令行](#配置与命令行) · [开发与测试](#开发与测试)

> [!NOTE]
> 本项目仅供测试与学习用途，使用前请确认符合相关平台的服务条款。项目源码采用 [MIT 许可证](LICENSE) 发布。

---

## 核心特性

- **三协议统一适配**：同时提供 `POST /v1/responses`、`POST /v1/chat/completions` 与 `POST /v1/messages`，支持 SSE 流式输出、图片与文件附件以及工具调用，一套本机服务即可兼容 Codex CLI、IDE 插件、OpenAI / Anthropic SDK 与聊天客户端。
- **直连上游与灵活会话源**：直接处理 Quick 的 AIDP WebSocket 协议，默认自动在独立端口拉起桌面版附带的 `quickwork-agent` 获取会话；亦支持连接外部独立 Outpost、读取会话 JSON 文件以及配置多账号轮询池（支持会话亲和与异常冷却）。
- **精确型号核验（`exact_model`）**：自动从真实请求中记录上游实际返回的模型 ID 并收录至 `GET /v1/models`。当客户端显式指定具体型号时，服务端会完整核验上游回报型号后再交付响应（含流式请求），避免静默路由到其他模型。
- **内置本机 Web 控制台**：开箱自带控制台与 OpenAPI 3.1 文档，支持在线聊天测试、按日期/模型/密钥统计调用量与 token 消耗、模型目录浏览、客户端 API Key 生命周期管理以及常用参数热更新。
- **清晰的安全边界**：管理后台严格限制本机回环地址访问并校验同源与请求头；客户端密钥仅以 SHA-256 摘要保存在本地 SQLite 数据库中，首次签发后采用 fail-closed 鉴权策略，且管理密钥与客户端密钥职责分离。
- **客户端工具透传与可选文件工具**：默认将客户端声明的函数工具及 Responses `custom` / `namespace` 工具交由客户端自行执行；如需服务端辅助，亦可按需在指定工作目录内开启受限文件工具。

## 工作原理

```mermaid
flowchart LR
    subgraph Clients["本机客户端"]
        C1["Codex CLI / 编辑器"]
        C2["OpenAI SDK / 客户端"]
        C3["Anthropic SDK / 客户端"]
    end

    subgraph Server["QuickAPI 本机服务 (127.0.0.1:8377)"]
        API["/v1/* 协议适配与型号核验"]
        Admin["/admin/ Web 控制台 (仅回环)"]
        Store[("SQLite: 用量与密钥摘要")]
    end

    Session["会话来源: quickwork-agent / Outpost / Session JSON"]
    Upstream["Amazon Quick (AIDP WebSocket)"]

    C1 & C2 & C3 --> API
    API --> Store
    Admin --> Store
    API -. "获取会话凭据" .-> Session
    API -- "直连 AIDP WebSocket" --> Upstream
```

## 快速开始

### 环境要求

- **Python 3.10** 或更高版本
- 已在本机安装并登录 **Amazon Quick 桌面版**（若通过外部 Outpost 或会话 JSON 文件接入，则无需本机桌面端）

### 1. 安装与启动

克隆或下载代码后，进入包含 `pyproject.toml` 的项目根目录，按操作系统执行以下命令。首次启动无需手动创建配置文件，服务会使用默认配置并监听 `127.0.0.1:8377`。

**macOS / Linux**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/quickapi
```

**Windows (PowerShell)**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\quickapi.exe
```

> 也可以通过 `.venv/bin/python -m quickapi`（Windows 为 `.\.venv\Scripts\python.exe -m quickapi`）启动。如需自定义配置，可将 [config.example.yaml](config.example.yaml) 复制为根目录的 `config.yaml`。

### 2. 验证服务状态

保持服务终端运行，在另一个终端执行健康检查（**不会触发模型调用，也不消耗额度**）：

```bash
curl -sS http://127.0.0.1:8377/healthz
```

- 返回 JSON 中 `"ok": true` 表示至少一个 Quick 会话通道已就绪。
- 若 `"ok": false`，请查看响应中的 `bridge.lanes_detail`，确认 Amazon Quick 桌面版已登录，或在 `config.yaml` 中正确指定 `quick.agent_path`。
- 如需快速验证端到端模型连通性，可执行 `.venv/bin/quickapi --probe`（Windows 为 `.\.venv\Scripts\quickapi.exe --probe`），该命令会发出一次真实请求并打印回复与用量后退出（消耗账号额度）。
- 打开本机浏览器访问 `http://127.0.0.1:8377/admin/` 即可进入 Web 管理控制台。

### 3. 发送第一个请求

默认配置下，未配置密钥时允许本机匿名调用。该请求会消耗 Quick 账号的模型额度：

```bash
curl -sS http://127.0.0.1:8377/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{"model":"quick","input":"请只回复 PONG","store":false}'
```

若已启用鉴权，请先在环境中导出客户端密钥 `QUICKAPI_KEY`，并在请求中附加 `-H "Authorization: Bearer ${QUICKAPI_KEY}"`。

成功响应中 `status` 为 `"completed"`，回复正文位于 `output[0].content[0].text`。也可以直接在管理后台的「聊天测试」页发送消息验证。

## 客户端接入

| 客户端类型 | Base URL | 鉴权请求头 |
| --- | --- | --- |
| OpenAI Responses / Chat Completions | `http://127.0.0.1:8377/v1` | `Authorization: Bearer ${QUICKAPI_KEY}` |
| Anthropic Messages | `http://127.0.0.1:8377` | `x-api-key: ${QUICKAPI_KEY}`（亦支持 `Bearer`） |

### Codex CLI 与 Responses 编辑器

将以下配置合并到 Codex CLI 的 `config.toml`。若 QuickAPI 已启用鉴权，请在运行环境中设置 `QUICKAPI_KEY` 并取消 `env_key` 行的注释：

```toml
model = "quick"
model_provider = "quickapi"
web_search = "disabled"

[model_providers.quickapi]
name = "QuickAPI"
base_url = "http://127.0.0.1:8377/v1"
wire_api = "responses"
supports_websockets = false
# env_key = "QUICKAPI_KEY"
```

在项目目录启动 `codex` 即可使用该配置，所有工具调用均由 Codex 本机执行。支持自定义服务端的编辑器填写相同的 `base_url` 与模型 ID，协议选择 **Responses** 即可。

> 提示：管理后台「API 文档」页支持按指定模型一键生成可直接运行的一次性 `codex exec` 命令与 TOML 配置。

### OpenAI Python SDK

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8377/v1",
    api_key=os.environ.get("QUICKAPI_KEY") or "local",
)

# Responses API
reply = client.responses.create(
    model="quick",
    instructions="用中文简洁回复。",
    input="请只回复 PONG",
    store=False,
)
print(reply.output_text)

# Chat Completions API 同样使用上述 client：
# completion = client.chat.completions.create(
#     model="quick",
#     messages=[{"role": "user", "content": "你好"}],
# )
```

### Anthropic Python SDK

```python
import os
from anthropic import Anthropic

client = Anthropic(
    base_url="http://127.0.0.1:8377",
    api_key=os.environ.get("QUICKAPI_KEY", "local"),
)

message = client.messages.create(
    model="quick",
    max_tokens=256,
    messages=[{"role": "user", "content": "请只回复 PONG"}],
)
print(message.content[0].text)
```

## 模型选择与精确型号核验

QuickAPI 同时支持**响应模式别名**与**精确型号 ID**，均可通过 `GET /v1/models` 或管理后台「模型 ID」页查询：

| 使用场景 | `model` 参数值 | 行为说明 |
| --- | --- | --- |
| 按响应模式自动调度 | `quick`、`quick-fast`、`quick-balanced`、`quick-smart` | 由 Quick 按对应模式（`quick` 默认映射为 `smart`）分配本次请求的底层模型。 |
| 锁定具体模型 | 目录中带有 `exact_model: true` 的公开 ID（如 `claude-sonnet-5-5`） | 服务端从历史调用中自动收录实际观测到的型号；请求时严格核验上游实际返回的型号后再交付结果。 |

> [!IMPORTANT]
> 请求 `exact_model: true` 的精确型号时，服务会在本机缓冲完整回合（包括流式 SSE 请求），确认上游上报的模型 ID 与请求一致后才会向客户端发送响应。若上游分配了其他型号（`model_mismatch`）或未上报型号（`model_unverified`），接口将返回 **`HTTP 409 Conflict`**。由于上游回合已经执行，这两种情况仍可能消耗账号额度。

## Web 管理控制台

服务启动后，在本机浏览器访问 `http://127.0.0.1:8377/admin/`（仅允许本机回环地址，拒绝跨站及代理转发请求）。

| 页面 | 功能说明 |
| --- | --- |
| **概览** | 查看上游连接状态、账号通道、活动会话、运行时长、客户端接入地址及最近 60 次请求状态，支持手动刷新会话。 |
| **聊天测试** | 直接在浏览器中测试任意可用模型的回复内容与 token 用量（消耗账号额度）。 |
| **调用量** | 按今日 / 近 7 天 / 近 30 天汇总调用次数、成功/失败数、输入/输出 token（输入含缓存读写）与平均耗时，支持按模型和密钥筛选。 |
| **模型 ID** | 查看实际观测到的响应模型与模式别名映射，一键复制精确模型 ID 或跳转至用量明细与聊天测试。 |
| **API Key** | 为不同客户端创建独立具名密钥（完整值仅在创建时显示一次）并支持单独撤销。 |
| **API 文档** | 交互式接口文档，按选定模型自动生成 cURL、Python、Codex CLI 与 TOML 示例，并提供 OpenAPI JSON 导出。 |
| **服务设置** | 在线修改最大并发数、回合超时、模型别名映射与管理密钥，保存后原子写入配置文件并即时热生效。 |

![QuickAPI 管理后台 — 模型 ID 与用量统计（演示数据）](docs/images/models.png)

<details>
<summary>展开预览：交互式 API 文档与 Codex CLI 示例（演示数据）</summary>

![QuickAPI 管理后台 — OpenAI Responses 接口文档与示例（演示数据）](docs/images/responses.png)

</details>

## API 参考

### 端点一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/v1/responses` | OpenAI Responses：文本、图片/文件附件、具名 SSE、`function` / `custom` / `namespace` 工具调用、`tool_choice`、`store` 与 `previous_response_id` 续聊。 |
| `POST` | `/v1/chat/completions` | OpenAI Chat Completions：多轮消息、图片/文件附件、函数工具调用、SSE 流与 `stream_options.include_usage`。 |
| `POST` | `/v1/messages` | Anthropic Messages：内容块、`system` 提示、`thinking` 开关、工具调用与工具结果、SSE 流。 |
| `POST` | `/v1/messages/count_tokens` | 按渲染后的 UTF-8 字节数在本地估算输入 token（不调用上游、不消耗额度）。 |
| `GET` | `/v1/models` | 列出预设模式别名与实际观测到的 `exact_model` 模型目录。 |
| `GET` | `/v1/models/{model_id}` | 查询单个模型 ID 的详细信息，不存在时返回 `404`。 |
| `GET` | `/healthz` | 检查上游会话源与账号通道健康状态（不消耗额度）。 |
| `GET` | `/openapi.json` | 导出 OpenAPI 3.1 JSON 规范，可直接导入各类 API 工具。 |

**会话复用机制：**
- **Responses**：默认 `store: true`，客户端使用同一 API Key 与上一回合的 `id`（`previous_response_id`）续聊。历史按凭据隔离保存在有界本机内存中，服务重启后清空；`store: false` 时由客户端自行传递完整上下文。
- **Chat Completions / Messages**：在请求头中传递相同 UUID 的 `X-Conversation-Id` 或 `X-Session-Id` 即可复用上游对话线程。

### 常见 HTTP 状态码

| 状态码 | 含义与排查方向 |
| --- | --- |
| `400` | 请求体 JSON 或参数格式无效，请检查字段类型与必填项。 |
| `401` | API Key 无效，或上游 Quick 账号会话已过期。 |
| `404` | 请求了未知的模型 ID 或不存在的 `previous_response_id`。 |
| `409` | 精确型号核验未通过（`model_mismatch` 或 `model_unverified`）。 |
| `413` | 请求体超过 4 MiB 限制，或待缓存的 Responses 续聊链过大（建议改用 `store: false`）。 |
| `429` | 超出本机 `server.max_concurrency` 并发上限或上游限流。 |
| `502 / 503 / 504` | 上游会话不可用、异常中断或单回合超时，请通过 `/healthz` 查看详情。 |

> 流式响应在发送 HTTP 200 后如发生异常，错误将通过 SSE 事件流内联返回，客户端应同时检查 HTTP 状态码与流内错误事件。

## 配置与命令行

### 命令行参数与环境变量

| 参数 | 环境变量 | 说明 |
| --- | --- | --- |
| `--config PATH` | `QUICKAPI_CONFIG` | 指定 YAML 配置文件路径。 |
| `--state-dir DIR` | `QUICKAPI_STATE_DIR` | 指定用量库、密钥库与调试日志的存储目录。 |
| `--probe` | — | 向默认模式发起一次真实上游探测并打印回复与用量后退出。 |
| `--probe-text TEXT` | — | 配合 `--probe` 自定义探测提示词（默认 `"Reply with exactly: PONG"`）。 |
| `--version` | — | 打印当前版本号并退出。 |

### 配置文件查找顺序与持久化路径

QuickAPI 按以下顺序定位配置文件；若均不存在，则直接使用内置默认配置启动：

1. 命令行参数 `--config`
2. 环境变量 `QUICKAPI_CONFIG`
3. 当前工作目录下的 `./config.yaml`
4. 系统用户配置目录：
   - **macOS**：`~/Library/Application Support/quickapi/config.yaml`
   - **Windows**：`%APPDATA%\quickapi\config.yaml`
   - **Linux**：`${XDG_CONFIG_HOME:-~/.config}/quickapi/config.yaml`

统计与密钥数据默认保存在状态目录（Windows 为 `%LOCALAPPDATA%\quickapi\python`，macOS / Linux 为 `${XDG_STATE_HOME:-~/.local/state}/quickapi/python`）：
- `usage.sqlite3`：按本机日期持久化的调用量与 token 汇总（服务重启后保留）。
- `client-keys.sqlite3`：客户端密钥元数据与 SHA-256 摘要。

完整注释模板请参阅 [config.example.yaml](config.example.yaml)。

### 核心配置项说明

- **服务与并发（`server`）**
  - `listen`：监听地址，默认 `127.0.0.1:8377`。
  - `max_concurrency`：上游最大并发回合数（默认 `16`），超限时返回 `429`。
  - `turn_timeout_seconds`：单回合超时时间（默认 `600` 秒）。
- **鉴权与密钥（`api`）**
  - `api.api_key`：管理密钥，用于保护本机管理后台，同时也兼容用于 `/v1/*` 请求。
  - **客户端独立密钥**：推荐在后台「API Key」页按客户端分别创建。创建第一把密钥后，所有 `/v1/*` 请求均须提供有效密钥；即使后续撤销全部客户端密钥，鉴权仍保持开启，不会回退为匿名访问。
- **上游会话源（`quick`）**
  - **自动拉起（默认）**：自动查找桌面版随附的 `quickwork-agent`（macOS 自动检查 `/Applications` 与 `~/Applications`，并在本机单账号模式默认采用 `QUICK_WORK_DESKTOP_MAC`）并在独立端口（`outpost_port: 0`，禁止使用桌面端端口 `8780`）运行。若桌面应用安装于非常规路径，可通过 `quick.agent_path` 指定。
  - **接入外部 Outpost**：同时配置 `quick.outpost_url` 与 `quick.outpost_token`，并按该 Outpost 所属平台填写 `quick.surface_type`（默认 `QUICK_WORK_DESKTOP_WINDOWS`）。
  - **会话文件**：通过 `quick.session_file` 指定包含 `ws_host`、`id_token`、`outpost_id`（可选 `actor_arn`、`usable_until`）的 JSON 文件。
  - **多账号池**：通过 `quick.accounts` 配置多组会话源；新会话在可用账号间轮询，已建立会话保持账号亲和，异常账号按 `cooldown_seconds`（默认 `60` 秒）自动冷却。
  - **模式与网络**：可通过 `agent_modes` 自定义别名映射，通过 `thinking_effort` 与 `proxy` 调整推理强度及代理。
- **工具执行（`tools`）**
  - `mode` 支持 `auto`（默认）、`passthrough`、`server`。默认情况下，客户端声明的工具全部交还客户端执行。
  - 设置 `tools.files.enabled: true` 并配置允许访问的 `tools.files.root` 后，可在服务端启用 `Read`、`Write`、`Edit`、`LS`、`Glob`、`Grep`（单次最多自动执行 `tools.max_tool_rounds` 轮，默认 `4`）。请注意服务端文件工具会直接读写指定工作目录。
  - `tools.bash.enabled` 须保持 `false`（命令执行由客户端负责）。
- **调试日志（`debug`）**
  - 开启 `debug.enabled: true` 后，会在状态目录记录请求路由、状态与耗时（默认保留 `14` 天）；`debug.log_frames: true` 可额外记录帧类型计数。日志不包含任何凭据、提示词或回复正文。

## 开发与测试

以可编辑模式安装项目并运行全部单元测试：

```bash
.venv/bin/python -m pip install -e .
.venv/bin/python -m unittest discover -s tests -v
```

### 提交前隐私检查

参与仓库开发或向远端推送前，请在克隆的仓库根目录初始化本地 Git 钩子：

```bash
python scripts/setup_privacy.py
```

该脚本会配置仓库专用署名并启用 `.githooks` 检查：在提交与推送前自动扫描暂存文件、提交说明与历史，拦截凭据、本机个人路径及未审查的敏感文件。如需额外过滤自定义词条，可在本机 `.git/quickapi-private-terms` 中逐行添加（仅作用于当前克隆）。

## 许可证

本项目基于 [MIT 许可证](LICENSE) 开源。
