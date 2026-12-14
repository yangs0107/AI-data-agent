export function confirmFields(container, turn, methods, submit) {
  const items = turn.work_items.filter((i) => i.questions?.length);
  const form = document.createElement("form");
  form.className = "field-resolution";
  const info = document.createElement("p");
  info.textContent =
    "选择只用于本次文件。保留自定义字段时仍检查其中的敏感信息。一致代号用于同字段相同值，限当前项目或对话。";
  form.append(info);
  const sections = [];
  for (const item of items) {
    const group = document.createElement("section");
    const title = document.createElement("label");
    const include = document.createElement("input");
    include.type = "checkbox";
    include.checked = true;
    title.append(include, document.createTextNode(item.filename));
    group.append(title);
    const controls = [];
    for (const question of item.questions) {
      const key = question.names.join("、");
      const label = document.createElement("label");
      const select = document.createElement("select");
      select.required = true;
      select.setAttribute("aria-label", key);
      select.add(new Option("请选择处理方式", ""));
      for (const option of question.options)
        select.add(new Option(methods[option], option));
      label.append(document.createTextNode(key), select);
      group.append(label);
      controls.push(select);
    }
    include.onchange = () => {
      for (const select of controls) select.disabled = !include.checked;
    };
    if (controls.length > 1) {
      const mask = document.createElement("button");
      mask.type = "button";
      mask.className = "text-button";
      mask.textContent = "此文件未选字段全部遮挡";
      mask.onclick = () => {
        for (const control of controls)
          if (!control.disabled && !control.value) control.value = "redact";
      };
      group.append(mask);
    }
    form.append(group);
    sections.push({ job: item.job, include, controls });
  }
  const submitter = document.createElement("button");
  submitter.type = "submit";
  submitter.className = "primarybtn";
  submitter.textContent = "确认并继续";
  const error = document.createElement("span");
  error.className = "field-error";
  error.setAttribute("role", "alert");
  form.append(error, submitter);
  form.onsubmit = async (e) => {
    e.preventDefault();
    const selections = {};
    let count = 0;
    for (const item of sections)
      if (item.include.checked) {
        selections[item.job] = item.controls.map((control) => control.value);
        count += item.controls.length;
      }
    if (!count) {
      error.textContent = "请选择至少一份文件。";
      return;
    }
    submitter.disabled = true;
    try {
      await submit({ turn: turn.id, selections }, count);
    } catch (err) {
      error.textContent = err.message;
      submitter.disabled = false;
    }
  };
  container.replaceChildren(form);
}
