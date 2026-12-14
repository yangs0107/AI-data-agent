// Draw only local, verified slide data. Original markup and hyperlinks are never inserted.
function item(tag, name, text) {
  const el = document.createElement(tag);
  if (name) el.className = name;
  if (text !== undefined) el.textContent = text;
  return el;
}
const pct = (v, dimension) => (100 * v) / dimension + "%";
const rgb = (value, other = "transparent") =>
  /^[a-fA-F0-9]{6}$/.test(value) ? "#" + value : other;

export function showSlide(view, doc, url, toolbar) {
  const area = item("section", "slide-stage");
  const slide = item("section", "slide-page");
  const outline = item("details", "slide-summary");
  const hidden = doc.items.filter((i) => i.hidden).length;
  const size = (length) => (100 * length) / doc.width + "cqw";
  const title = "第 " + doc.page + " 张幻灯片";
  slide.style.aspectRatio = doc.width + " / " + doc.height;
  slide.style.backgroundColor = rgb(doc.background, "white");
  slide.setAttribute("aria-label", title);
  area.append(slide);
  function toggle(text, on, off) {
    const button = item("button", "", text);
    button.type = "button";
    button.setAttribute("aria-pressed", "false");
    button.onclick = () => {
      const next = button.getAttribute("aria-pressed") !== "true";
      button.setAttribute("aria-pressed", String(next));
      if (next) on(button);
      else off(button);
    };
    toolbar.insertBefore(button, toolbar.querySelector(".doc-pager"));
  }
  const previous = toolbar.querySelector(".doc-pager");
  if (doc.hidden)
    toolbar.insertBefore(item("span", "slide-hidden", "隐藏页"), previous);
  toggle(
    "放大",
    (b) => {
      area.classList.add("zoom-slide");
      b.textContent = "适应宽度";
    },
    (b) => {
      area.classList.remove("zoom-slide");
      b.textContent = "放大";
    },
  );
  if (hidden) {
    toggle(
      "显示隐藏对象",
      (b) => {
        slide.classList.add("expose");
        b.textContent = "收起隐藏对象";
      },
      (b) => {
        slide.classList.remove("expose");
        b.textContent = "显示隐藏对象";
      },
    );
  }
  outline.append(item("summary", "", "核对本页文字与图片"));
  function content(parent, frame) {
    const text = item("div", "slide-content");
    text.style.justifyContent = frame.anchor;
    text.style.whiteSpace = frame.wrap ? "pre-wrap" : "pre";
    const margins = frame.margins;
    text.style.padding = [
      "margin_top",
      "margin_right",
      "margin_bottom",
      "margin_left",
    ]
      .map((k) => size(margins[k] || 0))
      .join(" ");
    for (const part of frame.paragraphs) {
      const p = item(
        "div",
        "slide-line-text",
        part.text.replaceAll("\v", "\n"),
      );
      Object.assign(p.style, {
        textAlign: part.align,
        fontSize: size(part.size * 12700),
        fontStyle: part.italic ? "italic" : "normal",
        fontWeight: part.strong ? "700" : "400",
        color: rgb(part.ink, "#272440"),
        fontFamily: part.font + ", 'Microsoft YaHei', sans-serif",
      });
      text.append(p);
    }
    parent.append(text);
  }
  function collect(index, frame, hidden) {
    const values = frame.paragraphs.map((x) => x.text).filter((x) => x.trim());
    if (values.length) {
      const p = item("p");
      p.append(
        item("small", "", index + (hidden ? " · 隐藏" : "")),
        item("span", "", values.join("\n")),
      );
      outline.append(p);
    }
  }
  for (const [i, obj] of doc.items.entries()) {
    const block = item("div", "slide-shape");
    const [x, y, w, h] = obj.box;
    const location = "对象 " + (i + 1);
    if (obj.hidden) block.classList.add("off-slide");
    Object.assign(block.style, {
      left: pct(x, doc.width),
      top: pct(y, doc.height),
      width: pct(w, doc.width),
      height: pct(h, doc.height),
      transform: "rotate(" + obj.rotation + "deg)",
    });
    if (obj.kind === "text") {
      block.style.backgroundColor = rgb(obj.fill);
      content(block, obj.text);
      collect(location, obj.text, obj.hidden);
    } else if (obj.kind === "picture") {
      const img = item("img", "slide-photo");
      img.alt = "脱敏图片 " + obj.picture;
      img.onerror = () =>
        img.replaceWith(item("span", "doc-error", "图片不可读取"));
      const [left, top, right, bottom] = obj.crop;
      const dw = Math.max(0.01, 1 - right - left),
        dh = Math.max(0.01, 1 - top - bottom);
      Object.assign(img.style, {
        width: pct(1, dw),
        height: pct(1, dh),
        left: pct(-left, dw),
        top: pct(-top, dh),
      });
      img.src = url + "?picture=" + obj.picture;
      block.append(img);
      const p = item("p");
      p.append(item("small", "", location + (obj.hidden ? " · 隐藏" : "")));
      const duplicate = item("img", "slide-source");
      duplicate.alt = "图片 " + obj.picture + " 的完整脱敏内容";
      duplicate.loading = "lazy";
      duplicate.src = img.src;
      p.append(duplicate);
      outline.append(p);
    } else if (obj.kind === "table") {
      block.classList.add("slide-grid");
      block.style.gridTemplateRows = docUnits(obj.heights);
      block.style.gridTemplateColumns = docUnits(obj.widths);
      for (const cel of obj.cells) {
        const cell = item("div", "slide-cell");
        cell.style.gridArea =
          cel.row +
          1 +
          "/" +
          (cel.column + 1) +
          "/span " +
          cel.rows +
          "/span " +
          cel.columns;
        cell.style.backgroundColor = rgb(cel.fill);
        content(cell, cel.text);
        collect(
          "行 " + (cel.row + 1) + " 列 " + (cel.column + 1),
          cel.text,
          obj.hidden,
        );
        block.append(cell);
      }
    } else if (obj.kind === "line") {
      block.style.height = "1px";
      block.style.backgroundColor = "#676477";
      block.style.width = pct(Math.hypot(w, h), doc.width);
      block.style.transformOrigin = "0 0";
      if (obj.reverse) block.style.top = pct(y + h, doc.height);
      block.style.transform =
        "rotate(" + Math.atan2(obj.reverse ? -h : h, w) + "rad)";
    }
    slide.append(block);
  }
  view.append(
    area,
    item("div", "slide-notice", "结构预览 · 字体与排版以下载的 PPTX 为准。"),
    outline,
  );
}
function docUnits(values) {
  return values.map((v) => "minmax(0, " + Math.max(v, 1) + "fr)").join(" ");
}
