// "$" only reads the local catalogue. Choosing an item updates the draft, never sends it.
import { addChoice } from "./picker.js";

export function bindSkillMentions({
  input,
  draft,
  request,
  refresh,
  esc,
  go,
  toast,
}) {
  const menu = document.createElement("div");
  menu.id = "skillMentions";
  menu.setAttribute("role", "listbox");
  menu.setAttribute("aria-label", "可用 Skills");
  menu.hidden = true;
  input.before(menu);
  input.setAttribute("aria-controls", menu.id);
  input.setAttribute("aria-autocomplete", "list");
  let sequence = 0,
    rows = [],
    index = 0,
    owner = null;
  function hide() {
    sequence++;
    menu.hidden = true;
    menu.replaceChildren();
    rows = [];
    input.removeAttribute("aria-activedescendant");
  }
  function highlight() {
    const buttons = menu.querySelectorAll("[role=option]");
    for (let i = 0; i < buttons.length; i++)
      buttons[i].setAttribute("aria-selected", String(i === index));
    if (!buttons[index]) return;
    input.setAttribute("aria-activedescendant", buttons[index].id);
    buttons[index].scrollIntoView({ block: "nearest" });
  }
  function choose(i) {
    if (!rows[i] || owner !== draft() || input.readOnly) return;
    const choice = rows[i];
    hide();
    if (choice.manage) {
      owner.text = "";
      owner.key = null;
      go("rules/skills");
      return;
    }
    addChoice(owner, { skill: choice });
    owner.text = "";
    refresh();
    input.focus();
  }
  async function update() {
    const match = /^\$([a-zA-Z0-9\-\u3400-\u9fff]{0,64})$/.exec(input.value);
    if (!match || input.readOnly) {
      hide();
      return;
    }
    const current = ++sequence;
    owner = draft();
    try {
      const { skills } = await request("/api/extensions/available");
      if (
        sequence !== current ||
        input.value !== match[0] ||
        owner !== draft() ||
        input !== document.activeElement
      )
        return;
      const prefix = match[1].toLowerCase();
      rows = skills
        .filter(
          (s) =>
            s.name.startsWith(prefix) || s.title.toLowerCase().includes(prefix),
        )
        .sort((a, b) => Number(b.name === prefix) - Number(a.name === prefix))
        .slice(0, 6);
      if (!rows.length) {
        if (prefix) {
          hide();
          return;
        }
        rows = [{ manage: true }];
      }
      menu.innerHTML = rows
        .map(
          (s, i) =>
            `<button type="button" id="skillOption${i}" tabindex="-1" role="option" data-index="${i}">${s.manage ? "进入 Skills，新建或导入技能 ↗" : `<strong>${esc(s.title)}</strong><code>$${esc(s.name)}</code><span>${esc(s.description)}</span>`}</button>`,
        )
        .join("");
      menu.hidden = false;
      index = 0;
      highlight();
    } catch (err) {
      if (sequence === current) {
        hide();
        toast(err.message);
      }
    }
  }
  menu.onmousedown = (e) => e.preventDefault();
  menu.onclick = (e) => {
    const option = e.target.closest("[data-index]");
    if (option) choose(Number(option.dataset.index));
  };
  input.addEventListener("input", (e) => {
    if (!e.isComposing) update();
  });
  input.addEventListener("compositionend", update);
  input.addEventListener("blur", () =>
    setTimeout(() => {
      if (document.activeElement !== input) hide();
    }, 160),
  );
  window.addEventListener("hashchange", hide);
  return (event) => {
    if (event.isComposing || event.keyCode === 229 || menu.hidden) return false;
    if (["ArrowDown", "ArrowUp"].includes(event.key)) {
      index =
        (index + (event.key === "ArrowDown" ? 1 : -1) + rows.length) %
        rows.length;
      highlight();
    } else if (event.key === "Escape") hide();
    else if ((event.key === "Enter" || event.key === "Tab") && !event.shiftKey)
      choose(index);
    else return false;
    event.preventDefault();
    return true;
  };
}
