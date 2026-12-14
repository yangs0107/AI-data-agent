"""Archive, search, restore and delete synthetic conversations on desktop and phone."""

import uuid

from playwright.sync_api import expect


def seed(app):
    chats = app.state.chats
    for label in ("保留", "手机", "桌面"):
        cid = uuid.uuid4().hex
        tid, _ = chats.reserve(cid, uuid.uuid4().hex, label + "演练资料", "local")
        chats.finish(cid, tid, label + "归档查找标记", "answered")


def run(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    ids = {item["title"]: item["id"] for item in page.request.get(base + "/api/chats").json()}
    keep = ids["保留演练资料"]

    def sidebar():
        if page.locator("#menu").is_visible() and not page.locator(".shell.open").count():
            page.locator("#menu").click()
        expect(page.locator("#archiveToggle")).to_be_in_viewport()

    def action(name):
        page.locator(f"[data-chat-menu='{cid}']").click()
        page.locator(f"[data-chat-action='{name}']:visible").click()

    def confirm_change(method, click):
        with page.expect_response(
            lambda r: r.url == url and r.request.method == method
        ) as response:
            click()
        assert response.value.ok, (method, response.value.status)

    for label, width in (("桌面", 1440), ("手机", 390)):
        page.set_viewport_size({"width": width, "height": 844})
        cid = ids[label + "演练资料"]
        url = base + "/api/chats/" + cid
        row = page.locator(f"[data-chat='{cid}']")
        marker = label + "归档查找标记"
        page.goto(base + "/#c/" + cid)
        expect(page.locator("#stream")).to_contain_text(marker)
        sidebar()
        expect(row).to_be_visible()
        confirm_change("PATCH", lambda: action("archive"))
        page.goto(base + f"/?archive-check={width}")
        expect(page.locator("#stream")).not_to_contain_text(marker)
        sidebar()
        expect(page.locator(f"[data-chat='{keep}']")).to_be_visible()
        expect(row).to_have_count(0)
        page.locator("#archiveToggle").click()
        expect(row).to_be_visible()
        expect(page.locator(f"[data-chat='{keep}']")).to_have_count(0)
        page.locator("#findHistory").click()
        page.locator("#historySearch").fill(marker)
        hit = page.locator("[data-hit-turn]")
        expect(hit).to_have_count(1)
        hit.click()
        expect(page.locator(".turn.located")).to_contain_text(marker)
        expect(page.locator("#prompt:visible:enabled")).to_have_count(0)
        sidebar()
        if page.locator("#historySearch").is_visible():
            page.locator("#historySearch").press("Escape")
        expect(row).to_be_visible()
        confirm_change("PATCH", lambda: action("restore"))
        page.goto(base + "/#c/" + cid)
        expect(page.locator("#stream")).to_contain_text(marker)
        expect(page.locator("#prompt")).to_be_editable()
        sidebar()
        action("delete")
        confirm = page.locator("#confirmChatDelete")
        expect(confirm).to_be_visible()
        page.keyboard.press("Escape")
        expect(confirm).to_be_hidden()
        assert page.request.get(url).status == 200
        sidebar()
        action("delete")
        confirm_change("DELETE", confirm.click)
        expect(page.locator("#stream")).not_to_contain_text(marker)
        assert page.request.get(url).status == 404
        assert page.request.get(base + "/api/chats/" + keep).status == 200
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors, errors
    print("Desktop and phone passed: archived search, read-only, restore, cancel and delete.")
