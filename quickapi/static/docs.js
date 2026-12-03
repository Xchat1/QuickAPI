"use strict";

(() => {
  const endpoints = [
    { id: "openai", label: "OpenAI 聊天", method: "POST", path: "/v1/chat/completions",
      summary: "发送角色消息，获取 Chat Completions 响应。",
      fields: [
        ["model", "string", "从模型页复制完整型号 ID 或选择 Quick 模式别名。"],
        ["messages", "array · 必填", "至少一条消息。支持文本、图片及文件内容块。"],
        ["stream", "boolean", "true 返回 SSE，最后一条为 [DONE]。"],
        ["stream_options.include_usage", "boolean", "在流结尾单独发送上游报告的 token 用量。"],
        ["tools", "array", "客户端函数工具定义。工具调用见 choices[].message.tool_calls。"],
      ] },
    { id: "responses", label: "OpenAI Responses（Codex）", method: "POST", path: "/v1/responses",
      summary: "用 OpenAI Responses SDK 或采用 Responses 协议的编辑器生成回复。Codex CLI 可直接运行一次性命令，也可复制 TOML 到独立实例的 config.toml。",
      fields: [
        ["model", "string", "可选用 Quick 模式别名或目录中的具体型号。上游报告实际型号时，已完成回复的 model 显示该短 ID。"],
        ["instructions", "string", "当前回合的指令。用 previous_response_id 续聊时，需再次发送希望沿用的指令。"],
        ["input", "string | array", "输入文本、角色消息或历史条目。消息支持 input_text、带 image_url 的 input_image 和带 file_data 或 file_url 的 input_file。"],
        ["tools", "array", "可声明 function、custom 或按 namespace 分组。函数 schema 和自定义 grammar 会加入生成提示，客户端执行前应校验参数。function_call.arguments 为 JSON 字符串，custom_tool_call.input 为原始字符串。"],
        ["input[].call_id", "string", "执行工具后在下一次 input 中发送 function_call_output 或 custom_tool_call_output，带上原调用的 call_id 和执行结果 output。"],
        ["tool_choice", "string | object", "支持 auto、none、required，或用含 type 和 name 的对象选择某个工具。服务核对强制调用的名称与类型，无法满足时返回错误。"],
        ["stream", "boolean", "true 返回具名 SSE 事件。用 response.output_text.delta 读取增量，最终检查 response.completed 或 response.failed。"],
        ["store / previous_response_id", "boolean / string", "store 默认 true。使用同一 API Key 和上一回合的 id 续聊。历史保存在有界本机内存中，重启后清空。store=false 时，新响应只返回给客户端，后续请求需自行带上历史。"],
      ] },
    { id: "anthropic", label: "Anthropic 消息", method: "POST", path: "/v1/messages",
      summary: "使用 Messages 消息和内容块格式，支持文本和工具调用。",
      fields: [
        ["model", "string", "从模型页复制完整型号 ID 或选择 Quick 模式别名。"],
        ["messages", "array · 必填", "支持 user、assistant 消息和 Anthropic 内容块。"],
        ["system", "string | array", "系统提示，可用文本或文本块。"],
        ["max_tokens", "integer", "Anthropic SDK 要求传入。上游输出长度由 Quick 控制。"],
        ["stream", "boolean", "true 返回 message_start、content_block_delta 等 SSE 事件。"],
      ] },
    { id: "count", label: "估算 Token", method: "POST", path: "/v1/messages/count_tokens",
      summary: "本地按渲染后文本的 UTF-8 字节数估算输入 token，不消耗模型调用额度。",
      fields: [["messages", "array · 必填", "与 Messages 请求采用相同的消息格式。"],
        ["system / tools", "string / array", "提供时纳入渲染后提示的估算。"]] },
    { id: "models", label: "模型列表", method: "GET", path: "/v1/models",
      summary: "列出具体型号和可用模式。exact_model 为 true 表示回复必须通过型号核验。",
      fields: [] },
    { id: "model", label: "模型详情", method: "GET", path: "/v1/models/{model_id}",
      summary: "通过公开的模型 ID 查询单个模型。ID 不存在时返回 404。",
      fields: [["model_id", "path · 必填", "按 URL 路径编码的客户端模型 ID。"]] },
    { id: "health", label: "健康检查", method: "GET", path: "/healthz",
      summary: "检查登录会话源与账号状态。使用响应中的 ok 判断是否就绪。",
      fields: [] },
  ];

  const node = (tag, cls, value) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (value !== undefined) el.textContent = value;
    return el;
  };
  const shellQuote = s => "'" + s.replaceAll("'", "'\"'\"'") + "'";
  function curlExample(item, base, model) {
    const path = item.path.replace("{model_id}", encodeURIComponent(model));
    const lines = ["curl -sS " + shellQuote(base + path)];
    if (item.id !== "health") {
      const header = ["anthropic", "count"].includes(item.id)
        ? "x-api-key: ${QUICKAPI_KEY}" : "Authorization: Bearer ${QUICKAPI_KEY}";
      lines.push('  -H "' + header + '"');
    }
    if (item.method === "POST") {
      const body = item.id === "responses"
        ? {model, instructions: "用中文回复。", input: "请只回复 PONG", store: false}
        : {model, messages: [{role: "user", content: "你好"}]};
      if (item.id === "anthropic") body.max_tokens = 256;
      if (item.id === "openai") body.stream = false;
      lines.push("  -H 'Content-Type: application/json'", "  --data " + shellQuote(JSON.stringify(body, null, 2)));
    }
    return lines.join(" \\\n");
  }
  function pythonExample(item, base, model) {
    const modelId = JSON.stringify(model);
    const apiUrl = JSON.stringify(base);
    if (item.id === "anthropic" || item.id === "count") {
      const method = item.id === "count" ? "count_tokens" : "create";
      return [
        "import os", "from anthropic import Anthropic", "",
        "client = Anthropic(", "    base_url=" + apiUrl + ",",
        '    api_key=os.environ.get("QUICKAPI_KEY", "local"),', ")", "",
        "reply = client.messages." + method + "(", "    model=" + modelId + ",",
        ...(item.id === "anthropic" ? ["    max_tokens=256,"] : []),
        '    messages=[{"role": "user", "content": "你好"}],', ")",
        item.id === "count" ? "print(reply.input_tokens)" : "print(reply.content[0].text)",
      ].join("\n");
    }
    if (item.id === "health") {
      return ["import json", "from urllib.request import urlopen", "",
        "with urlopen(" + JSON.stringify(base + "/healthz") + ", timeout=5) as response:",
        '    print(json.load(response)["ok"])'].join("\n");
    }
    const setup = ["import os", "from openai import OpenAI", "",
      "client = OpenAI(", "    base_url=" + JSON.stringify(base + "/v1") + ",",
      '    api_key=os.environ.get("QUICKAPI_KEY") or "local",', ")", ""];
    if (item.id === "responses") return [...setup,
      "reply = client.responses.create(", "    model=" + modelId + ",",
      '    instructions="用中文回复。",', '    input="请只回复 PONG",',
      "    store=False,", ")", "print(reply.output_text)"].join("\n");
    if (item.id === "models") return [...setup, "print([model.id for model in client.models.list().data])"].join("\n");
    if (item.id === "model") return [...setup, "print(client.models.retrieve(" + modelId + ").id)"].join("\n");
    return [...setup, "reply = client.chat.completions.create(", "    model=" + modelId + ",",
      '    messages=[{"role": "user", "content": "你好"}],', ")", "print(reply.choices[0].message.content)"].join("\n");
  }

  function codexExample(_item, base, model) {
    const provider = "model_providers.quickapi.";
    const options = [
      ["model", model], ["model_provider", "quickapi"], ["web_search", "disabled"],
      [provider + "name", "QuickAPI"], [provider + "base_url", base + "/v1"],
      [provider + "wire_api", "responses"], [provider + "supports_websockets", false],
      [provider + "env_key", "QUICKAPI_KEY"],
    ];
    const command = ["codex exec --ignore-user-config --ephemeral --skip-git-repo-check --sandbox read-only",
      ...options.map(([key, value]) => "  -c " + shellQuote(key + "=" + JSON.stringify(value))),
      '  "请只回复 PONG，不调用工具。"'];
    return "# 若服务允许匿名访问，删除 env_key 所在的参数行。\n" + command.join(" \\\n");
  }

  function codexConfig(_item, base, model) {
    return [
      "model = " + JSON.stringify(model), 'model_provider = "quickapi"',
      'web_search = "disabled"', "", "[model_providers.quickapi]", 'name = "QuickAPI"',
      "base_url = " + JSON.stringify(base + "/v1"), 'wire_api = "responses"',
      "supports_websockets = false",
      'env_key = "QUICKAPI_KEY"  # 服务允许匿名访问时，删除此行',
    ].join("\n");
  }

  async function copyExample(button, value) {
    try {
      await navigator.clipboard.writeText(value);
      button.textContent = "已复制";
    } catch {
      const text = button.closest(".docs-sample").querySelector("pre");
      const range = document.createRange();
      range.selectNodeContents(text);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      button.textContent = "已选中，请手动复制";
    }
    setTimeout(() => {button.textContent = "复制示例";}, 1800);
  }

  function select(label, entries) {
    const field = node("label", "docs-select", label);
    const select = node("select");
    for (const [key, title] of entries) select.add(new Option(title, key));
    field.append(select);
    return [field, select];
  }

  window.renderApiDocs = function(container, {models = [], baseUrl = location.origin} = {}) {
    const ids = [...new Set(models.map(m => typeof m === "string" ? m : m.id).filter(Boolean))];
    if (!ids.length) ids.push("quick");
    const exact = models.find(m => m?.exact_model)?.id;
    const deepLink = location.hash.split("?")[0].split("/")[1];
    const initialId = endpoints.find(e => e.id === deepLink)?.id || endpoints[0].id;
    const options = JSON.stringify([ids, exact, baseUrl, initialId]);
    if (container.dataset.options === options) return;
    container.dataset.options = options;
    const lead = node("div", "panel docs-intro");
    const heading = node("div");
    heading.append(node("h2", "", "客户端接入"), node("p", "", "OpenAI 使用 /v1 基址，Anthropic 使用服务根地址。示例从环境变量 QUICKAPI_KEY 读取客户端密钥。"));
    const spec = node("a", "button secondary", "OpenAPI JSON");
    spec.href = "/openapi.json"; spec.target = "_blank"; spec.rel = "noopener";
    lead.append(heading, spec);

    const reference = node("section", "panel docs-reference");
    const filters = node("div", "docs-filters");
    const [endpointField, endpointSelect] = select("接口", endpoints.map(e => [e.id, e.label]));
    endpointSelect.value = initialId;
    const [modelField, modelSelect] = select("示例模型 ID", ids.map(id => [id, id]));
    modelSelect.value = exact || (ids.includes("quick") ? "quick" : ids[0]);
    filters.append(endpointField, modelField);
    const detail = node("div", "docs-detail");
    reference.append(filters, detail);
    const notes = node("section", "panel docs-notes");
    notes.append(node("h2", "", "鉴权与错误处理"));
    const facts = [
      ["API Key", "创建第一把客户端密钥后，/v1 请求需要有效密钥。OpenAI 使用 Authorization: Bearer，Anthropic 可使用 x-api-key。"],
      ["会话复用", "Responses 使用 previous_response_id 或客户端提供的历史。Chat Completions 和 Messages 可发送同一 UUID 的 X-Conversation-Id 或 X-Session-Id，继续同一上游对话。"],
      ["具体型号", "将模型目录中的公开型号 ID 填入 model。Quick 在回合末尾报告实际型号，核验一致后才发送回复或 SSE。型号不同或未上报时返回 409，该次调用仍可能消耗额度。"],
      ["错误状态", "400 检查请求格式，401 检查密钥或账号会话，404 检查模型 ID，429 表示限流，502、503、504 请查看上游状态。"],
      ["流式响应", "流开始后的错误通过 SSE 事件返回。请同时检查流中的 error 和 HTTP 状态。"],
    ];
    const list = node("dl", "docs-facts");
    for (const [label, value] of facts) list.append(node("dt", "", label), node("dd", "", value));
    notes.append(list);
    container.replaceChildren(lead, reference, notes);

    let language = "curl";
    function render() {
      const item = endpoints.find(e => e.id === endpointSelect.value) || endpoints[0];
      const id = modelSelect.value;
      modelField.hidden = ["models", "health"].includes(item.id);
      const endpoint = node("div", "docs-endpoint");
      endpoint.append(node("b", "docs-method", item.method), node("code", "", item.path));
      const description = node("p", "docs-summary", item.summary);
      const sample = node("div", "docs-sample");
      const controls = node("div", "docs-code-controls");
      const tabs = node("div", "docs-languages");
      const languages = [["curl", "cURL"], ["python", "Python"]];
      if (item.id === "responses") languages.push(["codex", "Codex CLI"], ["toml", "TOML"]);
      if (!languages.some(([key]) => key === language)) language = "curl";
      for (const [key, name] of languages) {
        const btn = node("button", "docs-language", name);
        btn.type = "button"; btn.setAttribute("aria-pressed", String(language === key));
        btn.addEventListener("click", () => {language = key; render(); detail.querySelector('[aria-pressed="true"]').focus();});
        tabs.append(btn);
      }
      const example = {curl: curlExample, python: pythonExample, codex: codexExample, toml: codexConfig};
      const code = example[language](item, baseUrl, id);
      const copy = node("button", "docs-copy", "复制示例");
      copy.type = "button"; copy.addEventListener("click", () => copyExample(copy, code));
      controls.append(tabs, copy);
      const pre = node("pre"); pre.append(node("code", "", code)); sample.append(controls, pre);
      detail.replaceChildren(endpoint, description, sample);
      if (item.fields.length) {
        const table = node("table", "docs-fields");
        const header = table.createTHead().insertRow();
        for (const name of ["参数", "类型", "说明"]) header.append(node("th", "", name));
        const body = table.createTBody();
        for (const fields of item.fields) {
          const row = body.insertRow();
          fields.forEach((value, i) => row.append(node("td", i === 0 ? "mono" : "", value)));
        }
        const wrap = node("div", "table-wrap"); wrap.append(table); detail.append(wrap);
      }
    }
    endpointSelect.addEventListener("change", () => {
      const id = endpointSelect.value;
      history.replaceState(history.state, "", id === endpoints[0].id ? "#docs" : "#docs/" + id);
      container.dataset.options = JSON.stringify([ids, exact, baseUrl, id]);
      render();
    });
    modelSelect.addEventListener("change", render);
    render();
  };
})();
