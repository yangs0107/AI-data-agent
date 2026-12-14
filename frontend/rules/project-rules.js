export function showProjectRules(container, data, ctx, helpers) {
  const { esc, meta, request, toast } = ctx;
  const { act, form, write, live, button } = helpers;
  const counts = new Map();
  data.files.forEach((f) =>
    counts.set(f.project, (counts.get(f.project) || 0) + 1),
  );
  const when = (t) =>
    new Date(t * 1000).toLocaleString("zh-CN", { hour12: false });
  const list = (v) => v.redact.map((k) => meta.fields[k] || k).join("、");
  const badge = (v) =>
    v?.require_review
      ? "<span class='project-strict'>须人工复核</span>"
      : "<span class='project-inherit'>沿用全局复核</span>";
  async function edit(id) {
    const path = "/api/projects/" + encodeURIComponent(id) + "/requirements";
    const detail = await request(path);
    if (!live()) return;
    const current = detail.current;
    const labels = Object.entries(meta.fields)
      .map(
        ([k, name]) =>
          "<label><input type='checkbox' name='force' value='" +
          esc(k) +
          "' " +
          (current.redact.includes(k) ? "checked" : "") +
          ">" +
          esc(name) +
          "</label>",
      )
      .join("");
    const history = detail.history
      .map(
        (v) =>
          "<div><span>v" +
          v.version +
          " · " +
          esc(when(v.created)) +
          "</span>" +
          badge(v) +
          "<small>" +
          esc(list(v) || "沿用原字段规则") +
          "</small></div>",
      )
      .join("");
    form(
      "项目要求 · " + detail.name,
      "<div class='project-edit'><p class='caption'>保存后适用于本项目的下一次生成，历史交付和已提交的复核记录保持不变。</p>" +
        "<fieldset><legend>文档中必须全遮的字段</legend><p>由知识库识别字段。用户或模型均不能为这些字段改用保留部分内容的方式。</p>" +
        "<div class='project-fields'>" +
        labels +
        "</div></fieldset>" +
        "<div class='project-review'><label><input type='checkbox' name='require_review' " +
        (current.require_review ? "checked" : "") +
        ">本项目所有新副本都须人工复核</label>" +
        "<p>适用于文档、图片和视频。未勾选时沿用全局设置。</p></div>" +
        (history
          ? "<details class='project-history'><summary>查看变更记录 · 最近 " +
            detail.history.length +
            " 版</summary>" +
            history +
            "</details>"
          : "") +
        "</div>",
      async (_, f) => {
        const body = new FormData(f);
        await write(path, "PUT", {
          require_review: body.has("require_review"),
          redact: body.getAll("force"),
          version: current.version,
        });
        toast("已保存项目要求");
      },
      "保存要求",
    );
  }
  const projects = data.projects.map((p) => {
    const r = data.project_requirements?.[p.id] || { version: 0, redact: [] };
    return (
      "<article class='project-card' data-project-id='" +
      esc(p.id) +
      "'>" +
      "<div><h3>" +
      esc(p.name) +
      "</h3><small>" +
      (counts.get(p.id) || 0) +
      " 份源文件 · " +
      (r.version ? "要求 v" + r.version : "沿用工作区规则") +
      "</small></div>" +
      "<div class='project-field-list'><small>文档必须全遮</small><p>" +
      esc(list(r) || "未额外指定") +
      "</p></div>" +
      badge(r) +
      button(
        "编辑要求",
        act("edit-" + p.id, () => edit(p.id)),
      ) +
      "</article>"
    );
  });
  container.innerHTML =
    "<section class='sheet project-settings'><div class='libhead'><h2>项目要求</h2>" +
    button("新增项目", "project", "primarybtn") +
    "</div>" +
    "<p class='caption'>给不同项目设置额外的遮挡和复核要求。在文件工作区批量归类，聊天和离线执行都将遵守对应要求。</p>" +
    (projects.length
      ? projects.join("")
      : "<div class='emptyrow'>还没有项目。新建项目后，可以选择需要全遮的字段。</div>") +
    "</section>";
}
