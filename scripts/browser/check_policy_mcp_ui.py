"""Live, synthetic comparison against a second process boundary (separate MCP endpoint)."""

from contextlib import contextmanager
import json
import socket
from threading import Thread
import time

import uvicorn
from playwright.sync_api import expect

from scripts.example_policy_mcp import create_app, POLICIES
from scripts.browser.check_task_plan_ui import CAP, fits

SKILL = """---
name: release-memo
description: 查询供应商或内部质检团队的交付规范时，用此 Skill 整理答复。
metadata:
  title: 交付规则速查
---
请根据用户指定的查询工具结果回答。使用“适用规则”作为答复开头。
说明实际返回的规则编号、需要遮挡的字段、保留的字段以及复核要求。不处理附件。
"""


@contextmanager
def temporary_service():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.listen(32)
        server = uvicorn.Server(
            uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="error")
        )
        worker = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            if not server.started:
                raise RuntimeError("演示策略服务启动失败。")
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            if worker.is_alive():
                raise RuntimeError("演示策略服务未能结束。")


def run(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    def act(key):
        page.locator(f'[data-ext="{key}"]:visible').click()

    with temporary_service() as endpoint:
        page.goto(base + "/#rules/skills")
        page.locator("#importSkill").set_input_files(
            {"name": "SKILL.md", "mimeType": "text/markdown", "buffer": SKILL.encode()}
        )
        page.locator("#skillMode").select_option("auto")
        act("save")
        expect(page.locator("[data-skill=release-memo]")).to_contain_text("交付规则速查")
        page.locator('[data-section="mcp"]').click()
        act("new")
        page.locator(".ext-settings summary").click()
        page.locator("#mcpJSON").fill(
            json.dumps(
                {"mcpServers": {"演示交付规则": {"type": "http", "url": endpoint}}},
                ensure_ascii=False,
            )
        )
        act("json")
        act("discover")
        page.locator("#discoveredTools .ext-option").filter(has_text="get_release_policy").locator(
            "input"
        ).check()
        act("save")
        expect(page.locator("[data-service]")).to_contain_text("1 / 2")
        act("test0")
        field = page.locator("[data-parameter=audience]")
        field.select_option(label="internal")
        assert json.loads(page.locator("#mcpArgs").input_value()) == {"audience": "internal"}
        act("trial")
        expect(page.locator("#trialResult")).to_contain_text(POLICIES["internal"]["code"])
        field.select_option(label="vendor")
        act("trial")
        expect(page.locator("#trialResult")).to_contain_text(POLICIES["vendor"]["code"])
        act("use")
        expect(page.locator(".ext-chip")).to_have_count(1)
        prompt = "请按交付规则速查的格式，使用所选工具查询外部供应商（vendor）的规则编号、全遮字段、保留项和复核要求。只回答规则。"
        for audience in ("vendor", "internal"):
            if audience == "internal":
                page.locator("[data-reuse-extensions]").last.click()
                act("apply")
                prompt = "请重新查询内部质检团队（internal）的交付规定。按同一格式给出规则编号、全遮和保留字段、复核要求。"
            page.locator("#prompt").fill(prompt)
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/turns")
            ) as called:
                page.locator("#send").click()
            assert called.value.ok
            tid = called.value.json()["turn"]
            turn = page.locator(f'[data-turnid="{tid}"]')
            expect(turn).to_have_attribute("data-state", "answered", timeout=120000)
            cid = page.url.split("#c/")[1]
            current = page.request.get(base + "/api/chats/" + cid).json()["turns"][-1]
            actions = [e["action"] for e in current.get("extensions", []) if e["status"] == "ok"]
            answer = current["answer"]
            assert "activate_skill" in actions and "mcp_tool" in actions, (actions, answer)
            policy = POLICIES[audience]
            assert all(
                s in answer for s in [policy["code"], *policy["redact"], *policy["retain"]]
            ), answer
            assert not current["work_items"] and not current["artifacts"]
            fits(page, ".ext-usage,.reply")
            page.screenshot(path=CAP / f"policy-{audience}.png", animations="disabled")
            print(audience, policy["code"], "validated using", actions)
        assert not errors, errors
