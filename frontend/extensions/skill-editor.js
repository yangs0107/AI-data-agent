import {
  button,
  constraints,
  exchange,
  message,
  modeOptions,
  panel,
} from "./common.js";

export const presets = {
  vendor: {
    name: "vendor-handoff",
    title: "供应商交付核对",
    description: "交给外部供应商的联系清单、交接文档或工单附件。",
    constraints: { mode: "assist", redact: ["phone", "email"], review: true },
    instructions:
      "# 供应商交付\n\n- 确认用户需要检查还是生成外发副本。\n- 检查手机号、邮箱及工单号。生成副本时保护工单号，遮挡联系方式。\n- 有多份附件时，逐份说明核验和人工复核状态。缺少附件时列出待补项。\n- 不在答复中展示原文。",
  },
  audit: {
    name: "audit-only",
    title: "仅检查风险",
    description: "交付前盘点敏感字段，不修改源文件，不生成副本。",
    constraints: { mode: "inspect" },
    instructions:
      "# 检查范围\n\n- 使用本地检查工具读取附件的风险摘要。\n- 按类型列出命中数量和位置，说明检测边界。\n- 不生成副本，不引用实际命中值。",
  },
};
const extractBody = (source) =>
  source?.replace(/^---[ \t]*\n[\s\S]*?\n---[ \t]*\n/, "").trim() || "";
function sourceFor({
  name,
  title,
  description,
  instructions,
  constraints: c = {},
  extras = {},
}) {
  const lines = [
    "---",
    "name: " + JSON.stringify(name.trim()),
    "description: " + JSON.stringify(description.trim()),
    ...Object.entries(extras.header || {}).map(
      ([k, v]) => JSON.stringify(k) + ": " + JSON.stringify(v),
    ),
    "metadata:",
    ...Object.entries(extras.metadata || {}).map(
      ([k, v]) => "  " + JSON.stringify(k) + ": " + JSON.stringify(v),
    ),
    "  title: " + JSON.stringify(title.trim() || name.trim()),
  ];
  if (c.mode === "inspect") lines.push("  yinmo-mode: inspect");
  else {
    if (c.redact?.length)
      lines.push("  yinmo-redact: " + [...c.redact].sort().join(","));
    if (c.review) lines.push("  yinmo-review: required");
    if (c.bundle) lines.push("  yinmo-bundle: all");
  }
  return [...lines, "---", instructions.trim(), ""].join("\n");
}
function copyOf(item) {
  const name = item.name.slice(0, 56).replace(/-$/, "") + "-copy";
  let source = item.source.replace(
    /^name[ \t]*:.*$/m,
    "name: " + JSON.stringify(name),
  );
  const values = {
    ...item,
    name,
    title: item.title.slice(0, 64) + " 副本",
    instructions: extractBody(item.source),
  };
  if (
    item.mode === "builtin" ||
    item.source === sourceFor({ ...item, instructions: values.instructions })
  )
    source = sourceFor(values);
  return { ...values, id: null, mode: "manual", version: 0, source };
}
const field = (label, control) =>
  `<label class="ext-field"><span>${label}</span>${control}</label>`;

export function editSkill(ctx, reload, initial = {}, clone = false) {
  const item = clone ? copyOf(initial) : initial;
  const E = ctx.esc,
    editing = !!item.id,
    restoring = editing && item.version !== item.revision;
  const { view, close, el, all, on } = panel(
    ctx,
    restoring
      ? "从 v" + item.revision + " 恢复 Skill"
      : editing
        ? "编辑 Skill"
        : clone
          ? "复制 Skill"
          : "新建 Skill",
    "skill-editor",
  );
  const fixed = item.constraints || {};
  const instructions = item.instructions || extractBody(item.source);
  const isRaw =
    !!item.source && item.source !== sourceFor({ ...item, instructions });
  const fields = Object.entries(ctx.meta.fields);
  view.innerHTML = `<div class="ext-tabs" role="group" aria-label="编辑方式">
 ${button("form", "填写表单")}${button("source", "SKILL.md")}${button("files", "参考资料")}${button("preview", "校验与预览")}</div>
 <div data-pane="form" class="ext-stack"><small id="keepExtras" hidden>其他元数据会保留。改动表单会重新排版 YAML，如需保留原注释请在源文件中编辑。</small>
 <div class="ext-pair">
 ${field("展示名称", `<input id="skillTitle" maxlength="70" placeholder="例：客户交接检查" value="${E(item.title || "")}">`)}
 ${field("唯一标识", `<input id="skillName" autocomplete="off" maxlength="64" placeholder="customer-review" value="${E(item.name)}" ${editing ? "readonly" : ""}>`)}</div>
 ${field("适用场景", `<textarea id="skillDescription" rows="2" maxlength="1024" placeholder="写清什么时候应使用这个 Skill。">${E(item.description)}</textarea>`)}
 ${field("执行指令 · Markdown", `<textarea id="skillBody" rows="7" maxlength="18000" placeholder="写下处理顺序、需要检查的字段、交付要求和异常处理。">${E(instructions)}</textarea>`)}
 <fieldset class="ext-constraints"><legend>由工作台强制执行</legend>
 <label class="ext-check"><input type="checkbox" id="skillInspect" ${fixed.mode === "inspect" ? "checked" : ""}>只检查，不生成副本</label>
 <div id="skillGeneration">
 <div class="ext-checks">${fields.map(([key, label]) => `<label class="ext-check"><input type="checkbox" name="redact" value="${E(key)}" ${fixed.redact?.includes(key) ? "checked" : ""}>遮挡${E(label)}</label>`).join("")}</div>
 <div class="ext-checks"><label class="ext-check"><input type="checkbox" id="skillReview" ${fixed.review ? "checked" : ""}>交付前人工复核</label>
 <label class="ext-check"><input type="checkbox" id="skillBundle" ${fixed.bundle ? "checked" : ""}>整批通过才打包</label></div>
 </div><small>选择字段会加强文档脱敏规则。未选字段继续遵循项目和知识库要求。</small></fieldset></div>
 <div data-pane="source" class="ext-stack" hidden>
 ${field("SKILL.md 源文件", `<textarea class="ext-code" id="skillSource" rows="16" maxlength="18000" spellcheck="false">${E(item.source)}</textarea>`)}
 <small>开头的 YAML 需含 name、description。可在 metadata 配置 yinmo-mode、yinmo-redact、yinmo-review 和 yinmo-bundle。保存时保留原始格式。</small>
 </div>
 <div data-pane="files" class="ext-stack" hidden>
 <p>Agent 在需要时才读取资料。请在指令中写明文件路径，避免加入原始业务数据、密钥或脚本。</p>
 <div id="skillFiles"></div>
 <div class="ext-actions">${button("add-ref", "＋ 新增资料")}${button("upload-ref", "从本机添加")}<input type="file" id="refUpload" accept=".md,.txt,.json,.csv,.yaml,.yml" hidden multiple></div>
 <small>最多 16 份 UTF-8 文本，每份 48,000 字符，合计 192,000 字符。可放入 references、templates 或 assets。</small></div>
 <div data-pane="preview" class="ext-stack" hidden></div>
 <div class="ext-message" role="alert" hidden></div>
 <div class="ext-footer"><label class="ext-mode">调用方式 <select id="skillMode">${modeOptions(item.mode || "manual")}</select></label>
 ${button("cancel", "取消")}${button("save", restoring ? "另存为新版本" : "保存 Skill", "primary")}</div>
 <small class="ext-disclosure">启用后，指令和按需读取的资料可能发送给所选模型。自动匹配还会提供名称和描述。请只保存可信内容。</small>`;
  let extras = item.extras || {},
    originalSource = "",
    formSnapshot = "";
  let pane,
    raw = isRaw;
  const alert = (text = "", bad = true) =>
    message(el(".ext-message"), text, bad);
  function show(next) {
    pane = next;
    for (const node of all("[data-pane]"))
      node.hidden = node.dataset.pane !== next;
    for (const node of all(".ext-tabs button"))
      node.setAttribute("aria-pressed", String(node.dataset.ext === next));
    view.closest("dialog").scrollTop = 0;
    view.parentElement.scrollTop = 0;
  }
  const refreshMode = () => {
    el("#skillGeneration").hidden = el("#skillInspect").checked;
  };
  el("#skillInspect").onchange = refreshMode;
  refreshMode();
  function add(path = "", text = "") {
    if (all(".ext-ref").length >= 16) throw Error("最多添加 16 份参考资料。");
    const row = document.createElement("div");
    row.className = "ext-ref";
    row.innerHTML = `<div class="ext-actions"><input class="ext-grow" aria-label="资料路径" maxlength="160" placeholder="references/check.md" value="${E(path)}">${button("remove", "移除")}</div><textarea aria-label="资料内容" class="ext-code" rows="4" maxlength="48000">${E(text)}</textarea>`;
    row.querySelector("button").onclick = () => row.remove();
    el("#skillFiles").append(row);
    return row;
  }
  Object.entries(item.files || {}).forEach(([path, text]) => add(path, text));
  on("add-ref", () => add("references/").querySelector("input").focus());
  on("upload-ref", () => el("#refUpload").click());
  el("#refUpload").onchange = async (e) => {
    try {
      for (const file of e.target.files) {
        if (file.size > 192000)
          throw Error("文件过大，每份资料最多 48,000 字符。");
        const value = new TextDecoder("utf-8", { fatal: true }).decode(
          await file.arrayBuffer(),
        );
        if (value.length > 48000) throw Error("资料超过单份长度上限。");
        add("references/" + file.name, value);
      }
    } catch (err) {
      alert(err.message);
    } finally {
      e.target.value = "";
    }
  };
  function generated() {
    return sourceFor({
      extras,
      name: el("#skillName").value,
      title: el("#skillTitle").value,
      description: el("#skillDescription").value,
      instructions: el("#skillBody").value,
      constraints: {
        mode: el("#skillInspect").checked ? "inspect" : "assist",
        redact: all("[name=redact]:checked").map((c) => c.value),
        review: el("#skillReview").checked,
        bundle: el("#skillBundle").checked,
      },
    });
  }
  function formSource() {
    const current = generated();
    return formSnapshot === current && originalSource
      ? originalSource
      : current;
  }
  function payload() {
    const files = Object.create(null);
    for (const row of all(".ext-ref")) {
      const name = row.querySelector("input").value.trim();
      if (!name || Object.hasOwn(files, name))
        throw Error("请填写不重复的资料路径。");
      files[name] = row.querySelector("textarea").value;
    }
    return {
      mode: el("#skillMode").value,
      version: editing ? item.version : 0,
      source: raw ? el("#skillSource").value : formSource(),
      files,
    };
  }
  function handle(action, callback) {
    on(action, async () => {
      alert();
      try {
        await callback();
      } catch (err) {
        alert(err.message);
      }
    });
  }
  handle("source", () => {
    if (!raw) el("#skillSource").value = formSource();
    raw = true;
    show("source");
  });
  handle("form", async () => {
    if (raw && formSource() !== el("#skillSource").value) {
      const data = await exchange(ctx, "skills/validate", payload());
      const body = extractBody(data.source);
      extras = data.extras || {};
      originalSource = data.source;
      el("#keepExtras").hidden = false;
      el("#skillName").value = data.name;
      el("#skillTitle").value = data.title;
      el("#skillDescription").value = data.description;
      el("#skillBody").value = body;
      el("#skillInspect").checked = data.constraints.mode === "inspect";
      for (const field of all("[name=redact]"))
        field.checked = data.constraints.redact.includes(field.value);
      el("#skillReview").checked = data.constraints.review;
      el("#skillBundle").checked = data.constraints.bundle;
      formSnapshot = generated();
      refreshMode();
    }
    raw = false;
    show("form");
  });
  handle("files", () => show("files"));
  handle("preview", async () => {
    const data = await exchange(ctx, "skills/validate", payload());
    el("[data-pane=preview]").innerHTML =
      `<div class="ext-title"><h3>${E(data.title)}</h3><span class="ext-status">格式通过</span></div>
   <p>${E(data.description)}</p><div class="ext-actions">${constraints(ctx, data)}</div>
   <pre>${E(data.source)}</pre>${data.references.map((path) => `<details><summary>${E(path)}</summary><pre>${E(data.files[path])}</pre></details>`).join("")}`;
    show("preview");
  });
  on("cancel", close);
  handle("save", async () => {
    const values = payload();
    await exchange(ctx, "skills/validate", values);
    if (!view.isConnected) return;
    const result = await exchange(
      ctx,
      editing ? "skills/" + item.id : "skills",
      values,
      editing ? "PUT" : "POST",
    );
    close();
    ctx.toast("已保存 " + result.title + " · v" + result.version);
    await reload();
  });
  show(isRaw ? "source" : "form");
  el(isRaw ? "#skillSource" : "#skillTitle").focus({ preventScroll: true });
}
