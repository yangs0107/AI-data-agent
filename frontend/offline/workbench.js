import {
  showDocument,
  documentFacts,
  carLogoFacts,
  attachTimeline,
  progressBar,
} from "../preview/preview.js";

const $ = (selector, parent = document) => parent.querySelector(selector);
const all = (selector, parent = document) =>
  Array.from(parent.querySelectorAll(selector));
const e = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const names = { document: "文档", image: "图片", video: "视频" };
const formats = {
  document: [
    ".txt,.log,.csv,.tsv,.json,.jsonl,.ndjson,.xlsx,.docx,.pptx,.pdf",
    "文本、CSV、TSV、JSON、JSONL ≤ 4 MiB · XLSX、DOCX、PPTX、PDF ≤ 24 MiB",
  ],
  image: [".png,.jpg,.jpeg,.webp", "PNG、JPEG、WebP · 最大 96 MiB"],
  video: [".mp4,.mov,.webm,.mkv", "MP4、MOV、WebM、MKV · 最长 120 秒"],
};
const states = {
  ready: "待处理",
  running: "执行中",
  cancelled: "已停止",
  needs_input: "待补充",
  verified: "已核验",
  failed: "执行失败",
};
const labels = {
  inspect_asset: "检查文件",
  scan_visual_frame: "画面检测",
  lookup_policy: "查询规则",
  prepare_delivery: "准备交付",
  make_preview: "生成副本",
  verify_preview: "核验输出",
  request_input: "请求补充",
  model: "模型用量",
  error: "执行失败",
};
const paths = {
  home: "<path d='m3 10 9-7 9 7v10H3z'/><path d='M9 20v-7h6v7'/>",
  jobs: "<rect x='4' y='4' width='16' height='16' rx='3'/><path d='M8 9h8M8 14h6'/>",
  policies:
    "<path d='M12 3 4 6v6c0 4 3 7 8 9 5-2 8-5 8-9V6z'/><path d='m8 12 3 3 5-6'/>",
  document: "<path d='M6 3h8l4 4v14H6z'/><path d='M14 3v5h4M9 12h6M9 16h5'/>",
  image:
    "<rect x='3' y='4' width='18' height='16' rx='2'/><circle cx='9' cy='9' r='1.4'/><path d='m3 17 5-4 4 3 4-6 5 6'/>",
  video:
    "<rect x='3' y='5' width='18' height='14' rx='2'/><path d='m10 9 5 3-5 3z'/>",
  up: "<path d='M12 15V4m-5 5 5-5 5 5M4 15v5h16v-5'/>",
  settings:
    "<path d='M4 7h16M4 17h16'/><circle cx='9' cy='7' r='2' fill='white'/><circle cx='15' cy='17' r='2' fill='white'/>",
  arrow: "<path d='M4 12h15m-6-6 6 6-6 6'/>",
  clock: "<circle cx='12' cy='12' r='9'/><path d='M12 7v5l3 2'/>",
};
const ico = (k) =>
  "<svg class='icon' viewBox='0 0 24 24' aria-hidden='true'>" +
  (paths[k] || "") +
  "</svg>";
const S = {
  kind: "document",
  policy: "standard",
  mode: "local",
  policies: [],
  jobs: [],
  meta: null,
  current: null,
  regions: [],
  timer: null,
  routeToken: 0,
};
const ws = $("#workspace");
const status = (state) =>
  "<span class='status " +
  e(state) +
  "'>" +
  e(states[state] || state) +
  "</span>";
const sec = (key, title) =>
  "<div class='sec-head'>" + ico(key) + "<h2>" + title + "</h2></div>";
function tell(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(tell.timer);
  tell.timer = setTimeout(() => (toast.hidden = true), 4500);
}
async function api(url, options = {}) {
  const response = await fetch(url, { cache: "no-store", ...options });
  if (!response.ok) {
    let msg = "请求失败 " + response.status;
    try {
      const detail = (await response.json()).detail;
      msg = typeof detail === "string" ? detail : msg;
    } catch {}
    throw Error(msg);
  }
  return response.json();
}
const post = (path, body) =>
  api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
function click(sel, fn) {
  const el = $(sel);
  if (el)
    el.addEventListener("click", (ev) => {
      ev.preventDefault();
      Promise.resolve()
        .then(() => fn(ev))
        .catch((err) => tell(err.message));
    });
}
function hash(route) {
  if (location.hash.slice(1) === route) render();
  else location.hash = route;
}
function bindJobs() {
  all("[data-job]").forEach(
    (el) => (el.onclick = () => hash("job/" + el.dataset.job)),
  );
}
function date(t) {
  return new Date(t * 1000).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}
function jobsTable(list) {
  if (!list.length)
    return "<div class='empty'><strong>暂无任务</strong><p class='micro'>上传文件或打开示例后，任务将保存在这里。</p></div>";
  return (
    "<div class='tablewrap'><table><thead><tr><th>文件名称</th><th>类型</th><th>状态</th><th>创建时间</th></tr></thead><tbody>" +
    list
      .map(
        (j) =>
          "<tr><td><button class='filename' data-job='" +
          e(j.id) +
          "'>" +
          e(j.filename) +
          "</button></td><td>" +
          names[j.kind] +
          "</td><td>" +
          status(j.state) +
          "</td><td class='micro'>" +
          date(j.created) +
          "</td></tr>",
      )
      .join("") +
    "</tbody></table></div>"
  );
}
async function createJob(file) {
  if (createJob.busy) return;
  createJob.busy = true;
  try {
    let job;
    const options = new URLSearchParams({
      policy: S.kind === "document" ? S.policy : "standard",
    });
    if ($("#autoFace")) {
      options.set("face", $("#autoFace").checked);
      options.set("plates", $("#autoPlate").checked);
      options.set("car_logo", $("#autoCarLogo").checked);
      options.set("ocr", $("#autoText").checked);
    }
    if (file) {
      const data = new FormData();
      data.append("file", file);
      options.forEach((value, name) => data.append(name, value));
      job = await api("/api/jobs", { method: "POST", body: data });
    } else
      job = await api("/api/samples/" + S.kind + "?" + options, {
        method: "POST",
      });
    hash("job/" + job.id);
  } finally {
    createJob.busy = false;
  }
}
function home() {
  const [accept, types] = formats[S.kind];
  ws.innerHTML =
    "<div class='head'><div><h1>脱敏工作台</h1><p class='lead'>上传文件，选择规则，生成经过核验的外发副本。</p></div></div>" +
    "<div class='grid'><section class='card'>" +
    sec("up", "新建任务") +
    "<div class='tabs'>" +
    Object.entries(names)
      .map(
        ([k, v]) =>
          "<button data-kind='" +
          k +
          "' class='" +
          (S.kind === k ? "active" : "") +
          "'>" +
          ico(k) +
          v +
          "</button>",
      )
      .join("") +
    "</div>" +
    "<button id='drop' class='drop'><span class='largeicon'>" +
    ico("up") +
    "</span><strong>点击选择或拖入" +
    names[S.kind] +
    "</strong><small>" +
    types +
    "</small></button><input id='upload' type='file' accept='" +
    accept +
    "' hidden>" +
    "<div class='row spread filefoot'><span class='micro'>" +
    {
      document: "清单按字段处理，Office 输出可编辑副本，PDF 输出图像页。",
      image: "自动检测人脸、车牌、车标和敏感文字，也可手动框选。",
      video: "逐帧检测人脸、车牌和车标，可限定时段，导出静音 MP4。",
    }[S.kind] +
    "</span><button class='quiet' id='sample'>打开示例 " +
    ico("arrow") +
    "</button></div></section>" +
    "<section class='card'>" +
    sec("settings", "任务设置") +
    (S.kind === "document"
      ? "<label class='field'>外发规则<select id='preset'>" +
        S.policies
          .map(
            (p) =>
              "<option value='" +
              e(p.id) +
              "'>" +
              e(p.name) +
              " · v" +
              p.version +
              "</option>",
          )
          .join("") +
        "</select></label>"
      : "<h3>自动检测</h3><label class='check'><input type='checkbox' id='autoFace' checked>人脸</label><label class='check'><input type='checkbox' id='autoPlate' checked>实体车牌</label><label class='check'><input type='checkbox' id='autoCarLogo' checked>车标（不区分品牌）</label><label class='check'><input type='checkbox' id='autoText' " +
        (S.kind === "image" ? "checked" : "") +
        ">敏感文字（OCR）</label><p class='micro'>本地 OCR 使用" +
        e(S.meta.ocr_source) +
        "。也可在原画面添加手动选区。</p>") +
    "<div class='hint'>" +
    (S.meta.sdk_available
      ? "这里直接执行选定的规则。自然语言需求请从聊天入口发送。"
      : "这些本地工具支持离线运行。") +
    "</div></section></div>" +
    "<section class='card section'><div class='bar'>" +
    sec("clock", "最近任务") +
    "<button id='all' class='quiet'>全部任务 " +
    ico("arrow") +
    "</button></div>" +
    jobsTable(S.jobs.slice(0, 5)) +
    "</section>";
  if ($("#preset")) {
    $("#preset").value = S.policy;
    $("#preset").onchange = (ev) => (S.policy = ev.target.value);
  }
  click("#sample", () => createJob());
  click("#all", () => hash("jobs"));
  const input = $("#upload"),
    drop = $("#drop");
  drop.onclick = () => input.click();
  input.onchange = () =>
    input.files[0] &&
    createJob(input.files[0]).catch((err) => tell(err.message));
  drop.ondragover = (ev) => {
    ev.preventDefault();
    drop.classList.add("over");
  };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = (ev) => {
    ev.preventDefault();
    drop.classList.remove("over");
    if (ev.dataTransfer.files[0])
      createJob(ev.dataTransfer.files[0]).catch((err) => tell(err.message));
  };
  all("[data-kind]").forEach(
    (b) =>
      (b.onclick = () => {
        S.kind = b.dataset.kind;
        home();
      }),
  );
  bindJobs();
}
function history() {
  ws.innerHTML =
    "<div class='head'><div><h1>任务记录</h1><p class='lead'>查看已保存的任务，继续处理或下载副本。</p></div><button id='new' class='primary'>新建任务</button></div><section class='card'><div class='bar'><h2>所有任务</h2><input id='search' class='search' type='search' placeholder='搜索文件名' aria-label='搜索文件名'></div><div id='table'></div></section>";
  const update = () => {
    $("#table").innerHTML = jobsTable(
      S.jobs.filter((j) =>
        j.filename.toLowerCase().includes($("#search").value.toLowerCase()),
      ),
    );
    bindJobs();
  };
  $("#search").oninput = update;
  update();
  click("#new", () => hash("home"));
}
function policyPage() {
  ws.innerHTML =
    "<div class='head'><div><h1>规则库</h1><p class='lead'>任务创建时保存规则快照，后续修改适用于新任务。</p></div><button id='addPolicy' class='primary'>新建规则</button></div><div class='polgrid'>" +
    S.policies
      .map(
        (p) =>
          "<article class='card'><div class='row spread'><h2>" +
          e(p.name) +
          "</h2><span class='type'>v" +
          p.version +
          "</span></div><div class='space'>" +
          Object.entries(S.meta.fields)
            .map(
              ([k, v]) =>
                "<div class='policyline'><span>" +
                v +
                "</span><span>" +
                (S.meta.methods[p.rules[k]] || "处理时询问") +
                "</span></div>",
            )
            .join("") +
          "</div><button data-policy='" +
          e(p.id) +
          "' class='secondary'>编辑规则</button></article>",
      )
      .join("") +
    "</div>";
  click("#addPolicy", () => editPolicy(null));
  all("[data-policy]").forEach(
    (b) =>
      (b.onclick = () =>
        editPolicy(S.policies.find((p) => p.id === b.dataset.policy))),
  );
}
function editPolicy(p) {
  const dlg = $("#editor");
  dlg.innerHTML =
    "<form id='policyForm'><h2>" +
    (p ? "编辑" : "新建") +
    "规则</h2><label class='field'>规则名称<input name='name' required maxlength='60' value='" +
    e(p?.name || "") +
    "'></label>" +
    Object.entries(S.meta.fields)
      .map(
        ([k, v]) =>
          "<label class='field'>" +
          v +
          "<select data-rule='" +
          k +
          "'><option value=''>处理时询问</option>" +
          S.meta.options[k]
            .map(
              (o) =>
                "<option value='" +
                o +
                "' " +
                (p?.rules[k] === o ? "selected" : "") +
                ">" +
                S.meta.methods[o] +
                "</option>",
            )
            .join("") +
          "</select></label>",
      )
      .join("") +
    "<div class='actions'><button class='primary'>保存规则</button><button type='button' class='secondary' id='cancel'>取消</button></div></form>";
  dlg.showModal();
  click("#cancel", () => dlg.close());
  $("#policyForm").onsubmit = async (ev) => {
    ev.preventDefault();
    const rules = {};
    all("[data-rule]", dlg).forEach((el) => {
      if (el.value) rules[el.dataset.rule] = el.value;
    });
    try {
      await post("/api/policies", {
        id: p?.id,
        version: p?.version || 0,
        name: ev.target.elements.name.value,
        rules,
      });
      dlg.close();
      await render();
    } catch (err) {
      tell(err.message);
    }
  };
}
function docFields(j) {
  return (
    "<div class='tablewrap'><table><thead><tr><th>字段</th><th>数量</th><th>本次处理规则</th></tr></thead><tbody>" +
    j.fields
      .map(
        (f) =>
          "<tr><td>" +
          e(f.key) +
          "</td><td>" +
          f.count +
          "</td><td><select aria-label='" +
          e(f.key) +
          "规则' data-choice='" +
          e(f.key) +
          "'" +
          (f.required ? " disabled title='本项目要求全部遮挡'" : "") +
          "><option value=''>请选择</option>" +
          f.options
            .map(
              (o) =>
                "<option value='" +
                o +
                "' " +
                (o === f.method ? "selected" : "") +
                ">" +
                S.meta.methods[o] +
                "</option>",
            )
            .join("") +
          "</select>" +
          (f.required ? " · 项目要求" : "") +
          "</td></tr>",
      )
      .join("") +
    "</tbody></table></div>"
  );
}
function mediaBox(j) {
  const video = j.kind === "video";
  return (
    "<p class='micro'>在画面上拖动可添加遮挡。" +
    (video
      ? "选区可限定起止秒，自动检测会逐帧执行，输出移除音轨。"
      : "输出为移除原始元数据的 PNG。") +
    "</p><div class='viewer'><div class='stage'><img id='frame' alt='原始画面'><canvas id='overlay' aria-label='拖动选择遮挡区域'></canvas></div></div>" +
    (video
      ? "<label class='field'>查看时间点 <span id='timeText'>0.0 秒</span><input class='slider' type='range' id='time' min='0' max='" +
        Math.max(0, j.meta.duration - 0.05) +
        "' step='0.05' value='0'></label><div class='timebox'><label class='field'>选区开始（秒）<input id='startSec' type='number' min='0' step='0.1' value='0'></label><label class='field'>选区结束（秒）<input id='endSec' type='number' min='0' step='0.1' placeholder='直到片尾'></label></div>"
      : "") +
    "<div class='row spread'><h3>画面选区</h3><button class='quiet' id='fullArea'>选择整个画面</button></div><div class='regions' id='regions'></div><label class='check'><input type='checkbox' id='withinZones' " +
    (j.config.search_zones?.length ? "checked" : "") +
    ">仅在选区内检测目标</label><p class='micro' id='zoneHint'></p><label class='check'><input type='checkbox' id='face' " +
    (j.config.face ? "checked" : "") +
    " >自动检测人脸</label><label class='check'><input type='checkbox' id='plate' " +
    ((j.config.plates ?? (j.config.face || j.config.ocr)) ? "checked" : "") +
    ">定位实体车牌</label><label class='check'><input type='checkbox' id='carLogo' " +
    (j.config.car_logo ? "checked" : "") +
    ">定位车标（不区分品牌）</label><label class='check'><input type='checkbox' id='ocr' " +
    (j.config.ocr ? "checked" : "") +
    ">检测敏感文字和二维码</label>"
  );
}
function bindRegions(j) {
  const image = $("#frame"),
    canvas = $("#overlay"),
    ctx = canvas.getContext("2d"),
    carLogo = $("#carLogo"),
    mode = $("#withinZones");
  let logoChosen =
    carLogo.checked && !j.config.face && !j.config.plates && !j.config.ocr;
  carLogo.onchange = () => (logoChosen = true);
  let drag = null;
  const sec = () => Number($("#time")?.value || 0);
  function draw() {
    const width = image.clientWidth,
      height = image.clientHeight;
    if (!width || !height) return;
    canvas.width = width;
    canvas.height = height;
    const paint = (r, color) => {
      ctx.fillStyle = color;
      ctx.strokeStyle = "#04ad82";
      ctx.lineWidth = 2;
      ctx.fillRect(r.x * width, r.y * height, r.w * width, r.h * height);
      ctx.strokeRect(r.x * width, r.y * height, r.w * width, r.h * height);
    };
    S.regions
      .filter((r) => sec() >= r.start && (r.end == null || sec() < r.end))
      .forEach((r) => paint(r, "#00ac7b40"));
    if (drag) paint(rect(drag.from, drag.to), "#00ac7b33");
  }
  const point = (ev) => {
    const b = canvas.getBoundingClientRect();
    return [
      Math.min(1, Math.max(0, (ev.clientX - b.left) / b.width)),
      Math.min(1, Math.max(0, (ev.clientY - b.top) / b.height)),
    ];
  };
  const rect = (a, b) => ({
    x: Math.min(a[0], b[0]),
    y: Math.min(a[1], b[1]),
    w: Math.abs(a[0] - b[0]),
    h: Math.abs(a[1] - b[1]),
  });
  function insert(r) {
    const start = Number($("#startSec")?.value || 0),
      t = $("#endSec")?.value,
      end = t ? Number(t) : null;
    if (start < 0 || (end !== null && end <= start)) {
      tell("请检查选区起止时间。");
      return;
    }
    // A manual-only mask must not enable full-frame logo detection by default.
    if (
      !S.regions.length &&
      !mode.checked &&
      !logoChosen &&
      carLogo.checked &&
      !$("#face").checked &&
      !$("#plate").checked &&
      !$("#ocr").checked
    ) {
      carLogo.checked = false;
      tell("当前仅遮挡手动选区。如需同时检测车标，请勾选「定位车标」。");
    }
    S.regions.push({ ...r, start, end });
    list();
  }
  function list() {
    $("#regions").innerHTML = S.regions.length
      ? S.regions
          .map(
            (r, i) =>
              "<button data-region='" +
              i +
              "' title='移除此选区'>选区 " +
              (i + 1) +
              (j.kind === "video"
                ? " · " + r.start + "–" + (r.end ?? "片尾")
                : "") +
              " ×</button>",
          )
          .join("")
      : "<span class='micro'>当前没有手动选区</span>";
    all("[data-region]").forEach(
      (b) =>
        (b.onclick = () => {
          S.regions.splice(Number(b.dataset.region), 1);
          list();
        }),
    );
    draw();
  }
  canvas.onpointerdown = (ev) => {
    canvas.setPointerCapture(ev.pointerId);
    drag = { from: point(ev), to: point(ev) };
    draw();
  };
  canvas.onpointermove = (ev) => {
    if (drag) {
      drag.to = point(ev);
      draw();
    }
  };
  canvas.onpointercancel = () => {
    drag = null;
    draw();
  };
  canvas.onpointerup = (ev) => {
    if (drag) {
      const r = rect(drag.from, point(ev));
      drag = null;
      if (r.w > 0.005 && r.h > 0.005) insert(r);
      else draw();
    }
  };
  click("#fullArea", () => insert({ x: 0, y: 0, w: 1, h: 1 }));
  mode.onchange = () => {
    $("#zoneHint").textContent = mode.checked
      ? "仅遮挡框内识别到的目标。请圈住完整目标并留出边距，复核选区边缘。"
      : "整个选区会被遮挡。已选的自动检测还会检查整个画面。";
  };
  mode.onchange();
  image.onload = draw;
  image.src = "/api/jobs/" + j.id + "/frame?t=0";
  if ($("#time")) {
    let timer;
    $("#time").oninput = () => {
      $("#timeText").textContent = sec().toFixed(2) + " 秒";
      clearTimeout(timer);
      timer = setTimeout(
        () => (image.src = "/api/jobs/" + j.id + "/frame?t=" + sec()),
        120,
      );
    };
  }
  list();
}
function resultBox(j) {
  if (j.state !== "verified") return "";
  if (j.review_state && !["direct", "approved"].includes(j.review_state)) {
    const title = {
      pending: "等待人工复核",
      rejected: "已退回",
      revoked: "已撤回",
      blocked: "复核未通过",
    }[j.review_state];
    return (
      "<section class='card section'><div class='bar'><h2>" +
      e(title || "暂不可下载") +
      "</h2><a class='primary' href='/#files/review/" +
      e(j.review_id) +
      "'>交付复核</a></div></section>"
    );
  }
  const base = "/api/jobs/" + j.id;
  const r = j.report;
  const summary =
    j.kind === "document"
      ? "已处理 " +
        r.changed +
        " 项，保留 " +
        r.preserved +
        " 项。" +
        documentFacts(r)
          .filter(([name]) => name !== "命中位置")
          .map(([name, value]) => name + " " + value)
          .join(" · ")
      : "已核验 " +
        r.frames +
        " 帧，其中 " +
        r.covered_frames +
        " 帧含遮挡。像素核验覆盖已识别及手动选中的区域，导出前请查看预览。" +
        (j.kind === "video" ? " 输出为静音 MP4。" : "") +
        carLogoFacts(r)
          .map(([label, value]) => " " + label + " " + value + "。")
          .join("");
  return (
    "<section class='card section'><div class='bar'><h2>已核验副本</h2><a class='primary' href='" +
    base +
    "/download'>下载外发版</a></div><div class='result'><p>" +
    e(summary) +
    "</p>" +
    (j.kind === "document"
      ? "<div id='docPreview'>正在读取…</div>"
      : j.kind === "image"
        ? "<img class='output-media' alt='脱敏结果' src='" + base + "/preview'>"
        : "<video class='output-media' controls preload='metadata' src='" +
          base +
          "/preview'></video>") +
    "</div></section>"
  );
}
function detail(j) {
  if (j.state === "deleting") {
    ws.innerHTML =
      "<section class='card'><h2>任务正在清理</h2><p class='lead'>关闭正在占用此任务文件的程序，然后重试。</p><button class='secondary' id='retryDelete'>重试删除</button></section>";
    click("#retryDelete", async () => {
      await api("/api/jobs/" + j.id, { method: "DELETE" });
      hash("jobs");
    });
    return;
  }
  S.current = j;
  S.regions = (
    j.config.search_zones?.length ? j.config.search_zones : j.config.regions
  ).map((r) => ({ ...r }));
  const running = j.state === "running";
  const messages = j.messages
    .slice(-5)
    .map(
      (m) =>
        "<div class='msg " +
        e(m.role) +
        "'><small>" +
        (m.role === "user" ? "你" : "助手") +
        "</small>" +
        e(m.body) +
        "</div>",
    )
    .join("");
  ws.innerHTML =
    "<button class='back quiet' id='back'>← 任务记录</button><div class='head'><div><h1 style='overflow-wrap:anywhere'>" +
    e(j.filename) +
    "</h1><p class='lead'>" +
    names[j.kind] +
    "　·　" +
    (j.kind === "document"
      ? e(j.policy.name) + " v" + j.policy.version
      : "画面区域遮挡") +
    "　·　" +
    date(j.created) +
    "</p></div>" +
    status(j.state) +
    "</div>" +
    "<div class='grid'><section class='card'>" +
    sec(j.kind, j.kind === "document" ? "字段与规则" : "画面与遮挡") +
    (running
      ? "<div class='busy'>" +
        e(j.progress) +
        " …</div>" +
        progressBar(j.progress)
      : j.kind === "document"
        ? docFields(j)
        : mediaBox(j)) +
    "</section><section class='card'>" +
    sec("settings", "离线文件工具") +
    (messages ||
      "<p class='micro'>选择规则或画面范围后，可以运行本地工具。</p>") +
    (running
      ? "<div class='hint' role='status'>正在执行 · " +
        e(j.runtime === "sdk" ? "Agents SDK" : "本地规则") +
        "</div>"
      : "<p class='micro'>自然语言需求请<a href='/'>进入 Agent 聊天</a>。本按钮执行已选规则。</p><button id='run' class='primary full'>" +
        (j.state === "needs_input"
          ? "补充并继续"
          : j.state === "verified"
            ? "重新执行"
            : "开始处理") +
        " " +
        ico("arrow") +
        "</button>") +
    "</section></div>" +
    resultBox(j) +
    "<section class='card section'>" +
    sec("clock", "执行记录") +
    (j.events.length
      ? j.events
          .slice(-40)
          .reverse()
          .map(
            (a) =>
              "<div class='receipt'><span><strong>" +
              e(labels[a.name] || a.name) +
              "</strong>　" +
              e(a.note) +
              "</span><small class='micro'>" +
              e(a.ms) +
              " ms · " +
              date(a.at) +
              "</small></div>",
          )
          .join("")
      : "<p class='micro'>执行后会显示实际工具调用与核验结果。</p>") +
    "</section>" +
    (!running
      ? "<button id='delete' class='quiet section'>删除此任务</button>"
      : "");
  click("#back", () => hash("jobs"));
  if (!running) {
    if (j.kind !== "document") bindRegions(j);
    click("#run", async () => {
      const choices = {};
      all("[data-choice]").forEach((el) => {
        const prev = j.fields.find((f) => f.key === el.dataset.choice);
        if (el.value && el.value !== prev.method)
          choices[el.dataset.choice] = el.value;
      });
      const body = { choices };
      if (j.kind !== "document") {
        const zoned = $("#withinZones").checked;
        if (zoned && !S.regions.length) return tell("请先框选要检测的区域。");
        Object.assign(body, {
          regions: zoned ? [] : S.regions,
          search_zones: zoned ? S.regions : [],
          face: $("#face").checked,
          plates: $("#plate").checked,
          car_logo: $("#carLogo").checked,
          ocr: $("#ocr").checked,
        });
      }
      $("#run").disabled = true;
      try {
        await post("/api/jobs/" + j.id + "/execute", body);
        await render();
      } finally {
        if ($("#run")) $("#run").disabled = false;
      }
    });
    click("#delete", async () => {
      if (confirm("删除此任务的原件、副本和记录？")) {
        await api("/api/jobs/" + j.id, { method: "DELETE" });
        hash("jobs");
      }
    });
  }
  if ($("#docPreview")) {
    const p = $("#docPreview");
    showDocument(p, "/api/jobs/" + j.id + "/preview");
  }
  if (j.kind === "video" && $(".result video"))
    attachTimeline($(".result video"), j.report.timeline);
}
async function render() {
  clearTimeout(S.timer);
  const token = ++S.routeToken;
  const route = location.hash.slice(1) || "home",
    page = route.startsWith("job/") ? "job" : route;
  const nav = page === "job" ? "jobs" : page;
  all("[data-nav]").forEach((b) =>
    b.classList.toggle("on", b.dataset.nav === nav),
  );
  $("#crumb").textContent =
    "工作区　/　" +
    ({ home: "工作台", job: "任务详情", jobs: "任务记录", policies: "规则库" }[
      page
    ] || "工作台");
  try {
    if (page === "job") {
      const j = await api("/api/jobs/" + encodeURIComponent(route.slice(4)));
      if (token !== S.routeToken) return;
      detail(j);
      if (j.state === "running") S.timer = setTimeout(render, 850);
      return;
    }
    const [jobs, policies] = await Promise.all([
      api("/api/jobs"),
      api("/api/policies"),
    ]);
    if (token !== S.routeToken) return;
    S.jobs = jobs;
    S.policies = policies;
    if (page === "jobs") history();
    else if (page === "policies") policyPage();
    else home();
  } catch (err) {
    if (token !== S.routeToken) return;
    ws.innerHTML =
      "<section class='card'><h2>暂时无法打开</h2><p class='lead'>" +
      e(err.message) +
      "</p><button class='quiet' id='refresh'>重新加载</button></section>";
    click("#refresh", render);
  }
}
async function init() {
  all("[data-nav]").forEach((b) => {
    b.innerHTML = ico(b.dataset.nav) + e(b.textContent);
    b.onclick = () => hash(b.dataset.nav);
  });
  S.meta = await api("/api/info");
  $("#env").textContent = "离线文件工具";
  window.addEventListener("hashchange", render);
  await render();
}
init().catch((err) => tell(err.message));
