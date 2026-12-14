// The chat receives a summary. Rows are loaded only when the inspection is opened.
export function showLocations(parent, summary, { base, request, running }) {
  const block = document.createElement("section");
  block.className = "inspection-section location-panel";
  block.innerHTML =
    "<h3>正文命中位置</h3>" +
    "<p class='position-note'></p>" +
    "<div class='location-bar'><select aria-label='按类别筛选位置'></select><a class='act' download>导出位置 CSV</a></div>" +
    "<p role='status' class='location-count'></p>" +
    "<div class='location-table'><table><thead><tr><th>原件位置</th><th>类别</th><th>检查时规则</th><th>项数</th></tr></thead><tbody></tbody></table></div>" +
    "<div class='location-pages'><button class='act' type='button'>上一页</button><span></span><button type='button' class='act'>下一页</button></div>";
  parent.prepend(block);
  const select = block.querySelector("select");
  const count = block.querySelector(".location-count");
  const grid = block.querySelector("tbody");
  const download = block.querySelector("a");
  const pager = block.querySelector(".location-pages");
  const [back, next] = pager.querySelectorAll("button");
  const note = block.querySelector(".position-note");
  note.textContent = summary.note;
  if (summary.omitted)
    note.textContent +=
      " 已达位置存储上限，另有 " + summary.omitted + " 项仅统计数量。";
  if (running) {
    count.textContent = "本轮结束后可查询具体位置。";
    block.querySelector(".location-bar").hidden = true;
    block.querySelector(".location-table").hidden = true;
    pager.hidden = true;
    return;
  }
  select.add(new Option("全部类别 · " + summary.total + " 项", ""));
  for (const [key, n] of Object.entries(summary.counts))
    select.add(new Option(key + " · " + n + " 项", key));
  let counter = 0;
  const load = async (offset) => {
    const seq = ++counter;
    const category = encodeURIComponent(select.value);
    back.disabled = next.disabled = true;
    count.textContent = "正在读取本机检查记录…";
    grid.replaceChildren();
    download.removeAttribute("href");
    pager.querySelector("span").textContent = "";
    try {
      const data = await request(
        base + "?category=" + category + "&offset=" + offset,
      );
      if (seq !== counter || !block.isConnected) return;
      for (const item of data.items) {
        const row = grid.insertRow();
        for (const value of [
          item.where,
          item.category,
          item.method,
          item.count,
        ]) {
          const cell = row.insertCell();
          cell.textContent = String(value);
        }
      }
      block.querySelector(".location-table").scrollTop = 0;
      count.textContent =
        "共 " +
        data.category_count +
        " 项，已记录 " +
        data.locations +
        " 处位置";
      pager.querySelector("span").textContent = data.locations
        ? offset +
          1 +
          " – " +
          (offset + data.items.length) +
          " / " +
          data.locations
        : "0 / 0";
      pager.hidden = !offset && data.next_offset === null;
      back.disabled = !offset;
      next.disabled = data.next_offset === null;
      back.onclick = () => load(data.previous_offset);
      next.onclick = () => load(data.next_offset);
      download.href = base + ".csv?category=" + category;
    } catch (e) {
      if (seq === counter) count.textContent = e.message;
    }
  };
  select.onchange = () => load(0);
  load(0);
}
