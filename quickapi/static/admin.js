"use strict";

(() => {
  const $ = id => document.getElementById(id);
  const pages = {overview: "概览", chat: "聊天测试", usage: "调用量", models: "模型 ID",
    keys: "API Key", docs: "API 文档", settings: "服务设置"};
  const sourceNames = {spawned: "本机 Outpost", attached: "已连接的 Outpost", file: "会话文件"};
  const laneStates = {live: ["已连接", "good"], cooled: ["冷却中", "warn"], degraded: ["待恢复", "warn"]};
  const dialog = $("auth");
  let key = "";
  let snapshot = null;
  let settings = null;
  let page = "overview";
  let statusTicket = 0;
  let settingsTicket = 0;
  let reconnecting = false;
  let dirty = false;
  let saving = false;
  let chatController = null;
  let history = [];
  let toastTimer;

  function element(tag, className, text) {
    const result = document.createElement(tag);
    if (className) result.className = className;
    if (text !== undefined) result.textContent = String(text);
    return result;
  }

  function icon(name) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", "icon");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(ns, "use");
    use.setAttribute("href", "#i-" + name);
    svg.append(use);
    return svg;
  }

  function badge(target, label, tone, dot = true) {
    target.className = "badge " + tone;
    target.replaceChildren();
    if (dot) target.append(element("i"));
    target.append(document.createTextNode(label));
  }

  function notice(target, message, error = false) {
    target.textContent = message;
    target.className = "notice" + (error ? " error" : "");
    target.hidden = !message;
  }

  function toast(text) {
    clearTimeout(toastTimer);
    $("toast").textContent = text;
    $("toast").hidden = false;
    toastTimer = setTimeout(() => { $("toast").hidden = true; }, 2200);
  }

  function showAuth() {
    badge($("admin-state"), "需要密钥", "warn");
    if (!dialog.open) {
      $("auth-error").hidden = true;
      $("auth-key").value = "";
      dialog.showModal();
      $("auth-key").focus();
    }
  }

  async function api(path, {method = "GET", data, signal, credential = key, unlock = true} = {}) {
    const isAdmin = path.startsWith("/admin/api/");
    const headers = {Accept: "application/json"};
    if (isAdmin) headers["X-QuickAPI-Admin"] = "1";
    if (credential) {
      const bytes = new TextEncoder().encode(credential);
      headers.Authorization = "Bearer " + Array.from(bytes, b => String.fromCharCode(b)).join("");
    }
    if (data !== undefined) headers["Content-Type"] = "application/json";
    let response;
    try {
      response = await fetch(path, {method, headers, cache: "no-store", credentials: "omit",
        redirect: "error", body: data === undefined ? undefined : JSON.stringify(data), signal});
    } catch (error) {
      if (signal?.aborted) throw error;
      throw new Error("无法连接本机服务，请检查服务是否正在运行。");
    }
    let result;
    try { result = await response.json(); } catch { result = null; }
    if (!response.ok) {
      if (isAdmin && response.status === 401 && unlock && credential === key) {
        key = "";
        showAuth();
      }
      const error = new Error(result?.error?.message || "请求失败（HTTP " + response.status + "）");
      error.status = response.status;
      throw error;
    }
    if (!result || typeof result !== "object") throw new Error("服务返回了无效的 JSON 响应。");
    return result;
  }

  function reportError(error) {
    if (error.status === 401 && dialog.open) return;
    notice($("global-error"), error.message, true);
  }

  function formatUptime(seconds) {
    if (!Number.isFinite(seconds)) return "—";
    if (seconds < 60) return seconds + " 秒";
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + " 分";
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + " 时 " + minutes % 60 + " 分";
    return Math.floor(hours / 24) + " 天 " + hours % 24 + " 时";
  }

  function renderLanes(lanes) {
    const container = $("lanes");
    container.replaceChildren();
    if (!lanes.length) container.append(element("p", "empty", "暂无账号通道"));
    for (const lane of lanes) {
      const wrapper = element("div", "lane");
      const line = element("div", "list-line");
      const mark = element("span", "item-icon");
      mark.append(icon("server"));
      const detail = element("div", "item-main");
      detail.append(element("b", "", lane.name), element("small", "",
        (sourceNames[lane.session_source] || lane.session_source || "来源未知") +
        " · " + (lane.pooled_conversations ?? "—") + " 个会话"));
      const state = element("span");
      const [label, tone] = laneStates[lane.state] || [String(lane.state || "未知"), "neutral"];
      badge(state, label, tone);
      line.append(mark, detail, state);
      wrapper.append(line);
      if (lane.last_error) wrapper.append(element("p", "lane-error", lane.last_error));
      container.append(wrapper);
    }
  }

  function renderRequests(rows) {
    const target = $("request-rows");
    target.replaceChildren();
    $("request-empty").hidden = rows.length > 0;
    $("request-empty").textContent = "暂无客户端请求";
    $("recent-count").textContent = rows.length ? "最近 " + rows.length + " 条" : "";
    for (const row of rows) {
      const tr = element("tr");
      const date = new Date(row.time);
      const time = element("td", "", Number.isNaN(date.getTime()) ? "—" :
        date.toLocaleTimeString("zh-CN", {hour12: false}));
      if (!Number.isNaN(date.getTime())) time.title = date.toLocaleString("zh-CN");
      const status = element("td");
      const chip = element("span");
      badge(chip, String(row.status ?? "—"), row.status >= 400 ? "bad" : "good", false);
      chip.classList.add("status-code");
      status.append(chip);
      tr.append(time, element("td", "", row.method), element("td", "", row.path), status,
        element("td", "right", Number.isFinite(row.ms) ? row.ms + " ms" : "—"));
      target.append(tr);
    }
  }

  function renderStatus(data) {
    snapshot = data;
    const bridge = data.bridge;
    const lanes = bridge.lanes_detail || [];
    const ok = bridge.upstream_state === "ok";
    $("hero-dot").className = "dot " + (ok ? "good" : "warn");
    $("upstream-label").textContent = ok ? "上游已连接" : "上游连接待恢复";
    $("listen").textContent = data.listen;
    $("version").textContent = "v" + data.version;
    $("metric-lanes").textContent = bridge.lanes ?? lanes.length;
    $("metric-sessions").textContent = lanes.reduce((n, lane) => n + (lane.pooled_conversations || 0), 0);
    $("metric-requests").textContent = data.requests_total;
    $("active-requests").textContent = (data.active_requests ?? 0) + " 处理中";
    $("metric-uptime").textContent = formatUptime(data.uptime_seconds);
    renderLanes(lanes);
    renderRequests(data.requests || []);
    badge($("admin-state"), "管理接口在线", "good");
    notice($("global-error"), "");
  }

  async function loadStatus() {
    const ticket = ++statusTicket;
    try {
      const data = await api("/admin/api/status");
      if (ticket === statusTicket && !dialog.open) renderStatus(data);
    } catch (error) {
      if (ticket !== statusTicket) return;
      if (!dialog.open) {
        badge($("admin-state"), "连接失败", "bad");
        if (!snapshot) $("upstream-label").textContent = "无法读取上游状态";
      }
      reportError(error);
    }
  }

  async function copy(value, label = "地址") {
    if (navigator.clipboard?.writeText) {
      try { await navigator.clipboard.writeText(value); toast(label + "已复制"); return true; }
      catch { /* A local browser can disable the Clipboard API. */ }
    }
    const input = element("textarea", "sr-only");
    input.value = value;
    input.readOnly = true;
    document.body.append(input);
    input.select();
    let copied = false;
    try { copied = document.execCommand("copy"); } catch { /* Manual selection remains available. */ }
    input.remove();
    toast(copied ? label + "已复制" : "请选中内容手动复制");
    return copied;
  }

  function renderEndpoints() {
    const paths = $("endpoint-type").value === "routes" ? [
      ["编程接口（Responses）", "/v1/responses"],
      ["OpenAI 聊天接口", "/v1/chat/completions"], ["Anthropic 消息接口", "/v1/messages"],
      ["模型列表", "/v1/models"], ["Token 估算", "/v1/messages/count_tokens"],
    ] : [["OpenAI Base URL", "/v1"], ["Anthropic Base URL", ""]];
    $("endpoints").replaceChildren();
    for (const [name, path] of paths) {
      const url = location.origin + path;
      const row = element("div", "list-line");
      const mark = element("span", "item-icon");
      mark.append(icon("code"));
      const detail = element("div", "item-main");
      detail.append(element("b", "", name), element("code", "", url));
      const button = element("button", "icon-button");
      button.type = "button";
      button.setAttribute("aria-label", "复制 " + name);
      button.title = "复制地址";
      button.append(icon("copy"));
      button.addEventListener("click", () => copy(url));
      row.append(mark, detail, button);
      $("endpoints").append(row);
    }
  }

  function markDirty() {
    dirty = true;
    $("save").disabled = !settings || saving;
    notice($("settings-note"), "");
  }

  function appendMapping(alias, mode) {
    const row = element("div", "map-row");
    const name = element("input", "alias");
    const value = element("input", "mode");
    const fixed = alias === "quick";
    for (const [input, label, initial] of [[name,"客户端模型名",alias],[value,"上游模式",mode]]) {
      input.required = true;
      input.autocomplete = "off";
      input.spellcheck = false;
      input.setAttribute("aria-label", label);
      input.value = initial;
    }
    name.readOnly = fixed;
    const button = element("button", "icon-button");
    button.append(icon("trash"));
    button.type = "button";
    button.disabled = fixed;
    button.title = fixed ? "默认模型必须保留" : "删除映射";
    button.setAttribute("aria-label", button.title);
    button.addEventListener("click", () => { row.remove(); markDirty(); });
    row.append(name, value, button);
    $("model-rows").append(row);
    return name;
  }

  function setModelOptions(entries) {
    const model = $("chat-model");
    const selected = model.value;
    const linked = page === "chat" ? fragment().query.get("model") : null;
    const supported = entries.some(entry => entry.id === linked);
    model.replaceChildren();
    for (const exact of [true, false]) {
      const group = element("optgroup");
      group.label = exact ? "具体型号" : "客户端预设";
      for (const entry of entries.filter(item => Boolean(item.exact_model) === exact)) {
        group.append(new Option(entry.id, entry.id));
      }
      if (group.childElementCount) model.append(group);
    }
    if (supported) model.value = linked;
    else if (entries.some(entry => entry.id === selected)) model.value = selected;
    else if (entries.some(entry => entry.id === "quick")) model.value = "quick";
    if (linked && !supported && catalog !== null) {
      // A bookmarked model may have been removed. Require a conscious choice.
      model.selectedIndex = -1;
      notice($("chat-model-note"), "此型号已不在可请求目录中，请重新选择模型。", true);
    } else notice($("chat-model-note"), "");
    $("send").disabled = !model.value || Boolean(chatController);
  }

  function applySettings(data) {
    settings = data;
    for (const id of ["edit-key", "add-model", "turn-timeout", "max-concurrency"]) $(id).disabled = false;
    setModelOptions(catalog ?? Object.keys(data.agent_modes).map(id => ({id})));
    $("send").disabled = !$("chat-model").value || Boolean(chatController);
    badge($("key-state"), data.api_key_set ? "已启用" : "未启用", data.api_key_set ? "good" : "neutral");
    $("edit-key").checked = false;
    $("new-key").value = "";
    $("key-editor").hidden = true;
    $("turn-timeout").value = data.turn_timeout_seconds;
    $("max-concurrency").value = data.max_concurrency;
    $("model-rows").replaceChildren();
    for (const [alias, mode] of Object.entries(data.agent_modes)) appendMapping(alias, mode);
    dirty = false;
    $("save").disabled = true;
  }

  async function loadSettings(force = false) {
    if (dirty && !force) return;
    const ticket = ++settingsTicket;
    try {
      const data = await api("/admin/api/settings");
      if (ticket === settingsTicket && (force || !dirty)) {
        applySettings(data);
        notice($("settings-note"), "");
      }
    } catch (error) {
      if (ticket !== settingsTicket) return;
      if (!dialog.open) notice($("settings-note"), error.message, true);
      if (page !== "settings") reportError(error);
    }
  }

  function settingsPayload() {
    const agent_modes = Object.create(null);
    for (const row of $("model-rows").children) {
      const alias = row.querySelector(".alias").value.trim();
      const mode = row.querySelector(".mode").value.trim();
      if (!alias || !mode) throw new Error("请填写各行的模型名和上游模式。");
      if (Object.hasOwn(agent_modes, alias)) throw new Error("模型名重复：" + alias);
      agent_modes[alias] = mode;
    }
    const payload = {revision: settings.revision, agent_modes,
      max_concurrency: $("max-concurrency").valueAsNumber,
      turn_timeout_seconds: $("turn-timeout").valueAsNumber};
    if (![payload.max_concurrency, payload.turn_timeout_seconds].every(n => Number.isSafeInteger(n) && n > 0)) {
      throw new Error("最大并发数和回合超时必须是正整数。");
    }
    if ($("edit-key").checked) {
      payload.api_key = $("new-key").value;
      if (/[^!-~]/.test(payload.api_key)) throw new Error("新密钥只能使用可见 ASCII 字符，不能包含空格。");
    }
    return payload;
  }

  async function saveSettings(event) {
    event.preventDefault();
    if (!settings || saving || !dirty) return;
    saving = true;
    ++settingsTicket;
    $("save").disabled = true;
    const form = $("settings-form");
    try {
      const payload = settingsPayload();
      if (payload.api_key === "" && settings.api_key_set &&
        !confirm("清除管理密钥后，本机可直接访问管理后台。已启用的命名密钥鉴权仍会保留。继续保存？")) return;
      form.inert = true;
      const data = await api("/admin/api/settings", {method: "PUT", data: payload});
      if (Object.hasOwn(payload, "api_key")) {
        ++statusTicket;
        key = payload.api_key;
      }
      applySettings(data);
      notice($("settings-note"), "设置已保存。");
      await loadModels();
    } catch (error) {
      notice($("settings-note"), error.message, true);
    } finally {
      saving = false;
      form.inert = false;
      $("save").disabled = !dirty;
    }
  }

  function chatEmpty() {
    const wrap = element("div", "chat-empty");
    const mark = element("span", "empty-icon");
    mark.append(icon("chat"));
    wrap.append(mark, element("b", "", "测试模型回复"), element("p", "", "发送一条消息，查看实际回复与 token 用量。"));
    $("chat-log").replaceChildren(wrap);
  }

  function addMessage(kind, content, meta) {
    const log = $("chat-log");
    log.querySelector(".chat-empty")?.remove();
    const group = element("div", "message " + kind);
    const labels = {user: "你", assistant: "模型回复", failed: "请求未完成"};
    group.append(element("b", "", labels[kind]), element("pre", "", content));
    if (meta) group.append(element("small", "", meta));
    log.append(group);
    log.scrollTop = log.scrollHeight;
  }

  function chatBusy(busy) {
    $("send").disabled = busy || !$("chat-model").value;
    $("send").firstChild.textContent = busy ? "等待回复" : "发送消息";
    $("stop-chat").hidden = !busy;
    $("chat-model").disabled = busy;
    $("clear-chat").disabled = busy || !$("chat-log").querySelector(".message");
  }

  async function sendChat(event) {
    event.preventDefault();
    const model = $("chat-model").value;
    const text = $("prompt").value.trim();
    if (!text || chatController) return;
    if (!model) { notice($("global-error"), "请先载入模型配置。", true); return; }
    const fresh = {role: "user", content: text};
    const controller = new AbortController();
    chatController = controller;
    const start = performance.now();
    $("prompt").value = "";
    addMessage("user", text);
    chatBusy(true);
    try {
      const data = await api("/admin/api/chat", {method: "POST", signal: controller.signal, unlock: false,
        data: {model, messages: [...history, fresh], stream: false, tool_choice: "none"}});
      const answer = data.choices?.[0]?.message?.content;
      if (typeof answer !== "string") throw new Error("回复中没有文本内容。");
      const ms = Math.round(performance.now() - start);
      const info = [data.model || model, ms + " ms"];
      if (data.usage) {
        if (data.usage.prompt_tokens != null) info.push("输入 " + data.usage.prompt_tokens + " tokens");
        if (data.usage.completion_tokens != null) info.push("输出 " + data.usage.completion_tokens + " tokens");
      }
      addMessage("assistant", answer || "（空文本）", info.join(" · "));
      history.push(fresh, {role: "assistant", content: answer});
    } catch (error) {
      addMessage("failed", controller.signal.aborted ? "请求已停止。" : error.message);
      if (!$("prompt").value) $("prompt").value = text;
    } finally {
      chatController = null;
      chatBusy(false);
      if (!dialog.open) loadStatus();
    }
  }

  const numberFormat = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 1});
  const fmt = value => Number.isFinite(value) ? numberFormat.format(value) : "—";
  const dateLabels = new Intl.DateTimeFormat("zh-CN", {year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hour12: false});
  let usageQueryString = "";
  let observedPeriod = "";
  let observedData = null;
  let modelOptions = {};
  let usageData = null;
  let catalog = null;
  const keyNames = new Map();
  const keySources = new Map([["admin", "后台聊天测试"], ["legacy", "管理密钥"],
    ["anonymous", "免密客户端"], ["unauthenticated", "未通过鉴权"]]);
  const readTickets = {usage: 0, models: 0, keys: 0, observed: 0};

  async function readPanel(name, path, render) {
    const ticket = ++readTickets[name];
    try {
      const data = await api(path);
      if (ticket !== readTickets[name]) return;
      render(data);
      notice($(name + "-note"), "");
    } catch (error) {
      if (ticket !== readTickets[name] || dialog.open) return;
      notice($(name + "-note"), error.message, true);
      if (name === "models" && page === "docs") reportError(error);
    }
  }

  function cells(row, items) {
    for (const item of items) {
      const cell = element("td");
      if (item instanceof Node) cell.append(item);
      else cell.textContent = item ?? "—";
      row.append(cell);
    }
    return row;
  }

  function populate(id, rows, makeRow, emptyMessage) {
    const target = $(id + "-rows");
    const fragment = document.createDocumentFragment();
    for (const data of rows) fragment.append(makeRow(data));
    target.replaceChildren(fragment);
    const empty = $(id + "-empty");
    empty.textContent = emptyMessage;
    empty.hidden = rows.length > 0;
  }

  function svgItem(tag, attrs, value) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (value !== undefined) node.textContent = value;
    return node;
  }

  function drawChart() {
    if (page !== "usage" || !usageData) return;
    const container = $("usage-chart");
    const field = $("chart-metric").value;
    const {series, totals} = usageData;
    container.replaceChildren();
    if (!series.length || !totals.calls) {
      container.append(element("p", "empty", "所选时段暂无调用记录"));
      return;
    }
    const vals = series.map(row => row[field]);
    const max = Math.max(1, ...vals);
    const width = Math.max(245, container.clientWidth - 30);
    const chart = svgItem("svg", {viewBox: "0 0 " + width + " 180", role: "img",
      "aria-label": $("chart-metric").selectedOptions[0].text + "，" + series[0].date + " 至 " + series.at(-1).date});
    chart.append(svgItem("desc", {}, series.map((row, i) => row.date + "：" + fmt(vals[i])).join("，")));
    const left = Math.max(27, String(max).length * 8 + 10);
    const top = 16, bottom = 150, right = width - 10;
    const step = (right - left) / vals.length;
    const bar = Math.min(48, Math.max(2, step * 0.65));
    const marks = max < 2 ? [0, 1] : [0, Math.round(max / 2), max];
    for (const value of marks) {
      const y = bottom - (bottom - top) * value / max;
      chart.append(svgItem("line", {x1: left, y1: y, x2: right, y2: y, class: "chart-grid"}),
        svgItem("text", {x: left - 6, y: y + 4, "text-anchor": "end", class: "chart-label"}, String(value)));
    }
    const maxLabels = Math.max(2, Math.floor((right - left) / 70));
    const tickEvery = Math.ceil(vals.length / maxLabels);
    series.forEach((row, i) => {
      const x = left + step * (i + .5);
      const h = (bottom - top) * vals[i] / max;
      const rect = svgItem("rect", {x: x - bar / 2, y: bottom - h, width: bar, height: h,
        rx: Math.min(bar / 4, 3), class: "chart-bar"});
      rect.append(svgItem("title", {}, row.date + " · " + fmt(row.calls) + " 次 · 输入 " +
        fmt(row.input_tokens) + " / 输出 " + fmt(row.output_tokens) + " tokens"));
      chart.append(rect);
      if (i === vals.length - 1 || (i % tickEvery === 0 && i <= vals.length - 1 - tickEvery)) {
        const tx = Math.min(right - 12, Math.max(left + 10, x));
        chart.append(svgItem("text", {x: tx, y: 173, "text-anchor": "middle", class: "chart-label"}, row.date.slice(5)));
      }
    });
    container.append(chart);
  }

  function renderUsage(data) {
    usageData = data;
    const t = data.totals;
    $("usage-calls").textContent = fmt(t.calls);
    $("usage-outcomes").textContent = "成功 " + fmt(t.success) + " · 失败 " + fmt(t.failed);
    $("usage-in").textContent = fmt(t.input_tokens);
    $("usage-out").textContent = fmt(t.output_tokens);
    $("usage-ms").textContent = t.calls && Number.isFinite(t.avg_ms) ? fmt(t.avg_ms) + " ms" : "—";
    $("chart-meta").textContent = "统计时区：" + data.timezone;
    drawChart();
    populate("usage-model", data.models, m => cells(element("tr"), [m.model_id || "未指定",
      modelIdentity(m.resolved_model_id), fmt(m.calls), fmt(m.success), fmt(m.failed), fmt(m.input_tokens),
      fmt(m.output_tokens)]), "所选时段暂无模型调用记录");
    renderUsageKeys(data.keys);
  }

  function renderUsageKeys(rows) {
    populate("usage-key", rows, record => {
      const label = keyNames.get(record.key_id) || keySources.get(record.key_id);
      const cell = element("div");
      if (label) cell.append(element("b", "key-name", label));
      cell.append(element("code", label ? "key-id" : "", record.key_id || "未记录"));
      return cells(element("tr"), [cell, fmt(record.calls), fmt(record.input_tokens), fmt(record.output_tokens)]);
    }, "所选时段暂无密钥调用记录");
  }

  const dimensions = [
    {key: "model_id", id: "filter-request", all: "全部请求模型", missing: "未指定请求模型"},
    {key: "resolved_model_id", id: "filter-resolved", all: "全部响应模型", missing: "未上报响应模型"},
  ];

  function fragment() {
    const hash = location.hash.slice(1);
    const separator = hash.indexOf("?");
    return {
      path: separator < 0 ? hash : hash.slice(0, separator),
      query: new URLSearchParams(separator < 0 ? "" : hash.slice(separator + 1)),
    };
  }

  function statsQuery(section) {
    const source = fragment().query;
    const period = source.get("days");
    const query = new URLSearchParams({days: ["1", "7", "30"].includes(period) ? period : section === "models" ? "30" : "7"});
    if (section === "usage") {
      for (const {key} of dimensions) {
        if (source.has(key)) query.set(key, source.get(key));
      }
    }
    return query;
  }

  function goStats(section, query) {
    location.hash = section + "?" + query.toString();
  }

  function friendlyModel(id) {
    // Only label recognised provider/family formats. The original full ID is
    // always rendered as well and is the only value used for filtering.
    const claude = /^(?:(?:us|eu|apac|global)\.)?(?:anthropic[./])?claude-(?:(opus|sonnet|haiku)-(\d+(?:[.-]\d{1,2})?)|(\d+(?:[.-]\d{1,2})?)-(opus|sonnet|haiku))(?:-\d{8})?(?:-v\d+(?::\d+)?)?(?::\d+)?$/i.exec(id);
    if (claude) {
      const family = (claude[1] || claude[4]).toLowerCase();
      return "Claude " + family[0].toUpperCase() + family.slice(1) + " " + (claude[2] || claude[3]).replace("-", ".");
    }
    const nova = /^(?:(?:us|eu|apac|global)\.)?amazon[./]nova-(?:(\d+)-)?(micro|lite|pro|premier)(?:-v\d+(?::\d+)?)?$/i.exec(id);
    if (nova) {
      const tier = nova[2].toLowerCase();
      return "Amazon Nova " + (nova[1] ? nova[1] + " " : "") + tier[0].toUpperCase() + tier.slice(1);
    }
    return id;
  }

  function modelIdentity(id) {
    if (!id) return element("span", "subtle", "未上报");
    const group = element("div");
    const label = friendlyModel(id);
    if (label !== id) group.append(element("b", "model-label", label));
    group.append(element("code", "model-id", id));
    return group;
  }

  function syncFilters(query) {
    for (const {id, key, all, missing} of dimensions) {
      const select = $(id);
      const selected = query.get(key);
      const ids = new Set(modelOptions[key + "s"] || []);
      ids.delete("");
      if (selected) ids.add(selected);
      const sorted = Array.from(ids).sort();
      const fingerprint = JSON.stringify(sorted);
      if (select.dataset.options !== fingerprint) {
        select.dataset.options = fingerprint;
        select.replaceChildren(new Option(all, ""), new Option(missing, "id:"));
        for (const value of sorted) {
          const label = key === "resolved_model_id" ? friendlyModel(value) : value;
          select.append(new Option(label === value ? value : label + " · " + value, "id:" + value));
        }
      }
      select.value = selected === null ? "" : "id:" + selected;
    }
    $("clear-filters").disabled = !dimensions.some(({key}) => query.has(key));
  }

  function loadUsage() {
    const query = statsQuery("usage");
    const serialized = query.toString();
    if (serialized !== usageQueryString) {
      usageQueryString = serialized;
      usageData = null;
      $("usage-chart").replaceChildren(element("p", "empty", "正在读取历史记录…"));
      $("chart-meta").textContent = "";
      for (const id of ["usage-calls", "usage-in", "usage-out", "usage-ms"]) $(id).textContent = "—";
      $("usage-outcomes").textContent = "";
      for (const id of ["usage-model", "usage-key"]) populate(id, [], () => {}, "正在读取…");
    }
    syncFilters(query);
    for (const button of document.querySelectorAll("[data-days]")) {
      button.setAttribute("aria-pressed", String(button.dataset.days === query.get("days")));
    }
    return readPanel("usage", "/admin/api/usage?" + serialized, data => {
      modelOptions = data.model_options || {};
      syncFilters(query);
      renderUsage(data);
    });
  }

  function modelCopy(id, label = "复制型号 ID") {
    const button = element("button", "icon-button");
    button.type = "button";
    button.title = label;
    button.setAttribute("aria-label", label + " " + id);
    button.append(icon("copy"));
    button.addEventListener("click", () => copy(id, "模型 ID"));
    return button;
  }

  function modelActions(id, available) {
    const actions = element("div", "model-actions");
    const usage = element("a", "usage-drilldown", "查看用量");
    usage.href = "#usage?" + new URLSearchParams({days: observedPeriod, resolved_model_id: id});
    usage.setAttribute("aria-label", "查看用量：" + id);
    actions.append(usage);
    if (available) {
      const chat = element("a", "usage-drilldown", "测试聊天");
      chat.href = "#chat?" + new URLSearchParams({model: id});
      chat.setAttribute("aria-label", "测试聊天：" + id);
      actions.append(chat);
    }
    return actions;
  }

  function renderObserved() {
    if (!observedData) return;
    const exact = new Set((catalog || []).filter(m => m.exact_model).map(m => m.id));
    const seen = new Set(observedData.map(m => m.resolved_model_id));
    populate("observed", observedData, record => {
      const id = record.resolved_model_id;
      const available = exact.has(id);
      const identity = modelIdentity(id);
      const detail = element("div", "model-capabilities");
      const status = element("span");
      badge(status, available ? "可精确请求" : catalog === null ? "正在核对" : "仅观测",
        available ? "good" : "neutral", false);
      detail.append(status, modelCopy(id));
      identity.append(detail);
      const aliases = element("div", "alias-list");
      for (const name of record.model_ids) aliases.append(element("code", "alias-chip", name || "未指定"));
      if (!aliases.childElementCount) aliases.append(element("span", "subtle", "未指定"));
      return cells(element("tr"), [identity, aliases, fmt(record.calls),
        fmt(record.input_tokens), fmt(record.output_tokens), modelActions(id, available)]);
    }, "所选时段内没有上报实际模型 ID 的调用记录");
    const historical = [...exact].filter(id => !seen.has(id));
    $("other-models").hidden = !historical.length;
    $("other-models-label").textContent = "其他可精确请求的型号（" + historical.length + "）";
    $("other-model-rows").replaceChildren();
    for (const id of historical) {
      const row = element("div", "other-model-row");
      row.append(modelIdentity(id), modelCopy(id), modelActions(id, true));
      $("other-model-rows").append(row);
    }
  }

  function loadObserved() {
    const period = statsQuery("models").get("days");
    if (period !== observedPeriod) {
      observedPeriod = period;
      observedData = null;
      $("other-models").hidden = true;
      populate("observed", [], () => {}, "正在读取实际响应模型…");
    }
    for (const button of document.querySelectorAll("[data-observed-days]")) {
      button.setAttribute("aria-pressed", String(button.dataset.observedDays === period));
    }
    return readPanel("observed", "/admin/api/models/observed?days=" + period, data => {
      observedData = data.data;
      renderObserved();
    });
  }

  function renderDocs() {
    if (page !== "docs") return;
    if (typeof window.renderApiDocs !== "function") {
      $("api-docs").textContent = "API 文档未能载入，请刷新页面。";
      return;
    }
    const models = catalog ?? Object.keys(settings?.agent_modes || {});
    window.renderApiDocs($("api-docs"), {models, baseUrl: location.origin});
  }

  function loadModels() {
    return readPanel("models", "/admin/api/models", data => {
      catalog = data.data;
      populate("catalog", catalog.filter(model => !model.exact_model), model =>
        cells(element("tr"), [element("code", "", model.id), element("code", "", model.agent_mode),
          modelCopy(model.id, "复制模型 ID")]), "暂无客户端预设");
      setModelOptions(catalog);
      renderObserved();
      renderDocs();
    });
  }

  function localTime(value) {
    if (!value) return "—";
    const date = new Date(typeof value === "number" && value < 1e12 ? value * 1000 : value);
    return Number.isNaN(date.getTime()) ? "—" : dateLabels.format(date);
  }

  async function revokeKey(record, button) {
    if (!confirm("吊销客户端密钥「" + record.name + "」？使用此密钥的请求将立即失去访问权限。")) return;
    button.disabled = true;
    try {
      await api("/admin/api/keys/" + encodeURIComponent(record.id), {method: "DELETE"});
      await loadKeys();
      toast("客户端密钥已吊销");
    } catch (error) {
      notice($("keys-note"), error.message, true);
      button.disabled = false;
    }
  }

  function loadKeys() {
    return readPanel("keys", "/admin/api/keys", result => {
      keyNames.clear();
      for (const record of result.data) keyNames.set(record.id, record.name);
      if (page === "usage" && usageData) renderUsageKeys(usageData.keys);
      badge($("named-key-state"), result.enabled ? "命名密钥鉴权已启用" : "尚未启用命名密钥",
        result.enabled ? "good" : "neutral");
      $("named-key-hint").textContent = result.enabled
        ? "客户端请求须带有效密钥。即使全部命名密钥已吊销，客户端仍须通过鉴权。"
        : "创建首个命名密钥后，调用客户端 API 时须提供有效密钥。";
      populate("keys", result.data, record => {
        const name = element("div");
        name.append(element("b", "key-name", record.name), element("code", "key-id", record.id));
        const state = element("div");
        const pill = element("span");
        badge(pill, record.revoked_at ? "已吊销" : "可使用", record.revoked_at ? "neutral" : "good");
        state.append(pill);
        if (record.revoked_at) state.append(element("small", "revoked-on", localTime(record.revoked_at)));
        const action = element("div");
        if (!record.revoked_at) {
          const button = element("button", "text-action danger-link", "吊销");
          button.type = "button";
          button.setAttribute("aria-label", "吊销 " + record.name);
          button.addEventListener("click", () => revokeKey(record, button));
          action.append(button);
        }
        return cells(element("tr"), [name, record.prefix, localTime(record.created_at), state, action]);
      }, "暂无客户端密钥");
    });
  }

  async function createKey(event) {
    event.preventDefault();
    const button = $("create-key");
    const name = $("key-name").value.trim();
    if (button.disabled) return;
    if (!name) {
      notice($("keys-note"), "请输入客户端密钥名称。", true);
      $("key-name").focus();
      return;
    }
    button.disabled = true;
    try {
      const record = await api("/admin/api/keys", {method: "POST", data: {name}});
      $("secret-value").value = record.secret;
      $("secret-copy").lastChild.textContent = "复制密钥";
      $("new-secret").showModal();
      $("key-name").value = "";
      await loadKeys();
    } catch (error) {
      notice($("keys-note"), error.message, true);
    } finally { button.disabled = false; }
  }

  function loadPage() {
    if (dialog.open) return;
    if (page === "usage") return Promise.all([loadUsage(), loadKeys()]);
    if (page === "models") return Promise.all([loadObserved(), loadModels()]);
    if (page === "docs" || page === "chat") return loadModels();
    if (page === "keys") return loadKeys();
  }

  function route() {
    const {path, query} = fragment();
    const [name, anchor] = path.split("/");
    // API data already contains public IDs. Only old bookmarks need conversion.
    const modelFields = name === "chat" ? ["model"] : name === "usage" ? dimensions.map(d => d.key) : [];
    const prefix = "us.anthropic.";
    let migrated = false;
    for (const field of modelFields) {
      const value = query.get(field);
      if (value !== null && value.startsWith(prefix)) {
        query.set(field, value.slice(prefix.length));
        migrated = true;
      }
    }
    if (migrated) window.history.replaceState(window.history.state, "", "#" + path + "?" + query);
    const previous = page;
    page = Object.hasOwn(pages, name) ? name : "overview";
    for (const section of document.querySelectorAll(".page")) section.hidden = section.id !== page;
    for (const link of document.querySelectorAll(".nav-item")) {
      if (link.dataset.page === page) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    $("crumb").textContent = pages[page];
    document.title = pages[page] + " · QuickAPI";
    if (previous !== page) window.scrollTo(0, 0);
    if (page === "docs") renderDocs();
    if (page === "settings" && anchor === "mappings") {
      $("mapping-editor").focus({preventScroll: true});
      $("mapping-editor").scrollIntoView({block: "center"});
    }
    if (page === "usage" && anchor === "models") {
      Promise.all([loadUsage(), loadKeys()]).then(() => {
        if (location.hash === "#usage/models") $("usage-models").scrollIntoView({block: "center"});
      });
    } else loadPage();
  }

  async function refreshView() {
    if (dialog.open || saving) return;
    if (page === "settings" && dirty && !confirm("放弃未保存的更改并重新载入？")) return;
    $("refresh").disabled = true;
    try {
      await Promise.all([loadStatus(), loadPage(), page === "settings" ? loadSettings(true) : (!settings ? loadSettings() : null)]);
    } finally { $("refresh").disabled = false; }
  }

  for (const {id, key} of dimensions) {
    $(id).addEventListener("change", event => {
      const query = statsQuery("usage");
      const value = event.target.value;
      if (value === "") query.delete(key);
      else query.set(key, value.slice(3));
      goStats("usage", query);
    });
  }
  $("clear-filters").addEventListener("click", () => {
    goStats("usage", new URLSearchParams({days: statsQuery("usage").get("days")}));
  });
  for (const button of document.querySelectorAll("[data-days], [data-observed-days]")) {
    button.addEventListener("click", () => {
      const section = button.hasAttribute("data-days") ? "usage" : "models";
      const query = statsQuery(section);
      query.set("days", button.dataset.days || button.dataset.observedDays);
      goStats(section, query);
    });
  }
  $("chart-metric").addEventListener("change", drawChart);
  new ResizeObserver(drawChart).observe($("usage-chart"));
  $("create-key-form").addEventListener("submit", createKey);
  $("secret-copy").addEventListener("click", async () => {
    if (await copy($("secret-value").value, "密钥")) $("secret-copy").lastChild.textContent = "已复制";
  });
  $("secret-close").addEventListener("click", () => {
    $("secret-value").value = "";
    $("new-secret").close();
  });
  $("new-secret").addEventListener("cancel", () => { $("secret-value").value = ""; });
  $("new-secret").addEventListener("close", () => { $("secret-value").value = ""; });
  window.addEventListener("pagehide", () => {
    if ($("new-secret").open) $("new-secret").close();
    $("secret-value").value = "";
  });

  $("reconnect").addEventListener("click", async () => {
    if (reconnecting) return;
    reconnecting = true;
    $("reconnect").disabled = true;
    $("reconnect").textContent = "正在刷新…";
    ++statusTicket;
    try {
      const data = await api("/admin/api/refresh", {method: "POST", data: {}});
      ++statusTicket;
      renderStatus(data);
      toast(data.bridge.upstream_state === "ok" ? "账号会话已刷新" : "已重新检查账号，请查看连接状态");
    } catch (error) { reportError(error); }
    finally {
      reconnecting = false;
      $("reconnect").disabled = false;
      $("reconnect").textContent = "刷新账号会话";
    }
  });
  $("auth-form").addEventListener("submit", async event => {
    event.preventDefault();
    const candidate = $("auth-key").value;
    $("unlock").disabled = true;
    $("auth-error").hidden = true;
    try {
      const data = await api("/admin/api/status", {credential: candidate, unlock: false});
      ++statusTicket;
      ++settingsTicket;
      key = candidate;
      $("auth-key").value = "";
      dialog.close();
      renderStatus(data);
      await Promise.all([loadSettings(), loadPage()]);
    } catch (error) {
      $("auth-error").textContent = error.status === 401 ? "密钥不正确，请重新输入。" : error.message;
      $("auth-error").hidden = false;
      $("auth-key").select();
    } finally { $("unlock").disabled = false; }
  });
  dialog.addEventListener("cancel", event => event.preventDefault());
  $("settings-form").addEventListener("input", markDirty);
  $("settings-form").addEventListener("submit", saveSettings);
  $("edit-key").addEventListener("change", () => {
    $("key-editor").hidden = !$("edit-key").checked;
    if ($("edit-key").checked) $("new-key").focus();
    else $("new-key").value = "";
    markDirty();
  });
  $("add-model").addEventListener("click", () => { appendMapping("", "").focus(); markDirty(); });
  $("reload-settings").addEventListener("click", async () => {
    if (dirty && !confirm("放弃未保存的更改并重新载入？")) return;
    await loadSettings(true);
  });
  $("chat-model").addEventListener("change", () => {
    const model = $("chat-model").value;
    if (!model) return;
    window.history.replaceState(null, "", "#chat?" + new URLSearchParams({model}));
    notice($("chat-model-note"), "");
    $("send").disabled = Boolean(chatController);
  });
  $("chat-form").addEventListener("submit", sendChat);
  $("stop-chat").addEventListener("click", () => chatController?.abort());
  $("clear-chat").addEventListener("click", () => { history = []; chatEmpty(); chatBusy(false); });
  $("prompt").addEventListener("keydown", event => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) {
      event.preventDefault();
      $("chat-form").requestSubmit();
    }
  });
  $("endpoint-type").addEventListener("change", renderEndpoints);
  $("refresh").addEventListener("click", refreshView);
  window.addEventListener("hashchange", route);
  let polling = false;
  async function refreshVisible() {
    if (document.hidden || dialog.open || reconnecting || saving || polling) return;
    polling = true;
    try {
      const panel = ["models", "usage"].includes(page) ? loadPage() : null;
      await Promise.all([loadStatus(), panel]);
    } finally { polling = false; }
  }
  document.addEventListener("visibilitychange", refreshVisible);
  renderEndpoints();
  route();
  Promise.all([loadStatus(), loadSettings()]);
  setInterval(() => {
    if (["overview", "models", "usage"].includes(page)) refreshVisible();
  }, 15000);
})();
