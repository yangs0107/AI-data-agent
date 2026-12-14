import { showSlide } from "./slide-preview.js";
import { showLocations } from "./locations.js";
// Shared renderer for preview-only copies. No file text is interpreted as HTML.
function element(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = String(text);
  return el;
}

function workbook(view, doc) {
  if (!doc.rows.length) {
    view.append(element("p", "doc-empty", "此工作表没有单元格数据。"));
    return;
  }
  const table = element("table", "doc-grid");
  const tr = table.createTHead().insertRow();
  tr.append(element("th", "", "行"));
  for (const column of doc.columns) tr.append(element("th", "", column));
  const body = table.createTBody();
  for (const row of doc.rows) {
    const line = body.insertRow();
    line.append(element("th", "", row.index));
    for (const col of doc.columns) {
      const value = row.values[col] ?? "";
      const cell = element(
        "td",
        value.includes("***") ? "doc-mask" : "",
        value,
      );
      cell.dataset.cell = col + row.index;
      line.append(cell);
    }
  }
  view.append(table);
}

function image(view, url, alt) {
  const photo = element("img", "doc-scan");
  photo.alt = alt;
  photo.onerror = () =>
    photo.replaceWith(
      element("p", "doc-error", "该页暂时无法读取，请检查当前复核状态。"),
    );
  photo.src = url;
  view.append(photo);
}

function reading(view, doc) {
  const paper = element("div", "doc-paper");
  for (const { where, text } of doc.paragraphs) {
    const p = element("p");
    p.append(element("small", "", where), element("span", "", text));
    paper.append(p);
  }
  if (doc.paragraphs.length === 0)
    paper.append(element("p", "doc-empty", "可在上方选择内嵌图片。"));
  view.append(paper);
}

function makeButton(label, disabled, fn) {
  const b = element("button", "", label);
  b.type = "button";
  b.disabled = disabled;
  b.onclick = fn;
  return b;
}

export async function showDocument(container, url) {
  const shell = element("section", "doc-reader");
  const toolbar = element("div", "doc-tools");
  const view = element("div", "doc-view");
  shell.append(toolbar, view);
  container.replaceChildren(shell);
  let serial = 0;
  async function load(page = 1, sheet = 1, picture = 0) {
    const thisRequest = ++serial;
    view.setAttribute("aria-busy", "true");
    view.replaceChildren(element("div", "doc-empty", "正在读取已处理的副本…"));
    try {
      const r = await fetch(
        url + "?" + new URLSearchParams({ layout: "true", page, sheet }),
        { cache: "no-store" },
      );
      if (!r.ok) throw Error("此版本暂时不可预览，请刷新核对复核状态。");
      const doc = await r.json();
      if (thisRequest !== serial || !shell.isConnected) return;
      const format = doc.type.toUpperCase();
      toolbar.replaceChildren(element("strong", "doc-format", format));
      if (doc.type === "xlsx" || doc.images > 0) {
        const select = element("select");
        select.setAttribute("aria-label", "选择预览内容");
        if (doc.sheets)
          doc.sheets.forEach((s, i) =>
            select.add(
              new Option(
                s.title + (s.hidden ? "（隐藏表）" : ""),
                String(i + 1),
              ),
            ),
          );
        else select.add(new Option("文档正文与页眉页脚", "1"));
        for (let n = 1; n <= (doc.images || 0); n++)
          select.add(new Option("内嵌图片 " + n, String(-n)));
        select.value = String(picture ? -picture : sheet);
        select.onchange = () => {
          const selection = Number(select.value);
          if (selection < 0) load(1, 1, -selection);
          else load(1, selection);
        };
        toolbar.append(select);
      }
      if (!picture && (doc.total > 1 || doc.type === "pdf")) {
        const pager = element("div", "doc-pager");
        pager.append(
          makeButton("上一页", page <= 1, () => load(page - 1, sheet)),
          element("span", "", page + " / " + doc.total),
          makeButton("下一页", page >= doc.total, () => load(page + 1, sheet)),
        );
        toolbar.append(pager);
      }
      view.replaceChildren();
      view.scrollTo(0, 0);
      if (picture)
        image(view, url + "?picture=" + picture, "处理后的文档图片 " + picture);
      else if (doc.type === "pdf")
        image(view, url + "?page=" + page, "脱敏 PDF 第 " + page + " 页");
      else if (doc.type === "xlsx") workbook(view, doc);
      else if (doc.type === "pptx") showSlide(view, doc, url, toolbar);
      else if (doc.type === "docx") reading(view, doc);
      else view.append(element("pre", "textpreview", doc.text));
    } catch (error) {
      if (thisRequest === serial)
        view.replaceChildren(element("p", "doc-error", error.message));
    } finally {
      if (thisRequest === serial) view.removeAttribute("aria-busy");
    }
  }
  await load();
}

export function progressBar(detail) {
  const match = /(\d+)\s*\/\s*(\d+)\s*(?:帧|页|张|个|份)?/.exec(detail || "");
  if (!match || !Number(match[2]) || Number(match[1]) > Number(match[2]))
    return "";
  return (
    "<div class='stage-meter'><progress aria-label='当前步骤进度' max='" +
    Number(match[2]) +
    "' value='" +
    Number(match[1]) +
    "'></progress><span>" +
    Math.floor((100 * Number(match[1])) / Number(match[2])) +
    "%</span></div>"
  );
}

export function carLogoFacts(r) {
  if (!r.car_logo_detection) return [];
  const facts = [];
  const hits = r.categories?.["车标"] ?? r.hits?.["车标"];
  if (r.car_logo_frames != null) {
    const frames = r.car_logo_frames + " 帧";
    facts.push([
      "车标遮挡",
      hits ? frames + " · 共 " + hits + " 处次" : frames,
    ]);
  }
  const rescans = r.rescans?.["车标"];
  if (rescans != null) facts.push(["输出车标复扫", rescans + " 帧"]);
  return facts;
}

export function documentFacts(r) {
  const facts = [];
  if (r.rules_revision)
    facts.push(["沿用字段规则", "第 " + r.rules_revision + " 版"]);
  if (r.inference?.passes) {
    facts.push(["输出复核轮次", r.inference.passes + " 遍"]);
    for (const [key, title] of [
      ["source", "源画面检测"],
      ["verification", "输出画面检测"],
    ]) {
      const x = r.inference[key];
      if (x?.measurements)
        facts.push([
          title,
          x.measurements +
            " 帧次 · 推理 " +
            x.detector_calls +
            " 次 · 相同画面复用 " +
            x.reused +
            " 次",
        ]);
    }
  }
  facts.push(...carLogoFacts(r));
  if (r.rescans) {
    const items = Object.entries(r.rescans)
      .filter(
        ([label]) =>
          label !== "车牌" && !(label === "车标" && r.car_logo_detection),
      )
      .map(([label, n]) => label + " " + n + " 帧");
    if (items.length) facts.push(["输出复扫", items.join("，")]);
    if (r.rescan_repaired_frames)
      facts.push(["局部补遮", r.rescan_repaired_frames + " 帧"]);
  }
  const structure = r.structure || {};
  if (r.residual_checks) facts.push(["副本复扫", r.residual_checks + " 个值"]);
  if (r.encoding) facts.push(["文本编码", r.encoding]);
  if (structure.depth)
    facts.push([
      "JSON 结构",
      structure.depth + " 层 · " + structure.leaves + " 个值",
    ]);
  const termHits = Object.entries(r.private_hits || {}).map(
    ([name, count]) => name + " " + count + " 处",
  );
  if (termHits.length) facts.push(["本机规则命中", termHits.join("，")]);
  if (r.extra_terms)
    facts.push([
      "本机指定词",
      "已检测 " +
        r.extra_terms.seen +
        " / " +
        r.extra_terms.total +
        " 个" +
        (r.extra_terms.unconfirmed ? " · 请人工复核未命中的词" : ""),
    ]);
  if (r.code_formats) facts.push(["业务编码格式", r.code_formats + " 个"]);
  if (r.pseudonyms?.distinct)
    facts.push([
      "一致代号",
      r.pseudonyms.scope + " · " + r.pseudonyms.distinct + " 个不同值",
    ]);
  if (structure.sheets)
    facts.push([
      "工作表",
      structure.sheets + " 张，含隐藏表 " + structure.hidden_sheets + " 张",
    ]);
  if (structure.slides)
    facts.push([
      "演示文稿",
      structure.slides +
        " 页 · 含 " +
        structure.hidden_slides +
        " 张隐藏页、" +
        structure.tables +
        " 个表格",
    ]);
  if (structure.stories)
    facts.push([
      "Word 结构",
      structure.sections + " 节 · " + structure.tables + " 个表格",
    ]);
  if (structure.pages)
    facts.push([
      "PDF 核验",
      r.verified_pages +
        " 页 · 扫描检测 " +
        structure.scan_pages +
        " 页 · 图像型副本",
    ]);
  if (r.embedded_images) facts.push(["内嵌图片", r.embedded_images + " 张"]);
  const marks = Object.entries(r.image_hits || {}).map(
    ([name, n]) => name + " " + n + " 处",
  );
  if (marks.length) facts.push(["图片遮挡", marks.join("，")]);
  const removed = Object.entries(r.removed || {}).map(
    ([name, n]) => name + " " + n + " 项",
  );
  if (removed.length) facts.push(["附属内容清理", removed.join("，")]);
  if (r.locations?.length)
    facts.push([
      "命中位置",
      r.locations
        .map((x) => x.where)
        .slice(0, 12)
        .join("、") + (r.locations.length > 12 ? " 等" : ""),
    ]);
  return facts;
}

function seconds(value) {
  return Number(value.toFixed(3)) + " 秒";
}

export function attachTimeline(video, timeline) {
  if (!timeline?.segments?.length) return;
  const panel = element("div", "mask-timeline");
  const title = element("div", "timeline-title");
  title.append(
    element("strong", "", "遮挡时段"),
    element("span", "", "选择时段定位画面"),
  );
  panel.append(title);
  const lanes = new Map();
  for (const segment of timeline.segments) {
    if (!lanes.has(segment.label)) lanes.set(segment.label, []);
    lanes.get(segment.label).push(segment);
  }
  for (const [label, segments] of lanes) {
    const row = element("div", "timeline-lane");
    row.append(element("span", "", label));
    const track = element("div", "timeline-track");
    for (const segment of segments) {
      const button = makeButton("", false, () => {
        video.pause();
        video.currentTime =
          segment.start + Math.min(0.01, (segment.end - segment.start) / 2);
        panel
          .querySelectorAll("button")
          .forEach((b) => b.setAttribute("aria-pressed", String(b === button)));
        caption.textContent = button.title;
      });
      button.title =
        label +
        " · " +
        seconds(segment.start) +
        " 至 " +
        seconds(segment.end) +
        " · " +
        segment.frames +
        " 帧";
      button.setAttribute("aria-label", "定位" + button.title);
      button.setAttribute("aria-pressed", "false");
      button.style.left = (100 * segment.start) / timeline.duration + "%";
      button.style.width =
        (100 * (segment.end - segment.start)) / timeline.duration + "%";
      track.append(button);
    }
    row.append(
      track,
      element("small", "", timeline.frames_by_target[label] + " 帧"),
    );
    panel.append(row);
  }
  const caption = element(
    "p",
    "timeline-caption",
    timeline.count > timeline.segments.length
      ? "已展开前 " +
          timeline.segments.length +
          " 段，共 " +
          timeline.count +
          " 段。"
      : "共 " + timeline.count + " 段 · 时长 " + seconds(timeline.duration),
  );
  caption.setAttribute("aria-live", "polite");
  panel.append(caption);
  video.after(panel);
}

export function showChecks(node, item, meta, source) {
  const checks = element("section", "inspection-log");
  const label = (k) => meta.fields[k] || { unknown: "其他字段" }[k] || k;
  function add(title, pairs) {
    const block = element("section", "inspection-section");
    block.append(element("h3", "", title));
    for (const [k, v] of pairs) {
      const row = element("div", "pair");
      row.append(element("span", "", k), element("span", "", v));
      block.append(row);
    }
    checks.append(block);
  }
  const counts = (data) =>
    Object.entries(data || {}).map(([k, v]) => [label(k), v + " 项"]);
  if (item.coverage) {
    add("检查范围", [
      ["已查", item.coverage.checked.join("、") || "无"],
      ["待查", item.coverage.pending.join("、") || "无"],
    ]);
  }
  for (const { tool, data } of item.observations || []) {
    if (tool === "document_locations" && source) {
      showLocations(checks, data, source);
    } else if (tool === "inspect_asset") {
      const pairs = [];
      if (data.rows)
        pairs.push([
          "数据规模",
          data.rows +
            (data.structure?.pages || data.structure?.slides
              ? " 页"
              : data.structure?.stories
                ? " 段"
                : " 行"),
        ]);
      if (data.width && data.height)
        pairs.push(["画面尺寸", data.width + " × " + data.height]);
      if (data.duration) pairs.push(["视频时长", seconds(data.duration)]);
      if (data.structure?.slides)
        pairs.push([
          "演示文稿",
          data.structure.slides +
            " 页 · 含隐藏页 " +
            data.structure.hidden_slides +
            " 张",
        ]);
      if (data.structure?.sheets)
        pairs.push([
          "工作表",
          data.structure.sheets +
            " 张 · 含隐藏表 " +
            data.structure.hidden_sheets +
            " 张",
        ]);
      if (data.additional_literals)
        pairs.push([
          "正文中的指定词",
          "已检测 " +
            data.additional_literals.seen_in_text +
            " / " +
            data.additional_literals.total +
            " 个",
        ]);
      if (data.embedded_images)
        pairs.push(["内嵌图片", data.embedded_images + " 张"]);
      if (pairs.length) add("文件结构", pairs);
      if (Object.keys(data.private_hits || {}).length)
        add("本机规则命中", counts(data.private_hits));
      const rules = data.methods || [];
      if (rules.length)
        add(
          "识别与规则",
          rules.map((v) => [
            label(v.type),
            v.count + " 项 · " + (meta.methods[v.method] || "待确认"),
          ]),
        );
    } else if (tool === "lookup_policy") {
      add("规则快照", [
        ["版本", "v" + data.version],
        ["缺少规则", data.missing_types.map(label).join("、") || "无"],
        ...(data.project_requirements?.version
          ? [
              [
                "项目要求",
                "v" +
                  data.project_requirements.version +
                  " · " +
                  (data.project_requirements.requires_human_review
                    ? "须人工复核"
                    : "沿用全局复核"),
              ],
              ...(item.kind === "document" &&
              data.project_requirements.document_full_mask.length
                ? [
                    [
                      "项目全遮字段",
                      data.project_requirements.document_full_mask.join("、"),
                    ],
                  ]
                : []),
            ]
          : []),
      ]);
    } else if (tool === "inspect_document_images" && data.checked) {
      const unit = data.scope === "page" ? "PDF 图像页" : "内嵌图片";
      add(
        unit + " · 已检查 " + data.checked + " 个",
        data.units.map((u) => [
          u.slide
            ? "幻灯片 " +
              u.slide +
              (u.hidden ? "（隐藏）" : "") +
              " · 图片 " +
              u.number
            : "第 " + u.number + (data.scope === "page" ? " 页" : " 张"),
          counts(u.hits)
            .map(([k, v]) => k + " " + v)
            .join("、") || "未检出目标",
        ]),
      );
    } else if (tool === "inspect_document_part") {
      const pairs = [
        ...counts(data.text_hits).map(([k, v]) => ["文本 · " + k, v]),
        ...counts(data.visual_hits).map(([k, v]) => ["图像 · " + k, v]),
      ];
      add(
        data.slide
          ? "幻灯片 " + data.slide + (data.hidden ? "（隐藏页）" : "")
          : "第 " + (data.page || data.part) + (data.page ? " 页" : " 部分"),
        pairs.length ? pairs : [["识别结果", "未检出目标"]],
      );
    } else if (tool === "scan_visual_frame") {
      const pairs = counts(data.categories);
      add(item.kind === "image" ? "图片检测" : "画面 " + seconds(data.second), [
        ...(data.areas?.length ? [["指定区域", data.areas.join("、")]] : []),
        ...(data.targets?.length
          ? [["检测范围", data.targets.join("、")]]
          : []),
        ...(pairs.length ? pairs : [["识别结果", "未检出目标"]]),
      ]);
    } else if (tool === "inspect_video_timeline") {
      add("检测时段", [
        ...(data.areas?.length ? [["指定区域", data.areas.join("、")]] : []),
        ["实际检查", data.checked_frames + " / " + data.total_frames + " 帧"],
        ...(data.targets?.length
          ? [["检测范围", data.targets.join("、")]]
          : []),
        ...(data.checked_frames > 0 && !data.count
          ? [["识别结果", "未检出目标"]]
          : []),
        ...(data.count > data.segments.length
          ? [
              [
                "命中区间",
                "共 " +
                  data.count +
                  " 段，展示前 " +
                  data.segments.length +
                  " 段",
              ],
            ]
          : []),
        ...data.segments.map((s) => [
          s.label,
          seconds(s.start) + " 至 " + seconds(s.end) + " · " + s.frames + " 帧",
        ]),
      ]);
    }
  }
  node.replaceChildren(checks);
}
