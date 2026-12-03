# QuickAPI

QuickAPI 把已登录的 Amazon Quick 桌面会话接入本机开发工具。Codex CLI 可以通过 OpenAI Responses 调用模型，聊天客户端可以使用 Chat Completions 或 Anthropic Messages。随服务启动的 Web 后台用于查看实际响应型号、按客户端统计用量和管理 API 密钥。

**本项目仅供测试和学习。** 软件采用 [MIT 许可证](LICENSE)。

## 快速开始

准备 Python 3.10 或更高版本，在运行服务的电脑上安装 Amazon Quick 桌面版并完成登录。克隆或下载源码后，进入包含 `pyproject.toml` 的目录，执行所在平台的命令。首次启动可以直接使用默认配置。

**macOS**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -m quickapi
```

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -m quickapi
```

保持终端运行，用本机浏览器打开管理后台。如果健康检查返回 `"ok": true`，说明至少一个 Quick 会话已就绪。若为 `false`，查看响应中的 `bridge.lanes_detail`，并确认桌面版已登录。健康检查不会发起模型调用。[打开管理后台](http://127.0.0.1:8377/admin/) · [查看健康状态](http://127.0.0.1:8377/healthz)

### 发送第一个请求

在另一个终端运行以下 cURL 示例（macOS、Linux 或 Git Bash）。默认配置允许匿名请求。如果已启用鉴权，请将客户端密钥设为环境变量 `QUICKAPI_KEY`，并在命令中添加 `-H "Authorization: Bearer ${QUICKAPI_KEY}"`。这个请求会使用 Quick 账号的模型额度。

```sh
curl -sS http://127.0.0.1:8377/v1/responses \
  -H 'Content-Type: application/json' \
  -d '{"model":"quick","input":"请只回复 PONG","store":false}'
```

成功时，JSON 中的 `status` 为 `completed`，回复文本位于 `output[0].content[0].text`。也可以在后台的「聊天测试」发送同一条消息。

## 选择模型

首次调用可使用 `quick`，默认对应 Quick 的 Smart 模式。服务从实际调用中记录上游返回的具体型号，并将这些型号和配置的模式别名一起列入 `GET /v1/models`。

| 需求 | 请求中的 `model` | 行为 |
| --- | --- | --- |
| 选择响应模式 | `quick-fast`、`quick-balanced` 或 `quick-smart` | Quick 按所选模式分配本次请求使用的型号。 |
| 固定具体型号 | 从目录复制标有 `exact_model: true` 的 ID，例如 `claude-sonnet-5-5` | 服务核对上游实际返回的型号后再交付回复，流式请求也会等待核验。 |

固定型号时，HTTP 409 表示本次调用无法交付指定型号的回复。`model_mismatch` 表示上游分配了其他型号，`model_unverified` 表示上游没有报告型号。这两种情况都可能消耗本次额度。

![模型目录中的具体型号、客户端别名、调用次数和 token 用量（演示数据）](docs/images/models.png)

## 接入 Codex CLI 与编辑器

将以下配置合并到 Codex CLI 的 `config.toml`。如果 QuickAPI 已启用鉴权，在启动 Codex 的环境中设置客户端密钥 `QUICKAPI_KEY`，并取消最后一行的注释。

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

在项目目录启动 `codex` 即可使用该配置，工具调用由 Codex 执行。支持自定义服务的编辑器填写相同的 `base_url` 和模型 ID，协议选择 Responses。后台也可以按选定型号生成一次性 Codex 命令。[查看 Responses 接入示例](http://127.0.0.1:8377/admin/#docs/responses)

## API 参考

| 客户端或用途 | 接口 | 支持的操作 |
| --- | --- | --- |
| OpenAI Responses | `POST /v1/responses` | 文本生成、SSE、工具调用、使用 `previous_response_id` 续聊 |
| OpenAI Chat Completions | `POST /v1/chat/completions` | 消息列表、工具调用、流式输出 |
| Anthropic Messages | `POST /v1/messages` | 内容块、工具结果、流式输出 |
| 输入用量估算 | `POST /v1/messages/count_tokens` | 在本地估算输入 token 数 |
| 模型目录 | `GET /v1/models`、`GET /v1/models/{model_id}` | 列出型号与模式别名，或查询单个 ID |

OpenAI 客户端的基址为 `http://127.0.0.1:8377/v1`，Anthropic 客户端的基址为 `http://127.0.0.1:8377`。后台文档提供各接口的请求参数、鉴权头和可复制的示例，也可将 OpenAPI 3.1 定义导入自己的 API 工具。[浏览接口文档](http://127.0.0.1:8377/admin/#docs) · [打开 OpenAPI JSON](http://127.0.0.1:8377/openapi.json)

<details>
<summary>预览后台的 Responses 接口文档（演示数据）</summary>

![Responses 文档中的型号选择、请求参数和客户端接入示例](docs/images/responses.png)

</details>

## 密钥、用量与配置

- **客户端密钥**　在后台「API Key」中为每个客户端创建独立密钥。完整值仅在创建时显示。创建第一把后，所有 `/v1/*` 请求都需要鉴权，撤销最后一把后仍需鉴权。管理密钥通过 `api.api_key` 配置。
- **调用量**　在「调用量」按日期、模型或密钥查看请求次数、失败数、token 用量与耗时。统计保存在本机 SQLite 数据库中，重启后仍可查阅。Responses 的续聊历史保存在内存中，服务重启后需要由客户端重发上下文。
- **自定义配置**　将配置样例复制为根目录的 `config.yaml`，可调整监听地址、并发上限或会话来源。使用已有的独立 outpost 时，同时设置 `quick.outpost_url` 和 `quick.outpost_token`。用 `--state-dir` 可另选密钥和用量数据库目录。后台仅允许本机访问。[查看配置样例](config.example.yaml)

## 开发与发布

在已安装项目依赖的 Python 环境中运行 `python -m unittest discover -s tests -v` 执行测试。参与开发时，在新克隆中运行 `python scripts/setup_privacy.py` 启用仓库专用 Git 署名和隐私检查。提交时检查暂存文件与提交说明，推送前检查提交历史。可在本机 `.git/quickapi-private-terms` 中逐行添加要排除的私密标识。

**MIT 发布计划**包括审查公开文件与演示截图、构建源码包和 wheel、核对许可证和包内容，并在干净环境验证安装与测试。完成后按版本打标签，随发布说明提供产物和 SHA-256 校验值。[构建配置](pyproject.toml) · [许可证](LICENSE)
