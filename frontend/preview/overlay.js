// Coordinates are fractions of the displayed copy, never CSS pixels from the entire dialog.
export function markCopy(container, artifact, source, submit) {
  const video = artifact.kind === "video";
  const group = document.createElement("section");
  group.className = "paint-editor";
  group.innerHTML =
    '<p class="paint-hint">在第 ' +
    Number(artifact.revision) +
    " 版上拖出矩形，保留已有遮挡。" +
    (video ? "可以先定位画面，再为每个选区指定时段。" : "") +
    "</p>" +
    '<div class="paint-area"><div class="paint-frame"><div class="paint-layer" aria-label="拖动添加遮挡"></div></div></div>' +
    (video
      ? '<div class="paint-position"><button type="button" class="linebtn" data-play>播放</button>' +
        '<input aria-label="预览时间" type="range" min="0" max="0" step="0.01" value="0" data-seek><output data-time></output></div>' +
        '<div class="paint-range"><label><input type="checkbox" checked data-whole> 全片</label>' +
        '<label>开始（秒）<input type="number" step="0.01" min="0" value="0" data-from disabled></label>' +
        '<label>结束（秒）<input type="number" step="0.01" min="0" data-to disabled></label>' +
        '<button type="button" class="text-button" data-set-start>从当前画面开始</button></div>'
      : "") +
    '<div class="paint-list" aria-label="已选区域"></div>' +
    '<div class="paint-foot"><span role="status" class="paint-message">正在载入已核验副本…</span>' +
    '<button type="button" class="primarybtn" data-commit disabled>生成补遮版</button></div>';
  container.replaceChildren(group);
  const find = (selector) => group.querySelector(selector);
  const item = document.createElement(video ? "video" : "img");
  item.className = "paint-source";
  item.draggable = false;
  const layer = find(".paint-layer"),
    list = find(".paint-list"),
    commit = find("[data-commit]"),
    message = find(".paint-message");
  find(".paint-frame").prepend(item);
  let dragging = null;
  let ready = false;
  const boxes = [];
  const time = () => (video ? item.currentTime || 0 : 0);
  function drawBox(rect, index, active) {
    const box = document.createElement("span");
    box.className = "paint-box" + (active ? " previewing" : "");
    Object.assign(box.style, {
      left: rect.x * 100 + "%",
      top: rect.y * 100 + "%",
      width: rect.w * 100 + "%",
      height: rect.h * 100 + "%",
    });
    box.textContent = String(index + 1);
    layer.append(box);
  }
  function paint() {
    layer.replaceChildren();
    const now = time();
    boxes.forEach((box, index) => {
      if (!video || (now >= box.start && (box.end === null || now < box.end)))
        drawBox(box, index, false);
    });
    if (dragging?.rect) drawBox(dragging.rect, boxes.length, true);
  }
  function refresh() {
    list.replaceChildren();
    boxes.forEach((box, index) => {
      const chip = document.createElement("div");
      const label = document.createElement("button");
      const remove = document.createElement("button");
      label.type = remove.type = "button";
      label.textContent =
        "选区 " +
        (index + 1) +
        (video
          ? box.end === null
            ? " · 全片"
            : " · " + box.start + "–" + box.end + " 秒"
          : "");
      label.onclick = () => {
        if (video) {
          item.pause();
          item.currentTime = box.start + 0.001;
        }
        paint();
      };
      remove.textContent = "×";
      remove.setAttribute("aria-label", "移除选区 " + (index + 1));
      remove.onclick = () => {
        boxes.splice(index, 1);
        refresh();
      };
      chip.append(label, remove);
      list.append(chip);
    });
    commit.disabled = !ready || !boxes.length;
    message.textContent = boxes.length
      ? "已标注 " + boxes.length + " 个区域"
      : "拖动选区后可生成新版本";
    paint();
  }
  function error(text) {
    message.textContent = text;
  }
  function markStart() {
    if (!ready) return;
    item.pause();
    find("[data-whole]").checked = false;
    const start = find("[data-from]"),
      end = find("[data-to]");
    start.disabled = end.disabled = false;
    start.value = Math.min(time(), Math.max(0, item.duration - 0.04)).toFixed(
      2,
    );
    if (Number(end.value) <= Number(start.value))
      end.value = item.duration.toFixed(2);
  }
  if (video) {
    const play = find("[data-play]"),
      seek = find("[data-seek]"),
      from = find("[data-from]"),
      to = find("[data-to]");
    item.playsInline = true;
    item.muted = true;
    item.preload = "auto";
    item.onloadedmetadata = () => {
      if (!Number.isFinite(item.duration) || !item.duration)
        return error("无法读取视频时长。");
      seek.max = String(Math.max(0, item.duration - 0.001));
      from.max = to.max = to.value = item.duration.toFixed(2);
      ready = true;
      refresh();
      find("[data-time]").textContent =
        "0.00 / " + item.duration.toFixed(2) + " 秒";
    };
    item.ontimeupdate = () => {
      seek.value = String(time());
      find("[data-time]").textContent =
        time().toFixed(2) + " / " + item.duration.toFixed(2) + " 秒";
      paint();
    };
    item.onplay = () => (play.textContent = "暂停");
    item.onpause = () => (play.textContent = "播放");
    play.onclick = () => {
      if (item.paused) item.play().catch(() => error("请尝试重新打开视频。"));
      else item.pause();
    };
    seek.oninput = () => {
      item.pause();
      item.currentTime = Number(seek.value);
    };
    find("[data-whole]").onchange = (ev) => {
      from.disabled = to.disabled = ev.target.checked;
    };
    find("[data-set-start]").onclick = markStart;
    container.closest("dialog").addEventListener(
      "close",
      () => {
        item.pause();
        item.removeAttribute("src");
        item.load();
      },
      { once: true },
    );
  } else {
    item.alt = "已核验的脱敏图片";
    item.onload = () => {
      ready = true;
      refresh();
    };
  }
  item.onerror = () => {
    ready = false;
    commit.disabled = true;
    error("副本暂时不可读取，请刷新并核对交付状态。");
  };
  item.src = source;
  const point = (event) => {
    const r = layer.getBoundingClientRect();
    const norm = (v) => Math.max(0, Math.min(1, v));
    return {
      x: norm((event.clientX - r.left) / r.width),
      y: norm((event.clientY - r.top) / r.height),
    };
  };
  layer.onpointerdown = (event) => {
    if (!event.isPrimary || event.button !== 0 || !ready || dragging) return;
    if (boxes.length >= 24) return error("每次最多补充 24 个选区。");
    if (video) item.pause();
    const whole = !video || find("[data-whole]").checked;
    const start = whole ? 0 : find("[data-from]").valueAsNumber;
    const end = whole ? null : find("[data-to]").valueAsNumber;
    if (
      !whole &&
      !(
        start >= 0 &&
        start < end &&
        start < item.duration &&
        end <= item.duration + 0.01
      )
    )
      return error("请检查开始和结束时间。");
    if (!whole && (time() + 0.01 < start || time() >= end)) {
      item.currentTime = start;
      return error("已定位到选定时段的起点，请在此画面重新拖动。");
    }
    layer.setPointerCapture(event.pointerId);
    dragging = { ...point(event), start, end, pointer: event.pointerId };
  };
  layer.onpointermove = (event) => {
    if (!dragging || event.pointerId !== dragging.pointer) return;
    const p = point(event);
    dragging.rect = {
      x: Math.min(p.x, dragging.x),
      y: Math.min(p.y, dragging.y),
      w: Math.abs(p.x - dragging.x),
      h: Math.abs(p.y - dragging.y),
      start: dragging.start,
      end: dragging.end,
    };
    paint();
  };
  layer.onpointercancel = () => {
    dragging = null;
    paint();
  };
  layer.onpointerup = (event) => {
    if (!dragging || dragging.pointer !== event.pointerId) return;
    const r = dragging.rect;
    dragging = null;
    paint();
    if (!r || r.w * layer.clientWidth < 4 || r.h * layer.clientHeight < 4)
      return error("选区过小，请拖出一个较大的矩形。");
    if (r.w >= 0.99 && r.h >= 0.99) return error("补遮只适用于局部区域。");
    boxes.push(r);
    refresh();
  };
  commit.onclick = async () => {
    if (!ready || !boxes.length) return;
    commit.disabled = true;
    if (video) item.pause();
    try {
      await submit({
        output: artifact.id,
        regions: boxes.map((r) => ({ ...r })),
      });
    } catch (e) {
      error(e.message);
      commit.disabled = false;
    }
  };
}
