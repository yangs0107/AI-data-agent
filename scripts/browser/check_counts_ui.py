"""Ask the real model to screen three documents and prove that only passing sources were claimed."""

import io
import json
from pathlib import Path

from openpyxl import load_workbook
from playwright.sync_api import expect

CAP = Path(__file__).resolve().parents[2] / ".local/qa/browser"


def run(page, base):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/#new")
    files = [
        ("alpha.csv", "手机,工单号\n13800000001,WO-01\n13800000001,WO-02\n"),
        ("beta.txt", "联系人=合成甲\n手机=13800000002\n工单号=WO-03"),
        ("gamma.json", '{"name":"合成乙","email":"qa@example.test","ticket":"WO-04"}'),
    ]
    page.locator("#upload").set_input_files(
        [{"name": name, "mimeType": "text/plain", "buffer": body.encode()} for name, body in files]
    )
    page.locator("#prompt").fill(
        "先逐份检查三份附件，只有正文中手机号至少出现 2 次的文件才按知识库生成外发版，保留工单号。按出现次数统计，相同号码也分别计数。其余文件仅报告，不要生成。"
    )
    page.locator("#send").click()
    turn = page.locator(".turn").first
    expect(turn).to_be_visible(timeout=20000)
    expect(turn).not_to_have_attribute("data-state", "running", timeout=220000)
    cid = page.url.split("#c/")[1]
    data = page.request.get(base + "/api/chats/" + cid).json()["turns"][0]
    print(data["state"], [e["name"] for e in data["events"]], data["answer"][:250], flush=True)
    assert len(data["artifacts"]) == 1 and data["state"] == "done"
    assert [i["screening"]["measurement"]["value"] for i in data["work_items"]] == [2, 1, 0]
    assert [i["screening"]["matched"] for i in data["work_items"]] == [True, False, False]
    assert all(i["observations"] for i in data["work_items"])
    expect(turn.locator(".screen-outcome.hit")).to_have_count(1)
    expect(turn.locator(".screen-outcome.skip")).to_have_count(2)
    expect(turn.locator(".screen-outcome.hit")).to_contain_text("至少 2 项")
    for item in data["attachments"][1:]:
        job = page.request.get(base + "/api/jobs/" + item["id"]).json()
        assert job["state"] == "ready" and not job["events"]
    item = data["artifacts"][0]
    content = page.request.get(
        base + "/api/chats/" + cid + "/outputs/" + item["id"] + "/download"
    ).body()
    assert content.count(b"138****0001") == 2 and b"WO-01" in content and b"WO-02" in content
    assert not any(
        secret in json.dumps(data["work_items"], ensure_ascii=False)
        for secret in ("合成甲", "13800000001", "13800000002", "qa@example.test")
    )
    with page.expect_download() as dl:
        turn.locator("a.inspection-export").click()
    wb = load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))
    for i in range(3):
        note = wb["检查概览"].cell(i + 5, 7).value
        assert f"命中 {2 - i} 项" in note and "至少 2 项" in note
        if i:
            assert "不符合" in note
    assert wb["位置记录"].max_row > 4
    wb.close()
    assert not errors, errors
    page.screenshot(path=CAP / "screen-quantity.png", animations="disabled")
    print(
        "Only 2/2 passed the gate. Counts 1 and 0 stayed read-only. Output and Excel report match."
    )
