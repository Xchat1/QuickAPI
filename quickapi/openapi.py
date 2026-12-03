"""Public client contract. The document contains no installation or account data."""

from itertools import chain

from aiohttp import web

from . import __version__
from .api_prompt import compact
from .api_responses import Anthropic, OpenAI
from .responses_output import ResponsesWriter


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def obj(properties, *required):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


def array(items, **options):
    return {"type": "array", "items": items, **options}


def choice(*schemas):
    return {"oneOf": list(schemas)}


def block(kind, properties, *required):
    return obj({"type": {"const": kind}, **properties}, "type", *required)


TEXT = {"type": "string"}
INT = {"type": "integer"}
COUNT = {"type": "integer", "minimum": 0}
BOOL = {"type": "boolean"}
MAP = {"type": "object"}
NULL = {"type": "null"}
MODEL_ID = {
    "type": "string",
    "description": (
        "从 /v1/models 选择型号 ID（例如 claude-sonnet-5-5）或模式别名。带 exact_model=true 的条目逐次核对上游回报的型号。"
        "未公布的供应商型号返回 404。其他未映射的别名使用默认 agent_mode。"
        "内置 quick-fast、quick-balanced、quick-smart 分别请求 Fast、Balanced、Smart 响应模式。"
        "省略时取 agent_modes 中按名称排序的首项，无映射时取 quick。"
        "上游返回 resolved_model_id 时，非流式响应的 model 会显示实际模型。"
    ),
}
TOOL_CHOICE = {
    "oneOf": [TEXT, MAP],
    "description": "传 none 或 type 为 none 的对象可关闭工具。其余值不强制上游选择某个工具。",
}
TEXT_BLOCK = block("text", {"text": TEXT}, "text")
URL = {"type": "string", "description": "公开 HTTP(S) URL 或 data: URL。"}
REMOTE = {"type": "string", "description": "可公开访问且不含凭据的 HTTP(S) URL。"}
URL_SOURCE = block("url", {"url": REMOTE, "media_type": TEXT}, "url")
BASE64_SOURCE = block(
    "base64",
    {"data": {**TEXT, "contentEncoding": "base64"}, "media_type": TEXT},
    "data",
)
IMAGE = block("image", {"source": choice(URL_SOURCE, BASE64_SOURCE)}, "source")
DOCUMENT = block(
    "document",
    {
        "source": choice(
            URL_SOURCE, BASE64_SOURCE, block("text", {"data": TEXT}, "data")
        )
    },
    "source",
)
TOOL_USE = block(
    "tool_use", {"id": TEXT, "name": TEXT, "input": MAP}, "id", "name", "input"
)
OPENAI_CALL = block(
    "function",
    {
        "id": TEXT,
        "function": obj({"name": TEXT, "arguments": TEXT}, "name", "arguments"),
    },
    "id",
    "function",
)
OPENAI_FUNCTION = block(
    "function",
    {"function": obj({"name": TEXT, "description": TEXT, "parameters": MAP}, "name")},
    "function",
)
TOOLS_SCHEMA = obj({"name": TEXT, "description": TEXT, "input_schema": MAP}, "name")
TEXT_OR_BLOCKS = choice(TEXT, array(ref("AnthropicBlock")))
STREAM = {**BOOL, "default": False}
AUTH = [{"BearerAuth": []}, {"ApiKeyAuth": []}, {}]
AUTH_DESCRIPTION = (
    "每个 /v1 接口可使用 Authorization: Bearer 或 x-api-key。仅当未设置配置密钥且从未创建"
    "命名客户端密钥时才接受匿名请求；撤销最后一枚命名密钥后仍需认证。"
)
MODES = {
    "id": TEXT,
    "object": {"const": "model"},
    "owned_by": {"const": "quickapi"},
    "created": {**INT, "description": "响应生成时的 Unix 时间戳（秒）。"},
    "agent_mode": {**TEXT, "description": "与 id 不同时返回该别名对应的上游模式。"},
    "exact_model": {**BOOL, "description": "true 表示仅在上游回报相同型号时返回回复。"},
}
CACHE = {"cache_read_input_tokens": COUNT}
RESPONSE_TEXT = block("output_text", {"text": TEXT, "annotations": array(MAP)}, "text")
RESPONSE_CALL = block(
    "function_call",
    {"call_id": TEXT, "name": TEXT, "namespace": TEXT, "arguments": TEXT},
    "call_id",
    "name",
    "arguments",
)
CUSTOM_CALL = block(
    "custom_tool_call",
    {"call_id": TEXT, "name": TEXT, "namespace": TEXT, "input": TEXT},
    "call_id",
    "name",
    "input",
)
RESPONSE_FUNCTION = block(
    "function",
    {"name": TEXT, "description": TEXT, "parameters": MAP, "strict": BOOL},
    "name",
)
CUSTOM_TOOL = block(
    "custom",
    {
        "name": TEXT,
        "description": TEXT,
        "format": choice(
            block("text", {}),
            block(
                "grammar", {"syntax": TEXT, "definition": TEXT}, "syntax", "definition"
            ),
        ),
    },
    "name",
)
RESPONSE_TOOL = choice(RESPONSE_FUNCTION, CUSTOM_TOOL)
RESPONSE_TEXT_INPUT = block("input_text", {"text": TEXT}, "text")
RESPONSE_FILE = block(
    "input_file", {"file_data": TEXT, "file_url": REMOTE, "filename": TEXT}
)
RESPONSE_CONTENT = choice(
    TEXT,
    array(
        choice(
            RESPONSE_TEXT_INPUT,
            RESPONSE_TEXT,
            block("refusal", {"refusal": TEXT}, "refusal"),
            block("input_image", {"image_url": URL}, "image_url"),
            {
                **RESPONSE_FILE,
                "anyOf": [{"required": ["file_data"]}, {"required": ["file_url"]}],
            },
        )
    ),
)
RESPONSE_MESSAGE = obj(
    {
        "type": {"const": "message"},
        "role": {"enum": ["developer", "system", "user", "assistant"]},
        "content": RESPONSE_CONTENT,
    },
    "role",
    "content",
)

SCHEMAS = {
    "ResponsesInputItem": choice(
        RESPONSE_MESSAGE,
        RESPONSE_CALL,
        CUSTOM_CALL,
        block(
            "function_call_output",
            {"call_id": TEXT, "output": RESPONSE_CONTENT},
            "call_id",
            "output",
        ),
        block(
            "custom_tool_call_output",
            {"call_id": TEXT, "output": RESPONSE_CONTENT},
            "call_id",
            "output",
        ),
        block(
            "reasoning",
            {"summary": array(block("summary_text", {"text": TEXT}, "text"))},
        ),
    ),
    "CreateResponseRequest": obj(
        {
            "model": MODEL_ID,
            "input": choice(TEXT, array(ref("ResponsesInputItem"))),
            "instructions": {**TEXT, "description": "仅作用于当前请求。"},
            "stream": STREAM,
            "store": {
                **BOOL,
                "default": True,
                "description": "保存本轮历史以便同一客户端密钥续聊。",
            },
            "previous_response_id": {
                **TEXT,
                "description": "本机仍保留的上一回合响应 ID。",
            },
            "tools": array(
                choice(
                    RESPONSE_FUNCTION,
                    CUSTOM_TOOL,
                    block(
                        "namespace",
                        {
                            "name": TEXT,
                            "description": TEXT,
                            "tools": array(RESPONSE_TOOL),
                        },
                        "name",
                        "tools",
                    ),
                )
            ),
            "tool_choice": choice(
                {"enum": ["auto", "none", "required"]},
                obj(
                    {
                        "type": {"enum": ["function", "custom"]},
                        "name": TEXT,
                        "namespace": TEXT,
                    },
                    "type",
                    "name",
                ),
            ),
            "parallel_tool_calls": {**BOOL, "default": True},
            "reasoning": obj({"effort": TEXT}),
        },
        "input",
    ),
    "ResponsesUsage": obj(
        {
            "input_tokens": COUNT,
            "output_tokens": COUNT,
            "total_tokens": COUNT,
            "input_tokens_details": obj(
                {"cached_tokens": COUNT, "cache_write_tokens": COUNT}, "cached_tokens"
            ),
            "output_tokens_details": obj(
                {"reasoning_tokens": COUNT}, "reasoning_tokens"
            ),
        },
        "input_tokens",
        "output_tokens",
        "total_tokens",
    ),
    "Response": obj(
        {
            "id": TEXT,
            "object": {"const": "response"},
            "created_at": INT,
            "completed_at": choice(INT, NULL),
            "model": TEXT,
            "status": {"enum": ["in_progress", "completed", "failed"]},
            "output": array(
                choice(
                    block(
                        "message",
                        {
                            "id": TEXT,
                            "role": {"const": "assistant"},
                            "content": array(RESPONSE_TEXT),
                        },
                        "id",
                        "role",
                        "content",
                    ),
                    RESPONSE_CALL,
                    CUSTOM_CALL,
                )
            ),
            "store": BOOL,
            "previous_response_id": choice(TEXT, NULL),
            "usage": choice(ref("ResponsesUsage"), NULL),
            "error": choice(MAP, NULL),
        },
        "id",
        "object",
        "created_at",
        "model",
        "status",
        "output",
        "usage",
    ),
    "Model": obj(MODES, "id", "object", "owned_by", "created"),
    "ModelList": obj(
        {"object": {"const": "list"}, "data": array(ref("Model"))}, "object", "data"
    ),
    "OpenAIContentPart": choice(
        TEXT_BLOCK,
        block("refusal", {"refusal": TEXT}, "refusal"),
        block("image_url", {"image_url": obj({"url": URL}, "url")}, "image_url"),
        block(
            "file",
            {
                "file": {
                    **obj({"filename": TEXT, "file_data": URL, "url": URL}),
                    "anyOf": [{"required": ["file_data"]}, {"required": ["url"]}],
                }
            },
            "file",
        ),
    ),
    "OpenAIInputMessage": obj(
        {
            "role": {
                **TEXT,
                "examples": ["system", "developer", "user", "assistant", "tool"],
            },
            "content": choice(TEXT, array(ref("OpenAIContentPart")), NULL),
            "tool_calls": array(OPENAI_CALL),
            "tool_call_id": TEXT,
        },
        "role",
    ),
    "ChatRequest": obj(
        {
            "model": MODEL_ID,
            "messages": array(ref("OpenAIInputMessage"), minItems=1),
            "stream": STREAM,
            "stream_options": obj({"include_usage": BOOL}),
            "reasoning_effort": TEXT,
            "n": {"const": 1},
            "tools": array(OPENAI_FUNCTION),
            "tool_choice": TOOL_CHOICE,
            "conversation_id": {**TEXT, "format": "uuid"},
            "user": TEXT,
        },
        "messages",
    ),
    "OpenAIUsage": obj(
        {
            "prompt_tokens": COUNT,
            "completion_tokens": COUNT,
            "total_tokens": COUNT,
            **CACHE,
            "cache_write_input_tokens": COUNT,
            "quick_resolved_model_id": TEXT,
            "quick_reported_mode": {
                **TEXT,
                "description": "上游用量帧中报告的模式，仅在上游返回时提供。",
            },
            "quick_cost_usd": {"type": "number"},
            "quick_context_window": INT,
        },
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
    ),
    "ChatCompletion": obj(
        {
            "id": TEXT,
            "object": {"const": "chat.completion"},
            "created": INT,
            "model": TEXT,
            "choices": array(
                obj(
                    {
                        "index": {"const": 0},
                        "finish_reason": {"enum": ["stop", "tool_calls"]},
                        "message": obj(
                            {
                                "role": {"const": "assistant"},
                                "content": choice(TEXT, NULL),
                                "tool_calls": array(OPENAI_CALL),
                            },
                            "role",
                            "content",
                        ),
                    },
                    "index",
                    "finish_reason",
                    "message",
                )
            ),
            "usage": ref("OpenAIUsage"),
        },
        "id",
        "object",
        "created",
        "model",
        "choices",
    ),
    "AnthropicBlock": choice(
        TEXT_BLOCK,
        IMAGE,
        DOCUMENT,
        TOOL_USE,
        block(
            "tool_result",
            {
                "tool_use_id": TEXT,
                "is_error": BOOL,
                "content": choice(TEXT, array(choice(TEXT_BLOCK, IMAGE, DOCUMENT))),
            },
            "tool_use_id",
        ),
        {
            "type": "object",
            "properties": {"type": {"enum": ["thinking", "redacted_thinking"]}},
            "required": ["type"],
            "description": "历史中的思考块可随请求保留，适配器跳过其内容。",
        },
    ),
    "MessagesRequest": obj(
        {
            "model": MODEL_ID,
            "messages": array(
                obj(
                    {
                        "role": {"enum": ["user", "assistant"]},
                        "content": TEXT_OR_BLOCKS,
                    },
                    "role",
                    "content",
                ),
                minItems=1,
            ),
            "system": choice(TEXT, array(TEXT_BLOCK)),
            "stream": STREAM,
            "max_tokens": {
                **COUNT,
                "description": "兼容客户端参数，上游协议未透传该上限。",
            },
            "thinking": obj({"type": TEXT, "budget_tokens": COUNT}),
            "tools": array(TOOLS_SCHEMA),
            "tool_choice": TOOL_CHOICE,
            "metadata": obj({"user_id": TEXT}),
        },
        "messages",
    ),
    "AnthropicUsage": obj(
        {
            "input_tokens": COUNT,
            "output_tokens": COUNT,
            **CACHE,
            "cache_creation_input_tokens": COUNT,
        },
        "input_tokens",
        "output_tokens",
    ),
    "Message": obj(
        {
            "id": TEXT,
            "model": TEXT,
            "type": {"const": "message"},
            "role": {"const": "assistant"},
            "content": array(choice(TEXT_BLOCK, TOOL_USE)),
            "usage": ref("AnthropicUsage"),
            "stop_reason": {"enum": ["end_turn", "tool_use"]},
            "stop_sequence": NULL,
        },
        "id",
        "model",
        "type",
        "role",
        "content",
        "usage",
        "stop_reason",
        "stop_sequence",
    ),
    "TokenCount": obj({"input_tokens": COUNT}, "input_tokens"),
    "ErrorDetail": obj(
        {"message": TEXT, "type": TEXT, "code": TEXT, "param": choice(TEXT, NULL)},
        "message",
        "type",
    ),
    "OpenAIError": obj({"error": ref("ErrorDetail")}, "error"),
    "AnthropicError": block("error", {"error": ref("ErrorDetail")}, "error"),
    "Health": obj(
        {
            "ok": BOOL,
            "time": {**TEXT, "format": "date-time"},
            "version": TEXT,
            "bridge": obj(
                {
                    "upstream_state": {"enum": ["ok", "degraded"]},
                    "lanes": COUNT,
                    "lanes_detail": array(
                        obj(
                            {
                                "name": TEXT,
                                "state": {"enum": ["live", "degraded", "cooled"]},
                                "session_source": {
                                    "enum": ["attached", "spawned", "file"]
                                },
                                "pooled_conversations": COUNT,
                                "last_error": TEXT,
                                "until": {**TEXT, "format": "date-time"},
                            },
                            "name",
                            "state",
                            "session_source",
                            "pooled_conversations",
                        )
                    ),
                },
                "upstream_state",
                "lanes",
                "lanes_detail",
            ),
        },
        "ok",
        "time",
        "version",
        "bridge",
    ),
}


def response(description, schema):
    return {
        "description": description,
        "content": {"application/json": {"schema": schema}},
    }


ERRORS = {
    "400": "请求格式或附件无效。",
    "401": "客户端或上游身份验证失败。",
    "403": "上游拒绝请求或附件。",
    "404": "此模型 ID 未在目录中公布。",
    "409": "上游分配的型号不同（model_mismatch），或未提供可核验的型号（model_unverified）。",
    "413": "请求体超过 4 MiB。",
    "429": "已达到并发上限或上游限流。",
    "502": "上游协议、网络或模型请求失败。",
    "503": "会话源或密钥存储不可用。",
    "504": "等待 Quick 回合超时。",
}


def errors(codes, schema="OpenAIError"):
    return {code: response(ERRORS[code], ref(schema)) for code in codes.split()}


def header(name, explanation):
    return {
        "name": name,
        "in": "header",
        "required": False,
        "schema": TEXT,
        "description": explanation,
    }


CHAT_HEADERS = [
    header("X-Conversation-Id", "可选 UUID；相同值续写同一上游会话。"),
    header("X-Session-Id", "另一种会话 UUID 标头。"),
    header("X-Request-Id", "用于构造响应标识符。"),
]
CHAT_CODES = "400 401 403 404 409 413 429 502 503 504"


def stream_example(anthropic):
    writer = Anthropic("quick", "example") if anthropic else OpenAI("quick", "example")
    if not anthropic:
        writer.base["created"] = 0
    usage = {"input_tokens": 2, "output_tokens": 1}
    events = chain(
        writer.start(False), writer.text("你好"), writer.finish(False, "", [], usage)
    )
    lines = []
    for event in events:
        if anthropic:
            lines.append(f"event: {event['type']}")
        payload = event if isinstance(event, str) else compact(event)
        lines.extend(["data: " + payload, ""])
    return "\n".join(lines) + "\n"


def completion(anthropic):
    if anthropic:
        operation, title, request, result, error = (
            "createMessage",
            "生成 Anthropic 消息",
            "MessagesRequest",
            "Message",
            "AnthropicError",
        )
        stream = (
            "具名 SSE 事件依次包含 message_start、content_block_start、content_block_delta、"
            "content_block_stop、message_delta、message_stop。流启动后的失败通过 error 事件返回。"
        )
    else:
        operation, title, request, result, error = (
            "createChatCompletion",
            "生成 OpenAI 聊天回复",
            "ChatRequest",
            "ChatCompletion",
            "OpenAIError",
        )
        stream = (
            "每帧 data 为 chat.completion.chunk JSON，终止帧为 data: [DONE]。"
            "include_usage=true 且上游有用量时追加 choices 为空的用量帧。流启动后的错误作为 data 帧返回。"
        )
    success = response("stream=false 返回 JSON。stream=true 返回 SSE。", ref(result))
    success["content"]["text/event-stream"] = {
        "schema": {"type": "string", "description": stream},
        "example": stream_example(anthropic),
    }
    return {
        "operationId": operation,
        "summary": title,
        "parameters": CHAT_HEADERS,
        "description": "请求体上限 4 MiB，全部附件合计上限 20 MiB。使用具体型号时，服务在回合完成并核实型号后发送 JSON 或 SSE；409 也可能消耗一次上游调用。",
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": ref(request),
                    "example": {
                        "model": "quick",
                        "messages": [{"role": "user", "content": "你好"}],
                    },
                }
            },
        },
        "responses": {"200": success, **errors(CHAT_CODES, error)},
    }


def create_response():
    writer = ResponsesWriter("quick", "example", request_options={"store": False})
    writer.base["created_at"] = 0
    frames = []
    events = chain(
        writer.start(False),
        writer.text("PONG"),
        writer.finish(
            False,
            "",
            [],
            {
                "input_tokens": 2,
                "output_tokens": 1,
                "resolved_model_id": "claude-sonnet-5-5",
            },
        ),
    )
    for event in events:
        if event["type"] == "response.completed":
            event["response"]["completed_at"] = 1
        frames.append(f"event: {event['type']}\ndata: {compact(event)}\n\n")
    success = response("完整的 Responses 对象或具名 SSE 流。", ref("Response"))
    success["content"]["text/event-stream"] = {
        "schema": {
            **TEXT,
            "description": (
                "response.created 后接文本或工具条目事件。文本通过 response.output_text.delta 返回。"
                "工具参数增量使用 response.function_call_arguments.delta 或 response.custom_tool_call_input.delta。"
                "最终 response.completed 包含整份响应，流中失败时收到 response.failed。"
            ),
        },
        "example": "".join(frames),
    }
    failures = errors(CHAT_CODES)
    failures["404"] = response(
        "模型未公布，或此密钥无法读取 previous_response_id。", ref("OpenAIError")
    )
    failures["413"] = response(
        "请求体超过 4 MiB 或历史链超过 8 MiB。", ref("OpenAIError")
    )
    failures["502"] = response(
        "上游失败，或工具调用未满足 tool_choice 或 parallel_tool_calls。",
        ref("OpenAIError"),
    )
    return {
        "operationId": "createResponse",
        "summary": "创建 OpenAI Responses 回复",
        "description": (
            "支持文本、客户端工具和续聊。已完成的响应在上游报告型号时显示实际短 ID。具体型号请求会在输出前核验。"
            "函数参数 schema 与自定义 grammar 用于生成提示，客户端在执行前应校验参数。强制指定工具时核验调用名称及类型。"
            "store 默认开启，进程内至多保存 128 条响应、总共 32 MiB，重启后清空。"
            "续聊时沿用同一 API Key，按需重新传入 instructions。使用 store=false 时由客户端持有新回合的历史。"
        ),
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": ref("CreateResponseRequest"),
                    "example": {
                        "model": "quick",
                        "instructions": "用中文回复。",
                        "input": "请只回复 PONG",
                        "store": False,
                    },
                }
            },
        },
        "responses": {"200": success, **failures},
    }


PATHS = {
    "/v1/models": {
        "get": {
            "operationId": "listModels",
            "summary": "列出当前可请求的具体型号和模式别名",
            "responses": {
                "200": response(
                    "目录包含配置的模型及本实例成功调用中观测到的型号。",
                    ref("ModelList"),
                ),
                **errors("401 503"),
            },
        }
    },
    "/v1/models/{model_id}": {
        "get": {
            "operationId": "retrieveModel",
            "summary": "查询一个已公布的型号或别名",
            "parameters": [
                {"name": "model_id", "in": "path", "required": True, "schema": TEXT}
            ],
            "responses": {
                "200": response("模型目录项。", ref("Model")),
                **errors("401 404 503"),
            },
        }
    },
    "/v1/chat/completions": {"post": completion(False)},
    "/v1/responses": {"post": create_response()},
    "/v1/messages": {"post": completion(True)},
    "/v1/messages/count_tokens": {
        "post": {
            "operationId": "countMessageTokens",
            "summary": "在本地估算输入 token 数",
            "description": "将渲染后的提示 UTF-8 字节数整除 4；不启动上游模型，远程附件内容不计入估算。",
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": ref("MessagesRequest")}},
            },
            "responses": {
                "200": response("估算的输入 token 数。", ref("TokenCount")),
                **errors("400 401 413 503", "AnthropicError"),
            },
        }
    },
    "/healthz": {
        "get": {
            "operationId": "getHealth",
            "summary": "检查会话源",
            "security": [],
            "responses": {
                "200": response(
                    "查看 ok 与 bridge.upstream_state 判断上游状态。", ref("Health")
                )
            },
        }
    },
    "/": {
        "get": {
            "operationId": "getServiceIndex",
            "summary": "查询服务信息与路由",
            "security": [],
            "responses": {
                "200": response(
                    "服务索引。",
                    obj(
                        {"service": TEXT, "version": TEXT, "endpoints": array(TEXT)},
                        "service",
                        "version",
                        "endpoints",
                    ),
                ),
                "302": {"description": "本机浏览器请求 HTML 时跳转到管理页面。"},
            },
        }
    },
    "/openapi.json": {
        "get": {
            "operationId": "getOpenApiDocument",
            "summary": "读取公共 API 契约",
            "security": [],
            "responses": {"200": response("OpenAPI 3.1 描述文件。", MAP)},
        }
    },
}

DOCUMENTATION = {
    "openapi": "3.1.0",
    "info": {
        "title": "QuickAPI",
        "version": __version__,
        "description": AUTH_DESCRIPTION,
    },
    "servers": [{"url": "/"}],
    "security": AUTH,
    "paths": PATHS,
    "components": {
        "securitySchemes": {
            "BearerAuth": {"type": "http", "scheme": "bearer"},
            "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "x-api-key"},
        },
        "schemas": SCHEMAS,
    },
}


async def openapi(request):
    return web.json_response(DOCUMENTATION)
