"""Known-answer checks on deterministic fixtures, never on a user's files or policies."""

import hashlib
import io
import json
import tempfile
import time
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import av
import numpy as np
from PIL import Image
from scripts import evaluate_conditions, evaluate_masking

from backend.agent.cancellation import TurnCancelled, checkpoint
from backend.quality import agent_checks
from backend.documents.pdf_redaction import _open, preview_page
from backend.delivery.masking_service import claim, create_job, execute
from backend.workspace.job_store import Store, checksum

ROOT = Path(__file__).resolve().parents[2]
DEVELOPMENT = ROOT / "fixtures" / "quality-release.json"
EXECUTION = {"quick": "快速自检", "full": "完整自检"}
GROUPS = {
    "agent": "Agent 决策与工具约束",
    "text": "文本与结构化数据",
    "linkage": "同值关联与项目隔离",
    "cards": "图片文字与保留区",
    "forms": "不同拍摄条件",
    "files": "Office 与 PDF",
    "video": "视频逐帧检查",
}
FAST_CARDS = {"card-1-0", "card-3-3"}
FAST_FORMS = ["desktop", "quarter"]
BUSINESS = (
    "service-contacts.xlsx",
    "service-record.docx",
    "service-record.pdf",
    "service-brief.pptx",
)
MOVIE = "service-clip.mp4"


# Include orchestration, inspection and every file handler in the build fingerprint.
def engine_digest():
    digest = hashlib.sha256()
    for f in [
        *(
            p.relative_to(ROOT).as_posix()
            for p in sorted((ROOT / "backend").rglob("*.py"))
            if "assets" not in p.parts
        ),
        "backend/assets/manifest.json",
        *(
            p.relative_to(ROOT).as_posix()
            for p in sorted((ROOT / "backend/skills").glob("*/SKILL.md"))
        ),
        "requirements.txt",
        "scripts/evaluate_masking.py",
        "scripts/evaluate_conditions.py",
        *(f"fixtures/{name}" for name in (*BUSINESS, MOVIE)),
    ]:
        digest.update(f.encode())
        digest.update((ROOT / f).read_bytes())
    return digest.hexdigest()


def counts(mode):
    full = mode == "full"
    return {
        "agent": len(agent_checks.CASES),
        "text": sum(1 for _ in evaluate_masking.text_cases()),
        "linkage": 2,
        "cards": (len(evaluate_masking.CARD_STYLES) * len(evaluate_masking.CARD_FIELDS))
        if full
        else len(FAST_CARDS),
        "forms": len(evaluate_conditions.SCENARIOS if full else FAST_FORMS),
        "files": len(BUSINESS) if full else 1,
        "video": int(full),
    }


def _export(store, name):
    file = ROOT / "fixtures" / name
    with file.open("rb") as src:
        jid = create_job(store, name, src, "standard")
    version = claim(store, jid, "内置合成资料自检", "local", {})
    execute(store, jid, "内置合成资料自检", "local", expected_run=version)
    job = store.get(jid)
    if job["state"] != "verified" or not job["report"].get("passed"):
        raise ValueError("未生成通过核验的合成副本。")
    target = store.directory(jid) / job["output"]
    if not target.is_file() or checksum(target) != job["digest"]:
        raise ValueError("合成副本摘要不一致。")
    return target


def _office(store, name):
    target = _export(store, name)
    if target.suffix == ".pdf":
        with _open(target) as doc:
            if len(doc) != 2 or doc.count_attachments():
                return False
            for i in range(len(doc)):
                with closing(doc[i]) as page, closing(page.get_textpage()) as text:
                    if text.count_chars():
                        return False
        with Image.open(io.BytesIO(preview_page(target, 2))) as page:
            pixels = np.asarray(page.convert("RGB"))
        return bool(pixels[268:276, 140:393].max() <= 2 and pixels[370:390, 80:300].mean() > 160)
    with ZipFile(target) as z:
        if z.testzip() is not None:
            return False
        contents = b"".join(z.read(n) for n in z.namelist() if n.endswith((".xml", ".rels")))
        if any(
            s in contents for s in (b"13800000001", b"13700001234", b"mailto:", b"021-55550000")
        ):
            return False
        if target.suffix == ".pptx" and any(
            "notesSlides" in x or "thumbnail" in x for x in z.namelist()
        ):
            return False
        if target.suffix == ".xlsx":
            from openpyxl import load_workbook

            with closing(load_workbook(target)) as wb:
                if (
                    not any(s.sheet_state != "visible" for s in wb)
                    or wb.active["C3"].value != "138****0001"
                ):
                    return False
        return b"138****0001" in contents and b"13900001111" in contents


def _video(store):
    output = _export(store, MOVIE)
    unavailable = False, "视频核验未取得可比的 24 帧", None
    with av.open(str(ROOT / "fixtures" / MOVIE)) as original, av.open(str(output)) as processed:
        valid = not processed.streams.audio
        count = missed = 0
        for i, (source, copy) in enumerate(
            zip(original.decode(video=0), processed.decode(video=0), strict=True)
        ):
            checkpoint()
            before = source.to_ndarray(format="bgr24")
            after = copy.to_ndarray(format="bgr24")
            if before.shape != after.shape or abs(source.time - copy.time) > 0.02:
                return unavailable
            x = 50 + 3 * i
            dark = before[154:222, x : x + 285].max(axis=2) < 85
            covered = after[154:222, x : x + 285].max(axis=2) < 45
            if not np.any(dark):
                return unavailable
            missed += int(np.any(dark & ~covered))
            control = np.abs(before[238:300, 40:310].astype(np.int16) - after[238:300, 40:310])
            if control.mean() > 7:
                valid = False
            count += 1
    if count != 24:
        return unavailable
    note = f"{missed} 帧的预标目标未完全遮挡" if missed else ""
    return valid and not missed, note, {"target_frames": count, "missed_frames": missed}


def _linkage(store, name):
    """Compare two actual output files in the isolated self-test store."""
    values = []
    for i, number in enumerate(("13800000001", "+86 138 0000 0001")):
        project = "alpha" if i == 0 or name == "same-project" else "beta"
        data = {"phone": number, "ticket": "13900001111"}
        jid = create_job(store, "case.json", io.BytesIO(json.dumps(data).encode()), "linkage")
        with store.connection(True) as db:
            db.execute("INSERT OR IGNORE INTO projects VALUES(?,?)", (project, project))
            db.execute("INSERT INTO file_projects VALUES(?,?)", (jid, project))
        version = claim(store, jid, "代号自检", "local", {})
        execute(store, jid, "代号自检", "local", expected_run=version)
        result = store.get(jid)
        if result["state"] != "verified":
            return False
        out = json.loads((store.directory(jid) / result["output"]).read_bytes())
        if not out["phone"].startswith("〔手机号·") or out["ticket"] != data["ticket"]:
            return False
        values.append(out["phone"])
    return (values[0] == values[1]) == (name == "same-project")


def _case(root, store, group, name, sample):
    if group == "agent":
        return (
            agent_checks.run(Store(root / ("agent-" + sample)), sample),
            "本机 Agent 行为与对照不一致",
            None,
        )
    if group == "linkage":
        return _linkage(store, name), "", None
    if group in ("text", "cards"):
        test = evaluate_masking.analyze_text if group == "text" else evaluate_masking.analyze_visual
        row = test([sample])[0]
        reasons = []
        if not row["verified"]:
            reasons.append("未通过输出核验")
        if not row["retained"]:
            reasons.append("保留内容变化")
        if row["leak"] or row.get("unmasked_ink"):
            reasons.append("目标未完全遮挡")
        if not row["passed"] and not reasons:
            reasons.append("与预期文本或像素不一致")
        return row["passed"], "、".join(reasons), row.get("measurements")
    if group == "forms":
        row = evaluate_conditions.check(root, name)
        reasons = []
        if row["missed"]:
            reasons.append("未完整覆盖 " + "、".join(row["missed"]))
        if row["controls_changed"]:
            reasons.append(f"{len(row['controls_changed'])} 个保留区变化")
        return row["passed"], "。".join(reasons), None
    if group == "video":
        return _video(store)
    return _office(store, name), "", None


def metrics(rows):
    """Pool counts, never average percentages or treat failed measurements as clean copies."""

    def group_counts(group):
        selected = [r.get("measurements") for r in rows if r["group"] == group]
        if not selected:
            return {}, "快速自检不含视频" if group == "video" else "未测试"
        if not all(selected):
            return {}, "未取得全部样本的可比输出"
        return {key: sum(m[key] for m in selected) for key in selected[0]}, ""

    def ratio(label, n, total, reason):
        return {
            "label": label,
            "numerator": n if total else None,
            "denominator": total,
            "value": n / total if total else None,
            "reason": "" if total else (reason or "没有标注样本"),
        }

    text, why = group_counts("text")
    video, absent = group_counts("video")
    targets, missed = text.get("targets", 0), text.get("missed", 0)
    controls, altered = text.get("controls", 0), text.get("altered", 0)
    return {
        "text_leak_rate": ratio("文本漏遮率", missed, targets, why),
        "text_recall": ratio("文本召回率", targets - missed, targets, why),
        "text_overmask_rate": ratio("文本误遮率", altered, controls, why),
        "text_preservation": ratio("正常内容保留率", controls - altered, controls, why),
        "video_frame_leak_rate": ratio(
            "视频目标漏遮帧率", video.get("missed_frames", 0), video.get("target_frames", 0), absent
        ),
    }


def _inputs(mode):
    for key, name in agent_checks.CASES.items():
        yield "agent", name, key
    for case in evaluate_masking.text_cases():
        yield "text", case.name, case
    yield "linkage", "same-project", None
    yield "linkage", "different-projects", None
    for sample in evaluate_masking.visual_samples(None if mode == "full" else FAST_CARDS):
        yield "cards", sample[0], sample
    for name in evaluate_conditions.SCENARIOS if mode == "full" else FAST_FORMS:
        yield "forms", name, None
    for name in BUSINESS if mode == "full" else BUSINESS[:1]:
        yield "files", name, None
    if mode == "full":
        yield "video", MOVIE, None


def run(mode, progress=lambda *args: None):
    if mode not in EXECUTION:
        raise ValueError("无效自检类型")
    rows = []
    groups = {
        key: {"total": amount, "checked": 0, "passed": 0}
        for key, amount in counts(mode).items()
        if amount
    }
    total = sum(g["total"] for g in groups.values())
    started = time.time()
    origin = engine_digest()
    with tempfile.TemporaryDirectory(prefix="yinmo-selftest-") as temp:
        root = Path(temp)
        store = Store(root / "sandbox")
        for group, name, sample in _inputs(mode):
            checkpoint()
            if not groups[group]["checked"] or group != "text":
                progress(group, len(rows), total, sum(x["passed"] for x in groups.values()))
            before = time.perf_counter()
            measurements = None
            try:
                passed, note, measurements = _case(root, store, group, name, sample)
            except TurnCancelled:
                raise
            except Exception as exc:
                passed, note = False, "未能完成本项检查（" + type(exc).__name__ + "）"
            rows.append(
                dict(
                    group=group,
                    name=name,
                    passed=bool(passed),
                    note="" if passed else note or "实际输出与对照不一致",
                    ms=round((time.perf_counter() - before) * 1000, 2),
                    measurements=measurements,
                )
            )
            groups[group]["checked"] += 1
            groups[group]["passed"] += int(passed)
    checkpoint()
    if len(rows) != total or engine_digest() != origin:
        raise RuntimeError("自检样本或引擎发生变化。")
    return dict(
        mode=mode,
        build=origin,
        created=started,
        finished=time.time(),
        checked=len(rows),
        total=total,
        passed=sum(item["passed"] for item in rows),
        groups=groups,
        metrics=metrics(rows),
        rows=rows,
    )


def release_summary():
    if not DEVELOPMENT.exists():
        return None
    record = json.loads(DEVELOPMENT.read_text(encoding="utf-8"))
    return {k: v for k, v in record.items() if k != "rows"}
