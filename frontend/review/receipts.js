const headings = {
  released: "内容一致 · 当前已放行",
  held: "内容一致 · 禁止外发",
  ambiguous: "相同内容有多个版本",
  different: "与指定版本不一致",
  unknown: "未找到匹配记录",
  unavailable: "本机副本无法核对",
};
const when = (t) =>
  new Date(t * 1000).toLocaleString("zh-CN", { hour12: false });

export function receiptLink(id, esc) {
  return (
    "<a download class='act receipt-link' href='/api/receipts/" +
    esc(id) +
    "'>导出核对单</a>"
  );
}

export function checkCard(status, esc) {
  if (!status) return "";
  const matched = status.items[0];
  return (
    "<aside class='verification-card'><strong>副本核对记录 · " +
    esc(status.source) +
    (status.version ? " 对照 " + esc(status.version) : "") +
    "</strong><p>" +
    esc(when(status.checked_at)) +
    (status.count === 1 && matched
      ? " · " + esc(matched.ref) + " · 核对时" + esc(matched.label)
      : "") +
    "</p><small>放行状态可能发生变化。<a href='#files/review'>重新核对当前记录</a></small></aside>"
  );
}

export function compareLocal({ request, esc: E, modal }, expected = null) {
  const body = modal(expected ? "与当前副本核对" : "核对本地副本");
  body.innerHTML =
    "<section class='receipt-check'><p>选择手里的文件，浏览器会在本机计算 SHA-256。只提交摘要和指定版本的编号，不上传文件、文件名或正文。</p>" +
    (expected
      ? "<p class='receipt-target'>对照 " +
        E(expected.filename) +
        (expected.revision ? " · v" + expected.revision : "") +
        "</p>"
      : "") +
    "<button type='button' class='receipt-choose'>选择文件核对</button><input type='file' id='receiptSource' hidden>" +
    "<div class='receipt-result' role='status'></div><p class='caption'>文件摘要相同仅说明内容一致。核对单记录导出时的状态，不包含数字签名，也不代替当前复核决定。</p></section>";
  const zone = body.querySelector(".receipt-choose"),
    field = body.querySelector("#receiptSource");
  const output = body.querySelector(".receipt-result");
  let ticket = 0;
  async function verify(digest, id, token) {
    output.textContent = "正在核对本机登记记录…";
    try {
      const result = await request("/api/receipts/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ digest, review_id: id || null }),
      });
      if (!output.isConnected || token !== ticket) return;
      output.innerHTML =
        "<div data-outcome='" +
        E(result.outcome) +
        "'><h3>" +
        E(headings[result.outcome]) +
        "</h3>" +
        "<p>" +
        E(result.message) +
        "</p><small>" +
        E(when(result.checked_at)) +
        "</small></div>" +
        result.items
          .map(
            (row) =>
              "<article><div><strong>" +
              E(row.ref) +
              " · " +
              E(row.format) +
              (row.revision ? " · v" + row.revision : "") +
              "</strong><small>" +
              E(when(row.created)) +
              " · " +
              E(row.label) +
              "</small></div>" +
              (result.outcome === "ambiguous"
                ? "<button class='linebtn' type='button' data-lookup='" +
                  E(row.id) +
                  "'>核对此版</button>"
                : result.outcome === "unavailable"
                  ? ""
                  : receiptLink(row.id, E)) +
              "</article>",
          )
          .join("") +
        (result.count > result.items.length
          ? "<small>共有 " +
            result.count +
            " 个相同内容版本，只显示最近 " +
            result.items.length +
            " 个。</small>"
          : "");
      for (const el of output.querySelectorAll("[data-lookup]")) {
        el.onclick = () => verify(digest, el.dataset.lookup, ++ticket);
      }
    } catch (e) {
      if (token === ticket) output.textContent = e.message;
    }
  }
  async function calculate(file) {
    if (!file) return;
    const token = ++ticket;
    zone.textContent = file.name + " · 重新选择";
    output.textContent = "正在本机计算文件摘要…";
    try {
      if (!crypto.subtle)
        throw new Error("请通过本机 127.0.0.1 的工作台地址打开此页面。");
      const bytes = await crypto.subtle.digest(
        "SHA-256",
        await file.arrayBuffer(),
      );
      const digest = Array.from(new Uint8Array(bytes), (v) =>
        v.toString(16).padStart(2, "0"),
      ).join("");
      if (output.isConnected && token === ticket)
        await verify(digest, expected?.id, token);
    } catch (e) {
      if (token === ticket) output.textContent = "计算摘要失败。" + e.message;
    }
  }
  zone.onclick = () => field.click();
  field.onchange = () => {
    const f = field.files?.[0];
    field.value = "";
    calculate(f);
  };
  zone.ondragover = (e) => {
    e.preventDefault();
    zone.classList.add("waiting");
  };
  zone.ondragleave = () => zone.classList.remove("waiting");
  zone.ondrop = (e) => {
    e.preventDefault();
    zone.classList.remove("waiting");
    calculate(e.dataTransfer.files?.[0]);
  };
}
