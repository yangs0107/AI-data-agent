import { directoryPackage } from "./skill-import.js";
import {
  button,
  confirmRemoval,
  constraints,
  controls,
  drawActivity,
  exchange,
  filterCards,
  modeOptions,
  modes,
  panel,
  stamp,
} from "./common.js";
import { editSkill, presets } from "./skill-editor.js";

function inspect(ctx, initial, reload) {
  const { view, el, on, close } = panel(ctx, initial.title, "skill-detail");
  let data = initial;
  const E = ctx.esc;
  function render() {
    const root = "/api/skills/" + data.id + "/export?revision=" + data.revision;
    const builtin = data.mode === "builtin";
    view.innerHTML = `<div class="ext-title"><code>$${E(data.name)}</code>
    ${builtin ? '<span class="ext-badge">内置 · v1</span>' : `<label>查看版本 <select id="skillVersions">${data.versions.map((v) => `<option value="${v.version}" ${v.version === data.revision ? "selected" : ""}>v${v.version} · ${stamp(v.created)}</option>`).join("")}</select></label>`}</div>
    <p>${E(data.description)}</p><div class="ext-actions">${constraints(ctx, data)}</div>
    <pre class="ext-code">${E(data.source)}</pre>
    ${data.references.map((path) => `<details><summary>${E(path)}</summary><pre>${E(data.files[path])}</pre></details>`).join("")}
    <div class="ext-footer"><a class="ext-btn" href="${root}&format=md" download>下载 SKILL.md</a>
      <a class="ext-btn" href="${root}" download>导出 ZIP</a>${button("copy", "复制为新 Skill", builtin ? "primary" : "")}
      ${builtin ? "" : button("edit", data.version === data.revision ? "编辑 Skill" : "恢复此版本", "primary")}</div>`;
    on("copy", () => editSkill(ctx, reload, data, true));
    on("edit", () => editSkill(ctx, reload, data));
    const versions = el("#skillVersions");
    if (versions)
      versions.onchange = async () => {
        versions.disabled = true;
        try {
          const result = await ctx.request(
            "/api/skills/" + data.id + "?revision=" + versions.value,
          );
          if (!view.isConnected) return;
          if (result.version !== initial.version) {
            close();
            await reload();
            throw Error("Skill 已有新版本，请重新选择。");
          }
          data = result;
          render();
        } catch (err) {
          ctx.toast(err.message);
          versions.disabled = false;
        }
      };
  }
  render();
}

export async function showSkills(dest, ctx, live, scenes) {
  const { esc: E, icon } = ctx;
  const { on, el, all } = controls(dest, ctx);
  const reload = async () => {
    if (!live() || !dest.isConnected) return;
    const data = await ctx.request("/api/extensions");
    if (!live() || !dest.isConnected) return;
    const skills = [...data.skills, ...data.builtins];
    const card = (item, i) => {
      const builtin = item.mode === "builtin";
      const kind = builtin ? item.name.split("-")[0] : "skill";
      return `<article class="ext-card" data-skill="${E(item.name)}">
    <div class="ext-title"><span class="ext-symbol ${kind}">${icon(kind === "document" ? "doc" : kind)}</span>
      <div class="ext-grow"><h3>${E(item.title)}</h3><code>${builtin ? "" : "$"}${E(item.name)}</code></div>
      <span class="ext-badge">v${item.version}</span></div>
    <p>${E(item.description)}</p>
    <div class="ext-actions">${constraints(ctx, item)}</div>
    <div class="ext-card-bottom"><div class="ext-actions">
    ${builtin ? '<span class="ext-badge">随文件类型加载</span>' : `<select data-skill-mode="${i}" aria-label="${E(item.title)} 调用方式">${modeOptions(item.mode)}</select>`}
    ${button("view" + i, "查看与导出", "light")}
    ${builtin ? "" : button("edit" + i, "编辑", "light") + button("del" + i, "删除", "light")}
    </div>
    <div class="ext-actions">
    ${builtin ? button("copy" + i, "复制到我的 Skills") : ""}
    ${item.mode !== "off" ? button("use" + i, builtin ? "带入聊天" : "在聊天中使用", "soft") : ""}</div></div></article>`;
    };
    dest.innerHTML = `<div class="ext-area">
   <section class="ext-intro"><div><h2>Skills</h2>
    <p>把常用处理方法写成指令，按需附上参考资料。可在聊天中选择，或在消息开头输入 <code>$</code> 选用。</p></div>
    <div class="ext-actions">${button("folder", "导入目录")}${button("import", icon("upload") + "导入文件")}${button("new", icon("plus") + "新建 Skill", "primary")}
    <input type="file" id="importSkill" accept=".md,.zip" hidden><input type="file" id="importSkillFolder" webkitdirectory multiple hidden></div></section>
   <div class="ext-title"><h3>我的 Skills <span>${data.skills.length}</span></h3>
   <input class="ext-search" type="search" aria-label="搜索 Skills" placeholder="搜索名称、标识或场景"></div>
   ${
     data.skills.length
       ? `<div class="ext-grid">${data.skills.map(card).join("")}</div>`
       : `<section class="ext-onboard"><span class="ext-symbol">${icon("skill")}</span><div class="ext-grow">
   <h3>从一份模板开始</h3><p>保存前可以修改步骤和强制条件，也可导入自己的 SKILL.md 或 ZIP 技能包。</p>
   <div class="ext-actions">${button("vendor", "供应商交付核对 ↗")}${button("audit", "仅检查风险 ↗")}</div></div></section>`
   }
   <div class="ext-title"><h3>内置 Skills <span>${data.builtins.length}</span></h3>
   ${data.skills.length ? button("vendor", "从交付模板新建", "light") + button("audit", "从检查模板新建", "light") : ""}</div>
   <div class="ext-grid builtins">${data.builtins.map((item, i) => card(item, i + data.skills.length)).join("")}</div>
   <p data-empty hidden>没有匹配的 Skill，请换个关键词。</p>
   <details class="ext-help"><summary>指令、强制条件和调用方式有什么区别？</summary>
    <p>指令告诉模型如何完成任务。勾选的文档遮挡、复核和齐套条件由工作台执行，不能借助指令取消已有要求。仅检查会锁定只读操作。</p>
    <p>手动选择只在指定的任务中加载。允许自动匹配会把标识和简介加入候选，由模型决定是否调用。停用后不能选择或加载。此处支持文本资料，不执行脚本。</p></details>
    ${drawActivity(ctx, "skill", data.activity)}</div>`;
    filterCards(dest, "[data-skill]");
    on("new", () => editSkill(ctx, reload));
    for (const [name, preset] of Object.entries(presets))
      on(name, () => editSkill(ctx, reload, preset));
    on("folder", () => el("#importSkillFolder").click());
    const folder = el("#importSkillFolder");
    if (!("webkitdirectory" in folder)) el("[data-ext=folder]").hidden = true;
    folder.onchange = async () => {
      if (!folder.files.length) return;
      try {
        const result = await directoryPackage(ctx, folder.files);
        if (!live() || !dest.isConnected) return;
        editSkill(ctx, reload, result);
        ctx.toast("已读取目录，请确认内容后再保存。");
      } catch (err) {
        ctx.toast(err.message);
      } finally {
        folder.value = "";
      }
    };
    on("import", () => el("#importSkill").click());
    el("#importSkill").onchange = async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      e.target.value = "";
      try {
        if (file.size > 512 * 1024) throw Error("导入文件不能超过 512 KiB。");
        const body = new FormData();
        body.append("file", file);
        const result = await ctx.request("/api/skills/import", {
          method: "POST",
          body,
        });
        if (!live() || !dest.isConnected) return;
        editSkill(ctx, reload, result);
        ctx.toast("已解析文件，请检查指令与资料后保存。");
      } catch (err) {
        ctx.toast(err.message);
      }
    };
    for (const select of all("[data-skill-mode]")) {
      const item = skills[Number(select.dataset.skillMode)];
      select.onchange = async () => {
        select.disabled = true;
        try {
          await exchange(
            ctx,
            "skills/" + item.id + "/mode",
            { mode: select.value, version: item.version },
            "PUT",
          );
          ctx.toast(item.title + " · " + modes[select.value]);
          await reload();
        } catch (err) {
          ctx.toast(err.message);
          select.value = item.mode;
          select.disabled = false;
        }
      };
    }
    skills.forEach((item, i) => {
      const base = "skills/" + item.id;
      const load = async (callback) => {
        const detail = await ctx.request("/api/" + base);
        if (live() && dest.isConnected) callback(detail);
      };
      on("view" + i, () => load((detail) => inspect(ctx, detail, reload)));
      on("edit" + i, () => load((detail) => editSkill(ctx, reload, detail)));
      on("copy" + i, () =>
        load((detail) => editSkill(ctx, reload, detail, true)),
      );
      on("del" + i, () =>
        confirmRemoval(
          ctx,
          item.title,
          "所有已保存的版本及资料将一并删除。",
          async () => {
            await exchange(
              ctx,
              base + "?version=" + item.version,
              undefined,
              "DELETE",
            );
            await reload();
          },
        ),
      );
      on("use" + i, () => {
        if (item.mode === "builtin") {
          const scene = scenes.find((s) => s.id === item.name.split("-")[0]);
          if (!scene) throw Error("没有对应的示例文件。");
          ctx.useScene(scene);
        } else ctx.useExtension({ skill: item });
      });
    });
  };
  await reload();
}
