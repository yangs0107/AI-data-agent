"""Exercise the extension UI and SDK, with real MCP, a private store and synthetic text."""

from contextlib import ExitStack
import io
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from agents import ModelResponse, OpenAIResponsesModel, Usage
from openai.types.responses import ResponseFunctionToolCall
from playwright.sync_api import expect

from scripts.browser.check_task_plan_ui import CAP, SIZES, fits

REFERENCE = "references/handoff.md"
BODY = "phone=13800000001\nemail=qa@example.test\nticket=WO-123"
EXPECTED = "phone=***\nemail=***\nticket=WO-123"
PROMPT = "请读取 Skill 参考资料并用指定的 list_rules 查询规则。按知识库和当前 Skill 处理附件 F1，保留工单号，生成一份外发副本。"


def simulated_model():
    """Only the model is replaced. MCP, document masking, review and download stay real."""
    requests = []

    async def respond(adapter, *args, **kwargs):
        names = {t.name: t for t in kwargs["tools"]}
        requests.append(kwargs)
        if len(requests) == 1:
            name, payload = "read_skill_reference", {"path": REFERENCE, "offset": 0}
        elif len(requests) == 2:
            name = next(s for s in names if s.startswith("mcp__list_rules"))
            payload = {}
        elif len(requests) == 3:
            name = "route_turn"
            payload = dict(
                action="process",
                targets=["F1"],
                task="保留工单号，按指定的技能处理。",
                reply="",
                sample="none",
            )
            if "policy_id" in names[name].params_json_schema["properties"]:
                payload.update(policy_id=None, field_rules=[])
        else:
            name, payload = "prepare_delivery", {}
        assert name in names, list(names)
        call = ResponseFunctionToolCall(
            name=name,
            arguments=json.dumps(payload),
            type="function_call",
            call_id="scenario-" + str(len(requests)),
        )
        return ModelResponse(output=[call], usage=Usage(requests=1), response_id=None)

    return requests, respond


def screenshot(page, name, selector):
    for w, h, suffix in SIZES:
        page.set_viewport_size(dict(width=w, height=h))
        fits(page, selector)
        page.screenshot(path=CAP / f"extensions-{name}{suffix}.png", animations="disabled")
    page.set_viewport_size(dict(width=1440, height=1000))


def run(page, base, *, app, live=False):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))

    def act(key):
        page.locator(f'[data-ext="{key}"]:visible').click()

    def go(section):
        page.goto(base + "/#" + section)

    def catalog():
        return page.request.get(base + "/api/extensions").json()

    with ExitStack() as stack:
        if not live:
            stack.enter_context(
                patch.dict(
                    os.environ,
                    {"OPENAI_API_KEY": "local-controlled", "MASKING_AGENT_PROVIDER": "openai"},
                )
            )
            requests, model = simulated_model()
            stack.enter_context(patch.object(OpenAIResponsesModel, "get_response", new=model))
        go("new")
        expect(page.locator("#prompt")).to_be_visible()
        screenshot(page, "home", ".composer,.examples")
        page.locator("#chooseExtensions").click()
        act("skills")
        expect(page.locator('[data-ext="vendor"]')).to_be_visible()
        screenshot(page, "skills", ".ext-area,.ext-card")
        act("vendor")
        page.locator("#skillBody").fill(
            "# 交接\n先读取 references/handoff.md。根据知识库生成外发版，并严格执行已选字段遮挡及人工复核。"
        )
        act("files")
        act("add-ref")
        page.get_by_label("资料路径").fill(REFERENCE)
        page.get_by_label("资料内容").fill("交接要求为保留工单号，并标明人工复核状态。")
        act("preview")
        expect(page.locator("[data-pane=preview]")).to_contain_text("格式通过")
        act("save")
        card = page.locator("[data-skill=vendor-handoff]")
        expect(card).to_contain_text("v1")
        act("edit0")
        page.locator("#skillTitle").fill("交接清单修订版")
        act("save")
        expect(card).to_contain_text("v2")
        act("view0")
        page.locator("#skillVersions").select_option("1")
        expect(page.locator('[data-ext="edit"]:visible')).to_have_text("恢复此版本")
        act("edit")
        act("save")
        expect(card).to_contain_text("v3")
        expect(card).to_contain_text("供应商交付核对")
        act("view0")
        with page.expect_download() as download:
            page.get_by_role("link", name="导出 ZIP").click()
        raw = download.value.path().read_bytes()
        with ZipFile(io.BytesIO(raw)) as package:
            assert package.read("vendor-handoff/" + REFERENCE).decode().startswith("交接要求")
        page.locator("#closeDialog").click()
        page.locator("#importSkill").set_input_files(
            {"name": "review.zip", "mimeType": "application/zip", "buffer": raw}
        )
        expect(page.locator("#dialog")).to_be_visible()
        assert len(catalog()["skills"]) == 1
        act("cancel")
        go("rules/mcp")
        act("example")
        act("discover")
        option = (
            page.locator("#discoveredTools .ext-option")
            .filter(has_text="list_rules")
            .locator("input")
        )
        option.check()
        screenshot(page, "grants", ".ext-panel,.ext-option")
        act("save")
        expect(page.locator("[data-service]")).to_contain_text("已启用")
        act("test0")
        page.locator("#mcpArgs").fill("[1]")
        act("trial")
        expect(page.locator(".ext-panel .ext-message")).to_contain_text("JSON 对象")
        page.locator("#mcpArgs").fill("{}")
        act("trial")
        expect(page.locator("#trialResult")).to_be_visible()
        act("use")
        expect(page.locator("#selectedExtensions")).to_contain_text("list_rules")
        page.locator("#chooseExtensions").click()
        page.locator('[name=pick-skill][value="0"]').check()
        act("apply")
        expect(page.locator(".ext-chip")).to_have_count(2)
        page.locator("#upload").set_input_files(
            {"name": "vendor.txt", "mimeType": "text/plain", "buffer": BODY.encode()}
        )
        page.locator("#prompt").fill(PROMPT)
        page.locator("#privacyPreview").click()
        expect(page.locator(".privacy-card")).to_contain_text("list_rules")
        page.locator("#closeDialog").click()
        screenshot(page, "selected", ".composer,#selectedExtensions")
        with page.expect_response(
            lambda r: r.url.endswith("/turns") and r.request.method == "POST"
        ) as posted:
            page.locator("#send").click()
        assert posted.value.status == 202, posted.value.status
        turn = page.locator(".turn").last
        expect(turn).not_to_have_attribute("data-state", "running", timeout=120000)
        expect(turn).to_have_attribute("data-state", "done", timeout=120000)
        expect(turn.locator(".ext-usage")).to_contain_text("list_rules")
        expect(page.locator(".ext-chip")).to_have_count(0)
        turn.locator("[data-reuse-extensions]").click()
        expect(page.locator("[name=pick-tool]")).to_be_checked()
        expect(page.locator('[name=pick-skill][value="0"]')).to_be_checked()
        act("back")
        expect(page.locator(".ext-chip")).to_have_count(0)
        cid = page.url.split("#c/")[1]
        record = app.state.chats.get(cid)["turns"][-1]
        actions = {x["action"] for x in record["extensions"] if x["status"] == "ok"}
        assert {"activate_skill", "mcp_tool", "read_skill_reference"} <= actions, actions
        assert len(record["artifacts"]) == 1
        artifact = record["artifacts"][0]
        assert artifact["review_state"] == "pending"
        path = base + "/api/chats/" + cid + "/outputs/" + artifact["id"] + "/download"
        assert page.request.get(path).status == 409
        screenshot(page, "processed", ".ext-usage,.artifact")
        decision = page.request.post(
            base + "/api/reviews/" + artifact["review_id"] + "/decision",
            data={"decision": "approved", "version": 1},
        )
        assert decision.ok
        result = page.request.get(path)
        assert result.ok and result.body().decode() == EXPECTED, result.status
        if not live:
            assert len(requests) == 4 and "13800000001" not in str(requests)
        go("rules/mcp")
        expect(page.locator(".ext-history")).to_contain_text("调用工具")
        act("toggle0")
        expect(page.locator("[data-service]")).to_contain_text("已停用")
        act("delete0")
        act("remove")
        expect(page.locator("[data-service]")).to_have_count(0)
        go("rules/skills")
        card.locator("select").select_option("off")
        expect(card).to_contain_text("v4")
        act("del0")
        act("remove")
        expect(card).to_have_count(0)
        page.locator("#importSkill").set_input_files(
            {"name": "review.zip", "mimeType": "application/zip", "buffer": raw}
        )
        act("save")
        expect(card).to_contain_text("v1")
        assert len(catalog()["skills"]) == 1 and not catalog()["connections"]
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "catalog-demo"
            (package / "references").mkdir(parents=True)
            (package / "SKILL.md").write_text(
                "---\nname: catalog-demo\ndescription: 合成文件查询\nlicense: MIT\nmetadata:\n  author: QA\n  title: 交付归档\n---\n先阅读 references/guide.md。\n",
                encoding="utf8",
            )
            (package / "references/guide.md").write_text("仅用于检查。", encoding="utf8")
            page.locator("#importSkillFolder").set_input_files(str(package))
            expect(page.locator("#skillSource")).to_be_visible()
            assert len(catalog()["skills"]) == 1
            act("form")
            page.locator("#skillTitle").fill("交付归档检查")
            page.locator("#skillMode").select_option("auto")
            act("save")
            expect(page.locator("[data-skill=catalog-demo]")).to_contain_text("交付归档检查")
            entry = next(x for x in catalog()["skills"] if x["name"] == "catalog-demo")
            detail = page.request.get(base + "/api/skills/" + entry["id"]).json()
            assert list(detail["files"]) == ["references/guide.md"]
            assert "MIT" in detail["source"] and "QA" in detail["source"]
        go("new")
        page.locator("#prompt").fill("$cat")
        expect(page.locator("#skillMentions [role=option]")).to_have_count(1)
        page.locator("#prompt").press("Enter")
        expect(page.locator("#prompt")).to_have_value("")
        expect(page.locator("#selectedExtensions")).to_contain_text("交付归档检查")
        page.locator("#selectedExtensions [data-x=skill]").click()
        page.locator("#prompt").press("Control+.")
        page.locator("#skipAuto").check()
        act("apply")
        expect(page.locator("#selectedExtensions")).to_contain_text("不自动匹配")
        page.locator("#upload").set_input_files(
            [
                {"name": str(i) + ".txt", "mimeType": "text/plain", "buffer": BODY.encode()}
                for i in range(2)
            ]
        )
        page.locator("#bundleOnly").check()
        page.locator("#privacyPreview").click()
        expect(page.locator(".privacy-card")).to_contain_text("整批文件全部核验并放行")
        expect(page.locator(".privacy-card")).not_to_contain_text("catalog-demo")
        page.locator("#closeDialog").click()
        page.locator("[data-cut='1']").click()
        expect(page.locator("#bundleChoice")).to_be_hidden()
        expect(page.locator("#bundleOnly")).not_to_be_checked()
        assert not errors, errors
        print(
            "Skills and MCP passed: create, revise, restore, ZIP import/export, actual SDK and HTTP tool call, review, byte comparison and removal."
        )
