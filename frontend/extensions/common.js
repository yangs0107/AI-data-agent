// Shared controls for local extensions. All user and service content is rendered as text.
export const modes = {
  manual: "手动选择",
  auto: "允许自动匹配",
  off: "已停用",
  builtin: "内置",
};
export const modeOptions = (mode) =>
  Object.entries(modes)
    .filter(([key]) => key !== "builtin")
    .map(
      ([key, label]) =>
        `<option value="${key}" ${mode === key ? "selected" : ""}>${label}</option>`,
    )
    .join("");
export const stamp = (value) =>
  new Date(value * 1000).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
export const exchange = (ctx, path, data, method = "POST") =>
  ctx.request("/api/" + path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: data === undefined ? undefined : JSON.stringify(data),
  });
export const button = (action, label, cls = "") =>
  `<button type="button" class="ext-btn ${cls}" data-ext="${action}">${label}</button>`;
export function controls(container, ctx) {
  const el = (selector) => container.querySelector(selector);
  function on(action, callback) {
    const node = el(`[data-ext="${action}"]`);
    if (!node) return;
    node.onclick = async () => {
      if (node.disabled) return;
      node.disabled = true;
      try {
        await callback(node);
      } catch (err) {
        ctx.toast(err.message);
      } finally {
        node.disabled = false;
      }
    };
  }
  return {
    el,
    on,
    all: (selector) => Array.from(container.querySelectorAll(selector)),
  };
}
export function panel(ctx, title, cls = "") {
  const body = ctx.modal(title);
  const view = document.createElement("div");
  view.className = "ext-panel " + cls;
  body.append(view);
  const close = () => {
    if (view.isConnected) view.closest("dialog")?.close();
  };
  return { view, close, ...controls(view, ctx) };
}
export function message(el, text = "", error = false) {
  el.textContent = text;
  el.hidden = !text;
  el.classList.toggle("is-error", error);
}
export function confirmRemoval(ctx, label, summary, remove) {
  const { view, on, close } = panel(ctx, "确认删除", "ext-narrow");
  view.innerHTML = `<p>将删除 <strong>${ctx.esc(label)}</strong>。${summary} 历史对话中保留使用记录。</p>
  <div class="ext-footer">${button("back", "取消")}${button("remove", "确认删除", "danger")}</div>`;
  on("back", close);
  on("remove", async () => {
    await remove();
    close();
  });
}
export function constraints(ctx, skill) {
  const c = skill?.constraints;
  if (!c) return "";
  return [
    c.mode === "inspect" && "仅检查",
    c.redact?.length &&
      "强制遮挡 " +
        c.redact.map((key) => ctx.meta.fields[key] || key).join("、"),
    c.review && "人工复核",
    c.bundle && "齐套打包",
    skill.references?.length && skill.references.length + " 份资料",
  ]
    .filter(Boolean)
    .map((t) => `<span class="ext-badge">${ctx.esc(t)}</span>`)
    .join("");
}
const actionText = {
  activate_skill: "加载指令",
  read_skill_reference: "读取资料",
  test: "测试工具",
  mcp_tool: "调用工具",
};
export function drawActivity(ctx, kind, items) {
  const E = ctx.esc;
  const selected = items.filter((x) => x.kind === kind).slice(0, 12);
  if (!selected.length) return "";
  return `<section class="ext-history"><div class="ext-title"><h3>最近使用</h3><span>仅记录调用信息</span></div>
  ${selected
    .map(
      (x) => `<div class="ext-event">
    <span class="ext-status ${x.status === "ok" ? "" : "failed"}">${x.status === "ok" ? "成功" : "失败"}</span>
    <div class="ext-grow"><strong>${E(x.label)} · v${E(x.version)}</strong>
    <span>${E(actionText[x.action] || x.action)} ${E(x.tool)} ${x.ms ? E(x.ms) + " ms" : ""}</span></div>
    <time>${stamp(x.at)}</time>
    ${x.chat ? `<a href="#c/${E(x.chat)}/t/${E(x.turn)}">查看对话 ↗</a>` : ""}</div>`,
    )
    .join("")}</section>`;
}
export function filterCards(container, selector) {
  const input = container.querySelector(".ext-search");
  if (!input) return;
  const cards = Array.from(container.querySelectorAll(selector));
  const empty = container.querySelector("[data-empty]");
  input.oninput = () => {
    const word = input.value.trim().toLowerCase();
    for (const card of cards)
      card.hidden = !card.textContent.toLowerCase().includes(word);
    if (empty) empty.hidden = cards.some((c) => !c.hidden);
  };
}
