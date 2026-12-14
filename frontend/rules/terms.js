// The operator sees the original forms only when explicitly editing a group.
export async function showVocabulary(dest, ctx, write, live) {
  const { request, esc: E, toast, modal } = ctx;
  const data = await request("/api/terms");
  if (!live()) return;
  const find = (q) => dest.querySelector(q);
  const optionList = (items) =>
    Object.entries(items)
      .map(
        ([key, name]) =>
          '<option value="' + E(key) + '">' + E(name) + "</option>",
      )
      .join("");
  dest.innerHTML =
    '<div class="term-layout"><section class="sheet term-main">' +
    '<div class="libhead"><h2>专有词库</h2><button type="button" id="addTerm" class="primarybtn">＋ 新建词组</button></div>' +
    '<p class="caption">把同一对象的全称、简称或英文名放在一组。新建文件任务时保存当时的词库版本。</p>' +
    '<div class="term-filters"><select id="termCategory" aria-label="按类别筛选"><option value="">全部类别</option>' +
    optionList(data.categories) +
    "</select>" +
    '<input id="termQuery" type="search" autocomplete="off" placeholder="按原词或代号检索" aria-label="检索专有词">' +
    '<button type="button" class="linebtn" id="findTerms">查找</button></div>' +
    '<div id="termRows"></div></section>' +
    '<section class="sheet term-try"><h2>本地试算</h2><p class="caption">试算使用已启用的词组和默认规则，不会建立任务或请求模型。</p>' +
    '<form id="tryTerms"><label>测试文本<textarea name="text" required rows="5" maxlength="16000" placeholder="输入一段包含专有词的示例文字"></textarea></label>' +
    '<button type="submit" class="linebtn">查看替换效果</button></form>' +
    '<div aria-live="polite" id="termResult" hidden><small></small><pre></pre></div>' +
    '<p class="term-note">原词保存在本机工作区。可编辑文本支持一致代号，PDF、图片和视频中的命中区域会被遮挡。</p></section></div>';
  let matches = null;
  const category = find("#termCategory");
  const query = find("#termQuery");
  const rows = find("#termRows");
  function render() {
    const items = data.items.filter(
      (r) =>
        (!category.value || category.value === r.category) &&
        (!matches || matches.includes(r.id)),
    );
    rows.innerHTML =
      items
        .map((r) => {
          const label = data.categories[r.category];
          return (
            '<article class="term-row" data-term="' +
            E(r.id) +
            '"><div class="term-content"><div><strong>' +
            E(label) +
            " · " +
            E(r.token) +
            "</strong>" +
            '<span class="tag ' +
            (r.enabled ? "ok" : "off") +
            '">' +
            (r.enabled ? "已启用" : "已停用") +
            " · v" +
            r.version +
            "</span></div>" +
            "<p>" +
            r.count +
            " 种写法　→　" +
            (r.method === "alias"
              ? "〔" + E(label) + "·" + E(r.token) + "〕"
              : "全部遮挡 ***") +
            "</p></div>" +
            '<div class="term-links"><button type="button" class="text-button" data-term-edit>查看与编辑</button>' +
            '<button type="button" class="text-button" data-term-toggle>' +
            (r.enabled ? "停用" : "启用") +
            "</button></div></article>"
          );
        })
        .join("") ||
      '<div class="emptyrow">' +
        (data.items.length
          ? "没有符合条件的词组"
          : "还没有专有词。可从项目代号、机构名称或人员别名开始。") +
        "</div>";
  }
  async function refresh() {
    const updated = await request("/api/terms");
    if (!live()) return;
    data.items = updated.items;
    query.value = "";
    matches = null;
    category.value = "";
    find("#termResult").hidden = true;
    render();
  }
  async function edit(item) {
    const current = item ? await request("/api/terms/" + item.id) : null;
    if (!live()) return;
    const body = modal(item ? "编辑词组" : "新建词组");
    body.innerHTML =
      '<form class="profiles portalform" id="termEditor">' +
      '<label>类别<select name="category">' +
      optionList(data.categories) +
      "</select></label>" +
      '<label>原词与其他写法<textarea rows="6" required autocomplete="off" name="forms" maxlength="3630" placeholder="每行一种写法，例如&#10;示例研发中心&#10;示研中心"></textarea></label>' +
      '<p class="caption">每组最多 30 种写法，每项 2 至 120 字符。英文忽略大小写，较长写法优先。</p>' +
      '<label>替换方式<select name="method"><option value="redact">全部遮挡（***）</option><option value="alias">同组使用同一代号</option></select></label>' +
      '<small role="alert" class="term-error"></small><button type="submit" class="primarybtn">保存词组</button></form>';
    const form = body.querySelector("form");
    if (current) {
      form.elements.category.value = current.category;
      form.elements.forms.value = current.forms.join("\n");
      form.elements.method.value = current.method;
    }
    form.elements.forms.focus();
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const submit = form.querySelector("button");
      const error = form.querySelector(".term-error");
      const payload = Object.fromEntries(new FormData(form));
      payload.forms = payload.forms
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (!payload.forms.length || payload.forms.length > 30) {
        error.textContent = "请填写 1 至 30 种写法。";
        return;
      }
      payload.version = current?.version || 0;
      payload.enabled = current?.enabled ?? true;
      submit.disabled = true;
      try {
        await write(
          "/api/terms" + (current ? "/" + item.id : ""),
          current ? "PUT" : "POST",
          payload,
        );
        form.closest("dialog")?.close();
        toast("已保存，新任务将使用更新后的词库。");
        await refresh();
      } catch (err) {
        error.textContent = err.message;
        submit.disabled = false;
      }
    };
  }
  rows.onclick = async (e) => {
    const button = e.target.closest("button");
    if (!button) return;
    const item = data.items.find(
      (r) => r.id === button.closest("[data-term]").dataset.term,
    );
    if (!item) return;
    button.disabled = true;
    try {
      if (button.hasAttribute("data-term-edit")) await edit(item);
      else {
        await write("/api/terms/" + item.id + "/enabled", "PUT", {
          version: item.version,
          enabled: !item.enabled,
        });
        await refresh();
      }
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  };
  find("#addTerm").onclick = () => edit(null).catch((e) => toast(e.message));
  category.onchange = render;
  query.oninput = () => {
    if (!query.value.trim()) {
      matches = null;
      render();
    }
  };
  find("#findTerms").onclick = async () => {
    const term = query.value.trim();
    try {
      const results = term
        ? (await write("/api/terms/search", "POST", { text: term })).ids
        : null;
      if (live() && query.value.trim() === term) {
        matches = results;
        render();
      }
    } catch (e) {
      toast(e.message);
    }
  };
  query.onkeydown = (e) => {
    if (e.key === "Enter" && !e.isComposing) find("#findTerms").click();
  };
  const trial = find("#tryTerms");
  trial.onsubmit = async (ev) => {
    ev.preventDefault();
    const submit = trial.querySelector("button");
    submit.disabled = true;
    try {
      const result = await write("/api/terms/try", "POST", {
        text: trial.elements.text.value,
      });
      if (!live()) return;
      const report = find("#termResult");
      report.hidden = false;
      report.querySelector("small").textContent =
        Object.entries(result.counts)
          .map(([k, v]) => k + " " + v + " 处")
          .join(" · ") || "未命中已启用的专有词";
      report.querySelector("pre").textContent = result.output;
    } catch (e) {
      toast(e.message);
    } finally {
      submit.disabled = false;
    }
  };
  render();
}
