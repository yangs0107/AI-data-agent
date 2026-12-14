import { reviewLabels, showReviews } from "../review/reviews.js";
import { showVocabulary } from "../rules/terms.js";
import { showCodes } from "../rules/code-rules.js";
import { showSkills } from "../extensions/skills.js";
import { showMcp } from "../extensions/mcp-manager.js";
import { showQuality } from "./quality.js";
import { showOperations } from "./operations.js";
import { showProjectRules } from "../rules/project-rules.js";

const names = {
  document: "文档",
  image: "图片",
  video: "视频",
  all: "全部类型",
};
const triggers = {
  manual: "手动运行",
  upload: "上传新文件时",
  once: "定时运行",
};
const states = {
  ready: "待处理",
  queued: "排队中",
  running: "执行中",
  done: "已完成",
  verified: "已核验",
  ...reviewLabels,
  needs_input: "待补充",
  failed: "失败",
  cancelled: "已停止",
  answered: "已答复",
  waiting_file: "等待文件",
};
const fmt = (t) =>
  new Date(t * 1000).toLocaleString("zh-CN", { hour12: false });
const attributes = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[
        c
      ],
  );
const E = attributes;
const options = (items, value) =>
  items
    .map(
      ([v, label]) =>
        "<option value='" +
        E(v) +
        "' " +
        (v === value ? "selected" : "") +
        ">" +
        E(label) +
        "</option>",
    )
    .join("");
const button = (label, action, cls = "linebtn") =>
  "<button type='button' class='" +
  cls +
  "' data-act='" +
  E(action) +
  "'>" +
  label +
  "</button>";
const tag = (v, on = true) =>
  "<span class='tag " + (on ? "ok" : "off") + "'>" + E(v) + "</span>";
const field = (title, control) =>
  "<label class='inputlabel'>" + title + control + "</label>";
const input = (key, v = "", more = "") =>
  "<input name='" + key + "' value='" + E(v) + "' " + more + ">";
const select = (key, list, v) =>
  "<select name='" + key + "'>" + options(list, v) + "</select>";
const tabs = (list, current, prefix, line = false) =>
  "<div class='" +
  (line ? "tabline" : "segmented") +
  "'>" +
  list
    .map(([v, t]) =>
      button(t, prefix + v, "switch " + (current === v ? "selected" : "")),
    )
    .join("") +
  "</div>";
const head = (title, sub, action = "") =>
  "<div class='portalhead'><div><h1>" +
  title +
  "</h1><p>" +
  sub +
  "</p></div>" +
  action +
  "</div>";
const empty = (t) => "<div class='emptyrow'>" + t + "</div>";
const hint = (t) => "<p class='caption'>" + t + "</p>";
const fileTabs = [
  ["space", "文件工作区"],
  ["review", "交付复核"],
  ["projects", "项目要求"],
  ["scenes", "数据脱敏场景管理"],
  ["admin", "管理"],
  ["ops", "运营"],
];
const capTabs = [
  ["knowledge", "知识库"],
  ["terms", "专有词库"],
  ["codes", "业务编码"],
  ["quality", "质量自检"],
  ["skills", "Skills"],
  ["mcp", "MCP 集成"],
];
let token = 0;
export async function showPortal(ctx) {
  const ticket = ++token,
    { page, host, request, go, modal, toast, icon, useFile, useScene, meta } =
      ctx;
  const [data, tasks, rules, scenes] =
    (page === "files" && ["review", "ops"].includes(ctx.tab)) ||
    (page === "rules" &&
      ["terms", "codes", "quality", "skills", "mcp"].includes(ctx.tab))
      ? []
      : await Promise.all(
          [
            "/api/portal",
            "/api/automations",
            "/api/knowledge",
            "/api/scenes",
          ].map((x) => request(x)),
        );
  if (ticket !== token || host.hidden) return;
  const live = () => ticket === token && !host.hidden;
  const redraw = () => {
    if (live()) return showPortal(ctx);
  };
  const write = (path, method, body) =>
    request(path, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  const actions = new Map();
  function bind(parent = host) {
    parent.querySelectorAll("[data-act]").forEach(
      (el) =>
        (el.onclick = async () => {
          const f = actions.get(el.dataset.act);
          if (!f) return;
          el.disabled = true;
          try {
            await f(el);
          } catch (err) {
            toast(err.message);
          } finally {
            el.disabled = false;
          }
        }),
    );
  }
  function act(id, fn) {
    actions.set(id, fn);
    return id;
  }
  function form(title, html, submit, confirm = "保存") {
    const body = modal(title);
    body.innerHTML =
      "<form class='profiles portalform'>" +
      html +
      "<button class='primarybtn'>" +
      confirm +
      "</button></form>";
    const f = body.querySelector("form");
    f.onsubmit = async (ev) => {
      ev.preventDefault();
      const submitter = f.querySelector("[type=submit],.primarybtn");
      submitter.disabled = true;
      try {
        await submit(Object.fromEntries(new FormData(f)), f);
        await redraw();
        document.querySelector("#dialog").close();
      } catch (e) {
        toast(e.message);
      } finally {
        submitter.disabled = false;
      }
    };
    return f;
  }
  if (page === "automations") {
    const configured = ctx.providers.filter((item) => item.configured);
    const available = (id) =>
      configured.some((item) => item.id === (id || ctx.meta.default_provider));
    const setup = act("setupModel", ctx.manageModels);
    const notice = !configured.length
      ? "<div class='offline-notice automation-notice'><span>创建、启用和运行任务需要已配置的模型。你仍可以查看已有任务与回执。</span>" +
        button("配置模型", setup, "linebtn") +
        "<a href='/workbench' target='_blank' rel='noopener'>离线文件工具 ↗</a></div>"
      : "";
    host.innerHTML =
      head(
        "自动化任务",
        "保存业务要求，在约定的时间点或上传文件时交给助手处理。",
        configured.length ? button("＋ 新建任务", "new", "primarybtn") : "",
      ) +
      notice +
      "<section class='sheet'><h2>我的任务</h2>" +
      tasks
        .map((t) => {
          const last = t.history[0],
            history = last
              ? last.turn && last.chat
                ? "<a href='#c/" +
                  E(last.chat) +
                  "'>" +
                  E(
                    last.review_state && last.review_state !== "direct"
                      ? reviewLabels[last.review_state]
                      : states[last.state] || last.state,
                  ) +
                  " · 查看回执</a>"
                : E(last.note || states[last.state] || last.state)
              : "尚未运行";
          const toggle = act("toggle" + t.id, async () => {
            await write("/api/automations/" + t.id + "/enabled", "PUT", {
              enabled: !t.enabled,
            });
            await redraw();
          });
          const run = act("run" + t.id, async () => {
            const launch = async (source) => {
              await request(
                "/api/automations/" +
                  t.id +
                  "/run" +
                  (source ? "?source=" + encodeURIComponent(source) : ""),
                { method: "POST" },
              );
              toast("已提交运行，可查看任务回执");
            };
            if (t.trigger === "upload") {
              const inputs = [
                ...scenes
                  .filter((s) => t.kind === "all" || s.id === t.kind)
                  .map((s) => ["sample:" + s.id, s.name + "（示例）"]),
                ...data.files
                  .filter((j) => t.kind === "all" || j.kind === t.kind)
                  .map((j) => [j.id, j.filename]),
              ];
              form(
                "运行自动化任务",
                field("本次输入文件", select("source", inputs, "")),
                (d) => launch(d.source),
                "运行任务",
              );
            } else {
              await launch();
              await redraw();
            }
          });
          const ready = available(t.provider);
          const profile = ctx.providers.find(
            (item) => item.id === (t.provider || ctx.meta.default_provider),
          );
          const status = ready
            ? ""
            : tag((profile?.label || "执行模型") + " 待配置", false);
          return (
            "<div class='taskrow'><span class='square purple'>" +
            icon("bolt") +
            "</span><div class='grow'><h3>" +
            E(t.name) +
            "</h3><div class='caption'>" +
            E(t.prompt) +
            " · " +
            triggers[t.trigger] +
            (t.trigger === "once" ? " · " + fmt(t.due) : "") +
            "</div><small>" +
            history +
            " · 已完成 " +
            t.completed +
            " 次</small></div>" +
            (t.fired
              ? tag("已触发", false)
              : tag(t.enabled ? "已启用" : "已暂停", t.enabled) +
                (t.enabled || ready
                  ? button(t.enabled ? "暂停" : "启用", toggle, "text-button")
                  : "")) +
            (ready
              ? button("▷ 运行", run)
              : status + (configured.length ? button("模型设置", setup) : "")) +
            "</div>"
          );
        })
        .join("") +
      "</section>";
    act("new", () => {
      const fileOpts = [
        ...scenes.map((s) => ["sample:" + s.id, s.name + "（示例）"]),
        ...data.files.map((j) => [j.id, j.filename]),
      ];
      const f = form(
        "新建自动化任务",
        field("任务名称", input("name", "", "required maxlength=80")) +
          field(
            "业务要求",
            "<textarea required name='prompt' maxlength='2000' placeholder='例如：按知识库生成外发版联系清单'></textarea>",
          ) +
          field(
            "触发方式",
            select("trigger", Object.entries(triggers), "manual"),
          ) +
          field(
            "匹配上传类型",
            select("kind", Object.entries(names), "document"),
          ) +
          field("运行文件", select("source", fileOpts, "sample:document")) +
          field(
            "运行时间（本机时间）",
            "<input type='datetime-local' name='due'>",
          ) +
          field(
            "执行模型",
            select(
              "provider",
              configured.map((p) => [p.id, p.label + " · " + p.model]),
              ctx.active,
            ),
          ),
        async (d) => {
          await write("/api/automations", "POST", {
            ...d,
            due: d.trigger === "once" ? new Date(d.due).getTime() / 1000 : null,
          });
        },
      );
      const adjust = () => {
        const t = f.elements.trigger.value;
        f.elements.kind.closest("label").hidden = t !== "upload";
        f.elements.source.closest("label").hidden = t === "upload";
        f.elements.due.closest("label").hidden = t !== "once";
        f.elements.due.required = t === "once";
      };
      f.elements.trigger.onchange = adjust;
      adjust();
    });
    const refreshTasks = async () => {
      if (!live()) return;
      if (!document.hidden && !document.querySelector("#dialog").open) {
        try {
          const latest = await request("/api/automations");
          if (live() && JSON.stringify(latest) !== JSON.stringify(tasks)) {
            await redraw();
            return;
          }
        } catch (error) {
          if (live()) toast(error.message);
        }
      }
      if (live()) setTimeout(refreshTasks, 2500);
    };
    setTimeout(refreshTasks, 2500);
  } else if (page === "files") {
    const tab = fileTabs.some((t) => t[0] === ctx.tab) ? ctx.tab : "space";
    fileTabs.forEach(([k]) => act("tab" + k, () => go("files/" + k)));
    act("upload", () => {
      const f = document.createElement("input");
      f.type = "file";
      f.multiple = true;
      f.onchange = async () => {
        const failed = [];
        for (const x of f.files) {
          try {
            const d = new FormData();
            d.append("file", x);
            await request("/api/jobs", { method: "POST", body: d });
          } catch (err) {
            failed.push(x.name + " · " + err.message);
          }
        }
        const saved = f.files.length - failed.length;
        toast(
          failed.length
            ? "入库 " +
                saved +
                " 份，失败 " +
                failed.length +
                " 份。 " +
                failed[0]
            : "文件已入库",
        );
        if (saved && live()) go("files/space");
      };
      f.click();
    });
    host.innerHTML =
      head(
        "Agent工作后台",
        "管理源文件、脱敏结果和执行回执。",
        button("↑ 上传文件", "upload", "primarybtn"),
      ) +
      tabs(fileTabs, tab, "tab") +
      "<div id='deskcontent'></div>";
    const dest = host.querySelector("#deskcontent");
    act("project", () =>
      form(
        "新增项目",
        field("项目名", input("name", "", "required maxlength=60")),
        (d) => write("/api/projects", "POST", d),
      ),
    );
    if (tab === "space") {
      act("chat", () => go("new"));
      dest.innerHTML =
        "<section class='collab'><div><h2>与脱敏助手协作</h2><p>选择附件，用一句话告诉助手要遮挡哪些信息。</p>" +
        button("进入聊天", "chat", "lightbtn") +
        "</div><div class='bannerart' aria-hidden='true'><i>" +
        icon("doc") +
        "</i><i>" +
        icon("check") +
        "</i></div></section><div class='metrics'>" +
        [
          ["folder", "源文件", data.files.length],
          ["proof", "脱敏结果", data.outputs.length],
          ["bolt", "已启用自动化", data.enabled_tasks],
        ]
          .map(
            ([ic, n, v]) =>
              "<div><span class='square " +
              ic +
              "'>" +
              icon(ic) +
              "</span><section><small>" +
              n +
              "</small><strong>" +
              v +
              "</strong></section></div>",
          )
          .join("") +
        "</div>" +
        "<section class='sheet'><div class='libhead'><h2>文件库</h2><a class='text-button' href='#files/review'>查看复核记录</a></div><div id='fileTabs'></div><div id='filters' class='filters'>" +
        field(
          "项目",
          select(
            "project",
            [["", "全部项目"], ...data.projects.map((p) => [p.id, p.name])],
            "",
          ),
        ) +
        field(
          "文件格式",
          select(
            "ext",
            [
              ["", "全部格式"],
              ...Array.from(
                new Set([
                  ...data.files.map((f) => f.ext),
                  ...data.outputs.map((o) => o.filename.split(".").pop()),
                ]),
              ).map((x) => [x, x.toUpperCase()]),
            ],
            "",
          ),
        ) +
        field("上传起始日期", input("from", "", "type=date")) +
        field("上传截止日期", input("until", "", "type=date")) +
        field(
          "排序",
          select(
            "sort",
            [
              ["new", "最新上传优先"],
              ["old", "最早上传优先"],
              ["name", "文件名"],
            ],
            "new",
          ),
        ) +
        button("重置筛选", "reset", "text-button") +
        "</div><div class='factions'>" +
        button("新增项目", "project") +
        button("批量归类", "assign") +
        button("带入聊天", "batchChat", "primarybtn") +
        "</div><div id='rows'></div></section>";
      let kind = "sources";
      const selected = new Set();
      function selection() {
        const chat = dest.querySelector("[data-act=batchChat]");
        chat.hidden = kind !== "sources";
        chat.textContent = selected.size
          ? "带入聊天（" + selected.size + "）"
          : "带入聊天";
        chat.disabled = selected.size === 0;
      }
      act("batchChat", () => {
        const chosen = new Map(data.files.map((f) => [f.id, f]));
        useFile(Array.from(selected, (id) => chosen.get(id)).filter(Boolean));
      });
      function rows() {
        selection();
        const values = Object.fromEntries(
          Array.from(dest.querySelectorAll("#filters [name]"), (e) => [
            e.name,
            e.value,
          ]),
        );
        const list = (kind === "sources" ? data.files : data.outputs)
          .filter(
            (j) =>
              (!values.project || j.project === values.project) &&
              (!values.ext ||
                (j.ext || j.filename.split(".").pop().toLowerCase()) ===
                  values.ext) &&
              (!values.from ||
                j.created >=
                  new Date(values.from + "T00:00:00").getTime() / 1000) &&
              (!values.until ||
                j.created <=
                  new Date(values.until + "T23:59:59.999").getTime() / 1000),
          )
          .sort((a, b) =>
            values.sort === "name"
              ? a.filename.localeCompare(b.filename)
              : values.sort === "old"
                ? a.created - b.created
                : b.created - a.created,
          );
        dest.querySelector("#fileTabs").innerHTML = tabs(
          [
            ["sources", "源文件"],
            ["outputs", "脱敏结果"],
          ],
          kind,
          "list",
          true,
        );
        const content = dest.querySelector("#rows");
        content.innerHTML = list.length
          ? "<div class='table-scroll'><table><thead><tr><th>选择</th><th>文件名称</th><th>项目</th><th>状态</th><th>时间</th><th>操作</th></tr></thead><tbody>" +
            list
              .map((j) => {
                const id = j.source_id || j.job || j.id;
                const action =
                  kind === "sources"
                    ? button(
                        "去聊天",
                        act("reuse" + id, () => useFile(j)),
                        "text-button",
                      )
                    : j.url &&
                        (!j.state ||
                          ["verified", "direct", "approved"].includes(j.state))
                      ? "<a href='" + E(j.url) + "'>下载</a>"
                      : "<a href='#files/review'>查看复核</a>";
                return (
                  "<tr><td><input type='checkbox' data-file='" +
                  id +
                  "' aria-label='选择 " +
                  E(j.filename) +
                  "' " +
                  (selected.has(id) ? "checked" : "") +
                  "></td><td>" +
                  E(j.filename) +
                  "</td><td>" +
                  E(j.project_name || "未归类") +
                  "</td><td>" +
                  (states[j.state] || "已核验") +
                  "</td><td>" +
                  fmt(j.created) +
                  "</td><td>" +
                  action +
                  "</td></tr>"
                );
              })
              .join("") +
            "</tbody></table></div>"
          : empty("没有符合条件的文件");
        content.querySelectorAll("[data-file]").forEach(
          (e) =>
            (e.onchange = () => {
              if (e.checked) selected.add(e.dataset.file);
              else selected.delete(e.dataset.file);
              selection();
              for (const copy of content.querySelectorAll("[data-file]")) {
                if (copy.dataset.file === e.dataset.file)
                  copy.checked = e.checked;
              }
            }),
        );
        bind(dest);
      }
      ["sources", "outputs"].forEach((k) =>
        act("list" + k, () => {
          kind = k;
          selected.clear();
          rows();
        }),
      );
      dest.querySelectorAll("#filters [name]").forEach(
        (e) =>
          (e.onchange = () => {
            selected.clear();
            rows();
          }),
      );
      act("reset", () => {
        dest
          .querySelectorAll("#filters [name]")
          .forEach((e) => (e.value = e.name === "sort" ? "new" : ""));
        selected.clear();
        rows();
      });
      act("assign", () => {
        if (!selected.size) return toast("请先选择文件");
        form(
          "批量归类",
          field(
            "目标项目",
            select(
              "project",
              [["", "未归类"], ...data.projects.map((p) => [p.id, p.name])],
              "",
            ),
          ),
          (d) =>
            write("/api/projects/assign", "POST", { ...d, ids: [...selected] }),
        );
      });
      rows();
    } else if (tab === "projects") {
      showProjectRules(dest, data, ctx, { act, form, write, live, button });
    } else if (tab === "review") {
      bind();
      await showReviews(dest, ctx, write, live);
      return;
    } else if (tab === "scenes") {
      dest.innerHTML =
        "<section class='sheet'><h2>可用场景</h2><div class='rulegrid'>" +
        scenes
          .map(
            (s) =>
              "<article class='rulecard'><small>" +
              E(s.formats) +
              "</small><h3>" +
              E(s.name) +
              "</h3><p>" +
              E(s.description) +
              "</p>" +
              (s.enabled
                ? button(
                    "试用示例",
                    act("sample" + s.id, () => useScene(s)),
                  )
                : tag("已暂停", false)) +
              button(
                s.enabled ? "暂停新任务" : "启用场景",
                act("scene" + s.id, async () => {
                  await write("/api/scenes/" + s.id, "PUT", {
                    enabled: !s.enabled,
                  });
                  await redraw();
                }),
                "text-button",
              ) +
              "</article>",
          )
          .join("") +
        "</div></section>";
    } else if (tab === "admin") {
      act("models", ctx.manageModels);
      dest.innerHTML =
        "<section class='sheet'><h2>可用模型</h2>" +
        ctx.providers
          .map(
            (p) =>
              "<div class='taskrow'><div class='grow'><h3>" +
              E(p.label) +
              "</h3><small>" +
              E(p.model) +
              " · " +
              E(p.protocol) +
              "</small></div>" +
              tag(p.configured ? "已配置" : "待配置", p.configured) +
              "</div>",
          )
          .join("") +
        button("管理模型接入", "models") +
        "</section>";
    } else {
      bind();
      await showOperations(dest, ctx, live);
      return;
    }
  } else {
    const tab = capTabs.some((t) => t[0] === ctx.tab) ? ctx.tab : "knowledge";
    capTabs.forEach(([k]) => act("cap" + k, () => go("rules/" + k)));
    host.innerHTML =
      head("Agent 能力中心", "维护 Agent 的合规依据、处理方法和工具连接。") +
      tabs(capTabs, tab, "cap", true) +
      "<div id='caps'></div>";
    const dest = host.querySelector("#caps");
    if (tab === "knowledge") {
      function edit(r) {
        const isVision = r?.target.startsWith("visual:");
        const methods = isVision
          ? [["cover", "区域遮挡并复核"]]
          : Object.entries(meta.methods);
        const fields = [...Object.entries(meta.fields), ["custom", "自定义列"]];
        if (isVision) fields.push([r.target, r.name]);
        const target = r?.target?.startsWith("field:")
          ? "custom"
          : r?.target || "custom";
        const f = form(
          r ? "编辑规则" : "新增规则",
          field("规则名称", input("name", r?.name, "required maxlength=80")) +
            field("适用字段", select("target", fields, target)) +
            field(
              "自定义列名",
              input(
                "column",
                r?.target?.startsWith("field:") ? r.target.slice(6) : "",
                "maxlength=80",
              ),
            ) +
            field(
              "处理方式",
              select("method", methods, r?.method || "redact"),
            ) +
            field(
              "规则说明",
              "<textarea name='description' maxlength='300'>" +
                E(r?.description || "") +
                "</textarea>",
            ),
          (d) =>
            write(
              "/api/knowledge" + (r ? "/" + r.id : ""),
              r ? "PUT" : "POST",
              {
                name: d.name,
                target: r
                  ? r.target
                  : d.target === "custom"
                    ? d.column
                    : d.target,
                method: d.method,
                description: d.description,
                enabled: r ? !!r.enabled : true,
                version: r?.version || 0,
              },
            ),
        );
        f.elements.target.disabled = !!r;
        f.elements.column.readOnly = !!r;
        const sync = () => {
          const t = f.elements.target.value;
          f.elements.column.closest("label").hidden = t !== "custom";
          f.elements.column.required = t === "custom";
          const allow = isVision
            ? ["cover"]
            : meta.options[t === "custom" ? "unknown" : t];
          const keep = f.elements.method.value;
          f.elements.method.innerHTML = options(
            methods.filter(([v]) => allow.includes(v)),
            keep,
          );
        };
        f.elements.target.onchange = sync;
        f.elements.method.onchange = () => {
          f.elements.description.value = "";
        };
        sync();
      }
      act("addRule", () => edit(null));
      dest.innerHTML =
        "<section class='sheet'><div class='libhead'><h2>合规规则</h2>" +
        button("＋ 新增规则", "addRule", "primarybtn") +
        "</div>" +
        hint("助手执行前读取启用的规则，交付前逐项检查。修改应用到新任务。") +
        hint(
          "一致代号按字段和原始值匹配，限同一项目，未归类时限当前对话或单独源文件。PDF 与图像仍使用区域遮挡。",
        ) +
        "<div class='rulegrid'>" +
        rules
          .map(
            (r) =>
              "<article class='rulecard'><div class='libhead'><small class='media-tag'>" +
              (r.target.startsWith("visual:") ? "图片 / 视频" : "文档") +
              "</small><small class='version'>" +
              (r.enabled ? "已启用" : "已停用") +
              " · v" +
              r.version +
              "</small></div><h3>" +
              E(r.name) +
              "</h3><p>" +
              E(r.description) +
              "</p><footer>" +
              button(
                "编辑",
                act("edit" + r.id, () => edit(r)),
                "text-button",
              ) +
              button(
                r.enabled ? "停用" : "启用",
                act("switch" + r.id, async () => {
                  await write("/api/knowledge/" + r.id, "PUT", {
                    ...r,
                    enabled: !r.enabled,
                  });
                  await redraw();
                }),
                "text-button",
              ) +
              "</footer></article>",
          )
          .join("") +
        "</div></section>";
    } else if (tab === "terms") {
      await showVocabulary(dest, ctx, write, live);
    } else if (tab === "codes") {
      await showCodes(dest, ctx, live);
    } else if (tab === "quality") {
      await showQuality(dest, ctx, live);
    } else if (tab === "skills") {
      bind();
      await showSkills(dest, ctx, live, await request("/api/scenes"));
      return;
    } else {
      bind();
      await showMcp(dest, ctx, live);
      return;
    }
  }
  bind();
}
