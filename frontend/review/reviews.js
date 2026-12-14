import { showDocument, documentFacts, attachTimeline } from "../preview/preview.js";
import { compareLocal, receiptLink } from "./receipts.js";

export const reviewLabels = {
  pending: "待复核",
  approved: "已通过",
  direct: "自动放行",
  rejected: "已退回",
  revoked: "已撤回",
  blocked: "已拦截",
};
const events = {
  pending: "提交复核",
  approved: "复核通过",
  direct: "自动放行",
  rejected: "退回",
  revoked: "撤回",
  enabled: "开启逐份复核",
  disabled: "关闭逐份复核",
  download: "下载",
  preview: "预览",
  compare: "核对本地副本",
  receipt: "导出交付核对单",
};
const dateTime = (seconds) =>
  new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
const kinds = { document: "文档", image: "图片", video: "视频" };

function evidence(item) {
  const r = item.report || {};
  const rows = [
    ["生成时间", dateTime(item.created)],
    ["执行模型", item.model],
    [
      "项目要求",
      r.project_requirements &&
        "v" +
          r.project_requirements.version +
          " · " +
          (r.project_requirements.requires_human_review
            ? "须人工复核"
            : "沿用全局复核"),
    ],
    [
      "文档全遮字段",
      item.kind === "document" &&
        r.project_requirements?.document_full_mask?.join("、"),
    ],
    [
      "实际规则",
      Object.entries(item.methods || {})
        .map(([key, method]) => key + " · " + method)
        .join("，"),
    ],
    [
      "知识库",
      item.policy
        ? item.policy + (item.policy_version ? " v" + item.policy_version : "")
        : null,
    ],
    [
      "自动核验",
      r.passed === true ? "通过" : r.passed === false ? "未通过" : null,
    ],
    [
      "字段处理",
      r.changed != null
        ? `替换 ${r.changed} 项 · 保留 ${r.preserved ?? 0} 项`
        : null,
    ],
    [
      "画面处理",
      r.frames ? `共 ${r.frames} 帧 · ${r.covered_frames} 帧含遮挡` : null,
    ],
    [
      "识别结果",
      Object.entries(r.detected || r.hits || {})
        .map(([k, n]) => `${k} ${n}`)
        .join(" · "),
    ],
    [
      "车牌复扫",
      r.residual_plate_checks ? r.residual_plate_checks + " 帧" : null,
    ],
    ["音轨", r.audio_removed ? "已移除" : null],
    ...documentFacts(r),
    ["SHA-256", item.digest],
    ["复核意见", item.reason],
  ];
  return rows.filter(([, value]) => value);
}

export async function showReviews(
  dest,
  { request, toast, esc, modal, icon },
  write,
  live,
) {
  const find = (selector) => dest.querySelector(selector);
  let selected = location.hash.split("/")[2] || "";
  let data;
  let busy = false;
  dest.innerHTML = `
    <section class="sheet review-setting">
      <span class="square purple" aria-hidden="true">${icon("proof")}</span>
      <div class="grow">
        <h3>新结果逐份复核</h3>
        <p class="caption">开启后，新生成的副本通过自动核验和人工复核后才可下载。关闭后仍执行<a href="#files/projects">项目要求</a>中的逐份复核。</p>
      </div>
      <span id="modeStatus"></span>
      <button type="button" role="switch" id="reviewMode" aria-label="新结果逐份复核" disabled></button>
    </section>
    <section class="sheet review-work">
      <div class="libhead">
        <h2>复核队列 <span id="pendingCount" class="tag" aria-live="polite"></span></h2>
        <div class="review-actions"><button id="verifyLocal" type="button" class="linebtn">核对本地副本</button>
        <button id="reviewRefresh" type="button" class="text-button">刷新</button></div>
      </div>
      <div id="reviewNotice" role="alert" hidden></div>
      <p id="reviewChanged" class="caption" role="status" hidden>队列有更新。当前复核意见已保留，可以稍后刷新。</p>
      <div class="review-columns">
        <div>
          <div class="review-filters">
            <input type="search" id="reviewSearch" placeholder="搜索文件名" aria-label="搜索复核文件名">
            <select id="reviewFilter" aria-label="复核状态">
              <option value="">全部状态</option>
              ${Object.entries(reviewLabels)
                .map(([s, label]) => `<option value="${s}">${label}</option>`)
                .join("")}
            </select>
          </div>
          <div id="reviewList" class="review-list"></div>
        </div>
        <div id="reviewDetail" class="review-detail"></div>
      </div>
    </section>
    <section class="sheet">
      <div class="libhead">
        <h2>审计记录</h2>
        <a class="review-export" href="/api/reviews/export" download>${icon("down")} 导出全部 CSV</a>
      </div>
      <label class="audit-scope"><input type="checkbox" id="auditSelected">仅看选中副本 <span id="auditLimit"></span></label>
      <div id="reviewAudit"></div>
    </section>`;
  const mode = find("#reviewMode");
  const filter = find("#reviewFilter");
  const search = find("#reviewSearch");
  const list = find("#reviewList");
  const detail = find("#reviewDetail");
  const notice = find("#reviewNotice");
  const auditSelected = find("#auditSelected");
  const stamp = (s) =>
    `<span class="tag review-state" data-status="${esc(s)}">${esc(reviewLabels[s] || s)}</span>`;

  function rememberSelection() {
    const next = selected
      ? "#files/review/" + encodeURIComponent(selected)
      : "#files/review";
    if (location.hash !== next) window.history.replaceState(null, "", next);
  }

  function audit() {
    if (!data) return;
    const entries = data.events.filter(
      (e) => !auditSelected.checked || e.review === selected,
    );
    find("#auditLimit").textContent =
      data.events.length >= 200 ? "· 范围为最近 200 条记录" : "";
    find("#reviewAudit").innerHTML =
      entries
        .map(
          (e) => `
      <div class="review-entry">
        <span>${esc(dateTime(e.at))}</span>
        <strong>${esc(events[e.action] || e.action)}</strong>
        <span>${esc(e.filename || "工作区")}</span>
        <span>${esc(e.reason || "")}</span>
      </div>`,
        )
        .join("") || '<div class="emptyrow">暂无审计记录</div>';
  }

  function renderDetail(item) {
    if (!item) {
      detail.innerHTML = "";
      return;
    }
    const pending = item.state === "pending";
    const hits = pending && item.chat ? item.report?.review_hits || [] : [];
    const released = ["approved", "direct"].includes(item.state);
    const actions = pending
      ? '<button type="button" data-decision="rejected" class="linebtn">退回</button><button type="button" data-decision="approved" class="primarybtn">通过并放行</button>'
      : released
        ? '<button type="button" data-decision="revoked" class="linebtn">撤回放行</button>'
        : "";
    detail.innerHTML = `
      <div class="libhead"><h3>${esc(item.filename)}</h3>${stamp(item.state)}</div>
      <div class="review-actions">
        ${item.preview_url ? `<button type="button" class="lightbtn" id="reviewPreview">${icon("eye")}预览副本</button>` : ""}
        ${released && item.download_url ? `<a href="${esc(item.download_url)}" download>下载副本</a>` : ""}
        <button id="verifyVersion" type="button" class="linebtn">核对此版</button>
        ${receiptLink(item.id, esc)}
        ${item.chat ? `<a href="#c/${esc(item.chat)}">查看对话</a>` : ""}
      </div>
      <dl>${evidence(item)
        .map(([key, value]) => `<dt>${esc(key)}</dt><dd>${esc(value)}</dd>`)
        .join("")}</dl>
      ${hits.length ? `<details class="review-hits">
        <summary>逐项复核 · ${hits.length} 处可加强遮挡</summary>
        <p>勾选后退回，回到对话按意见重做。仅将选中的位置改为全部遮挡。${item.report.review_hits_truncated ? "仅列前 100 处，批量修改请在意见中明确字段。" : ""}</p>
        <div>${hits.map((hit, i) => `<label><input type="checkbox" data-hit="${esc(hit.key)}">
          ${i + 1} · ${esc(hit.where)} · ${esc(hit.label)} · ${esc(hit.method)}</label>`).join("")}</div>
      </details>` : ""}
      ${item.report?.review_mask_count ? `<p>已按复核意见加强遮挡 ${item.report.review_mask_count} 处</p>` : ""}
      ${
        actions
          ? `<label class="inputlabel">${pending ? "复核意见" : "撤回原因"}
        <textarea id="reviewReason" maxlength="300" rows="2" placeholder="${pending ? "退回时请填写原因" : "请填写撤回原因"}"></textarea>
      </label><div class="review-actions">${actions}</div>`
          : ""
      }`;
    if (item.preview_url) find("#reviewPreview").onclick = () => preview(item);
    detail.querySelector(".review-hits")?.addEventListener("change", () => {
      detail.querySelector("[data-decision=approved]").disabled = !!detail.querySelector("[data-hit]:checked");
    });
    find("#verifyVersion").onclick = () =>
      compareLocal({ request, esc, modal }, item);
    detail.querySelectorAll("[data-decision]").forEach(
      (btn) =>
        (btn.onclick = () => {
          const decision = btn.dataset.decision;
          const input = find("#reviewReason");
          const reason = input.value.trim();
          const marks = Array.from(detail.querySelectorAll("[data-hit]:checked"), el => el.dataset.hit);
          if (decision !== "approved" && !reason && !marks.length) {
            input.setCustomValidity("请填写" + events[decision] + "原因。");
            input.oninput = () => input.setCustomValidity("");
            input.reportValidity();
            return;
          }
          send(
            "/api/reviews/" + encodeURIComponent(item.id) + "/decision",
            "POST",
            { decision, reason, version: item.version, marks },
            events[decision] + "成功",
          );
        }),
    );
  }

  function render() {
    if (!data) return;
    const q = search.value.trim().toLowerCase();
    const rows = data.items.filter(
      (item) =>
        (!filter.value || filter.value === item.state) &&
        item.filename.toLowerCase().includes(q),
    );
    const missing =
      selected && !data.items.some((item) => item.id === selected);
    const current =
      !missing &&
      (rows.find((item) => item.id === selected) ||
        rows.find((item) => item.state === "pending") ||
        rows[0]);
    if (missing) {
      notice.textContent = "该副本已移除，请重新选择。";
      notice.hidden = false;
    }
    selected = current?.id || "";
    list.innerHTML =
      rows
        .map(
          (item) => `
      <button type="button" class="review-file" data-review-id="${esc(item.id)}" aria-pressed="${selected === item.id}">
        <strong>${esc(item.filename)}</strong>
        ${stamp(item.state)}
        <small>${esc(kinds[item.kind])} ${item.revision ? "· v" + esc(item.revision) : ""} · ${esc(dateTime(item.created))}</small>
      </button>`,
        )
        .join("") ||
      `<div class="emptyrow">${data.items.length ? "没有符合条件的结果" : "还没有脱敏结果"}</div>`;
    renderDetail(current);
    auditSelected.disabled = !current;
    if (!current) auditSelected.checked = false;
    audit();
  }

  list.onclick = (ev) => {
    const btn = ev.target.closest("[data-review-id]");
    if (!btn || busy) return;
    if (!selected) notice.hidden = true;
    selected = btn.dataset.reviewId;
    list
      .querySelector('[aria-pressed="true"]')
      ?.setAttribute("aria-pressed", "false");
    btn.setAttribute("aria-pressed", "true");
    auditSelected.disabled = false;
    rememberSelection();
    renderDetail(data.items.find((item) => item.id === selected));
    audit();
    if (window.innerWidth <= 950) detail.scrollIntoView({ block: "nearest" });
  };
  search.oninput = filter.onchange = () => {
    render();
    rememberSelection();
  };
  auditSelected.onchange = audit;
  mode.onclick = () =>
    send(
      "/api/reviews/settings",
      "PUT",
      { enabled: !data.settings.enabled, version: data.settings.version },
      data.settings.enabled ? "已关闭逐份复核" : "已开启逐份复核",
    );
  find("#reviewRefresh").onclick = () => send();
  find("#verifyLocal").onclick = () => compareLocal({ request, esc, modal });

  async function send(path, method, body, message) {
    if (busy || !live()) return;
    busy = true;
    dest.inert = true;
    notice.hidden = true;
    const draft = find("#reviewReason")?.value;
    const before = data?.items.find((item) => item.id === selected);
    let committed = false;
    try {
      if (path) {
        await write(path, method, body);
        committed = true;
        if (live()) toast(message);
      }
      const snapshot = await request("/api/reviews");
      if (!live()) return;
      data = snapshot;
      find("#reviewChanged").hidden = true;
      const enabled = data.settings.enabled;
      mode.setAttribute("aria-checked", String(enabled));
      mode.disabled = false;
      find(".review-columns").inert = false;
      find("#modeStatus").textContent = enabled ? "已开启" : "已关闭";
      const count = data.items.filter(
        (item) => item.state === "pending",
      ).length;
      find("#pendingCount").textContent = count + " 份待复核";
      render();
      if (
        draft &&
        selected === before?.id &&
        data.items.find((item) => item.id === selected)?.version ===
          before.version &&
        find("#reviewReason")
      ) {
        find("#reviewReason").value = draft;
      }
      const active = list.querySelector('[aria-pressed="true"]');
      if (active) list.scrollTop = active.offsetTop;
    } catch (error) {
      if (!live()) return;
      notice.textContent = committed
        ? "已保存，请刷新查看最新记录。"
        : error.status === 409 && !error.message.includes("刷新")
          ? error.message + " 请刷新后重试。"
          : error.message;
      notice.hidden = false;
      if (committed || error.status === 409) {
        mode.disabled = true;
        find(".review-columns").inert = true;
      }
    } finally {
      dest.inert = false;
      busy = false;
    }
  }

  async function preview(item) {
    const body = modal(item.filename);
    const dlg = body.closest("dialog");
    dlg.addEventListener(
      "close",
      async () => {
        if (!live()) return;
        try {
          const snapshot = await request("/api/reviews");
          if (!live() || busy) return;
          data.events = snapshot.events;
          audit();
        } catch (err) {
          if (live()) toast(err.message);
        }
      },
      { once: true },
    );
    if (item.kind === "document") {
      await showDocument(body, item.preview_url);
    } else {
      const media = document.createElement(
        item.kind === "video" ? "video" : "img",
      );
      media.className = "preview";
      if (item.kind === "video") media.controls = true;
      else media.alt = "脱敏副本";
      media.onerror = () => media.replaceWith("预览未能加载，请刷新核对状态。");
      media.src = item.preview_url;
      body.append(media);
      if (item.kind === "video") attachTimeline(media, item.report?.timeline);
    }
  }
  await send();
  const watch = async () => {
    if (!live()) return;
    try {
      if (
        busy ||
        !data ||
        document.hidden ||
        document.querySelector("dialog[open]")
      )
        return;
      const { stamp } = await request("/api/reviews/changes");
      if (!live() || busy || stamp === data.stamp) return;
      const input = find("#reviewReason");
      if (
        input?.value ||
        dest.contains(document.activeElement) ||
        document.querySelector("dialog[open]")
      ) {
        find("#reviewChanged").hidden = false;
        return;
      }
      await send();
    } catch {
      // A transient refresh failure must not interrupt a review currently being edited.
    } finally {
      if (live()) setTimeout(watch, 3200);
    }
  };
  if (live()) setTimeout(watch, 2100);
}
