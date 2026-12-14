"""End-to-end structured decisions. Unconfirmed columns use separate choices per file."""

import csv
import io
import json
import sys
from pathlib import Path
from zipfile import ZipFile

from playwright.sync_api import expect

ROOT = Path(__file__).resolve().parents[2]


def run(page, base):
    if "--live" not in sys.argv:
        raise RuntimeError("需要 --live 执行对话验收")
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/#new")
    data = '{"profile":{"姓名":"演示丙","部门":"测试部","备注":"普通回访"}}\r\n{"profile":{"姓名":"演示丁","部门":"财务部","备注":"来电 13800000001"}}\r\n'
    table = "联系人\t责任组\t手机\r\n测试甲\t甲组\t13900000002\r\n"
    page.locator("#upload").set_input_files(
        [
            dict(name="回访.jsonl", mimeType="application/json", buffer=data.encode()),
            dict(
                name="分派.tsv",
                mimeType="text/tab-separated-values",
                buffer=table.encode("gb18030"),
            ),
        ]
    )
    page.locator("#prompt").fill(
        "这两份都要按当前知识库生成外发版。没有配置处理方法的字段请问我，不要自行猜测。"
    )
    page.locator("#send").click()
    first = page.locator(".turn").first
    expect(first).not_to_have_attribute("data-state", "running", timeout=200000)
    expect(first.locator("[data-resolve]")).to_be_visible(timeout=150000)
    first.locator("[data-resolve]").click()
    form = page.locator(".field-resolution")
    expect(form.locator("section")).to_have_count(2)
    print(
        "Fields:",
        form.locator("select").evaluate_all("els=>els.map(el=>el.getAttribute('aria-label'))"),
        flush=True,
    )
    form.get_by_label("部门", exact=True).select_option("redact")
    form.get_by_label("备注", exact=True).select_option("keep")
    form.get_by_label("责任组", exact=True).select_option("keep")
    page.screenshot(path=ROOT / ".local/qa/browser/field-confirmation.png")
    form.get_by_role("button", name="确认并继续").click()
    done = page.locator(".turn").nth(1)
    expect(done).to_be_visible(timeout=25000)
    expect(done).not_to_have_attribute("data-state", "running", timeout=200000)
    expect(done).to_have_attribute("data-state", "done")
    assert page.locator("[data-resolve]").count() == 0
    with page.expect_download() as result:
        done.locator("[data-batch]").click()
    with ZipFile(result.value.path()) as archive:
        files = {Path(n).suffix: archive.read(n) for n in archive.namelist()}
    rows = [json.loads(line) for line in files[".jsonl"].splitlines()]
    assert rows[0]["profile"] == {"姓名": "***", "部门": "***", "备注": "普通回访"}
    assert rows[1]["profile"]["备注"] == "来电 138****0001"
    tab = list(csv.reader(io.StringIO(files[".tsv"].decode("gb18030")), delimiter="\t"))
    assert tab[1] == ["***", "甲组", "139****0002"]
    assert not errors, errors
    print("JSONL + GB18030 TSV: three choices saved, original shape and protected values verified.")
