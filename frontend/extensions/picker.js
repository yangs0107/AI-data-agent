import { button, constraints, modes, panel } from "./common.js";

const toolChoice = (server, tool) => ({
  id: server.id,
  version: server.version,
  tool: tool.name,
  label: server.name,
  description: tool.description,
  url: server.url,
});
export const locked = (d) => d.skill?.constraints?.mode === "inspect";
export function addChoice(d, { skill, server, tool }) {
  if (skill) d.skill = skill;
  else {
    const others = d.tools.filter(
      (v) => v.id !== server.id || v.tool !== tool.name,
    );
    if (others.length >= 6) throw Error("每轮最多选择 6 个查询工具。");
    d.tools = [...others, toolChoice(server, tool)];
  }
  d.key = null;
}
export function serialize(d) {
  if (!d.skill && !d.tools.length && d.allowAuto !== false) return "";
  return JSON.stringify({
    allow_auto: d.allowAuto !== false,
    skill: d.skill ? { id: d.skill.id, version: d.skill.version } : null,
    tools: d.tools.map(({ id, version, tool }) => ({ id, version, tool })),
  });
}
export function extensionTags(d, ctx, disabled, refresh) {
  const host = document.getElementById("selectedExtensions");
  const { esc: E, icon } = ctx;
  const tag = (
    name,
    type,
    index,
    detail,
  ) => `<span class="ext-chip" title="${E(detail)}">${icon(type)}
   <span>${E(name)}</span><button type="button" aria-label="移除 ${E(name)}" data-x="${index}" ${disabled ? "disabled" : ""}>×</button></span>`;
  host.innerHTML =
    (!d.skill && d.allowAuto === false
      ? tag("本轮不自动匹配", "skill", "automatic", "内置文件处理方法仍会加载")
      : "") +
    (d.skill
      ? tag(
          d.skill.title + " · v" + d.skill.version,
          "skill",
          "skill",
          d.skill.description,
        )
      : "") +
    d.tools
      .map((t, i) => tag(t.label + " / " + t.tool, "plug", i, t.url))
      .join("");
  host.querySelectorAll("button").forEach(
    (b) =>
      (b.onclick = () => {
        if (b.dataset.x === "skill") d.skill = null;
        else if (b.dataset.x === "automatic") d.allowAuto = true;
        else d.tools.splice(Number(b.dataset.x), 1);
        d.key = null;
        refresh();
      }),
  );
  document
    .getElementById("chooseExtensions")
    .setAttribute("aria-pressed", String(!!host.childElementCount));
}
export function renderUsage(events, E, choices, done) {
  if (!events?.length && !choices) return "";
  const labels = (events || []).map((v) => {
    const name =
      v.kind === "skill"
        ? v.action === "read_skill_reference"
          ? "资料 · " + v.tool
          : "Skill · " + v.label + " v" + v.version
        : "MCP · " + v.label + " / " + v.tool + " v" + v.version;
    return (
      "<span class='" +
      (v.status === "ok" ? "" : "failed") +
      "'>" +
      (v.status === "ok" ? "✓ " : "未成功 · ") +
      E(name) +
      "</span>"
    );
  });
  for (const tool of choices?.tools || []) {
    if (
      !events?.some(
        (e) => e.kind === "mcp" && e.item === tool.id && e.tool === tool.tool,
      )
    ) {
      labels.push(
        "<span>" +
          E(tool.tool) +
          (done ? " · 未调用" : " · 等待调用") +
          "</span>",
      );
    }
  }
  if (choices && done)
    labels.push(
      "<button type='button' data-reuse-extensions>再次选择</button>",
    );
  return "<div class='ext-usage'>" + labels.join("") + "</div>";
}
export async function pickExtensions(ctx, d, refresh, previous = null) {
  const initial = previous || d;
  const { esc: E } = ctx;
  const { view, close, el, on, all } = panel(ctx, "本轮扩展", "ext-picker");
  view.innerHTML = "<p>正在读取已启用的扩展…</p>";
  let data;
  try {
    data = await ctx.request("/api/extensions/available");
  } catch (err) {
    if (view.isConnected) view.textContent = err.message;
    return;
  }
  if (!view.isConnected) return;
  const skills = data.skills.filter((s) => s.mode !== "off");
  const tools = data.connections
    .filter((s) => s.enabled)
    .flatMap((s) =>
      s.tools
        .filter((t) => t.usable && s.allowed.includes(t.name))
        .map((t) => toolChoice(s, t)),
    );
  const isCurrent = (a, b) =>
    a?.id === b.id && a.version === b.version && a.tool === b.tool;
  const stale =
    (initial.skill && !skills.some((s) => isCurrent(initial.skill, s))) ||
    initial.tools.some((t) => !tools.some((v) => isCurrent(t, v)));
  const option = (
    checked,
    index,
    name,
    desc,
    type,
    tags = "",
  ) => `<section class="ext-option"><label>
   <input type="${type === "skill" ? "radio" : "checkbox"}" name="pick-${type}" value="${index}" ${checked ? "checked" : ""}><div><strong>${E(name)}</strong>
   ${desc ? `<p>${E(desc)}</p>` : ""}${tags ? `<div class="ext-actions">${tags}</div>` : ""}</div></label></section>`;
  view.innerHTML = `${stale ? '<div class="ext-message is-error">原选项已更新或停用，请重新核对。应用后会清除失效项。</div>' : ""}
 <div class="ext-title"><h3>Skill <span>选用一个</span></h3>${button("skills", "管理 Skills ↗", "light")}</div>
 ${
   skills.length
     ? option(
         !initial.skill || !skills.some((s) => isCurrent(initial.skill, s)),
         -1,
         "不指定 Skill",
         "内置方法随附件类型加载，已允许自动匹配的 Skill 仍可按需加载。",
         "skill",
       )
     : "<p>还没有启用自定义 Skill。可以从模板新建或导入 SKILL.md。内置方法会随附件加载。</p>"
 }
 ${skills.map((s, i) => option(isCurrent(initial.skill, s), i, s.title + " · v" + s.version, s.description, "skill", `<code>$${E(s.name)}</code><span class="ext-badge">${modes[s.mode]}</span>` + constraints(ctx, s))).join("")}
 ${skills.some((s) => s.mode === "auto") ? '<label class="ext-check"><input id="skipAuto" type="checkbox" ' + (d.allowAuto === false ? "checked" : "") + ">本轮不自动匹配其他自定义 Skill</label>" : ""}
 <div class="ext-title"><h3>MCP 工具 <span>最多 6 个</span></h3>${button("mcp", "管理 MCP ↗", "light")}</div>
 ${tools.length ? "<p>勾选后要求本轮实际调用。所选服务会收到工具参数，处理后的结果会提供给模型。</p>" : "<p>还没有启用查询工具。先添加服务，选择工具并保存。</p>"}
 ${tools
   .map((t, i) =>
     option(
       initial.tools.some((choice) => isCurrent(choice, t)),
       i,
       t.label + " / " + t.tool,
       t.description,
       "tool",
       `<code>${E(t.url)}</code>`,
     ),
   )
   .join("")}
 <div class="ext-footer">${button("clear", "清除选择", "light")}${button("back", "取消")}${button("apply", "应用到本轮", "primary")}</div>`;
  if (skills.length + tools.length > 8) {
    const search = document.createElement("input");
    search.type = "search";
    search.placeholder = "搜索 Skill 或 MCP 工具";
    search.setAttribute("aria-label", search.placeholder);
    view.prepend(search);
    search.oninput = () => {
      const text = search.value.trim().toLowerCase();
      for (const item of all(".ext-option")) {
        const node = item.querySelector("input");
        item.hidden =
          node.value !== "-1" &&
          !node.checked &&
          !item.textContent.toLowerCase().includes(text);
      }
    };
  }
  on("clear", () => {
    all("input:not([type=search])").forEach(
      (v) => (v.checked = v.value === "-1"),
    );
  });
  on("back", close);
  for (const key of ["skills", "mcp"])
    on(key, () => {
      close();
      ctx.manage(key);
    });
  on("apply", () => {
    const picked = all("[name=pick-tool]:checked").map(
      (node) => tools[Number(node.value)],
    );
    if (picked.length > 6) throw Error("每轮最多选择 6 个 MCP 工具。");
    d.skill = skills[Number(el("[name=pick-skill]:checked")?.value)] || null;
    d.tools = picked;
    d.allowAuto = !el("#skipAuto")?.checked;
    d.key = null;
    close();
    refresh();
    document.getElementById("prompt").focus();
  });
}
