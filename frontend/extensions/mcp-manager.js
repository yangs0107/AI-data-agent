import {
  button,
  confirmRemoval,
  controls,
  drawActivity,
  exchange,
  filterCards,
  message,
  stamp,
} from "./common.js";
import { editServer, localUrl, schema, testServer } from "./mcp-editor.js";

export async function showMcp(dest, ctx, live) {
  const { esc: E, icon } = ctx;
  const { on, el } = controls(dest, ctx);
  const reload = async () => {
    if (!live() || !dest.isConnected) return;
    const data = await ctx.request("/api/extensions");
    if (!live() || !dest.isConnected) return;
    const card = (server, i) => {
      const tools = server.tools.filter((t) => server.allowed.includes(t.name));
      return `<article class="ext-card ext-server" data-service="${E(server.name)}">
    <div class="ext-title"><span class="ext-symbol mcp">${icon("plug")}</span>
    <div class="ext-grow"><h3>${E(server.name)}</h3><code>${E(server.url)}</code></div>
    <span class="ext-status ${server.enabled ? "" : "off"}">${server.enabled ? "已启用" : "已停用"}</span></div>
    <p>${E(server.server)} · ${E(server.protocol)} · v${server.version} · 更新于 ${stamp(server.updated)}</p>
    <details><summary>已授权 ${tools.length} / ${server.tools.length} 个工具</summary>
      ${tools
        .map(
          (
            t,
          ) => `<section class="ext-option"><strong>${E(t.name)}</strong><p>${E(t.description)}</p>${schema(ctx, t)}
       ${server.enabled ? button("use" + i + "-" + tools.indexOf(t), "带入聊天", "soft") : ""}</section>`,
        )
        .join("")}</details>
    <div class="ext-actions ext-server-actions">${server.enabled ? button("test" + i, "测试工具", "soft") : ""}
     ${button("edit" + i, "编辑与更新")}${button("toggle" + i, server.enabled ? "停用" : "启用")}${button("delete" + i, "删除", "light")}</div>
    </article>`;
    };
    dest.innerHTML = `<div class="ext-area">
  <section class="ext-intro"><div><h2>MCP 集成</h2>
    <p>连接查询服务，选择允许的工具。聊天时逐次选择，工具只参与本轮任务。</p></div>
    ${button("new", icon("plus") + "添加 MCP 服务", "primary")}</section>
   <div class="ext-title"><h3>我的服务 <span>${data.connections.length}</span></h3>
   ${data.connections.length ? '<input class="ext-search" type="search" aria-label="搜索 MCP" placeholder="搜索服务或工具">' : ""}</div>
   ${
     data.connections.length
       ? `<div class="ext-grid">${data.connections.map(card).join("")}</div>
      <p data-empty hidden>没有匹配的服务或工具。</p>`
       : `<section class="ext-onboard"><span class="ext-symbol mcp">${icon("plug")}</span><div class="ext-grow">
    <h3>第一次连接 MCP</h3><p>用本机服务体验完整流程。点击发现工具，勾选 <code>list_rules</code> 并保存。测试时填 <code>{}</code> 即可查询规则。</p>
    ${button("example", "连接本机示例 ↗")}</div></section>`
   }
   <section class="ext-service"><div class="ext-title"><h3>本地工作区 MCP</h3><span class="ext-badge">提供给其他客户端</span></div>
   <p>通过 Streamable HTTP 向客户端提供规则查询和任务状态。客户端须能访问这台电脑。</p>
   <div class="ext-actions"><code class="ext-grow">${E(localUrl())}</code>
     ${button("copy", "复制地址")}${button("probe", "检测连接")}</div>
   <div id="probeResult" class="ext-message" role="status" hidden></div></section>
   <details class="ext-help"><summary>模型和 MCP 服务能看到什么？</summary>
   <p>模型会收到本轮所选工具的说明、参数结构和经处理的返回内容。MCP 服务接收工具参数，工作台不会自动把附件上传给它。请只连接可信服务，勿把原文写入参数。</p>
   <p>使用 Streamable HTTP。仅开放经授权的只读查询工具；工具定义变化后请重新发现并确认。停用不会自动删除连接信息。</p></details>
   ${drawActivity(ctx, "mcp", data.activity)}</div>`;
    filterCards(dest, "[data-service]");
    on("new", () => editServer(ctx, reload));
    on("example", () => editServer(ctx, reload, {}, true));
    on("copy", async () => {
      await navigator.clipboard.writeText(localUrl());
      ctx.toast("已复制本机服务地址");
    });
    on("probe", async () => {
      const box = el("#probeResult");
      message(box, "正在握手…");
      try {
        const result = await exchange(ctx, "mcp/discover", { url: localUrl() });
        message(
          box,
          "已连接 · " +
            result.protocol +
            " · " +
            result.tools.map((t) => t.name).join("、"),
        );
      } catch (err) {
        message(box, err.message, true);
      }
    });
    data.connections.forEach((server, i) => {
      const base = "mcp/connections/" + server.id;
      on("edit" + i, () => editServer(ctx, reload, server));
      on("test" + i, () => testServer(ctx, reload, server));
      on("toggle" + i, async () => {
        await exchange(
          ctx,
          base + "/enabled",
          { version: server.version, enabled: !server.enabled },
          "PUT",
        );
        await reload();
      });
      on("delete" + i, () =>
        confirmRemoval(
          ctx,
          server.name,
          "同时移除此服务的工具授权。",
          async () => {
            await exchange(
              ctx,
              base + "?version=" + server.version,
              undefined,
              "DELETE",
            );
            await reload();
          },
        ),
      );
      server.tools
        .filter((t) => server.allowed.includes(t.name))
        .forEach((tool, j) => {
          on("use" + i + "-" + j, () => ctx.useExtension({ server, tool }));
        });
    });
  };
  await reload();
}
