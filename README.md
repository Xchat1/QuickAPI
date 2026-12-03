# QuickAPI

**本项目仅供测试和学习。**

用 Python 把已登录的 Amazon Quick 账号接入 OpenAI Responses、Chat Completions 和 Anthropic Messages 客户端。Codex CLI 和使用 Responses 协议的编辑器可连接同一个本机服务。服务直接处理 Quick 的 AIDP WebSocket 协议，上游登录会话由 Quick 桌面版随附的 `quickwork-agent` 提供。

软件采用 MIT 许可证，授权范围及版权声明见仓库中的[许可证原文](LICENSE)。

## 安装与启动

使用 Python 3.10 或更高版本，在包含 `pyproject.toml` 的 QuickAPI 根目录执行以下命令。首次启动时可从样例创建 `config.yaml`。

Windows 上先安装并登录 Amazon Quick 桌面版，然后在当前用户的 PowerShell 中执行以下命令。

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
if (-not (Test-Path -LiteralPath .\config.yaml)) {
    Copy-Item .\config.example.yaml .\config.yaml
}
.\.venv\Scripts\python.exe -m quickapi --probe
.\.venv\Scripts\python.exe -m quickapi
```

macOS 上先安装并登录 Amazon Quick 桌面版。服务依次在 `/Applications` 和 `~/Applications` 中查找 `Amazon Quick.app/Contents/Resources/agent/quickwork-agent`。如果应用安装在其他位置，可在 `config.yaml` 中用 `quick.agent_path` 指定可执行文件的完整路径。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
[ -e config.yaml ] || cp -n config.example.yaml config.yaml
.venv/bin/python -m quickapi --probe
.venv/bin/python -m quickapi
```

`--probe` 使用账号额度发出一次真实请求，打印回复和可用的用量信息后退出。默认情况下服务在独立端口启动官方 agent。macOS 本机单账号模式默认使用 `QUICK_WORK_DESKTOP_MAC`。在 Linux 或 macOS 上连接自己管理的现有 outpost 时，同时设置 `quick.outpost_url` 和 `quick.outpost_token`，并按该 outpost 的桌面平台填写 `quick.surface_type`。使用现有 outpost、会话 JSON 或账号池时，默认值为 `QUICK_WORK_DESKTOP_WINDOWS`。

默认监听 `127.0.0.1:8377`。会话源不可用时仍可查询模型和健康状态，`/healthz` 的 `bridge.lanes_detail` 会给出具体原因。模型列表汇总本机配置和此前实际调用中已确认的型号，当前会话可用性可通过聊天测试验证。

## 本机管理后台

启动后，用本机浏览器打开[管理后台](http://127.0.0.1:8377/admin/)。概览显示账号状态、运行时间和本次启动以来最近 60 次 API 请求的耗时与 HTTP 状态。聊天测试会实际调用模型并使用 Quick 额度。

| 页面 | 可执行的操作 |
| --- | --- |
| [调用量](http://127.0.0.1:8377/admin/#usage) | 查看今天、近 7 天、近 30 天的调用次数、成功与失败、输入与输出 token 和平均耗时，可按模型与密钥查看明细。三个聊天接口及后台聊天测试均计入，查询模型和估算 token 不计入。 |
| [模型 ID](http://127.0.0.1:8377/admin/#models) | 查看实际响应型号、客户端 ID、调用次数及 token 数。可复制 ID，或打开该型号的聊天测试和用量明细。 |
| [API 文档](http://127.0.0.1:8377/admin/#docs) | 按接口查看参数、鉴权和流式响应说明，选择模型并复制 cURL、Python 或 Responses 的 Codex CLI 配置示例。[OpenAPI JSON](http://127.0.0.1:8377/openapi.json) 可直接导入 API 工具。 |
| [API Key](http://127.0.0.1:8377/admin/#keys) | 为每个客户端创建具名密钥，创建时复制一次完整值，之后可单独撤销。首次创建会对所有 `/v1/*` 调用启用鉴权，撤销最后一把后仍要求鉴权。 |

调用量从升级后的首个聊天请求起按服务所在机器的本地日期累计，重启后保留。token 来自上游上报的用量，输入总数包含缓存读写。状态目录中的 `usage.sqlite3` 保存用量汇总，`client-keys.sqlite3` 保存密钥摘要及管理信息。可通过 `--state-dir` 或 `QUICKAPI_STATE_DIR` 指定目录。

「服务设置」可调整并发数、回合超时、模型映射和管理密钥。保存后写入当前配置文件并即时生效。已配置的 `api.api_key` 可继续解锁本机管理页和调用 API。后台创建的客户端密钥仅授权 `/v1/*` 请求。

下图使用演示数据展示模型 ID、客户端别名和调用量。

![管理后台的模型 ID 页面](docs/images/models.png)

## 调用

OpenAI 客户端的 base URL 设为 `http://127.0.0.1:8377/v1`，Anthropic 客户端设为 `http://127.0.0.1:8377`。启用鉴权后，将下例中的环境变量 `QUICKAPI_KEY` 设为客户端密钥。

要指定具体型号，从模型页或 `GET /v1/models` 选择带有 `"exact_model": true` 的 ID，直接填入请求，例如 `"model": "claude-sonnet-5-5"`。服务会选择先前返回过该型号的 Quick 模式，并在回合结束时核对实际型号。型号一致才发送回复，包括 SSE。上游更换型号时返回 HTTP 409（`model_mismatch`），未报告型号时返回 HTTP 409（`model_unverified`）。两种情况都可能消耗本次 Quick 额度。

```sh
curl -N http://127.0.0.1:8377/v1/chat/completions \
  -H "Authorization: Bearer ${QUICKAPI_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"quick","messages":[{"role":"user","content":"请回复 PONG"}],"stream":true}'

curl http://127.0.0.1:8377/v1/messages \
  -H "x-api-key: ${QUICKAPI_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"quick","max_tokens":128,"messages":[{"role":"user","content":"请回复 PONG"}]}'
```

| 接口 | 行为 |
| --- | --- |
| `POST /v1/responses` | OpenAI Responses 文本、工具和历史，支持 JSON、具名 SSE 事件与按响应 ID 续聊 |
| `POST /v1/chat/completions` | OpenAI 消息与工具调用，支持 JSON、SSE 和上游用量 |
| `POST /v1/messages` | Anthropic 内容块、工具结果和 SSE 事件 |
| `POST /v1/messages/count_tokens` | 用渲染后提示的 UTF-8 字节数除以 4 估算输入 token，不调用模型 |
| `GET /v1/models` | 列出已确认的具体型号和本机配置的模式别名 |
| `GET /v1/models/{model_id}` | 查询完整型号或别名，目录中没有该 ID 时返回 404 |
| `GET /openapi.json` | 下载 OpenAPI 3.1 接口定义 |
| `GET /healthz` | 查看会话源、账号冷却和连接池状态 |

Chat Completions 和 Messages 的多轮请求可使用相同的 UUID 作为 `X-Conversation-Id` 或 `X-Session-Id`。不传时每个请求新建上游线程。这两个接口支持图片或文档，较长的提示优先经附件接口上传并等待上游策略检查。单个 HTTP 请求体上限为 4 MiB，附件总量上限为 20 MiB。可公开访问的 HTTP(S) URL 由服务端下载。上游缺少附件服务时，超长文本会分为多个连续回合，因此会增加耗时及用量。

### Responses 与 OpenAI Python SDK

在后台的 Responses 文档页选择模型后，可以复制对应的 cURL、Python 或 Codex CLI 示例。[打开 Responses 文档](http://127.0.0.1:8377/admin/#docs/responses)

![管理后台的 OpenAI Responses 文档页，可选择模型并复制接入示例](docs/images/responses.png)

以下请求只返回本次回复。设置 `"stream": true` 并使用 `curl -N` 即可接收 SSE。从 `response.output_text.delta` 读取增量文本，从 `response.completed` 读取最终响应、型号和用量。

```sh
curl -sS http://127.0.0.1:8377/v1/responses \
  -H "Authorization: Bearer ${QUICKAPI_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"quick","instructions":"用中文回复。","input":"请只回复 PONG","store":false}'
```

安装 OpenAI Python SDK（`python -m pip install openai`）后，可使用 `previous_response_id` 续聊。顶层 `instructions` 只作用于当前回合。

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8377/v1",
    api_key=os.environ.get("QUICKAPI_KEY") or "local",
)
first = client.responses.create(model="quick", input="请记住编号 37。")
reply = client.responses.create(
    model="quick", previous_response_id=first.id, input="刚才的编号是多少？"
)
print(reply.output_text)
```

`store` 默认开启。历史按客户端密钥隔离，最多留存 128 条响应，内存总量上限为 32 MiB，单条历史链上限为 8 MiB。换密钥、服务重启或记录被淘汰后，请在 `input` 中重新发送需要的消息。用 `store: false` 可以让客户端自行保管新回合的消息与输出条目。

工具在 `tools` 中声明，也可以用 `namespace` 分组。函数参数 schema 和自定义 grammar 会作为生成提示传给上游，客户端执行前应校验参数。要求特定工具时，服务会核对回复中的工具名称和类型，未满足要求时返回错误。收到 `function_call` 时解析其 `arguments` JSON 字符串，收到 `custom_tool_call` 时直接读取其 `input` 字符串。客户端执行后，把 `type`、相同的 `call_id` 和字符串 `output` 放入下一次请求的 `input` 数组，结果类型分别为 `function_call_output` 和 `custom_tool_call_output`。使用 `store: false` 时同时带上原消息和调用条目。

### Codex CLI

启动 QuickAPI 后，在 macOS 或 Linux 终端执行下面的一次性命令。这些参数只作用于本次运行。启用鉴权时，先将客户端密钥导出为 `QUICKAPI_KEY`。允许匿名请求时，删去 `env_key` 所在的参数行。要固定型号，把 `model` 改为目录中带 `exact_model: true` 的 ID，或从后台复制已选好型号的命令。[Responses 接入示例](http://127.0.0.1:8377/admin/#docs/responses)

```sh
codex exec --ignore-user-config --ephemeral --skip-git-repo-check --sandbox read-only \
  -c 'model="quick"' \
  -c 'model_provider="quickapi"' \
  -c 'web_search="disabled"' \
  -c 'model_providers.quickapi.name="QuickAPI"' \
  -c 'model_providers.quickapi.base_url="http://127.0.0.1:8377/v1"' \
  -c 'model_providers.quickapi.wire_api="responses"' \
  -c 'model_providers.quickapi.supports_websockets=false' \
  -c 'model_providers.quickapi.env_key="QUICKAPI_KEY"' \
  "请只回复 PONG，不调用工具。"
```

如需在独立的 Codex 实例中保存 provider，以下内容可直接放入该实例的 `config.toml`。允许匿名请求时，删去 `env_key` 行。

```toml
model = "quick"
model_provider = "quickapi"
web_search = "disabled"

[model_providers.quickapi]
name = "QuickAPI"
base_url = "http://127.0.0.1:8377/v1"
wire_api = "responses"
supports_websockets = false
env_key = "QUICKAPI_KEY"
```

该命令会通过 QuickAPI 发出一次模型请求。配置使用 HTTP SSE，并关闭 Codex 的托管网页搜索。Codex CLI 0.171.0 在此配置下会携带客户端工具声明，工具由 Codex 执行。可配置 OpenAI 兼容 provider 的编辑器可填相同的模型、密钥和以 `/v1` 结尾的基址，协议选择 Responses。[Codex 官方配置参考](https://developers.openai.com/codex/config-reference/)

## 配置与工具

配置按命令行 `--config`、环境变量 `QUICKAPI_CONFIG`、当前目录的 `config.yaml`、平台用户配置目录的顺序查找。初次运行可直接使用默认值。相对路径以服务启动目录为准。配置样例包含模型映射、账号池、代理和文件工具。[配置样例](config.example.yaml)

- 缺省配置提供 `quick-fast`、`quick-balanced`、`quick-smart` 三个模式别名，原有 `quick` 仍使用 Smart。已有显式 `quick.agent_modes` 配置沿用原映射。Quick 在每次调用时分配具体型号，用量看板可按请求 ID 和实际 ID 组合筛选。[Quick 响应模式](https://docs.aws.amazon.com/quick/latest/userguide/using-quick-chat.html)
- `quick.accounts` 可配置多组独立会话源。新线程轮询可用账号，已建立的线程保持账号亲和。也可通过 `quick.session_file` 读取已有 JSON，文件需包含 `ws_host`、`id_token` 和已注册的 `outpost_id`。如果会话提供 `actor_arn`，服务会在握手时传递它。
- `server.max_concurrency` 限制同时进行的上游回合，超限时返回 HTTP 429。`server.turn_timeout_seconds` 控制单回合超时。
- 默认将客户端声明的工具调用返回给客户端执行。设置 `tools.files.enabled: true` 可启用 `Read`、`Write`、`Edit`、`LS`、`Glob` 和 `Grep`。将 `tools.files.root` 指向允许操作的工作目录，`Grep` 按字面文本匹配。这些工具会在服务机器上实际读写文件。`tools.max_tool_rounds` 限制自动执行轮数。
- `tools.mode` 支持 `auto`、`passthrough`、`server`。Bash 工具由客户端执行，启动服务时请将 `tools.bash.enabled` 保持为 `false`。
- `debug.enabled` 记录请求路由、状态和耗时。`debug.log_frames` 附加帧类型计数。调试记录保存在 `--state-dir` 或 `QUICKAPI_STATE_DIR` 指定的目录下，记录中不含凭据、提示或回复正文。

## 测试

从项目目录运行 `python -m unittest discover -s tests -v`。测试覆盖本地协议与接口行为。真实账号联调使用上述 `--probe` 命令。

## 提交和推送前的隐私检查

每次新克隆后，在根目录执行 `python scripts/setup_privacy.py`。脚本在当前仓库启用 Git 钩子，将作者与提交者设为 `QuickAPI <quickapi@example.invalid>`，并关闭此仓库的自动提交签名。常规 `git commit` 会检查暂存内容、提交说明以及 Git 实际使用的作者和提交者身份。也可以先用 `python scripts/check_privacy.py` 检查暂存内容。

需要排除个人昵称、旧项目名称或仓库地址时，在本机 `.git/quickapi-private-terms` 中每行写一个需要拦截的字面值。此清单只存在于本机，每份新克隆都需要重新填写。

暂存检查只接受允许公开的文件路径，并扫描文本中的凭据和私密标识。两张演示截图按已人工检查的文件 SHA-256 放行。替换图片后，应复核画面和元数据，再更新对应指纹。

Git 自动创建合并提交或应用邮件补丁时也会触发检查。推送前，钩子会复核待推送的 Git 历史。初始化脚本只配置本地检查，远端仓库由维护者自行设置。本地钩子可被跳过或移除，不能作为远端的访问控制。

## MIT 开源发布计划

仓库已提供 Python 源码、接口测试、管理后台和配置样例。打包配置已声明 SPDX 许可证标识 `MIT` 并纳入原始 `LICENSE`。源码包清单已列入 README 使用的两张后台截图，`.gitignore` 已排除用量库 `usage.sqlite3*` 和密钥库 `client-keys.sqlite3*` 及其 SQLite 辅助文件。[项目元数据](pyproject.toml) · [源码包清单](MANIFEST.in)

每个候选版本都在本地执行以下三项发布检查。首个远端版本待维护者发布。

1. **检查公开内容。** 复核拟发布的文件清单和截图，确保样例中的凭据字段为空或使用占位值。排除运行中的 `config.yaml`、会话 JSON、真实密钥与令牌、SQLite 数据库、日志及虚拟环境。审查密钥时只记录文件位置，避免复制凭据值。
2. **打包并核对内容。** 在干净的源码副本中预装 `build`、`twine`、`wheel` 及 `pyproject.toml` 声明的构建依赖。离线执行 `python -m build --no-isolation` 生成源码包和 wheel，再用 `python -m twine check dist/*` 检查发布元数据。展开两种产物，复核许可证、管理页静态资源、配置样例及敏感文件排除结果，并确认源码包包含两张截图。
3. **验证候选版本。** 在干净的虚拟环境安装 wheel，执行 `quickapi --help` 并检查安装后的管理页静态资源。在解包后的源码中运行上述测试，验证协议、接口和本机管理页。记录通过验证的版本号和两种产物的 SHA-256。

**待发布。** 维护者核对版本号，整理变更记录、支持的 Python 版本、安装说明和校验值，确认渠道后创建对应标签并发布 MIT 源码、wheel 和源码包。
