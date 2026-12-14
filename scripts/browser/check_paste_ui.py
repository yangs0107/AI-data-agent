"""Exercise local clipboard capture, privacy preview and optional actual SDK delivery."""

import base64
import csv
import io
import json
import sys
from pathlib import Path

from playwright.sync_api import expect

BASE = Path(__file__).resolve().parents[2]
CAP = BASE / ".local/qa/browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/#new")
    prompt = page.locator("#prompt")
    expect(page.locator("#sourcePick option[value=paste]")).to_have_count(1)
    prompt.fill("请检查附件。")
    requests = []
    page.on(
        "request", lambda request: requests.append(request) if request.method == "POST" else None
    )
    page.locator("#sourcePick").select_option("paste")
    form = page.locator("#localPasteForm")
    expect(form).to_be_visible()
    page.set_viewport_size({"width": 390, "height": 830})
    form.get_by_label("原文", exact=True).fill("姓名=样例甲\n工单号=WO-0001")
    assert form.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
    page.screenshot(path=CAP / "local-paste-mobile.png", animations="disabled")
    form.get_by_role("button", name="添加为附件").click()
    expect(prompt).to_have_value("请检查附件。")
    expect(page.locator("#attached")).to_contain_text("本机原文1.txt")
    assert not requests
    page.locator("[data-cut]").click()
    prompt.fill("本机保存的模拟资料，明细仅供业务复核")
    page.locator("#privacyPreview").click()
    page.get_by_role("button", name="把输入内容转为本机附件").click()
    expect(form.get_by_label("原文", exact=True)).to_have_value(
        "本机保存的模拟资料，明细仅供业务复核"
    )
    form.get_by_role("button", name="添加为附件").click()
    expect(prompt).to_have_value("")
    page.locator("[data-cut]").click()
    page.set_viewport_size({"width": 1440, "height": 1000})

    # Browser-generated clipboard event with synthetic image bytes, no system clipboard access.
    picture = base64.b64encode((BASE / "fixtures/contact-card.png").read_bytes()).decode()
    prompt.evaluate(
        """(el,b64)=>{
        const transfer = new DataTransfer();
        const data = Uint8Array.from(atob(b64), c=>c.charCodeAt(0));
        transfer.items.add(new File([data],"image.png",{type:"image/png"}));
        el.dispatchEvent(new ClipboardEvent("paste",{bubbles:true,cancelable:true,clipboardData:transfer}));
    }""",
        picture,
    )
    expect(page.locator("#attached")).to_contain_text("粘贴图片1.png")

    prompt.fill('只检查这两份\n{"name":"合成甲"')
    page.locator("#privacyPreview").click()
    expect(page.locator(".privacy-card")).to_contain_text("格式不完整")
    assert "合成甲" not in page.locator(".privacy-card").inner_text()
    page.locator("#closeDialog").click()
    question = "这张截图和两份表格都按知识库生成外发版，保留工单号。"
    messages = (
        question
        + "\n姓名\t手机号\t工单号\t邮箱\n合成甲\t13800000001\tWO-071\tqa@example.test\n合成乙\t13900000002\tWO-072\t\n\n"
        + '{"name":"合成丙","phone":13700000003,"ticket":"WO-073"}'
    )
    prompt.fill(messages)
    with page.expect_response("**/privacy-preview") as prepared:
        page.locator("#privacyPreview").click()
    preview = prepared.value.json()
    assert preview["model_message"] == question
    assert preview["pasted"] == ["TSV", "JSON"]
    expect(page.locator(".privacy-question")).to_have_text(question)
    expect(page.locator(".privacy-aliases code")).to_have_count(3)
    for raw in ("合成甲", "合成乙", "合成丙", "WO-07", "13800000001", "13700000003"):
        assert raw not in json.dumps(preview, ensure_ascii=False)
    assert not page.request.get(base + "/api/jobs").json()
    assert all(req.url.endswith("privacy-preview") for req in requests)
    assert not errors, errors
    page.screenshot(path=CAP / "local-paste-preview.png", animations="disabled")
    if "--live" not in sys.argv:
        print(
            "Local private note, image clipboard event, invalid input feedback, TSV and JSON preview passed."
        )
        return
    page.get_by_role("button", name="发送本轮").click()
    expect(page.locator(".turn")).to_be_visible(timeout=30000)
    expect(page.locator(".turn")).not_to_have_attribute("data-state", "running", timeout=240000)
    chat = page.request.get(base + "/api/chats/" + page.url.split("#c/")[1]).json()
    turn = chat["turns"][0]
    print(turn["state"], turn["answer"][:240], [e["name"] for e in turn["events"]], flush=True)
    assert turn["question"] == question
    assert turn["state"] == "done" and len(turn["artifacts"]) == 3
    assert [a["ext"] for a in turn["attachments"]] == ["png", "tsv", "json"]
    outputs = {}
    for item in turn["artifacts"]:
        data = page.request.get(
            base + "/api/chats/" + chat["id"] + "/outputs/" + item["id"] + "/download"
        ).body()
        outputs[Path(item["filename"]).suffix] = data
    assert outputs[".png"].startswith(b"\x89PNG")
    rows = list(csv.reader(io.StringIO(outputs[".tsv"].decode("utf-8-sig")), delimiter="\t"))
    assert rows[1] == ["***", "138****0001", "WO-071", "***@example.test"]
    assert rows[2] == ["***", "139****0002", "WO-072", ""]
    assert json.loads(outputs[".json"]) == {
        "name": "***",
        "phone": "137****0003",
        "ticket": "WO-073",
    }
    assert not errors, errors
    page.screenshot(path=CAP / "local-paste-outputs.png", animations="disabled")
    print("Verified SDK delivery of one synthetic clipboard image and two pasted data blocks.")
