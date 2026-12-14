const statusNames = {
  done: "已完成",
  answered: "已答复",
  running: "处理中",
  needs_input: "待补充",
  waiting_file: "等待附件",
  cancelled: "已停止",
  failed: "失败",
};
const actionNames = {
  quality: "质量自检",
  answer: "问答",
  inspect: "只读检查",
  process: "文件处理",
  clarify: "追问",
  await_file: "等待附件",
  deliver: "取回版本",
  other: "其他",
};
const fmt = (n) => (n == null ? "—" : n.toLocaleString("zh-CN"));
const time = (ms) =>
  ms == null ? "—" : ms < 1000 ? ms + " ms" : (ms / 1000).toFixed(1) + " 秒";

export function usageLine(metrics = {}) {
  const parts = [];
  if (metrics.elapsed_ms != null)
    parts.push("本轮用时 " + time(metrics.elapsed_ms));
  if (metrics.runs) {
    parts.push(
      fmt(metrics.requests) + " 次模型请求",
      fmt(metrics.tool_calls) + " 次工具调用",
    );
    if (metrics.total_tokens)
      parts.push(
        fmt(metrics.total_tokens) +
          " Token（输入 " +
          fmt(metrics.input_tokens) +
          " / 输出 " +
          fmt(metrics.output_tokens) +
          "）",
      );
  }
  return parts.join(" · ");
}

export async function showOperations(dest, { request, esc: E, toast }, live) {
  dest.innerHTML =
    '<div class="ops-panel"><div class="ops-controls"><h2>运行概况</h2>' +
    '<select aria-label="统计时段" id="opsPeriod">' +
    '<option value="1">今天</option><option value="7" selected>近 7 天</option><option value="30">近 30 天</option>' +
    '<option value="90">近 90 天</option><option value="0">全部时间</option></select>' +
    '<button id="opsRefresh" class="linebtn">刷新</button></div>' +
    '<div id="opsSummary"></div><section class="sheet"><div class="ops-controls"><h2>最近回执</h2>' +
    '<select aria-label="回执状态" id="opsState"><option value="">全部状态</option>' +
    Object.entries(statusNames)
      .map(([key, text]) => '<option value="' + key + '">' + text + "</option>")
      .join("") +
    '</select><a class="text-button" id="opsExport" download>导出统计 CSV</a></div>' +
    '<div id="opsList"></div><div id="opsPager" class="ops-controls"></div></section></div>';
  const $ = (selector) => dest.querySelector(selector);
  const period = $("#opsPeriod"),
    state = $("#opsState"),
    summary = $("#opsSummary"),
    list = $("#opsList"),
    pager = $("#opsPager");
  const limit = 20;
  let offset = 0,
    sequence = 0;
  function metric(label, value, hint) {
    return (
      "<div><span>" +
      label +
      "</span><strong>" +
      value +
      "</strong><small>" +
      hint +
      "</small></div>"
    );
  }
  function overview(data) {
    const outputs = data.outputs,
      usage = data.usage,
      byState = data.by_state;
    const pending = (byState.needs_input || 0) + (byState.waiting_file || 0);
    const modelBreakdown = data.models
      .map(
        (m) =>
          '<div class="ops-model"><span>' +
          E(m.provider) +
          " · " +
          E(m.model) +
          "</span><strong>" +
          fmt(m.total_tokens) +
          " Token</strong>" +
          "<small>" +
          fmt(m.requests) +
          " 次请求 · " +
          fmt(m.tool_calls) +
          " 次工具调用</small></div>",
      )
      .join("");
    const distribution = Object.entries(data.by_action)
      .sort((a, b) => b[1] - a[1])
      .map(
        ([action, count]) =>
          '<div class="ops-bar"><span>' +
          E(actionNames[action] || action) +
          '</span><div><i style="width:' +
          Math.round((100 * count) / Math.max(1, data.total)) +
          '%"></i></div><strong>' +
          fmt(count) +
          "</strong></div>",
      )
      .join("");
    const unknown = data.total - (usage.metered_turns || 0);
    const stats = data.reliability || {};
    const rate = (n, total) => total ? (100 * n / total).toFixed(1) + "%" : "—";
    summary.innerHTML =
      '<div class="ops-cards">' +
      metric(
        "对话轮次",
        fmt(data.total),
        pending + " 轮待补充 · " + (byState.failed || 0) + " 轮失败",
      ) +
      metric(
        "新生成副本",
        fmt(outputs.made || 0),
        (outputs.available || 0) +
          " 份可用 · " +
          (outputs.pending || 0) +
          " 份待复核",
      ) +
      metric(
        "每轮耗时中位数",
        time(data.median_ms),
        fmt(data.timed_turns) + " 轮有计时记录",
      ) +
      metric(
        "已记录 Token",
        fmt(usage.total_tokens),
        usage.requests == null
          ? "尚无用量回传"
          : fmt(usage.requests) +
              " 次请求 · " +
              fmt(usage.tool_calls) +
              " 次工具调用",
      ) +
      metric("附件执行完成率", rate(stats.completed, stats.planned),
        fmt(stats.completed) + " / " + fmt(stats.planned) + " 份 · 含核验后待放行") +
      metric("自动纠错成功率", rate(stats.recovered, stats.corrected),
        fmt(stats.recovered) + " / " + fmt(stats.corrected) + " 份完成修正") +
      metric("已拦截的选错目标", fmt(stats.selection_errors), "次 · 按计划校验记录统计") +
      metric("需要人工介入", fmt(stats.assisted), "份 · 执行时待补充或待复核") +
      '</div><p class="caption">附件指标从启用执行计划后开始统计，排除已取消及执行中的附件。无样本时显示 —。</p><div class="ops-detail"><section class="sheet"><h2>任务分布</h2>' +
      (distribution || '<p class="caption">这段时间还没有对话。</p>') +
      '</section><section class="sheet"><h2>模型用量</h2>' +
      (modelBreakdown || '<p class="caption">暂无模型用量记录。</p>') +
      (unknown
        ? '<p class="ops-unmeasured">' +
          fmt(unknown) +
          " 轮缺少 SDK 用量记录。</p>"
        : "") +
      "</section></div>";
  }
  async function load() {
    const serial = ++sequence;
    const query = new URLSearchParams({
      days: period.value,
      state: state.value,
    });
    list.setAttribute("aria-busy", "true");
    try {
      const data = await request(
        "/api/operations?" + query + "&limit=" + limit + "&offset=" + offset,
      );
      if (!live() || sequence !== serial) return;
      if (offset && offset >= data.matched) {
        offset = 0;
        return load();
      }
      overview(data);
      $("#opsExport").href = "/api/operations/export?" + query;
      list.innerHTML =
        data.items
          .map((r) => {
            const details = usageLine(r.metrics);
            const allowed = r.made
              ? fmt(r.available) + " 份可用 / " + fmt(r.made) + " 份新副本"
              : "";
            return (
              '<div class="taskrow"><div class="grow"><h3>' +
              E(r.question) +
              "</h3><small>" +
              E(
                new Date(r.created * 1000).toLocaleString("zh-CN", {
                  hour12: false,
                }),
              ) +
              " · " +
              E(actionNames[r.action] || "其他") +
              (r.model ? " · " + E(r.model) : "") +
              (allowed ? " · " + allowed : "") +
              "</small>" +
              (details
                ? '<small class="ops-measure">' + E(details) + "</small>"
                : "") +
              "</div>" +
              '<span class="tag ' +
              (["done", "answered"].includes(r.state) ? "ok" : "off") +
              '">' +
              E(statusNames[r.state] || r.state) +
              "</span>" +
              '<a data-receipt="' +
              E(r.id) +
              '" href="#c/' +
              E(r.chat) +
              "/t/" +
              E(r.id) +
              '">查看记录</a></div>'
            );
          })
          .join("") || '<div class="emptyrow">没有符合条件的回执。</div>';
      pager.hidden = data.matched <= limit;
      pager.innerHTML =
        "<small>" +
        fmt(offset + 1) +
        " – " +
        fmt(offset + data.items.length) +
        " / " +
        fmt(data.matched) +
        "</small>" +
        '<button type="button" class="linebtn" ' +
        (!offset ? "disabled" : "") +
        ">上一页</button>" +
        '<button type="button" class="linebtn" ' +
        (offset + limit >= data.matched ? "disabled" : "") +
        ">下一页</button>";
      pager.querySelectorAll("button").forEach(
        (btn, i) =>
          (btn.onclick = () => {
            offset += (i ? 1 : -1) * limit;
            load();
          }),
      );
    } catch (err) {
      if (live() && serial === sequence) toast(err.message);
    } finally {
      if (sequence === serial) list.removeAttribute("aria-busy");
    }
  }
  period.onchange = state.onchange = () => {
    offset = 0;
    load();
  };
  $("#opsRefresh").onclick = load;
  await load();
}
