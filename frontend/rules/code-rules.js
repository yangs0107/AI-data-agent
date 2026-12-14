const types = { digits: "数字", letters: "英文字母", alnum: "英文字母或数字" };
const url = "/api/code-rules";

function post(request, path, method, body) {
  return request(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}
function proposal(r) {
  return (
    "固定前缀 " + r.prefix + " · 后接 " + r.width + " 位" + types[r.alphabet]
  );
}
export function codeCard(turn, esc) {
  if (!turn.code_proposals || turn.state === "running") return "";
  return turn.code_proposals
    .map(
      (r, index) =>
        "<aside class='code-card'><div><strong>业务编码草案</strong><span>" +
        esc(proposal(r)) +
        "</span><small>需在能力中心保存后，才会应用于其他新文件。</small></div>" +
        "<button type='button' class='act' data-code-draft='" +
        index +
        "'>试算与保存</button></aside>",
    )
    .join("");
}
export function editCode(ctx, initial = {}, after = null) {
  const { modal, request, toast } = ctx;
  const content = modal(initial.id ? "编辑业务编码" : "新建业务编码规则");
  content.innerHTML =
    "<form id='codeEditor' class='profiles'>" +
    "<label>规则名称<input required name='name' maxlength='60' placeholder='例如，供应商编号'></label>" +
    "<div class='code-spec'><label>固定前缀<input name='prefix' required maxlength='24' placeholder='如 SUP-'></label>" +
    "<label>后续字符<select name='alphabet'>" +
    Object.entries(types)
      .map(
        ([key, value]) => "<option value='" + key + "'>" + value + "</option>",
      )
      .join("") +
    "</select></label>" +
    "<label>字符数<input type='number' required min='1' max='48' name='width'></label></div>" +
    "<p class='caption'>前缀需要包含字母或汉字，可以有数字、短横线和下划线。合计至少 4 个字符，不分英文大小写。只匹配完整编号。</p>" +
    "<div class='code-sample'><label>本地试算<textarea name='text' rows='3' maxlength='16000' placeholder='输入一段含编号的合成资料'></textarea></label>" +
    "<button type='button' class='linebtn' id='testCode'>试算本条规则</button><pre id='codeResult' aria-live='polite' hidden></pre></div>" +
    "<label class='code-enable'><input name='enabled' type='checkbox'>对新文件启用</label>" +
    "<p class='caption'>命中后整体遮挡，包括工单号中与该格式相符的部分。已建档的文件保留原规则版本。</p>" +
    "<div class='code-error' role='alert' hidden></div>" +
    "<button type='submit' class='primarybtn'>保存到工作区</button></form>";
  const form = content.querySelector("#codeEditor");
  const get = (k) => form.elements.namedItem(k);
  get("name").value = initial.name || "";
  get("prefix").value = initial.prefix || "";
  get("alphabet").value = initial.alphabet || "digits";
  get("width").value = initial.width || 6;
  get("enabled").checked = initial.enabled ?? true;
  const makeSpec = () => ({
    prefix: get("prefix").value.trim(),
    alphabet: get("alphabet").value,
    width: Number(get("width").value),
  });
  const feedback = form.querySelector(".code-error");
  const result = form.querySelector("#codeResult");
  const run = form.querySelector("#testCode");
  let revision = 0;
  form.oninput = () => {
    revision++;
    result.hidden = true;
    feedback.hidden = true;
  };
  const fail = (message) => {
    feedback.hidden = false;
    feedback.textContent = message;
  };
  run.onclick = async () => {
    if (!get("prefix").reportValidity() || !get("width").reportValidity())
      return;
    if (!get("text").value.trim()) return fail("请输入要试算的文本。");
    const requestVersion = revision;
    feedback.hidden = true;
    run.disabled = true;
    try {
      const data = await post(request, url + "/trial", "POST", {
        spec: makeSpec(),
        text: get("text").value,
      });
      if (requestVersion !== revision) return;
      result.hidden = false;
      result.textContent = "命中 " + data.matches + " 处\n" + data.output;
    } catch (e) {
      fail(e.message);
    } finally {
      run.disabled = false;
    }
  };
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    if (form.inert) return;
    feedback.hidden = true;
    form.inert = true;
    try {
      await post(
        request,
        url + (initial.id ? "/" + initial.id : ""),
        initial.id ? "PUT" : "POST",
        {
          ...makeSpec(),
          name: get("name").value.trim(),
          version: initial.version || 0,
          enabled: get("enabled").checked,
        },
      );
      if (form.isConnected) content.closest("dialog").close();
      toast("已保存业务编码规则");
      if (after) await after();
    } catch (e) {
      fail(e.message);
    } finally {
      form.inert = false;
    }
  };
}
export async function showCodes(dest, ctx, live) {
  const { request, esc, toast } = ctx;
  const load = async () => {
    const rows = await request(url);
    if (!live()) return;
    dest.innerHTML =
      "<section class='sheet'><div class='libhead'><h2>业务编码</h2><button type='button' id='addCode' class='primarybtn'>＋ 新建规则</button></div>" +
      "<p class='caption'>适合员工工号、内部零件号或供应商编号。输入前缀、后续字符类型和位数，匹配整段编码并遮挡。</p>" +
      "<div class='code-example'><strong>也可以在聊天里提出规则</strong><p>请把以 SUP- 开头、后接 6 位数字的供应商编号全部遮挡，生成外发版。</p></div>" +
      (rows
        .map(
          (r) =>
            "<article class='taskrow' data-code-id='" +
            esc(r.id) +
            "'><div class='grow'><h3>" +
            esc(r.name) +
            "</h3><small>后接 " +
            r.width +
            " 位" +
            esc(types[r.alphabet]) +
            " · v" +
            r.version +
            "</small></div>" +
            "<span class='tag " +
            (r.enabled ? "ok" : "off") +
            "'>" +
            (r.enabled ? "已启用" : "已停用") +
            "</span>" +
            "<button type='button' class='text-button' data-code-edit>查看与编辑</button>" +
            "<button type='button' class='linebtn' data-code-toggle>" +
            (r.enabled ? "停用" : "启用") +
            "</button></article>",
        )
        .join("") ||
        "<div class='emptyrow'>还没有固定格式的业务编码规则。</div>") +
      "</section>";
    dest.querySelector("#addCode").onclick = () => editCode(ctx, {}, load);
    for (const el of dest.querySelectorAll("[data-code-id]")) {
      const id = el.dataset.codeId;
      const current = rows.find((item) => item.id === id);
      el.onclick = async (e) => {
        const button = e.target.closest("button");
        if (!button || button.disabled) return;
        button.disabled = true;
        try {
          const path = url + "/" + id;
          const item = await request(path);
          if (!live()) return;
          if (current.version !== item.version) {
            await load();
            throw new Error("规则已更新，请重新核对。");
          }
          if (button.hasAttribute("data-code-edit")) {
            editCode(ctx, item, load);
            return;
          }
          const { name, version, prefix, width, alphabet } = item;
          await post(request, path, "PUT", {
            name,
            version,
            prefix,
            width,
            alphabet,
            enabled: !item.enabled,
          });
          await load();
        } catch (error) {
          toast(error.message);
        } finally {
          button.disabled = false;
        }
      };
    }
  };
  await load();
}
