// JSON remains the authoritative payload. Simple schemas also get labelled form controls.
const primitives = new Set(["integer", "number", "boolean", "string"]);

export function parameterFields(host, schema, raw, reset) {
  const props = Object.entries(schema.properties || {});
  const required = new Set(schema.required || []);
  const fields = [];
  host.replaceChildren();
  const read = () => {
    try {
      const value = JSON.parse(raw.value);
      if (value && typeof value === "object" && !Array.isArray(value))
        return value;
    } catch {}
    return null;
  };
  function sync() {
    const obj = read();
    for (const field of fields) {
      const { node, key, values } = field;
      node.disabled = !obj;
      if (!obj) continue;
      const value = Object.hasOwn(obj, key) ? obj[key] : undefined;
      if (values) {
        const index = values.findIndex((x) => Object.is(value, x));
        node.value = index < 0 ? "" : String(index);
      } else node.value = value ?? "";
    }
  }
  for (const [key, rule] of props) {
    if (
      !rule ||
      !primitives.has(rule.type) ||
      rule.oneOf ||
      rule.anyOf ||
      rule.$ref
    )
      continue;
    const label = document.createElement("label");
    label.className = "ext-field";
    const text = document.createElement("span");
    text.textContent = key + (required.has(key) ? " · 必填" : " · 可选");
    label.append(text);
    const values = Array.isArray(rule.enum)
      ? rule.enum
      : rule.type === "boolean"
        ? [true, false]
        : null;
    const node = document.createElement(values ? "select" : "input");
    node.autocomplete = "off";
    node.setAttribute("data-parameter", key);
    if (values) {
      node.append(new Option(required.has(key) ? "请选择" : "不设置", ""));
      values.forEach((v, i) => node.append(new Option(String(v), String(i))));
    } else if (rule.type === "integer" || rule.type === "number") {
      node.type = "number";
      node.step = rule.type === "integer" ? "1" : "any";
      if (Number.isFinite(rule.minimum)) node.min = rule.minimum;
      if (Number.isFinite(rule.maximum)) node.max = rule.maximum;
    } else {
      node.type = "text";
      node.maxLength = Math.max(
        0,
        Math.min(
          6000,
          Number.isInteger(rule.maxLength) ? rule.maxLength : 6000,
        ),
      );
    }
    node.oninput = () => {
      const obj = read();
      if (!obj) return;
      const value = values
        ? values[Number(node.value)]
        : node.type === "number"
          ? node.valueAsNumber
          : node.value;
      if (node.value === "") delete obj[key];
      else
        Object.defineProperty(obj, key, {
          value,
          enumerable: true,
          configurable: true,
        });
      raw.value = JSON.stringify(obj, null, 2);
      reset();
    };
    label.append(node);
    if (rule.description) {
      const detail = document.createElement("small");
      detail.textContent = String(rule.description).slice(0, 350);
      label.append(detail);
    }
    host.append(label);
    fields.push({ node, key, values });
  }
  host.hidden = !fields.length;
  raw.oninput = () => {
    sync();
    reset();
  };
  sync();
  return (flag) => {
    if (flag) for (const f of fields) f.node.disabled = true;
    else sync();
  };
}
