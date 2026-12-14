import { parameterFields } from "./mcp-parameters.js";
import { button, exchange, message, panel } from "./common.js";

export const localUrl = () => location.origin + "/integrations/mcp";
export const schema = (ctx, t) =>
  `<details class="ext-schema"><summary>参数定义</summary><pre>${ctx.esc(JSON.stringify(t.schema, null, 2))}</pre></details>`;

function parseSettings(source) {
  let root;
  try {
    root = JSON.parse(source);
  } catch {
    throw Error("请粘贴完整的 JSON 配置。");
  }
  const entries = Object.entries(root?.mcpServers ?? {});
  if (entries.length !== 1) throw Error("每次请在 mcpServers 中提供一个服务。");
  const [name, settings] = entries[0];
  if (
    !settings ||
    typeof settings.url !== "string" ||
    settings.command ||
    !["http", "streamable-http", "streamable_http", undefined].includes(
      settings.type,
    )
  )
    throw Error(
      "请选择提供 Streamable HTTP 地址的服务。当前工作台不启动外部进程。",
    );
  if (
    Object.keys(settings).some(
      (k) => !["url", "type", "token_env", "bearer_token_env_var"].includes(k),
    )
  )
    throw Error(
      "配置只接受 url、type 和专用令牌环境变量名。请移除 headers、明文令牌或其他选项。",
    );
  return {
    name,
    url: settings.url,
    token_env: settings.token_env || settings.bearer_token_env_var || "",
  };
}

export function editServer(ctx, reload, existing = {}, example = false) {
  const E = ctx.esc;
  const { view, close, el, all, on } = panel(
    ctx,
    existing.id ? "编辑 MCP 服务" : "添加 MCP 服务",
    "mcp-editor",
  );
  view.innerHTML = `<div class="ext-stack">
   <div class="ext-title"><h3>1 · 连接服务</h3>${button("local", "填写本机示例", "light")}</div>
   <label class="ext-field"><span>服务名称</span><input id="mcpName" value="${E(existing.name)}" maxlength="48" placeholder="如 交付策略中心"></label>
   <label class="ext-field"><span>Streamable HTTP 地址</span>
      <input id="mcpUrl" value="${E(existing.url)}" maxlength="1024" placeholder="https://example.org/mcp" type="url" autocomplete="off" spellcheck="false"></label>
   <small>请使用可信的 HTTPS 端点。本机服务可用 HTTP。发现工具时只读取清单。</small>
   <details class="ext-settings" ${existing.token_env ? "open" : ""}>
    <summary>授权或导入 JSON 配置</summary>
    <label class="ext-field"><span>令牌环境变量名 · 可选</span>
      <input id="mcpEnv" value="${E(existing.token_env)}" maxlength="90" placeholder="MASKING_MCP_POLICY_TOKEN" autocomplete="off"></label>
    <small>请在工作台进程中配置专用的 MASKING_MCP_POLICY_TOKEN 和对应 MASKING_MCP_POLICY_URL。后者须与填写的地址一致。这里不填密钥。</small>
    <label class="ext-field"><span>从 mcpServers 导入单个服务</span>
     <textarea id="mcpJSON" rows="4" spellcheck="false" autocomplete="off" placeholder='{"mcpServers":{"policy":{"url":"https://example.org/mcp","type":"http"}}}'></textarea></label>
    ${button("json", "读取配置")}</details>
   <div class="ext-actions">${button("discover", existing.id ? "重新发现工具" : "发现工具", "soft")}<span role="status" class="ext-muted" id="discovery"></span></div>
   <section id="mcpGrants" hidden>
    <div class="ext-title"><h3>2 · 允许哪些工具</h3><span id="grantedCount"></span></div>
    <div id="discoveredTools"></div>
    <label class="ext-check" id="grantWarning" hidden><input type="checkbox" id="mcpConfirm">我已核实未声明用途的所选工具仅用于查询</label>
   </section></div>
   <div class="ext-message" role="alert" hidden></div>
   <div class="ext-footer"><label class="ext-check"><input id="mcpEnabled" type="checkbox" ${existing.enabled === false ? "" : "checked"}>保存后启用</label>
    ${button("cancel", "取消")}${button("save", "保存服务", "primary")}</div>`;
  let snapshot = null;
  const alert = (text = "", bad = true) =>
    message(el(".ext-message"), text, bad);
  const endpoint = () => ({
    url: el("#mcpUrl").value.trim(),
    token_env: el("#mcpEnv").value.trim(),
  });
  function clear() {
    snapshot = null;
    el("#mcpGrants").hidden = true;
    el("#discoveredTools").replaceChildren();
    el("#discovery").textContent = "";
    el("#mcpConfirm").checked = false;
    el("[data-ext=save]").disabled = true;
    alert();
  }
  el("#mcpUrl").oninput = el("#mcpEnv").oninput = clear;
  function fill({ name, url, token_env }) {
    clear();
    el("#mcpUrl").value = url;
    el("#mcpName").value = name;
    el("#mcpEnv").value = token_env;
  }
  const local = () =>
    fill({ name: "本机工作区", url: localUrl(), token_env: "" });
  on("local", local);
  on("json", () => {
    try {
      fill(parseSettings(el("#mcpJSON").value));
      el(".ext-settings").open = false;
    } catch (err) {
      alert(err.message);
    } finally {
      el("#mcpJSON").value = "";
    }
  });
  function selected() {
    return all("#discoveredTools input:checked").map(
      (input) => snapshot.tools[Number(input.value)],
    );
  }
  function count() {
    const tools = selected();
    el("#grantedCount").textContent =
      "已选 " + tools.length + " / " + snapshot.tools.length;
    el("#grantWarning").hidden = !tools.some((t) => !t.read_only);
  }
  function render(data, stored = false) {
    const from = endpoint();
    const same =
      existing.url === from.url &&
      (existing.token_env || "") === from.token_env;
    snapshot = data;
    el("#mcpGrants").hidden = false;
    el("#discovery").textContent =
      (stored ? "上次保存" : "已连接") +
      " · " +
      data.server +
      " · " +
      data.protocol;
    el("#discoveredTools").innerHTML =
      data.tools
        .map((t, i) => {
          const checked =
            same &&
            existing.allowed.includes(t.name) &&
            existing.tools.some(
              (old) => old.fingerprint === t.fingerprint && old.name === t.name,
            );
          return `<section class="ext-option ${t.usable ? "" : "muted"}">
    <label><input type="checkbox" value="${i}" ${t.usable ? "" : "disabled"} ${checked ? "checked" : ""}>
      <div><div class="ext-title"><strong>${E(t.name)}</strong>
       <span class="ext-badge">${!t.usable ? "不可选" : t.read_only ? "声明只读" : "需确认只读"}</span></div>
       <p>${E(t.description)}</p>${t.problem ? `<small>${E(t.problem)}</small>` : ""}</div></label>
       ${t.usable ? schema(ctx, t) : ""}</section>`;
        })
        .join("") || "<p>服务没有提供工具，请核对端点。</p>";
    el("#discoveredTools").onchange = () => {
      el("#mcpConfirm").checked = false;
      count();
      alert();
    };
    el("[data-ext=save]").disabled = false;
    count();
  }
  async function discover() {
    clear();
    const from = endpoint();
    if (!from.url) {
      alert("请先填写 MCP 地址。");
      return;
    }
    el("#discovery").textContent = "正在握手并获取工具定义…";
    try {
      const data = await exchange(ctx, "mcp/discover", from);
      if (
        !view.isConnected ||
        JSON.stringify(endpoint()) !== JSON.stringify(from)
      )
        return;
      if (!el("#mcpName").value.trim())
        el("#mcpName").value = data.server.slice(0, 48);
      render(data);
      el("#mcpGrants").scrollIntoView({ block: "nearest" });
    } catch (err) {
      el("#discovery").textContent = "";
      alert(err.message);
    }
  }
  on("discover", discover);
  on("cancel", close);
  on("save", async () => {
    try {
      if (!snapshot) throw Error("请先发现工具。");
      const tools = selected(),
        enabled = el("#mcpEnabled").checked;
      if (!el("#mcpName").value.trim()) throw Error("请填写服务名称。");
      if (tools.some((t) => !t.read_only) && !el("#mcpConfirm").checked)
        throw Error("请确认所选工具只执行查询，或取消选择。");
      if (enabled && !tools.length) throw Error("启用前请至少选择一个工具。");
      if (tools.length > 24) throw Error("每个服务最多选择 24 个工具。");
      const data = {
        ...endpoint(),
        name: el("#mcpName").value.trim(),
        enabled,
        version: existing.version || 0,
        allowed: tools.map((t) => t.name),
        fingerprints: Object.fromEntries(
          tools.map((t) => [t.name, t.fingerprint]),
        ),
      };
      alert("正在复核服务清单…", false);
      await exchange(
        ctx,
        "mcp/connections" + (existing.id ? "/" + existing.id : ""),
        data,
        existing.id ? "PUT" : "POST",
      );
      close();
      ctx.toast("已保存服务 · " + data.name);
      await reload();
    } catch (err) {
      alert(err.message);
    }
  });
  clear();
  if (example) local();
  else if (existing.id) render(existing, true);
}

function valuesFor(schema) {
  const result = Object.create(null);
  for (const [key, field] of Object.entries(schema.properties || {})) {
    if (!field || !schema.required?.includes(key)) continue;
    result[key] =
      field.default ??
      field.enum?.[0] ??
      { boolean: false, integer: 0, number: 0, array: [], object: {} }[
        field.type
      ] ??
      "";
  }
  return JSON.stringify(result, null, 2);
}
export function testServer(ctx, reload, server) {
  const E = ctx.esc,
    { view, el, on, close } = panel(
      ctx,
      "测试工具 · " + server.name,
      "mcp-test",
    );
  const tools = server.tools.filter((t) => server.allowed.includes(t.name));
  view.innerHTML = `<div class="ext-stack"><p>本次直接请求 <code>${E(server.url)}</code>。只用合成参数测试，请勿输入个人信息。测试不会调用模型。</p>
 <label class="ext-field">工具<select id="mcpTool">${tools.map((t, i) => `<option value="${i}">${E(t.name)}</option>`).join("")}</select></label>
 <div id="trialHelp"></div><div id="argumentFields" class="ext-pair" hidden></div>
 <label class="ext-field">参数 · JSON 对象<textarea class="ext-code" rows="5" maxlength="6000" id="mcpArgs" spellcheck="false"></textarea></label>
 <div class="ext-message" role="status" hidden></div><pre id="trialResult" hidden></pre>
 </div><div class="ext-footer">${button("close", "关闭")}${button("use", "带入聊天")}${button("trial", "运行测试", "primary")}</div>`;
  const selected = () => tools[Number(el("#mcpTool").value)];
  const status = (text = "", bad = false) =>
    message(el(".ext-message"), text, bad);
  const reset = () => {
    el("#trialResult").hidden = true;
    el("#trialResult").textContent = "";
    status();
  };
  let lockParams;
  const change = () => {
    const tool = selected();
    el("#trialHelp").innerHTML =
      `<p>${E(tool.description)}</p>${schema(ctx, tool)}`;
    el("#mcpArgs").value = valuesFor(tool.schema);
    lockParams = parameterFields(
      el("#argumentFields"),
      tool.schema,
      el("#mcpArgs"),
      reset,
    );
    reset();
  };
  el("#mcpTool").onchange = change;
  change();
  on("close", close);
  on("use", () => {
    close();
    ctx.useExtension({ server, tool: selected() });
  });
  on("trial", async () => {
    reset();
    let args;
    try {
      args = JSON.parse(el("#mcpArgs").value);
      if (!args || Array.isArray(args) || typeof args !== "object")
        throw Error();
    } catch {
      status("请填写有效的 JSON 对象，例如 {}。", true);
      return;
    }
    const tool = selected();
    lockParams(true);
    el("#mcpTool").disabled = el("#mcpArgs").disabled = true;
    status("正在调用 " + tool.name + "…");
    try {
      const result = await exchange(
        ctx,
        "mcp/connections/" + server.id + "/test",
        { tool: tool.name, version: server.version, arguments: args },
      );
      if (!view.isConnected) return;
      status(
        "调用成功 · " +
          result.milliseconds +
          " ms" +
          (result.truncated ? " · 结果已截短" : ""),
      );
      let text = result.text;
      try {
        text = JSON.stringify(JSON.parse(text), null, 2);
      } catch {}
      el("#trialResult").textContent = text;
      el("#trialResult").hidden = false;
      el("#trialResult").scrollIntoView({ block: "nearest" });
    } catch (err) {
      status(err.message, true);
    } finally {
      lockParams(false);
      el("#mcpTool").disabled = el("#mcpArgs").disabled = false;
      await reload();
    }
  });
}
