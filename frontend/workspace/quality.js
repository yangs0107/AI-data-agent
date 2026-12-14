const labels = {
  queued: "排队中",
  running: "运行中",
  cancelled: "已停止",
  issues: "需核查",
  failed: "未完成",
  done: "全部通过",
};
const total = (mode) => Object.values(mode.groups).reduce((a, b) => a + b, 0);
const when = (seconds) =>
  new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
const active = (item) => item && ["queued", "running"].includes(item.state);
const url = "/api/quality/runs";
const elapsed = (seconds) =>
  seconds < 60
    ? Math.max(0, seconds).toFixed(1) + " 秒"
    : Math.floor(seconds / 60) + " 分 " + Math.round(seconds % 60) + " 秒";

export async function showQuality(dest, ctx, live) {
  const { request, esc: E, toast, modal, icon } = ctx;
  let selected = location.hash.split("/")[2] || "";
  let timer = null,
    ticket = 0,
    data,
    running = null,
    busy = false;
  const find = (q) => dest.querySelector(q);
  dest.innerHTML =
    "<section class='sheet quality-intro'><div class='quality-launch'><div><h2>合成资料自检</h2><p>在临时工作区用可控的模型回复测试 Agent 决策与工具调用，再用合成文件核对实际输出。自检不读取业务文件，不连接外部服务。</p></div>" +
    "<div class='quality-btns'><button type='button' class='primarybtn' data-check-mode='quick'>快速自检</button>" +
    "<button type='button' class='linebtn' data-check-mode='full'>完整自检</button></div></div>" +
    "<div id='qualityPlan' class='quality-desc'></div><div id='qualityProgress' hidden aria-live='polite'></div></section>" +
    "<section id='qualityResults' class='sheet'><div class='libhead'><h2>检查记录</h2><div class='quality-header'><select id='qualityPick' aria-label='选择自检记录'></select><button type='button' id='qualityRefresh' class='text-button'>刷新</button></div></div>" +
    "<div id='qualityOutput' aria-live='polite'></div></section>";
  const pick = find("#qualityPick");
  const path = (id) => url + "/" + encodeURIComponent(id);
  const remember = (id) => {
    selected = id;
    window.history.replaceState(
      null,
      "",
      "#rules/quality/" + encodeURIComponent(id),
    );
  };
  const setEnabled = () => {
    dest
      .querySelectorAll("[data-check-mode]")
      .forEach((b) => (b.disabled = busy || Boolean(running)));
    const cancel = find("#qualityCancel");
    if (cancel) cancel.disabled = busy;
  };
  function details(r) {
    const body = modal(
      "逐项检查 · " +
        (r.id === "release" ? "开发机发行前验收" : data.modes[r.mode].name),
    );
    body.innerHTML =
      "<div class='quality-header'><select aria-label='筛选自检分组'><option value=''>全部分组</option>" +
      Object.keys(r.groups)
        .map(
          (k) =>
            "<option value='" + E(k) + "'>" + E(data.labels[k]) + "</option>",
        )
        .join("") +
      "</select><label><input type='checkbox'>仅看未通过</label></div><div class='quality-cases'></div>";
    const filter = body.querySelector("select"),
      failures = body.querySelector("input");
    failures.checked = r.passed !== r.total;
    const render = () => {
      const rows = r.rows.filter(
        (c) =>
          (!filter.value || c.group === filter.value) &&
          (!failures.checked || !c.passed),
      );
      body.querySelector(".quality-cases").innerHTML = rows.length
        ? rows
            .map(
              (c) =>
                "<div><section><strong>" +
                E(c.name) +
                "</strong><small>" +
                E(data.labels[c.group]) +
                (c.note ? " · " + E(c.note) : "") +
                "</small></section><span>" +
                E(c.ms) +
                " ms</span><span class='tag " +
                (c.passed ? "ok" : "off") +
                "'>" +
                (c.passed ? "通过" : "需核查") +
                "</span></div>",
            )
            .join("")
        : "<div class='emptyrow'>当前条件下没有匹配的样例。</div>";
    };
    filter.onchange = failures.onchange = render;
    render();
  }
  function metrics(r) {
    if (!r.metrics)
      return "<p class='caption'>这份历史记录未测量漏遮和误遮。可重新运行自检。</p>";
    return (
      "<section aria-label='脱敏质量指标'><h3>合成样本的脱敏质量</h3>" +
      Object.values(r.metrics)
        .map((m) => {
          const result =
            m.value == null
              ? "未测量 · " + E(m.reason)
              : "<strong>" +
                (100 * m.value).toFixed(2) +
                "%</strong>（" +
                E(m.numerator) +
                " / " +
                E(m.denominator) +
                "）";
          return "<p>" + E(m.label) + "　" + result + "</p>";
        })
        .join("") +
      "<p class='caption'>漏遮率和召回率按应遮项中完整原值残留和消失的比例计算，部分遮挡是否符合规则另核对预期全文。误遮率和保留率按应保留片段中发生变化和保持原样的比例计算。视频按预标目标未完全遮挡的帧数占目标出现帧数的比例计算。</p></section>"
    );
  }
  function showReport(r) {
    const output = find("#qualityOutput");
    const release = r.id === "release";
    if (!r.groups) {
      output.innerHTML =
        "<div class='quality-incomplete'>" +
        E(r.problem || "检查进行中，完成后这里会列出各项结果。") +
        "</div>";
      return;
    }
    output.innerHTML =
      "<div class='quality-overview'><div><div class='quality-origin'>" +
      (release ? "开发机发行前验收" : "本机 · " + E(data.modes[r.mode].name)) +
      "</div>" +
      "<strong>" +
      r.passed +
      " <span>/ " +
      r.total +
      " 项通过</span></strong></div>" +
      "<div><span class='tag " +
      (r.passed === r.total ? "ok" : "off") +
      "'>" +
      E(labels[r.state]) +
      "</span>" +
      "<p>" +
      E(when(r.created)) +
      " · " +
      elapsed(r.finished - r.created) +
      "</p>" +
      "<small>" +
      (r.build === data.build ? "当前引擎" : "其他引擎版本") +
      " · " +
      E(r.build.slice(0, 12)) +
      "</small></div></div>" +
      "<div class='quality-groups'>" +
      Object.entries(r.groups)
        .map(([k, g]) => {
          const percent = g.total ? Math.round((100 * g.passed) / g.total) : 0;
          return (
            "<article><span>" +
            E(data.labels[k]) +
            "</span><div class='quality-track'><i style='width:" +
            percent +
            "%'></i></div><span>" +
            g.passed +
            " / " +
            g.total +
            "</span></article>"
          );
        })
        .join("") +
      "</div>" +
      metrics(r) +
      "<div class='quality-footer'><p class='caption'>" +
      (release
        ? "这是发行前的合成样本结果。本机实测请使用上方按钮。"
        : "自检只覆盖内置样例。") +
      "实际业务文件仍需按交付要求复核。</p>" +
      "<div class='quality-btns'><button id='qualityDetails' type='button' class='linebtn'>逐项查看</button>" +
      "<a class='text-button' download href='" +
      path(r.id) +
      "/export'>" +
      icon("down") +
      "导出 CSV</a></div></div>";
    find("#qualityDetails").onclick = () => details(r);
  }
  async function refresh() {
    if (!live()) return;
    const current = ++ticket;
    clearTimeout(timer);
    try {
      const snapshot = await request("/api/quality");
      if (!live() || current !== ticket) return;
      data = snapshot;
      const { quick, full } = data.modes;
      find("#qualityPlan").textContent =
        "快速 " +
        total(quick) +
        " 项，覆盖 Agent 决策、文本、跨文件代号、图片、表单和工作簿。完整 " +
        total(full) +
        " 项，增加更多图片条件、Word、PPTX、PDF 和视频。";
      running = data.items.find(active);
      const progress = find("#qualityProgress");
      progress.hidden = !running;
      if (running) {
        progress.innerHTML =
          "<div><strong>" +
          E(data.modes[running.mode].name) +
          " · " +
          E(data.labels[running.stage] || labels[running.state]) +
          "</strong>" +
          "<p>已检查 " +
          running.checked +
          " / " +
          running.total +
          " 项，已通过 " +
          running.passed +
          " 项</p>" +
          "<progress max='" +
          running.total +
          "' value='" +
          running.checked +
          "' aria-label='自检进度'></progress></div><button id='qualityCancel' class='linebtn' type='button'>停止</button>";
        find("#qualityCancel").onclick = () =>
          post(path(running.id) + "/cancel");
      } else progress.replaceChildren();
      setEnabled();
      const choices = data.items.map((x) => [
        x.id,
        when(x.created) +
          " · " +
          data.modes[x.mode].name +
          " · " +
          labels[x.state],
      ]);
      if (data.release) choices.push(["release", "开发机发行前验收"]);
      if (selected && !choices.some((v) => v[0] === selected))
        choices.unshift([selected, "指定历史记录"]);
      if (!selected) selected = choices[0]?.[0] || "";
      const serialized = JSON.stringify(choices);
      if (pick.dataset.list !== serialized) {
        pick.replaceChildren(
          ...choices.map(([v, text]) => new Option(text, v)),
        );
        pick.dataset.list = serialized;
      }
      pick.value = selected;
      if (!selected) {
        find("#qualityOutput").textContent = "暂时没有检查记录。";
        return;
      }
      const r =
        running?.id === selected ? running : await request(path(selected));
      if (live() && current === ticket) showReport(r);
    } catch (e) {
      if (live() && current === ticket)
        find("#qualityOutput").textContent = e.message;
    } finally {
      if (live() && current === ticket && running)
        timer = setTimeout(refresh, 900);
    }
  }
  async function post(endpoint, body = {}) {
    if (busy) return;
    busy = true;
    setEnabled();
    try {
      const result = await request(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!live()) return;
      if (result.id) remember(result.id);
      else toast("已请求停止本次自检");
    } catch (error) {
      toast(error.message);
    } finally {
      busy = false;
      if (live()) await refresh();
    }
  }
  pick.onchange = () => {
    remember(pick.value);
    refresh();
  };
  find("#qualityRefresh").onclick = refresh;
  dest
    .querySelectorAll("[data-check-mode]")
    .forEach(
      (b) => (b.onclick = () => post(url, { mode: b.dataset.checkMode })),
    );
  await refresh();
}
