import {
  addChoice,
  extensionTags,
  locked,
  pickExtensions,
  renderUsage,
  serialize,
} from "../extensions/picker.js";
import { showPortal } from "../workspace/portal.js";
import { bindSkillMentions } from "../extensions/skill-mentions.js";
import { markCopy } from "../preview/overlay.js";
import { confirmFields } from "./field-reply.js";
import { codeCard, editCode } from "../rules/code-rules.js";
import { checkCard, compareLocal } from "../review/receipts.js";
import { usageLine } from "../workspace/operations.js";
import { matchCard, matchDialog } from "./value-matches.js";
import {
  showDocument,
  progressBar,
  documentFacts,
  attachTimeline,
  showChecks,
} from "../preview/preview.js";
("use strict");

const $ = (selector) => document.querySelector(selector);
const all = (selector) => Array.from(document.querySelectorAll(selector));
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const paths = {
  skill:
    "M9 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4 M7 12h4 M7 16h7 M17 2l1.5 4.5L23 8l-4.5 1.5L17 14l-1.5-4.5L11 8l4.5-1.5z",
  plug: "m15 7 4-4m-1 7 4-4M3 21l5-5m-1-5 6 6m-1-13 8 8m-7-7-4 4a4.25 4.25 0 0 0 6 6l4-4M4 13l7 7",
  upload: "M12 16V3m-5 5 5-5 5 5M4 17v4h16v-4",
  cube: "m12 2 9 5v10l-9 5-9-5V7z M3 7l9 5 9-5 M12 12v10",
  bolt: "m13 2-9 12h7l-1 8 10-13h-7z",
  plus: "M12 5v14M5 12h14",
  chat: "M4 4h16v12H9l-5 4z M8 8h8M8 12h5",
  folder: "M3 6h6l2 2h10v11H3z",
  book: "M3 5q5-2 9 1 4-3 9-1v14q-5-2-9 0-4-2-9 0z M12 6v13",
  search: "M16 16l5 5 M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0",
  layers: "m12 3 9 5-9 5-9-5z M3 12l9 5 9-5M3 16l9 5 9-5",
  menu: "M3 6h18M3 12h18M3 18h18",
  clip: "m9 14 7-7a2 2 0 0 1 3 3l-9 9a4 4 0 0 1-6-6L14 3a3.5 3.5 0 0 1 5 5l-9 9",
  spark: "m12 3 2 6 6 2-6 2-2 7-2-7-6-2 6-2z",
  up: "M12 19V5m-6 6 6-6 6 6",
  doc: "M5 3h9l5 5v13H5z M14 3v6h5M9 12h6M9 16h6",
  image: "M3 4h18v16H3z M4 17l5-5 4 3 4-6 4 6 M9 8h.01",
  video: "M3 5h18v14H3z M10 9l5 3-5 3z",
  close: "m6 6 12 12M18 6 6 18",
  down: "M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4",
  eye: "M2 12q10-14 20 0-10 14-20 0z M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0",
  check: "m4 12 5 5 11-11",
  proof: "M5 3h14v18l-3-2-4 2-4-2-3 2z M8 9h8M8 13h6",
};
const icon = (k) =>
  "<svg class='ico' viewBox='0 0 24 24' aria-hidden='true'><path d='" +
  (paths[k] || paths.doc) +
  "'/></svg>";
const kindName = {
  document: "文档",
  xlsx: "Excel 工作簿",
  docx: "Word 维修记录",
  pptx: "回访交接演示文稿",
  pdf: "混合 PDF",
  image: "图片",
  video: "视频",
};
const statusNames = {
  pending: "待复核",
  approved: "已放行",
  rejected: "已退回",
  revoked: "已撤回",
  blocked: "已拦截",
  queued: "排队中",
  running: "处理中",
  needs_input: "待补充",
  verified: "已核验",
  failed: "失败",
  answered: "已检查",
  cancelled: "已停止",
};
const activityNames = {
  quality: "正在运行本地自检",
  answer: "正在整理答复",
  clarify: "正在核对要求",
  await_file: "正在确认所需文件",
  inspect: "正在检查文件",
  process: "正在处理文件",
  deliver: "正在复核历史版本",
};
const samplePrompt = {
  document: "请按知识库生成一份外发版示例联系清单，保留工单号。",
  image: "请按知识库检查示例图片，自动选择需要遮挡的内容，生成外发版。",
  video: "请把示例视频第 1 到 2 秒的下半部分遮住，生成外发版。",
};
const S = {
  meta: null,
  id: null,
  page: "chat",
  items: [],
  archivedList: false,
  chat: null,
  drafts: new Map(),
  timer: null,
  epoch: 0,
  provider: "",
  posting: null,
  stopping: null,
};
const blank = () => ({
  text: "",
  inspectOnly: false,
  requireBundle: false,
  skill: null,
  allowAuto: true,
  tools: [],
  files: [],
  sample: "",
  reuse: [],
  key: null,
});
const maxFiles = () => S.meta?.limits?.attachments ?? 6;
function draft() {
  const k = S.id || "new";
  if (!S.drafts.has(k)) S.drafts.set(k, blank());
  return S.drafts.get(k);
}
function uuid() {
  return crypto.randomUUID().replaceAll("-", "");
}
function toast(msg) {
  const el = $("#toast");
  const dialog = $("#dialog");
  (dialog.open ? dialog : document.body).append(el);
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (el.hidden = true), 3800);
}
async function request(url, opts = {}) {
  const r = await fetch(url, { cache: "no-store", ...opts });
  if (!r.ok) {
    let msg = "请求未完成（" + r.status + "）";
    try {
      const d = (await r.json()).detail;
      if (typeof d === "string") msg = d;
    } catch {}
    throw Object.assign(new Error(msg), { status: r.status });
  }
  return r.json();
}
function openNav(yes) {
  $(".shell").classList.toggle("open", yes);
  $("#scrim").hidden = !yes;
}
function time(ts) {
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}
function when(ts) {
  const d = new Date(ts * 1000);
  return d.toDateString() === new Date().toDateString()
    ? "今天"
    : d.toLocaleDateString("zh-CN", { month: "long", day: "numeric" });
}
let searchTicket = 0;
let searchDelay = null;
let searchController = null;
async function searchHistory(term, ticket, offset = 0) {
  const host = $("#history");
  const controller = new AbortController();
  searchController = controller;
  try {
    const result = await request("/api/history/search", {
      method: "POST",
      signal: controller.signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: term, offset, archived: S.archivedList }),
    });
    if (ticket !== searchTicket) return;
    if (!offset) {
      host.innerHTML =
        "<small class='date'>" +
        (S.archivedList ? "已归档" : "最近对话") +
        " · 不查文件正文</small>";
      if (!result.items.length)
        host.innerHTML += "<p class='nothing'>没有匹配的记录</p>";
    }
    host.querySelector("[data-more-history]")?.remove();
    for (const item of result.items) {
      const b = document.createElement("button");
      b.type = "button";
      b.className =
        "hit-chat" + (location.hash.endsWith(item.turn) ? " current" : "");
      b.dataset.hitTurn = item.turn;
      b.innerHTML =
        "<small>" +
        esc(item.part) +
        " · " +
        esc(when(item.created)) +
        " " +
        esc(time(item.created)) +
        "</small><strong>" +
        esc(item.title) +
        "</strong><span>" +
        esc(item.snippet) +
        "</span>";
      b.onclick = () => go("c/" + item.id + "/t/" + item.turn);
      const row = document.createElement("div");
      row.className = "history-row";
      row.append(b, historyMenu(item));
      host.append(row);
    }
    if (result.next_offset !== null) {
      const next = document.createElement("button");
      next.type = "button";
      next.dataset.moreHistory = "";
      next.textContent = "加载更多";
      next.onclick = () => {
        next.disabled = true;
        searchHistory(term, ticket, result.next_offset);
      };
      host.append(next);
    }
  } catch (e) {
    if (ticket !== searchTicket || e.name === "AbortError") return;
    host.innerHTML = "<p class='nothing'>" + esc(e.message) + "</p>";
  }
}
function renderHistory() {
  const ticket = ++searchTicket;
  clearTimeout(searchDelay);
  searchController?.abort();
  const term = $("#historySearch").value.trim().toLowerCase();
  if (term) {
    $("#history").innerHTML = "<p class='nothing'>正在本机查找…</p>";
    searchDelay = setTimeout(() => searchHistory(term, ticket), 180);
    return;
  }
  let last = "";
  $("#history").innerHTML =
    S.items
      .map((c) => {
        const day = when(c.updated),
          header =
            last === day ? "" : "<small class='date'>" + esc(day) + "</small>";
        last = day;
        return (
          header +
          "<div class='history-row'><button data-chat='" +
          esc(c.id) +
          "' class='" +
          (c.id === S.id ? "current" : "") +
          "' title='" +
          esc(c.title) +
          "'>" +
          esc(c.title) +
          "</button></div>"
        );
      })
      .join("") ||
    "<p class='nothing'>" +
      (S.archivedList ? "暂无归档对话。" : "你的对话会保存在这里。") +
      "</p>";
  all("[data-chat]").forEach((b, i) => {
    b.onclick = () => go("c/" + b.dataset.chat);
    b.parentElement.append(historyMenu(S.items[i]));
  });
}

let historyRequest = 0;
async function syncHistory() {
  const ticket = ++historyRequest;
  const list = await request(
    "/api/chats" + (S.archivedList ? "?archived=true" : ""),
  );
  if (ticket !== historyRequest) return;
  S.items = list;
  renderHistory();
}
function historyMode(archived) {
  S.archivedList = archived;
  $("#historySearch").value = "";
  $("#historySearch").hidden = true;
  $("#history").hidden = false;
  $("#toggleHistory").setAttribute("aria-expanded", "true");
  $("#toggleHistory").textContent = archived ? "⌄ 已归档" : "⌄ 对话历史";
  $("#archiveToggle").setAttribute("aria-pressed", String(archived));
  $("#archiveToggle span").textContent = archived ? "返回最近对话" : "已归档";
  S.items = [];
  renderHistory();
}
function historyMenu(item) {
  const more = document.createElement("button");
  more.type = "button";
  more.dataset.chatMenu = item.id;
  more.setAttribute("aria-label", "管理对话 " + item.title);
  more.setAttribute("aria-controls", "chatActions");
  more.textContent = "···";
  more.onclick = () => {
    const pop = $("#chatActions");
    const action = S.archivedList ? "restore" : "archive";
    const label = S.archivedList ? "恢复对话" : "归档对话";
    pop.innerHTML =
      "<button data-chat-action='" +
      action +
      "'>" +
      label +
      "</button><button data-chat-action='delete'>删除对话</button>";
    pop.firstElementChild.onclick = () => {
      pop.hidePopover();
      changeChat(item, action);
    };
    pop.lastElementChild.onclick = () => {
      pop.hidePopover();
      const box = modal("删除此对话？");
      box.innerHTML =
        "<p class='delete-title'></p><p>消息和对话上下文将永久删除，无法恢复。文件库原件、交付版本和复核记录会保留。</p>" +
        "<div class='delete-actions'><button class='act'>取消</button><button class='act' id='confirmChatDelete'>永久删除</button></div>";
      box.firstElementChild.textContent = item.title;
      box.querySelector(".act").onclick = () => $("#dialog").close();
      box.querySelector("#confirmChatDelete").onclick = (ev) =>
        changeChat(item, "delete", ev.currentTarget);
      box.querySelector(".act").focus();
    };
    const rect = more.getBoundingClientRect();
    pop.showPopover();
    pop.style.left =
      Math.max(
        8,
        Math.min(
          innerWidth - pop.offsetWidth - 8,
          rect.right - pop.offsetWidth,
        ),
      ) + "px";
    pop.style.top =
      (rect.bottom + pop.offsetHeight + 6 < innerHeight
        ? rect.bottom + 3
        : rect.top - pop.offsetHeight - 3) + "px";
    pop.firstElementChild.focus();
  };
  return more;
}
async function changeChat(item, action, confirmButton) {
  const removing = action === "delete";
  if (confirmButton) confirmButton.disabled = true;
  try {
    await request(
      "/api/chats/" + item.id,
      removing
        ? { method: "DELETE" }
        : {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ archived: action === "archive" }),
          },
    );
    if (removing) {
      S.drafts.delete(item.id);
      $("#dialog").close();
    }
    const current = S.id === item.id;
    if (current && action !== "restore") {
      clearTimeout(S.timer);
      ++S.epoch;
      S.id = null;
      S.chat = null;
      $("#stream").replaceChildren();
      window.history.replaceState(null, "", "#new");
    }
    if (action === "restore") historyMode(false);
    await syncHistory();
    if (current) await navigate();
    else if (S.page !== "chat") await navigate();
    toast(
      removing
        ? "已删除对话，文件和复核记录已保留"
        : action === "archive"
          ? "已归档，可在侧栏底部查看"
          : "已恢复对话",
    );
  } catch (e) {
    toast(e.message);
  } finally {
    if (confirmButton) confirmButton.disabled = false;
  }
}
function go(route) {
  openNav(false);
  if ((location.hash.slice(1) || "new") === route) navigate();
  else location.hash = route;
}
function running() {
  return S.chat?.turns.find((t) => t.state === "running");
}
async function stopTurn() {
  const turn = running();
  if (!turn || turn.cancelling || S.stopping === turn.id) return;
  const id = S.id;
  S.stopping = turn.id;
  editor();
  try {
    await request("/api/chats/" + id + "/turns/" + turn.id + "/cancel", {
      method: "POST",
    });
  } catch (err) {
    if (S.stopping === turn.id) S.stopping = null;
    if (S.id === id && running()?.id === turn.id) {
      toast(err.message);
      editor();
    }
  }
}
function resize() {
  const t = $("#prompt");
  t.style.height = "auto";
  t.style.height = Math.min(t.scrollHeight, 184) + "px";
}
function editor() {
  const d = draft();
  const uploading = Boolean(S.posting && S.posting === S.id);
  const archived = Boolean(S.chat?.archived);
  $("#archivedNotice").hidden = !archived;
  $(".compose-zone").hidden = archived;
  $("#prompt").disabled = archived;
  $("#prompt").readOnly = uploading;
  $("#chooseFile").disabled = uploading;
  $("#privacyPreview").disabled = uploading;
  $("#sourcePick").disabled = uploading;
  $("#chooseExtensions").disabled = uploading;
  extensionTags(d, { esc, icon }, uploading, editor);
  const readOnly = d.inspectOnly || locked(d);
  const multiple = d.files.length + d.reuse.length + Number(!!d.sample) > 1;
  if (!multiple) d.requireBundle = false;
  const bundleRule = !!d.skill?.constraints?.bundle;
  $("#bundleChoice").hidden = readOnly || !multiple;
  $("#bundleOnly").checked = bundleRule || d.requireBundle;
  $("#bundleOnly").disabled = uploading || bundleRule;
  $("#bundleLabel").textContent = bundleRule
    ? "Skill 要求全部通过才打包"
    : "全部核验并放行后才打包";
  $("#inspectOnly").disabled = uploading || locked(d);
  $("#inspectOnly").setAttribute("aria-pressed", String(readOnly));
  $("#inspectionHint").hidden = !readOnly;
  $("#prompt").placeholder = readOnly
    ? "描述想检查的项目、字段或画面时段，也可以只发附件…"
    : "描述处理要求，也可以直接粘贴需要脱敏的文字…";
  all("[data-sample]").forEach((b) => (b.disabled = uploading));
  if ($("#prompt").value !== d.text) $("#prompt").value = d.text;
  resize();
  const sourcePicker = $("#sourcePick");
  if (sourcePicker) sourcePicker.value = d.sample ? "sample:" + d.sample : "";
  const chips = d.files.map(
    (f, i) =>
      "<span class='chip'>" +
      icon("doc") +
      esc(f.name) +
      "<button type='button' data-cut='" +
      i +
      "' aria-label='移除附件'>×</button></span>",
  );
  if (d.sample)
    chips.push(
      "<span class='chip'>" +
        icon(d.sample === "document" ? "doc" : d.sample) +
        kindName[d.sample] +
        "示例<button type='button' data-cut='sample' aria-label='移除示例'>×</button></span>",
    );
  d.reuse.forEach((file, i) =>
    chips.push(
      "<span class='chip' data-stored='" +
        esc(file.id) +
        "'>" +
        icon("folder") +
        esc(file.filename) +
        "<button type='button' data-cut='reuse-" +
        i +
        "' aria-label='移除文件 " +
        esc(file.filename) +
        "'>×</button></span>",
    ),
  );
  $("#attached").innerHTML = chips.join("");
  all("[data-cut]").forEach((b) => {
    b.disabled = uploading;
    b.onclick = () => {
      if (b.dataset.cut === "sample") d.sample = "";
      else if (b.dataset.cut.startsWith("reuse-"))
        d.reuse.splice(Number(b.dataset.cut.slice(6)), 1);
      else d.files.splice(Number(b.dataset.cut), 1);
      d.key = null;
      editor();
    };
  });
  const turn = running();
  const stop = $("#stopTurn");
  stop.hidden = !turn;
  if (turn) {
    stop.dataset.cancel = turn.id;
    stop.disabled = turn.cancelling || S.stopping === turn.id;
    stop.firstElementChild.textContent = stop.disabled
      ? "正在停止"
      : "停止处理";
  } else {
    delete stop.dataset.cancel;
  }
  $("#send").hidden = Boolean(turn);
  $("#send").disabled = Boolean(
    !S.provider ||
      S.posting ||
      turn ||
      (!d.text.trim() && !d.files.length && !d.sample && !d.reuse.length),
  );
}
function attach(files) {
  if (S.posting && S.posting === S.id) return;
  const d = draft();
  if (
    d.files.length + files.length + d.reuse.length + Number(Boolean(d.sample)) >
    maxFiles()
  ) {
    toast("每条消息最多 " + maxFiles() + " 个附件。");
    return;
  }
  d.files.push(...files);
  d.key = null;
  editor();
  $("#prompt").focus();
  return true;
}
// Keep trailing empty TSV cells. Trim message padding without deleting tabs.
function outgoingText(d) {
  return d.text.trim() ? d.text.replace(/^[ \r\n]+|[ \r\n]+$/g, "") : "";
}
function pasteAsFile(moveText = false) {
  const d = draft();
  const original = d.text;
  const panel = modal("原文作为本机附件");
  panel.innerHTML =
    "<form id='localPasteForm' class='profiles local-paste-form'>" +
    "<p class='meta'>在这里粘贴正文。添加后，回到聊天框里单独写处理要求。发送前，内容只在当前页面暂存。</p>" +
    "<label>原文格式<select name='format'><option value='txt'>自动识别纯文本、CSV、TSV 或 JSON</option><option value='csv'>CSV 表格</option><option value='tsv'>TSV 表格</option><option value='json'>JSON</option><option value='jsonl'>JSONL</option></select></label>" +
    "<label>原文<textarea name='content' rows='8' maxlength='64000' required placeholder='例如，粘贴一份带列名的表格'></textarea></label>" +
    "<div class='privacy-actions'><button type='button' class='act'>取消</button><button type='submit' class='act primary'>添加为附件</button></div></form>";
  const form = $("#localPasteForm");
  if (moveText) form.elements.content.value = original;
  form.querySelector("button[type=button]").onclick = () =>
    $("#dialog").close();
  form.onsubmit = (event) => {
    event.preventDefault();
    if (d !== draft() || d.text !== original || S.page !== "chat") return;
    const value = form.elements.content.value;
    if (!value.trim()) return toast("请先填写要处理的内容。");
    const ext = form.elements.format.value;
    const name = "本机原文" + (d.files.length + 1) + "." + ext;
    if (!attach([new File([value], name, { type: "text/plain" })])) return;
    if (moveText) d.text = "";
    form.elements.content.value = "";
    $("#dialog").close();
    editor();
    $("#prompt").focus();
  };
  form.elements.content.focus();
}

function pasteClipboard(event) {
  if (S.posting || !event.clipboardData) return;
  // Excel can provide both a table and an image. Prefer the editable tabular data.
  const text = event.clipboardData.getData("text/plain");
  if (text && /[\t\r\n]/.test(text)) return;
  const images = [...event.clipboardData.files].filter((file) =>
    ["image/jpeg", "image/png", "image/webp"].includes(file.type),
  );
  if (!images.length) return;
  event.preventDefault();
  attach(
    images.map((img, i) => {
      if (img.name && !/^image\.(?:png|jpe?g|webp)$/i.test(img.name))
        return img;
      return new File(
        [img],
        "粘贴图片" +
          (draft().files.length + i + 1) +
          "." +
          img.type.split("/")[1],
        { type: img.type },
      );
    }),
  );
}

function documentRef(ref) {
  if (!ref) return "";
  const label =
    { F: "原始附件", D: "交付版本", I: "检查报告" }[ref[0]] || "文件";
  return (
    "<span class='document-ref' title='" +
    label +
    "编号，在聊天中可直接引用'>" +
    esc(ref) +
    "</span>"
  );
}
function makeChip(s) {
  return (
    "<span class='chip'>" +
    icon(s.kind === "document" ? "doc" : s.kind) +
    documentRef(s.ref) +
    esc(s.filename) +
    "</span>"
  );
}
function reportText(a) {
  const r = a.evidence.report;
  if (r.base_revision)
    return (
      "基于 v" +
      r.base_revision +
      " 补遮 · 本次覆盖 " +
      r.covered_frames +
      " 帧"
    );
  if (r.structure?.pages)
    return (
      "图像型 PDF · 已核验 " +
      r.verified_pages +
      " 页 · 文字遮挡 " +
      r.changed +
      " 项 · 图像遮挡 " +
      Object.values(r.image_hits || {}).reduce((a, b) => a + b, 0) +
      " 处"
    );
  if (r.structure?.slides)
    return (
      "可编辑演示稿 · 已核验 " +
      r.structure.slides +
      " 张，含 " +
      r.structure.hidden_slides +
      " 张隐藏页"
    );
  if (a.kind === "document")
    return (
      (r.structure?.sheets ? r.structure.sheets + " 张表 · " : "") +
      "替换 " +
      (r.changed ?? 0) +
      " 项 · 保留 " +
      (r.preserved ?? 0) +
      " 项" +
      (r.embedded_images ? " · 内嵌图片 " + r.embedded_images + " 张" : "")
    );
  return (
    (a.kind === "video" ? "静音 MP4 · " : "PNG · ") +
    "核验 " +
    r.frames +
    " 帧 · " +
    r.covered_frames +
    " 帧含遮挡" +
    (r.car_logo_frames ? " · 车标 " + r.car_logo_frames + " 帧" : "")
  );
}
function released(a) {
  return (
    !a.review_issue &&
    (!a.review_state || ["approved", "direct"].includes(a.review_state))
  );
}
function card(a) {
  const base = "/api/chats/" + S.id + "/outputs/" + a.id;
  if (a.review_issue)
    return (
      "<article class='artifact audit-failed'><div class='top'><span class='file-icon'>" +
      icon("proof") +
      "</span><div><div class='artname'>" +
      documentRef(a.ref) +
      esc(a.filename) +
      "</div><div class='meta'>" +
      esc(a.review_issue) +
      "</div></div></div></article>"
    );
  if (!released(a)) {
    const pending = a.review_state === "pending";
    const label = statusNames[a.review_state] || "不可下载";
    return (
      "<article class='artifact held' data-output='" +
      esc(a.id) +
      "'><div class='top'><span class='file-icon'>" +
      icon("proof") +
      "</span><div><div class='artname'>" +
      documentRef(a.ref) +
      esc(a.filename) +
      "</div><div class='meta'>" +
      esc(pending ? "自动核验通过，等待人工复核" : a.review_reason || label) +
      "</div></div><span class='hold-state'>" +
      label +
      "</span></div><div class='acts'>" +
      (a.review_id
        ? "<a class='act primary' href='#files/review/" +
          esc(a.review_id) +
          "'>" +
          (pending ? "前往复核" : "复核记录") +
          "</a>"
        : "") +
      (a.review_state === "rejected"
        ? "<button class='act' data-rework='" +
          esc(a.id) +
          "'>按意见重做</button>"
        : "") +
      "<button class='act' data-evidence='" +
      esc(a.id) +
      "'>依据</button></div></article>"
    );
  }
  return (
    "<article class='artifact' data-output='" +
    esc(a.id) +
    "' data-reused='" +
    Boolean(a.reused) +
    "'><div class='top'><span class='file-icon'>" +
    icon(a.kind === "document" ? "doc" : a.kind) +
    "</span><div><div class='artname'>" +
    documentRef(a.ref) +
    esc(a.filename) +
    "</div><div class='meta'>" +
    (a.reused
      ? "<span class='reused'>历史版本 v" + esc(a.revision) + "</span>"
      : "") +
    esc(reportText(a)) +
    "</div></div><span class='pass'>✓ " +
    (a.review_state === "approved" ? "已放行" : "已核验") +
    "</span></div><div class='acts'><a class='act primary' href='" +
    base +
    "/download'>" +
    icon("down") +
    "下载结果</a><button class='act' data-preview='" +
    a.id +
    "'>" +
    icon("eye") +
    "预览</button><button class='act' data-evidence='" +
    a.id +
    "'>" +
    icon("proof") +
    "依据</button>" +
    (a.review_id
      ? "<button class='act' data-compare='" + esc(a.id) + "'>核对副本</button>"
      : "") +
    (a.kind === "image" || a.kind === "video"
      ? "<button class='act' data-mark='" + esc(a.id) + "'>框选补遮</button>"
      : "") +
    "</div></article>"
  );
}
function screeningLabel(screening) {
  const measured = screening.measurement;
  if (measured)
    return (
      measured.scope +
      " · " +
      measured.label +
      " " +
      measured.value +
      " " +
      measured.unit +
      "（要求" +
      measured.requirement +
      "）"
    );
  return (
    ({ any: "任一", all: "全部", none: "均不含" }[screening.relation] || "") +
    " " +
    screening.categories.join("、")
  );
}

function inspectionDownload(id, label, ref) {
  return (
    "<a class='act inspection-export' download href='/api/chats/" +
    S.id +
    "/turns/" +
    id +
    "/inspection.xlsx'>" +
    icon("down") +
    documentRef(ref) +
    esc(label) +
    "</a>"
  );
}
function taskPlan(turn, step, item) {
  if (!step) return "";
  const running = step.state === "running";
  const done = ["answered", "verified", "approved"].includes(step.state);
  const review = step.state === "pending";
  const inspect = step.action === "inspect";
  const stages = inspect
    ? ["明确范围", "实际检查", "汇总结果"]
    : ["明确范围", "检查规则", "生成副本", "核验", "放行"];
  const phase = step.phase || "";
  const pos =
    step.state === "queued"
      ? 0
      : done
        ? stages.length
        : review || ["revoked", "rejected", "blocked"].includes(step.state)
          ? stages.length - 1
          : inspect
            ? item.observations?.length
              ? 2
              : 1
            : phase === "核验副本"
              ? 3
              : phase === "生成候选副本"
                ? 2
                : 1;
  const stagesHtml = stages
    .map((label, i) => {
      const state =
        i < pos
          ? "complete"
          : i !== pos
            ? "waiting"
            : running
              ? "working"
              : step.state === "queued"
                ? "waiting"
                : "paused";
      return (
        "<span class='" +
        state +
        "'>" +
        (i < pos ? icon("check") : "") +
        label +
        "</span>"
      );
    })
    .join("");
  const rules = (step.rules || []).map((label) =>
    step.observations?.length ? label.replace(/^遮挡 /, "检测范围 · ") : label,
  );
  if (step.extra_count) rules.push("指定词 " + step.extra_count + " 个");
  const evidence = [
    ["observations", "实测结果", step.observations],
    ["decisions", "处理决定", step.decisions],
  ]
    .filter(([, , notes]) => notes?.length)
    .map(
      ([key, label, notes]) =>
        "<div class='plan-note plan-" +
        key +
        "'><span>" +
        label +
        "</span><div>" +
        notes.map(esc).join("<br>") +
        "</div></div>",
    )
    .join("");
  return (
    "<div class='agent-plan' data-ref='" +
    esc(step.ref) +
    "'>" +
    "<div class='plan-steps' aria-label='" +
    esc(step.goal) +
    "'>" +
    stagesHtml +
    "</div>" +
    evidence +
    (rules.length
      ? "<div class='plan-rules'>" + rules.map(esc).join("　") + "</div>"
      : "") +
    (step.corrections || [])
      .map(
        (reason, i) =>
          "<div class='plan-fix'>修正 " +
          (i + 1) +
          " · " +
          esc(reason) +
          "</div>",
      )
      .join("") +
    (running && phase && phase !== item.detail
      ? "<small>" + esc(phase) + "</small>"
      : "") +
    (step.state === "queued"
      ? "<small>验收要求 · " + esc(step.acceptance) + "</small>"
      : "") +
    "</div>"
  );
}
function workItems(turn, previous) {
  const items = turn.work_items;
  if (!items?.length) return "";
  const expanded =
    previous?.dataset.state === turn.state
      ? previous.open
      : ["running", "needs_input", "failed"].includes(turn.state) ||
        items.some((item) => item.observations?.length);
  const actions = new Set(items.map((item) => item.action || turn.action));
  const title =
    actions.size > 1
      ? "文件任务"
      : actions.has("inspect")
        ? "只读检查"
        : "附件处理";
  const counts = new Map();
  const rows = items.map((item) => {
    const step = turn.plan?.steps.find((s) => s.job === item.job);
    const state =
      item.state === "answered" && item.coverage?.pending.length
        ? "局部检查"
        : statusNames[item.state] || item.state;
    const index = S.chat.sources.findIndex((s) => s.id === item.job);
    counts.set(state, (counts.get(state) || 0) + 1);
    const action =
      actions.size > 1
        ? item.action === "inspect"
          ? "只读检查 · "
          : "脱敏 · "
        : "";
    const detail =
      item.detail && item.detail !== state
        ? "<small>" + esc(item.detail) + "</small>"
        : "";
    return (
      "<li data-job='" +
      esc(item.job) +
      "' data-state='" +
      esc(item.state) +
      "'>" +
      icon(item.kind === "document" ? "doc" : item.kind) +
      "<div><strong>" +
      (index >= 0 && (step || item.observations?.length)
        ? esc(S.chat.sources[index].ref) + " · "
        : "") +
      action +
      esc(item.filename) +
      "</strong>" +
      (item.screening
        ? "<span class='screen-outcome " +
          (item.screening.matched ? "hit" : "skip") +
          "'>" +
          (item.screening.matched ? "符合条件" : "不符合条件") +
          " · " +
          esc(screeningLabel(item.screening)) +
          "</span>"
        : "") +
      taskPlan(turn, step, item) +
      detail +
      (item.state === "running" ? progressBar(item.detail) : "") +
      (item.observations?.length
        ? "<button type='button' class='open-inspection' data-checks='" +
          esc(item.job) +
          "'>查看检查记录</button>"
        : "") +
      "</div>" +
      "<span>" +
      esc(state) +
      "</span></li>"
    );
  });
  const summary = Array.from(counts, ([state, n]) => n + " 份" + state).join(
    " · ",
  );
  return (
    "<details class='work-items' data-turn='" +
    esc(turn.id) +
    "' data-state='" +
    esc(turn.state) +
    "'" +
    (expanded ? " open" : "") +
    "><summary><strong>" +
    (turn.plan ? "任务计划 · " : "") +
    title +
    "</strong><span>" +
    esc(summary) +
    "</span></summary>" +
    (turn.plan?.adjustments || [])
      .map(
        (note) => "<div class='plan-fix plan-change'>" + esc(note) + "</div>",
      )
      .join("") +
    "<ul>" +
    rows.join("") +
    "</ul>" +
    (turn.state !== "running" && items.some((i) => i.observations?.length)
      ? inspectionDownload(turn.id, "导出检查报告 · Excel", turn.report_ref)
      : "") +
    (items.some((i) => i.questions?.length) && turn.state !== "running"
      ? "<button type='button' class='act primary resolve-fields' data-resolve>补齐字段规则</button>"
      : "") +
    "</details>"
  );
}
function outputs(turn) {
  const files = turn.artifacts;
  const group = turn.plan?.bundle;
  if (!files.length && !group) return "";
  const gate = group
    ? "<div class='batch-goal' role='status' data-ready='" +
      String(group.ready) +
      "'>" +
      icon(group.ready ? "check" : "layers") +
      "<div><strong>" +
      esc(group.note) +
      "</strong><small>" +
      (group.ready
        ? "包含本批已核验、已放行的全部文件。"
        : turn.state === "running"
          ? "正在核对整批文件的完成状态。"
          : group.pending
            ? "请先完成人工复核，整批放行后开放打包。"
            : "本次不提供部分打包。请处理未完成项或核对版本，续做后在最新回执下载。") +
      "</small></div></div>"
    : "";
  const bundle =
    turn.state !== "running" &&
    (group ? group.ready : files.length > 1 && files.every(released))
      ? "<a class='act batch' data-batch href='/api/chats/" +
        S.id +
        "/turns/" +
        turn.id +
        "/download'>" +
        icon("down") +
        "打包下载</a>"
      : "";
  return (
    "<div class='outputs'>" +
    gate +
    bundle +
    files.map(card).join("") +
    "</div>"
  );
}
function quickReplies(turn) {
  if (turn.state === "running" || !turn.suggestions?.length) return "";
  return (
    "<div class='quick-replies' role='group' aria-label='选择建议填入输入框'>" +
    turn.suggestions
      .map(
        (text) =>
          "<button type='button' data-suggestion>" + esc(text) + "</button>",
      )
      .join("") +
    "</div>"
  );
}
function chooseReply(text) {
  const d = draft();
  const previous = S.chat.turns
    .at(-1)
    .suggestions.find((s) => s && (d.text === s || d.text.endsWith("\n" + s)));
  const prefix = previous ? d.text.slice(0, -previous.length) : d.text;
  d.text = prefix.trim() ? prefix.trimEnd() + "\n" + text : text;
  d.key = null;
  editor();
  $("#prompt").focus();
}
function harnessStats(report) {
  if (!report) return "";
  const limits = report.limits;
  const parts = [
    "模型请求 " + report.model_calls + " / " + limits.model_calls + " 次",
    "任务判断 " + report.router_calls + " 次",
    "文件处理 " + report.file_calls + " 次",
    "工具调用 " + report.tool_calls + " / " + limits.tool_calls + " 次",
    "模型耗时 " + report.model_seconds + " / " + limits.model_seconds + " 秒",
  ];
  return (
    "<section class='harness-stats'><strong>本轮执行</strong><div>" +
    parts.map((part) => "<span>" + esc(part) + "</span>").join("") +
    "</div>" +
    (report.stop_reason
      ? "<small>已停止 · " + esc(report.stop_reason) + "</small>"
      : "<small>所有附件共用本轮额度。文件识别与核验耗时单独计算。</small>") +
    "</section>"
  );
}
function replyText(turn) {
  if (turn.state !== "running") {
    const text =
      turn.answer || (turn.state === "cancelled" ? "已停止处理。" : "");
    // Escape first. Render only explicit emphasis and headings from the model response.
    const rich = esc(text)
      .replace(/\*\*([^*\n]+?)\*\*/g, "<strong>$1</strong>")
      .replace(/^#{1,4}\s+(.+)$/gm, "<strong>$1</strong>")
      .replace(/^\s*[-*]\s+(?=\S)/gm, "• ");
    return "<div class='content'>" + rich + "</div>";
  }
  const stopping = turn.cancelling || S.stopping === turn.id;
  const progress = stopping
    ? "正在停止处理"
    : activityNames[turn.action] || "正在理解要求";
  return (
    "<div class='running' role='status'><i class='pulse'></i>" +
    progress +
    "…</div>"
  );
}
function conversation(scrollToEnd = false) {
  const turns = S.chat?.turns || [],
    scroll = $("#scroll"),
    near = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 100;
  $("#chatView").classList.toggle("fresh", turns.length === 0);
  const openTraces = new Set(
    all("details.trace[open]").map((x) => x.dataset.turn),
  );
  const previousItems = new Map(
    all("details.work-items").map((el) => [el.dataset.turn, el]),
  );
  $("#stream").innerHTML = turns
    .map((t) => {
      const events = t.events
        .map(
          (v) =>
            "<li>" +
            esc(v.note) +
            " <span class='meta'>" +
            esc(v.name) +
            " · " +
            v.ms +
            " ms</span></li>",
        )
        .join("");
      const trace = events
        ? "<details class='trace' data-turn='" +
          t.id +
          "' " +
          (openTraces.has(t.id) ? "open" : "") +
          "><summary>工具记录 · " +
          t.events.length +
          "</summary>" +
          harnessStats(t.harness) +
          (usageLine(t.metrics)
            ? "<div class='usage-detail'>" +
              esc(usageLine(t.metrics)) +
              "</div>"
            : "") +
          "<ul>" +
          events +
          "</ul></details>"
        : "";
      return (
        "<section class='turn' data-turnid='" +
        t.id +
        "' data-state='" +
        esc(t.state) +
        "'><div class='userblock'><div class='speaker'>你" +
        (t.inspect_only ? "<span class='only-tag'>仅检查</span>" : "") +
        (t.extra_count
          ? "<span class='only-tag'>本机加遮 " +
            esc(t.extra_count) +
            " 个词</span>"
          : "") +
        "</div><div class='content'>" +
        esc(t.question) +
        "</div><div class='sourcechips'>" +
        t.attachments.map(makeChip).join("") +
        "</div></div><div class='assistant'><span class='brandmark tiny' aria-hidden='true'><i></i><i></i><i></i></span><div class='reply'><div class='author'>隐墨助手 <small>" +
        (t.engine
          ? "Agents SDK · " + esc(t.engine.model)
          : t.mode === "sdk"
            ? "Agents SDK"
            : "旧版本地规则") +
        " · " +
        time(t.created) +
        "</small></div>" +
        renderUsage(
          t.extensions,
          esc,
          t.requested_extensions,
          t.state !== "running",
        ) +
        replyText(t) +
        (t.events.some((event) => event.name === "verify_extensions")
          ? '<div class="ext-jumps"><a class="ext-btn" href="#rules/skills">管理 Skills ↗</a><a class="ext-btn" href="#rules/mcp">管理 MCP ↗</a></div>'
          : "") +
        (t.self_check
          ? "<div class='quality-in-chat'>" +
            (t.state === "running"
              ? "<small>已检查 " +
                t.self_check.checked +
                " / " +
                t.self_check.total +
                " 个样例</small>" +
                progressBar(t.self_check.checked + "/" + t.self_check.total)
              : "") +
            "<a class='act' href='#rules/quality/" +
            esc(t.self_check.id) +
            "'>" +
            icon("proof") +
            (t.state === "running" ? "查看自检进度" : "查看自检记录") +
            "</a></div>"
          : "") +
        codeCard(t, esc) +
        checkCard(t.comparison, esc) +
        matchCard(S.id, t, esc) +
        workItems(t, previousItems.get(t.id)) +
        (t.reports || [])
          .map(
            (r) =>
              inspectionDownload(
                r.turn,
                "检查报告 · " + time(r.created) + " · Excel",
                r.ref,
              ) +
              " <a class='act' href='#c/" +
              esc(S.id) +
              "/t/" +
              esc(r.turn) +
              "'>查看原检查</a>",
          )
          .join("") +
        outputs(t) +
        trace +
        (t === turns.at(-1) ? quickReplies(t) : "") +
        "</div></div></section>"
      );
    })
    .join("");
  editor();
  if (scrollToEnd || near)
    requestAnimationFrame(() => {
      scroll.scrollTop = scroll.scrollHeight;
    });
}
function onStreamClick(event) {
  const button = event.target.closest("button");
  if (!button) return;
  if (
    S.chat?.archived &&
    button.matches(
      "[data-suggestion],[data-reuse-extensions],[data-resolve],[data-mark],[data-rework]",
    )
  )
    return toast("请先恢复对话。");
  if (button.hasAttribute("data-suggestion")) {
    chooseReply(button.textContent);
    return;
  }
  const turnId = button.closest(".turn").dataset.turnid;
  const turn = S.chat?.turns.find((t) => t.id === turnId);
  if (
    button.hasAttribute("data-reuse-extensions") &&
    turn?.requested_extensions
  ) {
    openExtensions(turn.requested_extensions);
    return;
  }
  if (button.hasAttribute("data-matches") && turn?.value_report) {
    matchDialog(modal("同值对照 · 命中位置"), request, S.id, turn);
    return;
  }
  if (button.hasAttribute("data-code-draft") && turn?.code_proposals) {
    editCode(
      { modal, toast, request },
      turn.code_proposals[Number(button.dataset.codeDraft)],
    );
    return;
  }
  if (
    (draft().inspectOnly || locked(draft())) &&
    (button.hasAttribute("data-resolve") ||
      button.dataset.mark ||
      button.dataset.rework)
  ) {
    return toast("这项操作将生成新副本，请先关闭输入框的“仅检查”。");
  }
  if (button.hasAttribute("data-resolve") && turn) {
    if (running() || S.posting) return toast("当前对话正在处理其他要求。");
    if (!S.provider) return toast("请先配置模型接入。");
    const id = S.id,
      d = draft();
    if (d.text.trim() || d.files.length || d.sample || d.reuse.length)
      return toast("请先处理输入框中的草稿。");
    const body = modal("补齐字段规则");
    confirmFields(body, turn, S.meta.methods, async (reply, count) => {
      if (id !== S.id || S.page !== "chat" || running() || S.posting)
        throw new Error("对话状态已变化，请重新打开。");
      d.text =
        "已为 " +
        Object.keys(reply.selections).length +
        " 份文件确认 " +
        count +
        " 项字段规则，请继续处理。";
      d.fieldReply = { reply, text: d.text };
      d.key = null;
      body.closest("dialog").close();
      await submit();
    });
    return;
  }
  if (button.dataset.checks) {
    const check = turn?.work_items.find((i) => i.job === button.dataset.checks);
    if (check)
      showChecks(modal(check.filename + " · 只读检查"), check, S.meta, {
        base:
          "/api/chats/" +
          S.id +
          "/turns/" +
          turnId +
          "/jobs/" +
          check.job +
          "/locations",
        request,
        running: turn.state === "running",
      });
    return;
  }
  const id =
    button.dataset.preview ||
    button.dataset.compare ||
    button.dataset.evidence ||
    button.dataset.rework ||
    button.dataset.mark;
  const artifact = turn?.artifacts.find((a) => a.id === id);
  if (button.dataset.compare && artifact?.review_id) {
    compareLocal(
      { request, esc, modal },
      { ...artifact, id: artifact.review_id },
    );
    return;
  }
  if (!artifact) return;
  if (button.dataset.mark) {
    if (running() || S.posting) return toast("请等本轮处理结束后再补遮。");
    if (!S.provider) return toast("请先配置可用的模型服务。");
    const id = S.id;
    const d = draft();
    if (d.text.trim() || d.files.length || d.sample || d.reuse.length)
      return toast("请先处理输入框中的草稿。");
    const body = modal("框选补遮 · " + artifact.filename);
    const url = "/api/chats/" + id + "/outputs/" + artifact.id + "/preview";
    markCopy(body, artifact, url, async (drawing) => {
      if (id !== S.id || S.page !== "chat" || running() || S.posting)
        throw new Error("当前对话已变化，请重新打开。");
      const index = S.chat.sources.findIndex((x) => x.id === artifact.job);
      if (index < 0) throw new Error("文件已移除。");
      d.text =
        "保留附件 " +
        S.chat.sources[index].ref +
        " 第 " +
        artifact.revision +
        " 版的遮挡，按我框选的 " +
        drawing.regions.length +
        " 处补遮并生成新版。";
      d.drawing = { ...drawing, text: d.text };
      d.key = null;
      body.closest("dialog").close();
      await submit();
    });
    return;
  }
  if (button.dataset.rework) {
    const index = S.chat.sources.findIndex(
      (source) => source.id === artifact.job,
    );
    if (index < 0) return toast("源文件已移除，请重新上传。");
    if (
      draft().text.trim() ||
      draft().files.length ||
      draft().sample ||
      draft().reuse.length
    )
      return toast("请先处理输入框中的草稿。");
    draft().text =
      "请按附件 " +
      S.chat.sources[index].ref +
      " 第 " +
      artifact.revision +
      " 版的退回意见重做，生成新版。";
    draft().revision = { id: artifact.id, text: draft().text };
    draft().key = null;
    editor();
    $("#prompt").focus();
  } else if (button.dataset.preview)
    preview(artifact).catch((err) => toast(err.message));
  else evidence(artifact);
}
function modal(title) {
  $("#dialogTitle").textContent = title;
  $("#dialogBody").replaceChildren();
  const dlg = $("#dialog");
  $("#toast").hidden = true;
  if (!dlg.open) dlg.showModal();
  return $("#dialogBody");
}
async function preview(a) {
  const url = "/api/chats/" + S.id + "/outputs/" + a.id + "/preview",
    body = modal(a.filename);
  let el;
  if (a.kind === "document") {
    await showDocument(body, url);
  } else {
    el = document.createElement(a.kind === "image" ? "img" : "video");
    el.className = "preview";
    if (a.kind === "video") el.controls = true;
    else el.alt = "已核验的图片副本";
    el.src = url;
    body.append(el);
    if (a.kind === "video") attachTimeline(el, a.evidence.report.timeline);
  }
}
function pair(k, v) {
  return (
    "<div class='pair'><span>" +
    esc(k) +
    "</span><span>" +
    esc(v) +
    "</span></div>"
  );
}
function evidence(a) {
  const ev = a.evidence,
    report = ev.report,
    policy = ev.policy;
  const rows = [
    ["输入格式", ev.format.toUpperCase()],
    ["副本版本", "v" + a.revision],
    ["执行方式", ev.runtime === "sdk" ? "Agents SDK" : "本地自动"],
    ["核验结果", reportText(a)],
  ];
  if (ev.engine)
    rows.push(["实际模型", ev.engine.provider + " / " + ev.engine.model]);
  if (ev.integrity?.source) {
    rows.push(["源文件 SHA-256", ev.integrity.source]);
  }
  if (ev.integrity?.output) {
    rows.push(["副本 SHA-256", ev.integrity.output]);
  }
  if (a.review_state)
    rows.push(["交付状态", statusNames[a.review_state] || "自动放行"]);
  if (a.review_reason) rows.push(["复核意见", a.review_reason]);
  if (report.project_requirements) {
    const p = report.project_requirements;
    rows.push([
      "项目要求",
      "v" +
        p.version +
        " · " +
        (p.requires_human_review ? "须人工复核" : "沿用全局复核"),
    ]);
    if (a.kind === "document" && p.document_full_mask.length)
      rows.push(["项目要求全遮", p.document_full_mask.join("、")]);
  }
  if (report.base_revision)
    rows.push(
      ["补遮基础版本", "v" + report.base_revision],
      ["本次增加的选区", report.added_regions + " 个"],
    );
  if (report.plate_detection) {
    rows.push(
      ["实体车牌遮挡", report.plate_frames + " 帧"],
      ["输出车牌复扫", report.residual_plate_checks + " 帧"],
    );
  }
  if (a.kind === "document") {
    rows.push(
      ["知识库", policy.name + " v" + policy.version],
      ...documentFacts(report),
    );
    const rules = { ...policy.rules, ...ev.settings.overrides };
    for (const [name, n] of Object.entries(ev.recognition)) {
      const method = ev.effective_methods?.[name];
      rows.push([
        name,
        n + " 项" + (method ? " · " + (S.meta.methods[method] || method) : ""),
      ]);
    }
    if (!ev.effective_methods) {
      for (const [k, v] of Object.entries(rules)) {
        rows.push([S.meta.fields[k] || k, S.meta.methods[v] || v]);
      }
    }
  } else {
    rows.push(...documentFacts(report));
    for (const [k, n] of Object.entries(report.hits || {})) {
      if (
        k === "车标" &&
        report.car_logo_detection &&
        report.car_logo_frames != null
      )
        continue;
      rows.push([k, n + " 处次"]);
    }
    const w = ev.settings.window;
    if (w?.end) rows.push(["自动识别时段", w.start + "–" + w.end + " 秒"]);
    if (ev.settings.regions?.length)
      rows.push(["指定选区", ev.settings.regions.length + " 个"]);
    (report.zone_checks || []).forEach((z, i) => {
      rows.push([
        "框内识别 · 选区 " + (i + 1),
        a.kind === "image"
          ? z.covered
            ? "命中目标"
            : "未命中"
          : "检查 " + z.checked + " 帧，命中 " + z.covered + " 帧",
      ]);
    });
    if (report.preserved_background)
      rows.push(["遮挡区域外的像素", "与源图一致"]);
  }
  for (const r of ev.knowledge || [])
    rows.push([
      "建档规则 · " + r.name,
      (r.enabled ? "已启用" : "已停用") + " · v" + r.version,
    ]);
  const body = modal("执行依据");
  body.innerHTML = rows.map((x) => pair(...x)).join("");
  if (a.kind === "document" && released(a)) {
    const source = S.chat.sources.find((s) => s.id === a.job)?.ref;
    if (!source) return;
    const use = document.createElement("button");
    use.type = "button";
    use.className = "act primary";
    use.dataset.baseVersion = String(a.revision);
    use.textContent = "沿用此版规则继续修改";
    use.style.marginTop = "14px";
    use.onclick = () => {
      const current = draft();
      if (
        current.text.trim() ||
        current.files.length ||
        current.sample ||
        current.reuse.length ||
        current.inspectOnly ||
        locked(current)
      )
        return toast("请先处理输入框里的草稿或关闭仅检查。");
      current.text =
        "请沿用附件 " +
        source +
        " 第 " +
        a.revision +
        " 版的字段规则，生成新版。";
      current.key = null;
      body.closest("dialog").close();
      editor();
      $("#prompt").focus();
    };
    body.append(use);
  }
}
async function poll(id, epoch, force = false) {
  clearTimeout(S.timer);
  try {
    const data = await request("/api/chats/" + id);
    if (S.id !== id || S.epoch !== epoch) return;
    const wasBusy = running();
    // Keep the focused controls and expanded details in place on unchanged polls.
    const changed =
      force ||
      data.archived !== S.chat?.archived ||
      JSON.stringify(data.turns) !== JSON.stringify(S.chat?.turns);
    S.chat = data;
    if (force && Boolean(data.archived) !== S.archivedList)
      historyMode(Boolean(data.archived));
    if (wasBusy?.id === S.stopping && !running()) S.stopping = null;
    $("#where").textContent = "聊天";
    $("#conversationTitle").textContent = data.title;
    $("#conversationTitle").title = data.title;
    if (changed) conversation(force);
    if (running()) S.timer = setTimeout(() => poll(id, epoch), 750);
    else if (wasBusy || force) await syncHistory();
  } catch (err) {
    if (S.id === id && S.epoch === epoch) {
      toast(err.message);
      if (err.status === 404) {
        go("new");
        return;
      }
      S.timer = setTimeout(() => poll(id, epoch), 2000);
    }
  }
}
async function previewDraft() {
  const d = draft();
  const question = outgoingText(d);
  const body = modal("发送前的隐私预览");
  body.replaceChildren();
  const dialog = body.closest("dialog");
  const panel = document.createElement("section");
  panel.className = "privacy-card";
  body.append(panel);
  function add(tag, text, cls = "") {
    const el = document.createElement(tag);
    el.className = cls;
    el.textContent = text;
    panel.append(el);
    return el;
  }
  add("span", "本机预览 · 不调用模型", "privacy-local");
  if (!question && !d.files.length && !d.reuse.length && !d.sample) {
    add(
      "p",
      "先在输入框填写问题或选择附件。把需要处理的正文放在“原文：”后面，或用代码块框住，系统会把它们作为本机附件。",
    );
    return;
  }
  d.previewId = S.id || d.previewId || uuid();
  const structured = [d.fieldReply, d.drawing, d.revision].some(
    (x) => x?.text === question,
  );
  const loading = add("p", "正在本机检查本轮提问…");
  let item;
  try {
    item = await request("/api/chats/" + d.previewId + "/privacy-preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text: question,
        inspect_only: d.inspectOnly || locked(d),
        extensions: serialize(d),
        sample: d.sample,
        structured,
        files: d.files.map((f) => f.name),
        existing: d.reuse.map((f) => f.id),
      }),
    });
  } catch (e) {
    loading.textContent = e.message;
    return;
  }
  if (!panel.isConnected || !dialog.open) return;
  loading.remove();
  const p = S.meta.providers.find((p) => p.id === S.provider);
  add("h3", "本轮提问");
  add("pre", item.model_message, "privacy-question");
  add(
    "div",
    (p ? p.label + " · " + p.model : "尚未选择模型") +
      " · " +
      (item.inspect_only ? "仅检查" : "由助手判断是否执行"),
    "privacy-caption",
  );
  if (d.requireBundle && !$("#bundleChoice").hidden)
    add("p", "整批文件全部核验并放行后才会提供打包下载。");
  const details = item.extensions;
  if (details?.warning) add("p", details.warning, "ext-message is-error");
  if (details?.skill || details?.tools.length || details?.automatic.length) {
    add("h3", "本轮扩展");
    if (details.skill) {
      const skill = details.skill;
      add(
        "p",
        skill.title +
          " · v" +
          skill.version +
          " 的以下指令会提供给模型。" +
          (skill.references
            ? skill.references + " 份参考资料可能按需读取。"
            : ""),
      );
      add("pre", skill.instructions, "privacy-question");
    }
    if (details.automatic.length)
      add(
        "p",
        "以下 Skill 的名称和简介可能提供给模型，匹配后才加载正文。可在扩展选择器中为本轮关闭自动匹配。",
      );
    if (details.automatic.length)
      add("pre", details.automatic.join("、"), "privacy-question");
    for (const tool of details.tools)
      add(
        "p",
        tool.name +
          " / " +
          tool.tool +
          " · v" +
          tool.version +
          " 将把查询参数发往 " +
          tool.url +
          "，处理后的结果会提供给模型。",
      );
  }
  add("h3", "本机附件与名称");
  if (item.attachments.length) {
    add(
      "p",
      "将有 " +
        item.attachments.length +
        " 份资料保存在本机。" +
        (item.pasted.length
          ? "其中 " +
            item.pasted.length +
            " 份从粘贴内容提取（" +
            item.pasted.join("、") +
            "）。"
          : "") +
        "模型通过文件引用和代号选择工具。",
    );
    const list = add("div", "", "privacy-aliases");
    for (const alias of item.attachments) {
      const chip = document.createElement("code");
      chip.textContent = alias;
      list.append(chip);
    }
  } else add("p", "这一轮没有新增附件。");
  if (item.project_aliases)
    add(
      "p",
      "本轮提问中的 " +
        item.project_aliases +
        " 个已知项目名称已换为项目编号。",
    );
  if (item.extra_count)
    add(
      "p",
      "本次另加 " +
        item.extra_count +
        " 个指定词，仅在本机匹配，随选中的附件保留。未确认命中的副本转人工复核。",
    );
  add("h3", "还会传给模型什么");
  add(
    "p",
    "发送时还会提供工具说明、相关对话、文件类型、规则和工具返回的统计信息。正文、图像和视频由本机工具处理。",
  );
  add(
    "p",
    "请检查上方提问中是否仍有未识别的隐私内容。涉及个人或客户的原文建议单独作为附件。",
    "privacy-tip",
  );
  const actions = add("div", "", "privacy-actions");
  const edit = add("button", "返回修改", "act");
  edit.type = "button";
  edit.onclick = () => {
    dialog.close();
    $("#prompt").focus();
  };
  actions.append(edit);
  if (question && !item.pasted.length && !structured) {
    const separate = add("button", "把输入内容转为本机附件", "act");
    separate.type = "button";
    separate.onclick = () => pasteAsFile(true);
    actions.append(separate);
  }
  const send = add("button", "发送本轮", "act primary");
  send.type = "button";
  send.disabled = Boolean(S.posting || running() || !S.provider);
  send.onclick = () => {
    if (d !== draft() || S.page !== "chat" || outgoingText(d) !== question)
      return;
    dialog.close();
    submit();
  };
  actions.append(send);
}
async function submit() {
  if (S.chat?.archived) return toast("请先恢复对话。");
  if (S.posting || running()) return;
  const d = draft(),
    question = outgoingText(d);
  if (!question && !d.files.length && !d.sample && !d.reuse.length) return;
  const id = S.id || d.previewId || uuid(),
    wasNew = !S.id;
  d.key = d.key || uuid();
  const body = new FormData();
  body.append("text", question);
  body.append("client_key", d.key);
  if (!S.provider) {
    toast("请先配置可用的模型接入，或进入文件工作区执行离线工具。");
    return;
  }
  body.append("runtime", "sdk");
  if (d.inspectOnly || locked(d)) body.append("inspect_only", "true");
  const extensions = serialize(d);
  if (extensions) body.append("extensions", extensions);
  if (d.requireBundle && !$("#bundleChoice").hidden)
    body.append("require_bundle", "true");
  body.append("provider", S.provider);
  if (
    d.fieldReply &&
    d.fieldReply.text === question &&
    !d.files.length &&
    !d.reuse.length &&
    !d.sample
  )
    body.append("field_reply", JSON.stringify(d.fieldReply.reply));
  if (
    d.drawing &&
    d.drawing.text === question &&
    !d.files.length &&
    !d.sample &&
    !d.reuse.length
  )
    body.append(
      "drawing",
      JSON.stringify({ output: d.drawing.output, regions: d.drawing.regions }),
    );
  if (
    d.revision &&
    question === d.revision.text &&
    !d.files.length &&
    !d.sample &&
    !d.reuse.length
  )
    body.append("revision_target", d.revision.id);
  if (d.sample) body.append("sample", d.sample);
  for (const file of d.reuse) body.append("existing", file.id);
  d.files.forEach((f) => body.append("files", f, f.name));
  if (wasNew) {
    S.drafts.set(id, d);
    S.drafts.delete("new");
    S.id = id;
    window.history.replaceState(null, "", "#c/" + id);
  }
  const epoch = S.epoch;
  S.posting = id;
  editor();
  try {
    await request("/api/chats/" + id + "/turns", { method: "POST", body });
    S.drafts.set(id, blank());
    if (S.id === id && epoch === S.epoch) {
      await Promise.all([
        poll(id, epoch, true),
        syncHistory(),
        fillSources(epoch),
      ]);
    }
  } catch (err) {
    if (
      wasNew &&
      S.id === id &&
      !S.chat &&
      err.status >= 400 &&
      err.status < 500
    ) {
      S.drafts.set("new", d);
      S.drafts.delete(id);
      S.id = null;
      window.history.replaceState(null, "", "#new");
    }
    toast(err.message);
  } finally {
    S.posting = null;
    if (S.page === "chat") editor();
  }
}
function useFile(file) {
  const files = Array.isArray(file) ? file : [file];
  if (!files.length || files.length > maxFiles())
    return toast("一次可选择 1 至 " + maxFiles() + " 份源文件。");
  const text =
    files.length > 1
      ? "按知识库分别生成这 " + files.length + " 份文件的外发版。"
      : "按知识库生成这份文件的外发版。";
  S.drafts.set("new", { ...blank(), reuse: files, text });
  go("new");
}
function useScene(scene) {
  S.drafts.set("new", { ...blank(), sample: scene.id, text: scene.prompt });
  go("new");
}
let extensionDraft = null;
function useExtension(choice) {
  const target = extensionDraft || "new";
  const d = S.drafts.get(target) || blank();
  addChoice(d, choice);
  S.drafts.set(target, d);
  extensionDraft = null;
  go(target === "new" ? "new" : "c/" + target);
}
async function library(page, tab) {
  await showPortal({
    page,
    tab,
    host: $("#library"),
    request,
    esc,
    icon,
    modal,
    toast,
    go,
    useFile,
    useScene,
    useExtension,
    manageModels,
    providers: S.meta.providers,
    active: S.provider,
    meta: S.meta,
  });
}
async function fillSources(epoch) {
  const select = $("#sourcePick");
  const files = await request("/api/jobs?sources_only=true");
  if (epoch !== S.epoch) return;
  select.replaceChildren(
    new Option("选择已有附件", ""),
    new Option("粘贴本机原文…", "paste"),
  );
  const ex = document.createElement("optgroup");
  ex.label = "合成示例";
  for (const [id, name] of Object.entries({
    document: "客户联系清单（示例）.txt",
    xlsx: "售后回访工作簿（示例）.xlsx",
    docx: "维修记录与联络卡（示例）.docx",
    pptx: "回访交接与隐藏页（示例）.pptx",
    pdf: "文字与扫描混合（示例）.pdf",
    image: "联系卡（示例）.png",
    video: "路测片段（示例）.mp4",
  }))
    ex.append(new Option(name, "sample:" + id));
  select.append(ex);
  for (const f of files)
    select.add(
      new Option(
        (f.project_name ? f.project_name + " / " : "") + f.filename,
        f.id,
      ),
    );
  select.onchange = () => {
    const v = select.value,
      d = draft();
    if (v === "paste") {
      editor();
      pasteAsFile();
      return;
    }
    const isSample = v.startsWith("sample:");
    const count = d.files.length + d.reuse.length + Number(Boolean(d.sample));
    if (v && count >= maxFiles() && !(isSample && d.sample)) {
      toast("每条消息最多 " + maxFiles() + " 个附件。");
      editor();
      return;
    }
    if (!v) d.sample = "";
    else if (isSample) d.sample = v.slice(7);
    else if (d.reuse.some((x) => x.id === v)) toast("已添加该文件。");
    else {
      const file = files.find((f) => f.id === v);
      if (file) d.reuse.push(file);
    }
    d.key = null;
    editor();
  };
}
async function navigate() {
  clearTimeout(S.timer);
  const epoch = ++S.epoch,
    route = location.hash.slice(1) || "new";
  if (route.startsWith("job/") || route === "jobs" || route === "policies") {
    location.replace("/workbench#" + route);
    return;
  }
  const [section, subtab] = route.split("/");
  S.page = ["files", "rules", "automations"].includes(section)
    ? section
    : "chat";
  if (section !== "rules" || !["skills", "mcp"].includes(subtab))
    extensionDraft = null;
  all("[data-section]").forEach((b) =>
    b.classList.toggle(
      "active",
      section === "rules" && b.dataset.section === subtab,
    ),
  );
  const target = /^c\/([a-f0-9]{32})(?:\/t\/([a-f0-9]{32}))?$/.exec(route);
  S.id = target?.[1] || null;
  S.chat = null;
  $("#chatView").hidden = S.page !== "chat";
  $("#library").hidden = S.page === "chat";
  all("[data-nav]").forEach((b) =>
    b.classList.toggle("active", b.dataset.nav === S.page),
  );
  if (S.page === "chat") $("#where").setAttribute("role", "heading");
  else $("#where").removeAttribute("role");
  $("#where").textContent = {
    chat: "聊天",
    files: "Agent工作后台",
    automations: "自动化任务",
    rules: "Agent 能力中心",
  }[S.page];
  renderHistory();
  if (S.page !== "chat") {
    await library(S.page, subtab);
    return;
  }
  $("#conversationTitle").textContent = "新对话";
  $("#conversationTitle").removeAttribute("title");
  await fillSources(epoch);
  if (epoch !== S.epoch) return;
  conversation(true);
  if (S.id) {
    await poll(S.id, epoch, true);
    if (target?.[2] && epoch === S.epoch) {
      const turn = $("#stream [data-turnid='" + target[2] + "']");
      if (turn)
        requestAnimationFrame(() => {
          turn.classList.add("located");
          turn.scrollIntoView({ block: "center" });
        });
    }
  } else $("#prompt").focus({ preventScroll: true });
}
function updateModels(items) {
  S.meta.providers = items;
  const sel = $("#mode");
  sel.replaceChildren();
  for (const p of items) {
    const option = new Option(
      p.label + " · " + p.model + (p.configured ? "" : "（待配置）"),
      p.id,
    );
    option.disabled = !p.configured;
    sel.add(option);
  }
  const available = items.filter((p) => p.configured);
  const wanted =
    sessionStorage.getItem("chat-provider") || S.meta.default_provider;
  S.provider =
    (
      available.find((p) => p.id === wanted) ||
      available.find((p) => p.id === S.meta.default_provider) ||
      available[0]
    )?.id || "";
  sel.value = S.provider;
  $("#offlineNotice").hidden = Boolean(S.provider);
  if (!S.provider) {
    sel.add(new Option("需要配置语言模型", "", false, true));
  }
}
async function manageModels() {
  const items = await request("/api/models");
  const body = modal("模型接入");
  body.innerHTML =
    "<p class='meta'>凭证由服务端环境变量提供。请只填写变量名，在本机设置相应的环境变量并重启服务。</p><form id='profileForm' class='profiles'><label>接入配置<select id='profilePick'></select></label><label>接入 ID<input name='id' required></label><label>显示名称<input name='label' required></label><label>协议<select name='protocol'><option value='responses'>OpenAI Responses</option><option value='chat_completions'>OpenAI 兼容 · Chat Completions</option></select></label><label>模型 ID<input name='model' required></label><label>Base URL<input name='base_url' required type='url'></label><label>密钥环境变量名<input name='key_env' required></label><div class='row'><button type='submit' class='act primary'>保存接入</button> <a class='act' href='/workbench'>离线文件工具</a></div></form>";
  if (S.meta.harness) {
    const info = document.createElement("p");
    info.className = "meta";
    const limits = S.meta.harness.limits;
    info.textContent =
      "OpenAI Agents SDK · 每条消息共用 " +
      limits.model_calls +
      " 次模型请求、" +
      limits.tool_calls +
      " 次工具调用和 " +
      limits.model_seconds +
      " 秒模型等待时间。";
    body.prepend(info);
  }
  const f = $("#profileForm"),
    pick = $("#profilePick");
  items.forEach((p) =>
    pick.add(
      new Option(
        p.label + " · " + (p.configured ? "已配置" : "缺少凭证"),
        p.id,
      ),
    ),
  );
  pick.add(new Option("新增兼容服务", "+"));
  pick.value = S.provider || items[0]?.id || "+";
  const fill = () => {
    const p = items.find((x) => x.id === pick.value) || {
      id: "",
      label: "",
      protocol: "chat_completions",
      model: "",
      base_url: "",
      key_env: "MASKING_COMPAT_API_KEY",
    };
    for (const k of ["id", "label", "protocol", "model", "base_url", "key_env"])
      f.elements.namedItem(k).value = p[k];
  };
  fill();
  pick.onchange = fill;
  f.onsubmit = async (ev) => {
    ev.preventDefault();
    const data = Object.fromEntries(new FormData(f));
    try {
      await request("/api/models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
      });
      sessionStorage.setItem("chat-provider", data.id);
      updateModels(await request("/api/models"));
      $("#dialog").close();
      if (S.page !== "chat") await navigate();
      else editor();
      toast(
        S.meta.providers.find((item) => item.id === data.id)?.configured
          ? "模型接入已保存"
          : "配置已保存。请设置对应环境变量并重启服务。",
      );
    } catch (err) {
      toast(err.message);
    }
  };
}
function openExtensions(prior = null) {
  if (S.posting) return;
  pickExtensions(
    {
      esc,
      icon,
      modal,
      toast,
      request,
      meta: S.meta,
      manage: (key) => {
        extensionDraft = S.id || "new";
        go("rules/" + key);
      },
    },
    draft(),
    editor,
    prior,
  ).catch((e) => toast(e.message));
}
async function init() {
  all("[data-icon]").forEach((el) => (el.innerHTML = icon(el.dataset.icon)));
  S.meta = await request("/api/info");
  $("#chooseFile").title = "每轮最多 " + maxFiles() + " 份资料";
  $("#prompt").maxLength = S.meta.limits?.message || 64000;
  updateModels(S.meta.providers);
  $("#mode").onchange = () => {
    S.provider = $("#mode").value;
    sessionStorage.setItem("chat-provider", S.provider);
  };
  $("#manageModels").onclick = () =>
    manageModels().catch((e) => toast(e.message));
  $("#online").textContent = "本地服务在线";
  if (S.meta.version) $("#buildVersion").textContent = "v" + S.meta.version;
  $("#toggleHistory").onclick = () => {
    const hist = $("#history");
    hist.hidden = !hist.hidden;
    $("#toggleHistory").setAttribute("aria-expanded", String(!hist.hidden));
  };
  $("#archiveToggle").onclick = () => {
    historyMode(!S.archivedList);
    syncHistory().catch((e) => toast(e.message));
  };
  $("#restoreCurrent").onclick = () => {
    if (S.chat?.archived) changeChat(S.chat, "restore");
  };
  $("#newChat").onclick = () => {
    if (S.archivedList) {
      historyMode(false);
      syncHistory().catch((e) => toast(e.message));
    }
    S.drafts.set("new", blank());
    go("new");
  };
  all("[data-nav]").forEach(
    (b) =>
      (b.onclick = () =>
        go(
          b.dataset.nav === "chat"
            ? S.items[0]
              ? "c/" + S.items[0].id
              : "new"
            : b.dataset.nav,
        )),
  );
  $("#menu").onclick = () => openNav(true);
  $("#scrim").onclick = () => openNav(false);
  $("#findHistory").onclick = () => {
    const f = $("#historySearch");
    f.hidden = !f.hidden;
    if (!f.hidden) {
      $("#history").hidden = false;
      $("#toggleHistory").setAttribute("aria-expanded", "true");
      f.focus();
    } else {
      f.value = "";
      renderHistory();
    }
  };
  $("#historySearch").oninput = renderHistory;
  $("#historySearch").onkeydown = (e) => {
    if (e.isComposing) return;
    if (e.key === "Enter") $("#history [data-hit-turn]")?.click();
    if (e.key === "Escape") $("#findHistory").click();
  };
  all("[data-section]").forEach(
    (link) => (link.onclick = () => openNav(false)),
  );
  $("#bundleOnly").onchange = (e) => {
    draft().requireBundle = e.target.checked;
    draft().key = null;
  };
  $("#chooseExtensions").onclick = () => openExtensions();
  $("#chooseFile").onclick = () => $("#upload").click();
  $("#privacyPreview").onclick = previewDraft;
  $("#inspectOnly").onclick = () => {
    const d = draft();
    if (d.revision && d.revision.text === d.text)
      return toast("当前草稿是复核重做请求，请先修改要求。");
    d.inspectOnly = !d.inspectOnly;
    d.key = null;
    editor();
  };
  $("#upload").onchange = (ev) => {
    attach([...ev.target.files]);
    ev.target.value = "";
  };
  $("#prompt").onpaste = pasteClipboard;
  $("#prompt").oninput = () => {
    const d = draft();
    d.text = $("#prompt").value;
    d.key = null;
    resize();
    editor();
  };
  const mention = bindSkillMentions({
    input: $("#prompt"),
    draft,
    request,
    refresh: editor,
    esc,
    go,
    toast,
  });
  $("#prompt").onkeydown = (ev) => {
    if (mention(ev)) return;
    if (!ev.isComposing && ev.key === "." && (ev.ctrlKey || ev.metaKey)) {
      ev.preventDefault();
      openExtensions();
      return;
    }
    if (
      ev.key === "Enter" &&
      !ev.shiftKey &&
      !ev.isComposing &&
      ev.keyCode !== 229
    ) {
      ev.preventDefault();
      submit();
    }
  };
  $("#composer").onsubmit = (ev) => {
    ev.preventDefault();
    submit();
  };
  $("#stopTurn").onclick = stopTurn;
  $("#stream").onclick = onStreamClick;
  const area = $("#chatView");
  area.ondragover = (ev) => {
    if (ev.dataTransfer.types.includes("Files")) {
      ev.preventDefault();
      $("#composer").classList.add("over");
    }
  };
  area.ondragleave = () => $("#composer").classList.remove("over");
  area.ondrop = (ev) => {
    ev.preventDefault();
    $("#composer").classList.remove("over");
    if (S.chat?.archived) return toast("请先恢复对话。");
    if (ev.dataTransfer.files.length) attach([...ev.dataTransfer.files]);
  };
  all("[data-sample]").forEach(
    (b) =>
      (b.onclick = () => {
        if (!S.provider) {
          manageModels().catch((e) => toast(e.message));
          return;
        }
        const d = draft();
        if (d.files.length || d.text.trim() || d.reuse.length || d.sample) {
          toast(
            "当前有未发送的内容。请在新对话中试用示例，或从附件栏添加示例。",
          );
          $("#prompt").focus();
          return;
        }
        d.files = [];
        d.reuse = [];
        d.sample = b.dataset.sample;
        d.text = samplePrompt[d.sample];
        d.key = null;
        editor();
        submit();
      }),
  );
  $("#closeDialog").onclick = () => $("#dialog").close();
  $("#dialog").onclose = () => {
    if (!$("#dialog").open) $("#dialogBody").replaceChildren();
  };
  window.addEventListener("hashchange", () =>
    navigate().catch((err) => toast(err.message)),
  );
  await syncHistory();
  if (!location.hash && S.items.length)
    window.history.replaceState(null, "", "#c/" + S.items[0].id);
  await navigate();
}
init().catch((err) => {
  $("#online").textContent = "连接未就绪";
  toast(err.message);
});
