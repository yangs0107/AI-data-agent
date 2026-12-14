// Only structural coordinates, never the original values or token hashes.
function endpoint(cid, turn) {
  return (
    "/api/chats/" +
    encodeURIComponent(cid) +
    "/turns/" +
    encodeURIComponent(turn.id) +
    "/matches"
  );
}

export function matchCard(cid, turn, esc) {
  const info = turn.value_report;
  if (!info) return "";
  const links = info.group_count
    ? "<div class='match-actions'><button type='button' data-matches class='act primary'>查看同值分组</button><a class='act' download href='" +
      endpoint(cid, turn) +
      ".csv'>导出同值位置 CSV</a></div>"
    : "";
  return (
    "<section class='match-card'><strong>正文同值检查</strong><p>" +
    esc(info.sources.join("、")) +
    " · " +
    esc(info.labels.join("、")) +
    " · " +
    (info.group_count
      ? esc(info.group_count) + " 组重复值"
      : "未发现可比较的重复值") +
    "</p>" +
    links +
    "</section>"
  );
}

export function matchDialog(body, request, cid, turn) {
  const info = turn.value_report;
  const root = document.createElement("section");
  root.className = "matches";
  body.replaceChildren(root);
  root.innerHTML =
    "<p>分组按相同字段值建立，组号仅用于这次报告。同一个值可能同时出现在多份文件里，也可能在单份文件里重复。同值不能确定是同一个人。</p>" +
    "<div class='match-actions'><select aria-label='查重字段'></select><select aria-label='重复范围'><option value=''>全部重复组</option><option value='cross'>跨文件相同</option><option value='within'>文件内重复</option></select></div>" +
    "<p class='match-summary' role='status'></p><div class='match-groups'></div><div class='location-pages'><button class='act' type='button'>上一页</button><span></span><button class='act' type='button'>下一页</button></div>";
  const [label, scope] = root.querySelectorAll("select");
  const content = root.querySelector(".match-groups");
  const summary = root.querySelector(".match-summary");
  const pager = root.querySelector(".location-pages");
  const [prev, next] = pager.querySelectorAll("button");
  if (info.sources.length < 2) scope.hidden = true;
  label.add(new Option("所有字段", ""));
  info.labels.forEach((item) => label.add(new Option(item, item)));
  let ticket = 0;
  const load = async (offset = 0) => {
    const seq = ++ticket;
    const url =
      endpoint(cid, turn) +
      "?" +
      new URLSearchParams({
        scope: scope.value,
        category: label.value,
        offset,
      });
    summary.textContent = "正在读取本机记录…";
    content.replaceChildren();
    pager.hidden = true;
    try {
      const data = await request(url);
      if (!root.isConnected || ticket !== seq) return;
      summary.textContent = data.total
        ? "共 " + data.total + " 组 · 仅列出附件编号、位置与次数"
        : "此范围内没有重复项。";
      for (const group of data.groups) {
        const section = document.createElement("section");
        const title = document.createElement("h3");
        title.textContent = "第 " + group.number + " 组 · " + group.category;
        const detail = document.createElement("small");
        detail.textContent =
          group.scope +
          (group.scope === "跨文件" && group.within ? "，含文件内重复" : "") +
          " · 共 " +
          group.count +
          " 次";
        section.append(title, detail);
        const groups = new Map();
        for (const row of group.locations) {
          if (!groups.has(row.source)) groups.set(row.source, []);
          groups
            .get(row.source)
            .push(row.where + (row.count > 1 ? " × " + row.count : ""));
        }
        for (const [name, spots] of groups) {
          const line = document.createElement("div");
          const key = document.createElement("b");
          key.textContent = name;
          const text = document.createElement("span");
          text.textContent = spots.join("、");
          line.append(key, text);
          section.append(line);
        }
        if (group.other_locations) {
          const omitted = document.createElement("p");
          omitted.textContent =
            "另 " + group.other_locations + " 处详见完整 CSV。";
          section.append(omitted);
        }
        content.append(section);
      }
      content.scrollTop = 0;
      pager.hidden = !offset && data.next_offset === null;
      pager.querySelector("span").textContent =
        offset + 1 + " – " + (offset + data.groups.length) + " / " + data.total;
      prev.disabled = data.previous_offset === null;
      next.disabled = data.next_offset === null;
      prev.onclick = () => load(data.previous_offset);
      next.onclick = () => load(data.next_offset);
    } catch (e) {
      if (seq === ticket) summary.textContent = e.message;
    }
  };
  label.onchange = scope.onchange = () => load();
  load();
}
