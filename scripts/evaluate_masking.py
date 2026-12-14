"""Repeatable local regression corpus with independent text answers and pixel annotations.

Only synthetic samples are processed. JSON reports contain case identifiers and scores, not file data.
"""

import argparse
import json
import re
import statistics
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

BASE = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))


@dataclass(frozen=True)
class TextCase:
    name: str
    source: str
    expected: str
    ext: str = "txt"
    targets: tuple[str, ...] = ()
    controls: tuple[str, ...] = ()


# Ground truth for the hand-written records below. These values never enter the detector.
RECORD_TARGETS = (
    "qa+test@sub.example.test",
    "QA.TEST@EXAMPLE.TEST",
    "合成甲",
    "测试甲",
    "样例甲",
    "测试客户",
    "Test Person",
    "模拟路1号",
    "样例路12号",
    "上海市合成区样例路1号",
    "合成市样例路1号",
    "模拟区样例路12号",
    "上海市测试路12号",
    "13800000001",
    "LSVAB123456789012",
    "京AD12345",
    "4111 1111 1111 1111",
    "qa@example.test",
    "沪A12345",
    "11010119900101001X",
    "021-55550000",
    "苏A12345",
    "粤B12345",
    "01055550000",
    "021 5555 0000 转 168",
    "+86 21 5555 0000",
    "110101 19900101 001X",
    "110101-19900101-001X",
    "110101-1990-01-01-001X",
    "沪A·12345",
    "沪 A 12345",
    "沪A-12345",
    "粤BD·12345",
    "京A1234学",
    "川A1234挂",
    "qa @ example.test",
    "合成用户@example.test",
)
RECORD_PATTERN = re.compile(
    "|".join(re.escape(v) for v in sorted(RECORD_TARGETS, key=len, reverse=True))
)


def _record(name, raw, expected):
    targets = tuple(RECORD_PATTERN.findall(raw))
    controls = tuple(v for v in ("13900001111", "WO-123") if v in expected)
    return TextCase(name, raw, expected, targets=targets, controls=controls)


def text_cases():
    ticket = "13900001111"
    for name, source, expected, private, unchanged in (
        (
            "roles",
            "联系人：演示甲（主）、演示乙（备）",
            "联系人：***（主）、***（备）",
            ("演示甲", "演示乙"),
            ("（主）", "（备）"),
        ),
        ("slash", "联系人名单：演示甲 / 演示乙", "联系人名单：*** / ***", ("演示甲", "演示乙"), ()),
        (
            "consignee",
            "收件人：齐样、陆演（代收）",
            "收件人：***、***（代收）",
            ("齐样", "陆演"),
            ("（代收）",),
        ),
        ("department", "负责人：苏演，客服部", "负责人：***，客服部", ("苏演",), ("客服部",)),
        ("team", "联系人：演示甲，销售部", "联系人：***，销售部", ("演示甲",), ("销售部",)),
        (
            "latin",
            "Full Name: Example Alpha / Example Beta",
            "Full Name: *** / ***",
            ("Example Alpha", "Example Beta"),
            (),
        ),
        (
            "address",
            "收货地址：演示市，模拟区，测试街 66 号",
            "收货地址：***",
            ("演示市，模拟区，测试街 66 号",),
            (),
        ),
        (
            "room",
            "地址：演示市测试路8号，3幢202室",
            "地址：***",
            ("演示市测试路8号，3幢202室",),
            (),
        ),
    ):
        suffix = "；工单号：" + ticket
        yield TextCase(
            "contact-" + name,
            source + suffix,
            expected + suffix,
            targets=private,
            controls=(*unchanged, ticket),
        )
    variants = [
        ("13800000001", "138****0001"),
        ("138-0000-0001", "138-****-0001"),
        ("138 0000 0001", "138 **** 0001"),
        ("＋８６ １３８ ００００ ０００１", "+86 138 **** 0001"),
        ("138\u200b0000\u20600001", "138****0001"),
        ("138\u00a00000\u00a00001", "138 **** 0001"),
        ("138‑0000‑0001", "138-****-0001"),
        ("008613800000001", "0086138****0001"),
        ("138  0000  0001", "138  ****  0001"),
        ("138\u20090000\u20090001", "138 **** 0001"),
        ("（+86）138 0000 0001", "(+86)138 **** 0001"),
    ]
    for number, (prefix, suffix) in enumerate(
        [
            ("请联系 ", "。"),
            ("手机：", ""),
            ("手机=", "，工单号=" + ticket),
            ("工单号=" + ticket + "，电话：", ""),
            ("同事：\n电话：", "；邮箱=***@example.test"),
            ("mobile: ", " / ticket ID: " + ticket),
        ]
    ):
        for i, (value, out) in enumerate(variants):
            yield TextCase(
                f"mobile-{number}-{i}",
                prefix + value + suffix.replace("***@", "qa@"),
                prefix + out + suffix,
                targets=(value,) + (("qa@example.test",) if "***@" in suffix else ()),
                controls=(ticket,) if ticket in prefix + suffix else (),
            )
    for i, (raw, expected) in enumerate(
        [
            ("邮箱=qa+test@sub.example.test", "邮箱=***@sub.example.test"),
            ("Email: QA.TEST@EXAMPLE.TEST", "Email: ***@EXAMPLE.TEST"),
            ("资料\n员工姓名：合成甲\n手机：13800000001", "资料\n员工姓名：***\n手机：138****0001"),
            ("联系人=测试甲\n地址=模拟路1号", "联系人=***\n地址=***"),
            (
                "来访记录\n车架号：LSVAB123456789012\n车牌号：京AD12345",
                "来访记录\n车架号：***\n车牌号：***",
            ),
            (
                "联系人：样例甲，手机号：13800000001，工单号：13900001111",
                "联系人：***，手机号：138****0001，工单号：13900001111",
            ),
            (
                "通知：开户卡 4111 1111 1111 1111，工单号 13900001111",
                "通知：开户卡 ***************1111，工单号 13900001111",
            ),
            (
                "工单号=WO-123，邮箱=qa@example.test，车牌=沪A12345",
                "工单号=WO-123，邮箱=***@example.test，车牌=***",
            ),
            ("证件号=11010119900101001X", "证件号=**************001X"),
            ("座机：021-55550000", "座机：***"),
            ("手机号码:13800000001,工单号:13900001111", "手机号码:138****0001,工单号:13900001111"),
            (
                "工单编号=13900001111，联系电话：13800000001",
                "工单编号=13900001111，联系电话：138****0001",
            ),
            (
                "服务记录\n姓名：测试甲；车牌：苏A12345\n联系地址：样例路12号",
                "服务记录\n姓名：***；车牌：***\n联系地址：***",
            ),
            ("姓名：测试甲 电话：13800000001", "姓名：*** 电话：138****0001"),
            ("工单号=13900001111\n号码 13800000001", "工单号=13900001111\n号码 138****0001"),
            (
                "请联系（13800000001），邮箱 qa@example.test。",
                "请联系（138****0001），邮箱 ***@example.test。",
            ),
            ("车牌：粤B12345\n工单号：WO-13900001111", "车牌：***\n工单号：WO-13900001111"),
            ("VIN: LSVAB123456789012\nPhone: 13800000001", "VIN: ***\nPhone: 138****0001"),
            ("电话=13800000001，分机联系 021-55550000", "电话=138****0001，分机联系 ***"),
        ]
    ):
        yield _record(f"record-{i}", raw, expected)
    for i, (raw, answer) in enumerate(
        [
            ("前台 01055550000，邮箱 qa@example.test", "前台 ***，邮箱 ***@example.test"),
            ("联系电话 021 5555 0000 转 168", "联系电话 ***"),
            ("座机 +86 21 5555 0000", "座机 ***"),
            ("资料 110101 19900101 001X", "资料 ****************001X"),
            ("资料 110101-19900101-001X", "资料 ****************001X"),
            ("资料 110101-1990-01-01-001X", "资料 ******************001X"),
            ("车牌 沪A·12345", "车牌 ***"),
            ("示例车 沪 A 12345", "示例车 ***"),
            ("模拟车 沪A-12345", "模拟车 ***"),
            ("测试粤BD·12345", "测试***"),
            ("入场 京A1234学 / 川A1234挂", "入场 *** / ***"),
            ("联系 qa @ example.test", "联系 *** @ example.test"),
            ("中文邮箱 合成用户@example.test", "中文邮箱 ***@example.test"),
            ("联系邮箱qa@example.test", "联系邮箱***@example.test"),
            ("电子邮箱合成用户@example.test", "电子邮箱***@example.test"),
            ("请联系qa@example.test", "请联系***@example.test"),
            ("客户姓名 测试甲，电话 13800000001", "客户姓名 ***，电话 138****0001"),
            ("联系人 测试客户 联系电话 13800000001", "联系人 *** 联系电话 138****0001"),
            ("Full Name Test Person", "Full Name ***"),
            ("收货地址 上海市合成区样例路1号", "收货地址 ***"),
            ("收货地址合成市样例路1号", "收货地址***"),
            ("联系方式：姓名测试甲，手机13800000001", "联系方式：姓名***，手机138****0001"),
            ("联系人姓名测试甲 手机 13800000001", "联系人姓名*** 手机 138****0001"),
            ("联系人为合成甲，街道：模拟区样例路12号", "联系人为***，街道：***"),
            ("联系地址在上海市测试路12号，请联系 13800000001", "联系地址在***，请联系 138****0001"),
            ("客户姓名为测试甲，电话 13800000001", "客户姓名为***，电话 138****0001"),
            (
                "用户信息：客户姓名：测试甲；联系电话：13800000001",
                "用户信息：客户姓名：***；联系电话：138****0001",
            ),
            (
                "工单号：13900001111 / 手机号：13800000001 / 姓名：测试甲",
                "工单号：13900001111 / 手机号：138****0001 / 姓名：***",
            ),
            (
                "乘客邮箱地址＝qa@example.test，联系人姓名＝合成甲",
                "乘客邮箱地址＝***@example.test，联系人姓名＝***",
            ),
        ]
    ):
        yield _record(f"typed-{i}", raw, answer)
    yield TextCase(
        "names-phone-ticket",
        "客户回访记录。联系人：测试甲、测试乙；手机：13800000001。工单号：13900001111。",
        "客户回访记录。联系人：***、***；手机：138****0001。工单号：13900001111。",
        targets=("测试甲", "测试乙", "13800000001"),
        controls=("客户回访记录", ticket),
    )
    yield TextCase(
        "names-desk",
        "回访记录：联系人 测试甲、测试乙，前台 021-55550000。",
        "回访记录：联系人 ***、***，前台 ***。",
        targets=("测试甲", "测试乙", "021-55550000"),
        controls=("回访记录", "前台"),
    )
    yield TextCase(
        "names-commas",
        "回访记录。姓名：合成甲，合成乙, 合成丙，已完成。",
        "回访记录。姓名：***，***, ***，已完成。",
        targets=("合成甲", "合成乙", "合成丙"),
        controls=("回访记录", "已完成"),
    )
    for i, untouched in enumerate(
        [
            "工单号 13900001111",
            "使用日期 2026-12-12 09:30:01",
            "系统版本 12.34.56",
            "工单号 4111111111111111",
            "姓名 字段如何处理",
            "备注 联系地址 需要人工确认",
            "收件人 手机号",
            "价格 123456.78",
            "检查姓名 全部遮挡",
            "产品编号 QA-20261212-0001",
            "普通业务文本，姓名规则保留",
            "联系人姓名 和手机号 全部遮挡",
            "请统计姓名信息",
            "客户姓名一列",
            "姓名以及邮箱字段",
            "联系人列表",
            "姓名还是按知识库",
            "联系人允许匿名查看",
            "联系人姓名 按知识库",
            "姓名照旧",
            "姓名列的规则",
            "服务工单 WO-001",
        ]
    ):
        yield TextCase(
            f"control-{i}",
            untouched + "，手机 13800000001",
            untouched + "，手机 138****0001",
            targets=("13800000001",),
            controls=(untouched,),
        )
    for i, key in enumerate(("phone", "手机", "联系电话", "手机号码", "Mobile")):
        header = f"姓名,{key},工单号,邮箱"
        body = "测试人,13800000001,13900001111,qa@example.test"
        answer = "***,138****0001,13900001111,***@example.test"
        yield TextCase(
            f"csv-{i}",
            header + "\r\n" + body + "\r\n",
            header + "\r\n" + answer + "\r\n",
            "csv",
            targets=("测试人", "13800000001", "qa@example.test"),
            controls=(ticket,),
        )
        yield TextCase(
            f"json-{i}",
            json.dumps(
                {key: 13800000001, "工单号": 13900001111, "姓名": "测试人"},
                ensure_ascii=False,
                indent=2,
            ),
            json.dumps(
                {key: "138****0001", "工单号": 13900001111, "姓名": "***"},
                ensure_ascii=False,
                indent=2,
            ),
            "json",
            targets=("测试人", "13800000001"),
            controls=(ticket,),
        )
        yield TextCase(
            f"json-nested-{i}",
            '{"records":[{"' + key + '":13800000001}],"ticket":13900001111}',
            '{"records":[{"' + key + '":"138****0001"}],"ticket":13900001111}',
            "json",
            targets=("13800000001",),
            controls=(ticket,),
        )
        yield TextCase(
            f"jsonl-{i}",
            '{"' + key + '":"13800000001"}\n{"邮箱":"qa@example.test"}\n',
            '{"' + key + '":"138****0001"}\n{"邮箱":"***@example.test"}\n',
            "jsonl",
            targets=("13800000001", "qa@example.test"),
        )
        yield TextCase(
            f"tsv-{i}",
            header.replace(",", "\t") + "\r\n" + body.replace(",", "\t") + "\r\n",
            header.replace(",", "\t") + "\r\n" + answer.replace(",", "\t") + "\r\n",
            "tsv",
            targets=("测试人", "13800000001", "qa@example.test"),
            controls=(ticket,),
        )


def score_text(case, output):
    """Count complete implanted values still readable and control phrases lost in the copy."""

    # Include typing variations even when the writer normalised the text without masking it.
    def compact(text):
        return re.sub(r"[\s\u200b\u2060\-‑‐]", "", unicodedata.normalize("NFKC", text)).casefold()

    actual = compact(output)
    return {
        "targets": len(case.targets),
        "missed": sum(compact(v) in actual for v in case.targets),
        "controls": len(case.controls),
        "altered": sum(v not in output for v in case.controls),
    }


def analyze_text(cases=None):
    from backend.documents.text_detection import RecognizedDocument, sniff
    from backend.documents.field_rules import DEFAULT, InputError

    scores = []
    for case in text_cases() if cases is None else cases:
        started = time.perf_counter()
        measurements = None
        try:
            data = case.source.encode()
            doc = RecognizedDocument(data, sniff(data, "case." + case.ext), DEFAULT)
            out = doc.make(DEFAULT)
            verified = doc.verify(out, DEFAULT)["passed"]
            value = out.decode()
            correct = verified and value == case.expected
            measurements = score_text(case, value)
            retained = measurements["altered"] == 0
            leaked = measurements["missed"] > 0
        except InputError:
            correct = retained = verified = leaked = False
        scores.append(
            dict(
                name=case.name,
                passed=correct,
                verified=verified,
                retained=retained,
                leak=leaked,
                measurements=measurements,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
            )
        )
    return scores


CARD_STYLES = [
    (46, "white", "#202534"),
    (32, "#f4f3ff", "#24222f"),
    (24, "white", "#10191a"),
    (33, "#171a24", "#f3f6fb"),
]
CARD_FIELDS = (
    "13800000001",
    "138 0000 0001",
    "qa@example.test",
    "姓名：测试人",
    "021-55550000",
    "LSVAB123456789012",
    "沪A·12345",
    "110101 19900101 001X",
    "客户姓名 测试甲",
    "收货地址 合成市样例路1号",
    "01055550000",
    "008613800000001",
)


def visual_samples(selected=None):
    fonts = Path("C:/Windows/Fonts")
    regular = next(
        (
            path
            for path in (fonts / "msyh.ttc", fonts / "simhei.ttf", "DejaVuSans.ttf")
            if isinstance(path, str) or path.is_file()
        ),
        None,
    )
    for i, (size, bg, ink) in enumerate(CARD_STYLES):
        font = ImageFont.truetype(str(regular), size)
        for j, line in enumerate(CARD_FIELDS):
            if selected is not None and f"card-{i}-{j}" not in selected:
                continue
            im = Image.new("RGB", (920, 320), bg)
            draw = ImageDraw.Draw(im)
            draw.text(
                (48, 24), "SERVICE RECORD", fill=ink, font=ImageFont.truetype(str(regular), 22)
            )
            target = draw.textbbox((47, 102), line, font=font)
            draw.text((47, 102), line, fill=ink, font=font)
            control = "工单号：13900001111"
            allowed = draw.textbbox((47, 222), control, font=font)
            draw.text((47, 222), control, fill=ink, font=font)
            yield f"card-{i}-{j}", im, target, allowed


def analyze_visual(cases=None):
    from backend.media import media_redaction as media

    scores = []
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "source.png"
        dst = Path(tmp) / "candidate.png"
        config = dict(face=False, ocr=True, plates=False, regions=[])
        for name, im, target, allowed in visual_samples() if cases is None else cases:
            started = time.perf_counter()
            im.save(src)
            manifest = media.render(src, "image", dst, config, lambda _: None)
            report = media.verify_delivery(src, "image", dst, manifest, config, lambda _: None)
            before = media.photo(src)
            after = media.photo(dst)
            x, y, xx, yy = target
            masked = after[y:yy, x:xx].max(axis=2) < 5
            covered = float(np.mean(masked))
            ink = np.abs(before[y:yy, x:xx].astype(np.int16) - before[0, 0]).max(axis=2) > 72
            retained_target_pixels = int((ink & ~masked).sum())
            assert ink.any()
            x, y, xx, yy = allowed
            retained = bool(np.array_equal(after[y:yy, x:xx], before[y:yy, x:xx]))
            ok = report["passed"] and covered >= 0.975 and not retained_target_pixels and retained
            scores.append(
                dict(
                    name=name,
                    passed=ok,
                    verified=report["passed"],
                    retained=retained,
                    coverage=round(covered, 4),
                    unmasked_ink=retained_target_pixels,
                    leak=bool((covered < 0.975 or retained_target_pixels) and report["passed"]),
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                )
            )
            if not ok:
                print(
                    name,
                    "coverage",
                    round(covered, 3),
                    "control",
                    retained,
                    "verified",
                    report["passed"],
                    flush=True,
                )
    return scores


def main():
    parser = argparse.ArgumentParser(description="本地合成样例评测")
    parser.add_argument("--suite", choices=("text", "visual", "all"), default="all")
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()
    results = {}
    for name, run in (("text", analyze_text), ("visual", analyze_visual)):
        if args.suite not in ("all", name):
            continue
        items = run()
        summary = {
            "cases": len(items),
            "passed": sum(r["passed"] for r in items),
            "leaks": sum(r["leak"] for r in items),
            "incorrect_controls": sum(not r["retained"] for r in items),
            "median_ms": round(statistics.median(r["elapsed_ms"] for r in items), 2),
            "failures": [r["name"] for r in items if not r["passed"]],
        }
        results[name] = {"summary": summary, "cases": items}
        print(name, summary, flush=True)
    report = BASE / ".local/qa" / ("evaluation-" + args.suite + ".json")
    report.parent.mkdir(exist_ok=True, parents=True)
    report.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.strict and any(result["summary"]["failures"] for result in results.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
