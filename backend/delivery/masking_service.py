import hashlib
import logging
import math
from collections import Counter
import shutil
import time
import uuid
from pathlib import Path

from backend.rules import code_rules
from backend.media import detection_zones
from backend.inspection import content_inspection as inspection
from backend.media import media_redaction as media
from backend.rules import project_rules
from backend.rules import masking_scope as scope
from backend.media import video_timeline as timeline
from backend.rules import pseudonyms
from backend.agent.cancellation import TurnCancelled, checkpoint
from backend.documents.text_detection import RecognizedDocument, sniff
from backend.documents.office_documents import MAX_OFFICE_BYTES, read_office
from backend.documents.pdf_redaction import PdfDocument
from backend.media.ocr_detection import TARGETS
from backend.rules.term_dictionary import for_job
from backend.agent.model_context import model_text
from backend.agent import execution_budget as harness
from backend.agent import task_plan, visual_plan
from backend.delivery import hit_review
from backend.documents.field_rules import (
    DEFAULT,
    FIELD_NAMES,
    OPTIONS,
    Document,
    InputError,
    field_id,
    kind_of,
    make_document,
    missing_fields,
    options_for,
    rule_for,
    verify_document,
)
from backend.workspace.job_store import checked_source, checksum

FORMATS = {
    "txt": "document",
    "csv": "document",
    "tsv": "document",
    "json": "document",
    "jsonl": "document",
    "ndjson": "document",
    "xlsx": "document",
    "docx": "document",
    "pptx": "document",
    "pdf": "document",
    "png": "image",
    "jpg": "image",
    "jpeg": "image",
    "webp": "image",
    "mp4": "video",
    "mov": "video",
    "webm": "video",
    "mkv": "video",
}
LIMIT = 96 * 1024 * 1024
RICH_FORMATS = {"xlsx", "docx", "pptx", "pdf"}


def read_rich(data, ext):
    return PdfDocument(data) if ext == "pdf" else read_office(data, ext)


def create_job(
    store, filename, stream, policy, face=True, ocr=None, plates=None, origin=None, car_logo=None
):
    filename = Path(str(filename).replace("\\", "/")).name[:160]
    first = stream.read(65536)
    ext = sniff(first, filename, stream)
    kind = FORMATS.get(ext)
    if not kind:
        raise InputError(
            "请选择文本、CSV、TSV、JSON、JSONL、XLSX、DOCX、PPTX、PDF、常见图片或视频文件。"
        )
    jid = uuid.uuid4().hex
    directory = store.directory(jid)
    directory.mkdir(parents=True)
    path = directory / ("source." + ext)
    try:
        total = len(first)
        digest = hashlib.sha256(first)
        max_bytes = LIMIT
        if kind == "document":
            max_bytes = MAX_OFFICE_BYTES if ext in RICH_FORMATS else 4 * 1024 * 1024
        with path.open("xb") as target:
            target.write(first)
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise InputError(
                        "文本上限为 4 MiB，Office 和 PDF 上限为 24 MiB，图片和视频上限为 96 MiB。"
                    )
                target.write(chunk)
                digest.update(chunk)
        summarize = None
        if kind == "document":
            raw = path.read_bytes()
            rich = read_rich(raw, ext) if ext in RICH_FORMATS else None

            def summarize(snapshot, terms):
                if rich is not None:
                    return rich.bind(
                        pseudonyms.transient(snapshot["rules"]), snapshot["knowledge"], terms
                    ).summary()
                doc = RecognizedDocument(raw, ext, snapshot["rules"], snapshot["knowledge"], terms)
                return {
                    "fields": doc.fields(),
                    "optional_flags": dict(doc.optional_flags),
                    "rows": doc.record_count,
                    "encoding": doc.codec.label,
                    "private_hits": dict(doc.private_hits),
                }

            meta = {}
        else:
            try:
                meta = media.info(path, kind)
            except InputError:
                raise
            except Exception as exc:
                raise InputError("无法读取此媒体，请检查文件格式或重新编码。") from exc
        config = {
            "face": face,
            "ocr": kind in ("image", "video") if ocr is None else ocr,
            "plates": bool(face or (kind in ("image", "video") if ocr is None else ocr))
            if plates is None
            else plates,
            "car_logo": (
                kind != "document"
                and (car_logo if car_logo is not None else bool(face or ocr is not False))
            ),
            "regions": [],
            "overrides": {},
        }
        store.create(
            jid,
            filename,
            kind,
            ext,
            policy,
            config,
            meta
            | {
                "bytes": total,
                "source_digest": digest.hexdigest(),
                "recognition": 2,
                "format": ext,
            },
            origin=origin,
            summarize=summarize,
        )
        return jid
    except BaseException:
        shutil.rmtree(directory)
        raise


def rules_for(job):
    return project_rules.effective(
        job["config"].get("active_policy") or job["policy"], job["config"], job["ext"]
    )


def config_for(job, changes):
    cfg = dict(job["config"])
    if "skill_contract" in changes:
        if changes["skill_contract"]:
            cfg["skill_contract"] = changes["skill_contract"]
        else:
            cfg.pop("skill_contract", None)
    if changes.get("review_masks"):
        cfg["review_masks"] = sorted(
            set(cfg.get("review_masks", [])) | set(changes["review_masks"])
        )
    if "document_settings" in changes:
        cfg.pop("rules_source", None)
        if base := changes.get("document_settings"):
            cfg.update(
                active_policy=base["policy"],
                overrides=base["overrides"],
                rules_source=base["reference"],
                code_specs=base["code_specs"],
            )
    if changes.get("reset_rules"):
        cfg.pop("active_policy", None)
        cfg["overrides"] = {}
    if changes.get("extra_terms"):
        cfg["extra_terms"] = list(
            dict.fromkeys([*cfg.get("extra_terms", []), *changes["extra_terms"]])
        )
    if changes.get("code_specs"):
        specs = list(cfg.get("code_specs", []))
        for item in changes["code_specs"]:
            spec = code_rules.validate(code_rules.CodeSpec.model_validate(item)).model_dump()
            if spec not in specs:
                specs.append(spec)
        cfg["code_specs"] = specs
    if "base" in changes:
        if changes["base"] is None:
            cfg.pop("base", None)
        elif job["kind"] in ("image", "video"):
            cfg["base"] = changes["base"]
        else:
            raise InputError("仅图片和视频可从已交付版本补遮。")
    if "active_policy" in changes:
        current = cfg.get("active_policy") or job["policy"]
        proposed = changes["active_policy"]
        if any(proposed.get(k) != current.get(k) for k in ("id", "version", "rules")):
            cfg.update(active_policy=changes["active_policy"], overrides={})
    overrides = dict(cfg["overrides"])
    fields = job["meta"].get("fields", {})
    selected = dict(changes.get("choices", {}))
    if job["ext"] == "pdf" and "pseudonym" in selected.values():
        raise InputError(
            "PDF 按画面区域遮挡，无法写入一致代号。请改用全部遮挡或提供可编辑的源文档。"
        )
    project_rules.check_choices(cfg, selected)
    available = set(fields).union(job["meta"].get("optional_flags", ()))
    kinds = Counter(kind_of(k) for k in available)
    active = (cfg.get("active_policy") or job["policy"])["rules"]
    for key, method in selected.items():
        if key not in available or method not in OPTIONS[kind_of(key)]:
            raise InputError("所选字段规则不适用于当前任务。")
        # Two columns can share a type without sharing a treatment. Exact column rules win.
        custom = "field:" + key.strip()
        exact = kinds[kind_of(key)] > 1 or custom in active or custom in overrides
        overrides[custom if exact else field_id(key)] = method
    cfg["overrides"] = overrides
    for key in ("regions", "search_zones"):
        if key not in changes:
            continue
        cfg[key] = media.regions_valid(changes[key])
        duration = job["meta"].get("duration", 0)
        for region in cfg[key]:
            if job["kind"] == "image" and (region["start"] or region["end"] is not None):
                raise InputError("图片选区无需时间范围。")
            if duration and region["start"] >= duration:
                raise InputError("选区开始时间超出视频时长。")
            if duration and region["end"] is not None and region["end"] > duration + 0.07:
                raise InputError("选区结束时间超出视频时长。")
    if "car_logo" not in changes and all(
        changes.get(k) is False for k in ("face", "ocr", "plates")
    ):
        cfg["car_logo"] = False  # Pre-2.3 manual selections never opted into a new detector.
    for name in ("face", "ocr", "plates", "car_logo", "require_plate"):
        if name in changes:
            cfg[name] = changes[name]
    if "targets" in changes:
        targets = changes["targets"]
        if targets is not None and any(x not in TARGETS for x in targets):
            raise InputError("尚未支持这种文字检测目标。")
        cfg["targets"] = targets
    if "window" in changes:
        span = changes["window"] or {}
        if span:
            start, end = span["start"], span["end"]
            if job["kind"] != "video" or not (
                0 <= start < end <= (job["meta"].get("duration") or media.MAX_SECONDS) + 0.07
            ):
                raise InputError("时间范围超出视频时长。")
        cfg["window"] = span
    if cfg.get("search_zones"):
        if job["kind"] == "document" or cfg["regions"] or cfg.get("window"):
            raise InputError("框内识别需单独设置，每个框可以有自己的时段。")
        if not (cfg["face"] or cfg["ocr"] or cfg.get("car_logo") or media.plate_enabled(cfg)):
            raise InputError("请为框内识别选择至少一个检测目标。")
    return cfg


def media_input(store, job):
    """An additive edit starts from the exact masked bytes the operator saw."""
    base = job["config"].get("base")
    if not base:
        return checked_source(store, job)
    from backend.workspace.conversation_store import Conversations

    row, path = Conversations(store, initialize=False).output(base["chat"], base["id"])
    if row["job"] != job["id"] or row["revision"] != base["revision"] or row["kind"] != job["kind"]:
        raise InputError("所选补遮版本和文件不匹配。")
    return path


class Work:
    def __init__(self, store, job):
        self.store, self.job = store, job
        self.jid, self.run = job["id"], job["run"]
        self.config = job["config"]
        directory = store.directory(self.jid)
        self.source = directory / ("source." + job["ext"])
        self.kind = job["kind"]
        ext = {"image": "png", "video": "mp4"}.get(self.kind, job["ext"])
        self.target = directory / ("output-" + self.run + "." + ext)
        self.rules = pseudonyms.bind(store, job, rules_for(job))
        self.terms = for_job(store, job)
        self.doc = None
        self.rich = ext in RICH_FORMATS
        if self.kind == "document":
            data = self.source.read_bytes()
            checked_source(store, job, content=data)
            knowledge = job["policy"].get("knowledge", [])
            if self.rich:
                self.doc = read_rich(data, ext).bind(self.rules, knowledge, self.terms)
            elif job["meta"].get("recognition") == 2:
                self.doc = RecognizedDocument(data, ext, self.rules, knowledge, self.terms)
            else:
                self.doc = Document.read(data, ext)
        else:
            checked_source(store, job)
        self.missing = missing_fields(self.doc, self.rules) if self.doc else []
        hit_review.apply(self)
        self.need_area = self.doc is None and not (
            self.config["regions"]
            or self.config["face"]
            or self.config["ocr"]
            or self.config.get("car_logo")
            or media.plate_enabled(self.config)
        )
        self.manifest = None
        self.scope_error = None
        self.report = {}
        self.generated = False
        self.frame_stats = {}
        self.verified_digest = ""
        self.committed = False
        self.readings = []
        self.location_pages = []
        # Reconfiguring a Work rebinds the document, but never resets its correction budget.
        self.corrections = getattr(self, "corrections", [])

    def correct(self, why):
        checkpoint()
        active = harness.current()
        limit = (active.limits if active else harness.DEFAULT).correction_rounds
        if len(self.corrections) >= limit:
            self.record("correction_limit", "已达到本附件自动纠错上限，等待人工判断")
            return False
        self.corrections.append(why)
        task_plan.record(self, phase="正在修正", corrections=self.corrections)
        self.record("auto_correction", f"第 {len(self.corrections)} 次修正 · {why}")
        return True

    def call(self, name, function):
        checkpoint()
        task_plan.progress(self, name)
        started = time.monotonic()
        if getattr(self, "observer", None) is None:
            self.store.progress(self.jid, self.run, LABELS[name])
        try:
            result, note = function()
            if getattr(self, "read_only", False):
                self._remember_inspection(name, result)
            if name == "inspect_asset" and self.doc is not None:
                facts = [
                    f"{FIELD_NAMES.get(k, '自定义字段')} {count} 项"
                    for k, count in result.get("field_counts", {}).items()
                    if count
                ]
                if facts:
                    task_plan.record(self, observations=facts[:15])
            if name in ("scan_visual_frame", "inspect_video_timeline") and getattr(
                self, "read_only", False
            ):
                counts = (
                    result.get("categories")
                    if name == "scan_visual_frame"
                    else result.get("frames_by_target")
                )
                unit = "处" if name == "scan_visual_frame" else "帧"
                facts = [f"{k} {v} {unit}" for k, v in (counts or {}).items()]
                task_plan.record(
                    self,
                    observations=facts or ["检测范围内未命中"],
                    decisions=["仅检查，不生成副本"],
                )
            if name == "verify_preview":
                task_plan.record(self, phase="核验通过" if result.get("passed") else "核验未通过")
            return result
        except TurnCancelled:
            note = "已停止"
            raise
        except BaseException:
            note = "执行失败"
            raise
        finally:
            self.record(name, note, round((time.monotonic() - started) * 1000))

    def record(self, name, note, ms=0):
        observer = getattr(self, "observer", None)
        if observer is not None:
            observer(name, note, ms)
        else:
            self.store.event(self.jid, self.run, name, note, ms)

    def _remember_inspection(self, name, result):
        """Retain only measured, non-content observations for the per-attachment inspection card."""
        if name == "inspect_asset":
            details = {k: v for k, v in result.items() if k != "fields"}
            if self.doc:
                details["methods"] = [
                    {"type": kind_of(k), "count": n, "method": rule_for(k, self.rules)}
                    for k, n in self.doc.fields().items()
                ]
        elif name == "lookup_policy":
            details = {
                k: result[k]
                for k in ("version", "missing_types", "needs_region", "project_requirements")
            }
            if "rules" in result:
                details["methods"] = self.rule_summary()
            else:
                details["detectors"] = inspection.targets(
                    result["face"],
                    result["license_plates"],
                    (result.get("targets") or sorted(TARGETS)) if result["sensitive_text"] else (),
                    result.get("car_logo", False),
                )
        elif name in (
            "scan_visual_frame",
            "inspect_document_part",
            "inspect_document_images",
            "inspect_video_timeline",
        ):
            details = result
        else:
            return
        entry = {"tool": name, "data": details}
        if entry not in self.readings:
            self.readings.append(entry)

    def inspect(self):
        meta = self.job["meta"]
        if self.doc:
            counts = {}
            for k, count in self.doc.fields().items():
                kind = kind_of(k)
                counts[kind] = counts.get(kind, 0) + count
            data = {
                "field_counts": counts,
                "private_hits": dict(
                    getattr(self.doc, "private_hits", meta.get("private_hits", {}))
                ),
                "rows": self.doc.rows if self.rich else meta.get("rows", len(self.doc.rows)),
                "fields": [
                    {
                        "ref": f"f{i}",
                        "label": FIELD_NAMES.get(kind_of(k), f"字段{i}"),
                        "kind": kind_of(k),
                        "allowed": options_for(k, self.job["ext"]),
                        "effective_method": rule_for(k, self.rules),
                        "user_confirmed": k in getattr(self, "field_contract", {}),
                    }
                    for i, k in enumerate(self.doc.fields(), 1)
                ],
            }
            if self.terms.extras:
                data["additional_literals"] = {
                    "total": len(self.terms.extras),
                    "seen_in_text": len(self.terms.extra_seen),
                }
            if self.rich:
                data.update(
                    {
                        k: meta[k]
                        for k in ("structure", "embedded_images", "removed", "flattened")
                        if k in meta
                    }
                )
        else:
            data = {
                k: meta[k] for k in ("width", "height", "duration", "frames", "fps") if k in meta
            }
        return {"kind": self.kind, **data}, "读取了文件结构与类型"

    def inspect_part(self, number):
        data = self.doc.scan(number)
        if self.job["ext"] == "pdf":
            data = data | {"visual_units_checked": int(self.doc.pages[number - 1].raster)}
        elif self.job["ext"] == "pptx":
            data = data | {"visual_units_checked": self.doc.picture_slides.count(number)}
        return data, f"已检查文件第 {number} 部分"

    def scan(self, second, faces, sensitive_text, license_plates=True, car_logo=None):
        if self.kind == "video" and getattr(self, "read_only", False):
            point = inspection.frame_time(
                getattr(self, "inspection_directives", ""), self.job["meta"].get("duration") or 0
            )
            if point is not None:
                second = point
        if not math.isfinite(second) or second < 0 or second > self.job["meta"].get("duration", 0):
            raise InputError("请选择有效的画面时间点。")
        faces, license_plates, types, zones, names, car_logo = inspection.visual_limits(
            self, faces, license_plates, TARGETS if sensitive_text else (), car_logo
        )
        if zones and not any(detection_zones.inside(second, r) for r in zones):
            raise InputError("此时间点不在本轮指定的检查范围。")
        frame = media.read_frame(self.source, self.kind, second)
        labels = [
            box[-1].split("|")
            for box in detection_zones.detect(
                frame,
                second,
                {"search_zones": zones},
                media.detect,
                faces,
                bool(types),
                types or None,
                license_plates=license_plates,
                car_logo=car_logo,
                source_scan=True,
                terms=self.terms,
            )
        ]
        counts = dict(Counter(items[0] for items in labels))
        return {
            "second": second,
            "targets": inspection.targets(faces, license_plates, types, car_logo),
            "areas": names,
            "counts": counts,
            "categories": dict(Counter(v for items in labels for v in (items[1:] or items[:1]))),
        }, "已在本地检查选定画面"

    def scan_timeline(self, faces, license_plates, text_types, start, end, car_logo=None):
        if self.kind != "video" or not getattr(self, "read_only", False):
            raise InputError("请从视频只读检查任务调用时间轴检查。")
        faces, license_plates, text_types, zones, names, car_logo = inspection.visual_limits(
            self, faces, license_plates, text_types, car_logo
        )
        duration = self.job["meta"].get("duration") or media.MAX_SECONDS
        text = getattr(self, "inspection_directives", "")
        requested = list(dict.fromkeys(scope.requested_times(text, duration)))
        if inspection.frame_time(text, duration) is not None:
            raise InputError("单帧检查请调用 scan_visual_frame。")
        if not zones:
            if len(requested) == 1:
                start, end = requested[0]
            elif requested:
                # Reuse the time-aware area detector so disjoint windows keep their gaps.
                zones = [scope.manual_region("full", {"start": a, "end": b}) for a, b in requested]
            elif inspection.TIMELINE.search(text):
                start, end = None, None
        window = {"start": 0.0 if start is None else start, "end": duration if end is None else end}
        cfg = config_for(
            self.job,
            dict(
                face=faces,
                ocr=bool(text_types),
                plates=license_plates,
                car_logo=car_logo,
                regions=[],
                search_zones=zones,
                targets=text_types or None,
                window=None if zones else window,
            ),
        )
        progress = getattr(self, "inspection_progress", lambda _: None)
        manifest = media.scan_video(
            self.source,
            cfg | {"terms": self.terms, "frame_stats": self.frame_stats},
            lambda n: progress(self.frame_progress("只读检查", n)),
        )
        summary = timeline.summarize(manifest, duration=duration)
        windows = sorted(
            {(z["start"], z["end"] if z["end"] is not None else duration) for z in zones}
        )
        if len(windows) > 1:
            summary["windows"] = [dict(start=a, end=b) for a, b in windows]
        summary.update(
            total_frames=len(manifest),
            inference=self.frame_stats.get("source", {}),
            targets=inspection.targets(faces, license_plates, text_types, car_logo),
            areas=names,
            window={
                "start": min(zone["start"] for zone in zones),
                "end": max(zone["end"] if zone["end"] is not None else duration for zone in zones),
            }
            if zones
            else window,
            checked_frames=sum(media.active_at(t, cfg) for t, _ in manifest),
        )
        if not summary["checked_frames"]:
            raise InputError("指定检查范围内没有可用视频帧。")
        if any(not any(a <= t < b for t, _ in manifest) for a, b in windows):
            raise InputError("所选时段未全部测到有效画面，请核对起止时间。")
        return summary, f"只读检查了 {summary['checked_frames']} 帧，找到 {summary['count']} 段目标"

    def frame_progress(self, stage, number):
        total = self.job["meta"].get("frames")
        if total and number <= total:
            return f"正在{stage} {number}/{total} 帧"
        return f"正在{stage}第 {number} 帧"

    def configure(self, changes):
        if getattr(self, "read_only", False):
            return {"state": "read_only"}, "本轮仅查询"
        if getattr(self, "fixed_drawing", False):
            return {"state": "fixed_selection"}, "已锁定用户标注的区域"
        contract = getattr(self, "field_contract", {})
        for key, method in changes.get("choices", {}).items():
            if (
                self.job["runtime"] == "sdk"
                and rule_for(key, self.rules) != method
                and contract.get(key) != method
                and not scope.permits_rule(
                    method, getattr(self, "user_directives", ""), key, self.doc.fields()
                )
            ):
                if key not in self.missing:
                    return {
                        "state": "keep_active_rule",
                        "field_type": kind_of(key),
                        "effective_method": rule_for(key, self.rules),
                        "detail": "该字段已有生效规则，本轮没有明确授权此项修改。请沿用现有规则。",
                    }, "未获用户明确授权，保留当前字段规则"
                self.asked = True
                return {
                    "state": "needs_input",
                    "field_type": kind_of(key),
                    "detail": "知识库缺此规则，用户尚未选择处理方式。请追问。",
                }, "缺规则，等待用户选择"
        if any(k in contract and contract[k] != v for k, v in changes.get("choices", {}).items()):
            return {
                "state": "use_user_rule",
                "required": {kind_of(k): v for k, v in contract.items()},
            }, "保留用户明确给定的字段约束"
        try:
            cfg = config_for(self.job, changes)
            if getattr(self, "visual_scope", None):
                try:
                    visual_plan.check_change(self, cfg)
                except InputError as exc:
                    if not self.correct(str(exc)):
                        self.scope_error = str(exc)
                    return {
                        "state": "scope_rejected",
                        "next": "prepare_delivery",
                        "reason": str(exc),
                    }, "保留已实测的检测范围"
        except InputError as exc:
            self.scope_error = str(exc)
            return {"state": "needs_input", "reason": self.scope_error}, "需要有效的处理范围"
        self.scope_error = None
        if cfg != self.config:
            with self.store.connection(True) as c:
                from backend.workspace.job_store import encode

                changed = c.execute(
                    "UPDATE jobs SET config=?,output='',digest='',report='{}' WHERE id=? AND run=? AND state='running'",
                    (encode(cfg), self.jid, self.run),
                ).rowcount
                if changed != 1:
                    raise InputError("任务状态已改变。")
            self.__init__(self.store, self.store.get(self.jid))
        return {
            "state": "configured",
            "missing_types": [kind_of(k) for k in self.missing],
        }, "已应用本任务的处理要求"

    def rule_summary(self):
        """Group active methods for the Agent without sending cell values or column names."""
        contract = getattr(self, "field_contract", {})
        groups = Counter(
            (kind_of(key), rule_for(key, self.rules), key in contract) for key in self.doc.fields()
        )
        return [
            dict(kind=kind, effective_method=method, confirmed=fixed, fields=count)
            for (kind, method, fixed), count in groups.items()
        ]

    def policy(self):
        missing_types = [kind_of(key) for key in self.missing]
        data = {
            "version": (self.config.get("active_policy") or self.job["policy"])["version"],
            "missing_types": missing_types,
            "knowledge_snapshot": [
                {
                    "type": model_text(r["target"]),
                    "method": r["method"],
                    "version": r["version"],
                }
                for r in self.job["policy"].get("knowledge", [])
                if r["enabled"]
            ],
            "private_groups": len(self.terms.snapshot),
            "additional_literals": len(self.terms.extras),
            "code_formats": len(self.terms.code_snapshot) + len(self.config.get("code_specs", [])),
            "project_requirements": project_rules.summary(self.config.get("project")),
            "needs_region": self.need_area,
        }
        if self.doc:
            data["rules"] = {k: v for k, v in self.rules.items() if k in DEFAULT}
            data["effective_fields"] = {
                f"f{i}": rule_for(key, self.rules) for i, key in enumerate(self.doc.fields(), 1)
            }
            data["ready_to_generate"] = not self.missing and not self.scope_error
        else:
            data.update(
                window=self.config.get("window"),
                targets=self.config.get("targets"),
                face=self.config["face"],
                license_plates=media.plate_enabled(self.config),
                car_logo=bool(self.config.get("car_logo")),
                sensitive_text=self.config["ocr"],
                regions=len(self.config["regions"]),
                search_zones=len(self.config.get("search_zones", [])),
                based_on=(self.config.get("base") or {}).get("revision"),
                fixed_selection=bool(getattr(self, "fixed_drawing", False)),
            )
        return data, "需要补充规则或选区" if self.missing or self.need_area else "适用规则齐全"

    def prepare(self):
        """One Agent call, with the same local preflight, evidence and independent verifier."""
        if getattr(self, "read_only", False) or not getattr(self, "delivery_required", False):
            return {"state": "read_only"}, "本轮未授权生成"
        if self.doc is not None:
            task_plan.record(self, decisions=["按已确认的字段规则处理，重新读取副本核验"])
        inspected = self.call("inspect_asset", self.inspect)
        policy = self.call("lookup_policy", self.policy)
        if self.missing or self.need_area:
            return {
                "state": "needs_input",
                "fields": [f for f in inspected.get("fields", []) if f["effective_method"] is None][
                    :30
                ],
                "missing_types": policy["missing_types"][:30],
                "needs_region": self.need_area,
                "next": "apply only explicit user instructions or request_input",
            }, "规则或范围尚待补充，未生成副本"
        candidate = self.call("make_preview", self.generate)
        if candidate.get("state") != "candidate_ready":
            return candidate, "未生成符合要求的候选文件"
        result = self.call("verify_preview", self.verify)
        if not self.report.get("passed"):
            return result, "核验未通过，未交付"
        return {"passed": True, "state": "verified"}, "本地检查、生成与核验已完成"

    def generate(self):
        if (
            self.doc
            and not self.doc.fields()
            and not getattr(self.doc, "private_hits", {})
            and not (
                self.job["meta"].get("embedded_images")
                or self.job["meta"].get("structure", {}).get("scan_pages")
            )
        ):
            self.scope_error = (
                "未找到指定词，也未发现其他可核验内容。请核对词语写法，未生成副本。"
                if self.terms.extras
                else "未识别到可处理的字段。请提供带字段名的清单，或说明具体需要遮挡的内容。"
            )
            return {"state": "needs_input", "reason": self.scope_error}, "未命中可核验的字段"
        if (
            not self.doc
            and getattr(self, "delivery_required", False)
            and not self.scope_error
            and not getattr(self, "fixed_drawing", False)
        ):
            try:
                scope.check_delivery(
                    self.user_directives, self.config, self.job["meta"].get("duration", 0)
                )
            except InputError as exc:
                self.scope_error = str(exc)
                return {
                    "state": "scope_not_confirmed",
                    "detail": self.scope_error,
                    "next": "set_visual_scope",
                }, "等待修正画面范围"
        if self.scope_error:
            return {"state": "needs_input", "reason": self.scope_error}, "等待补充范围"
        if getattr(self, "read_only", False):
            return {"state": "read_only"}, "本轮仅检查，不生成副本"
        if self.missing or self.need_area:
            return {
                "state": "needs_input",
                "missing_types": [kind_of(k) for k in self.missing],
                "needs_region": self.need_area,
            }, "等待补充规则或画面选区"
        if not self.generated:
            if self.rich:
                data = self.doc.make(
                    self.rules, lambda note: self.store.progress(self.jid, self.run, note)
                )
                self.target.write_bytes(data)
            elif self.doc:
                self.target.write_bytes(
                    self.doc.make(self.rules)
                    if isinstance(self.doc, RecognizedDocument)
                    else make_document(self.doc, self.rules)
                )
            else:
                self.render_source = media_input(self.store, self.job)
                prepared = None
                if getattr(self, "survey_config", None) == self.config:
                    checked_source(self.store, self.job)
                    prepared = self.survey_manifest
                self.manifest = media.render(
                    self.render_source,
                    self.kind,
                    self.target,
                    self.config
                    | {
                        "terms": self.terms,
                        "frame_stats": self.frame_stats,
                        "source_manifest": prepared,
                        "stage_progress": lambda note: self.store.progress(
                            self.jid, self.run, note
                        ),
                    },
                    lambda n: self.store.progress(
                        self.jid, self.run, self.frame_progress("识别源画面", n)
                    ),
                )
            self.generated = True
        return {"state": "candidate_ready"}, "已生成待核验副本"

    def verify(self):
        if not self.generated:
            return {"state": "no_candidate"}, "尚未生成候选文件"
        if not self.report:
            if self.doc:
                payload = self.target.read_bytes()
                self.report = (
                    self.doc.verify(payload, self.rules)
                    if not isinstance(self.doc, Document)
                    else verify_document(self.doc, payload, self.rules)
                )
                if (
                    self.report.get("residual_names")
                    and isinstance(self.doc, RecognizedDocument)
                    and self.doc.repair_names(self.rules, self.correct)
                ):
                    # Correct the original span map, never edit or trust the failed candidate.
                    self.generated = False
                    self.report = {}
                    checkpoint()
                    self.call("make_preview", self.generate)
                    return self.call(
                        "verify_preview", self.verify
                    ), "按并列姓名检查结果重新生成并核验"
                candidate_digest = hashlib.sha256(payload).hexdigest()
            else:
                self.report = media.verify_delivery(
                    self.render_source,
                    self.kind,
                    self.target,
                    self.manifest,
                    self.config
                    | {
                        "terms": self.terms,
                        "frame_stats": self.frame_stats,
                        "request_correction": self.correct,
                        "recheck_logo": getattr(self, "logo_retry", False),
                    },
                    lambda note: self.store.progress(self.jid, self.run, note),
                )
                candidate_digest = checksum(self.target)
            if self.config.get("base"):
                self.report["base_revision"] = self.config["base"]["revision"]
                self.report["added_regions"] = len(self.config["regions"])
            if self.config.get("rules_source"):
                self.report["rules_revision"] = self.config["rules_source"]["revision"]
            if self.doc is None:
                directions = (
                    getattr(self, "user_directives", "")
                    if getattr(self, "delivery_required", False)
                    else ""
                )
                scope.confirm_visual_targets(
                    self.report,
                    directions,
                    require_plate=bool(
                        self.config.get("require_plate") or scope.plate_required(directions)
                    ),
                )
            if self.doc is None and not self.report["passed"]:
                self.need_area = True
            if self.report["passed"]:
                if getattr(self, "agent_review", False):
                    self.report["agent_review"] = True
                if self.corrections:
                    self.report["corrections"] = list(self.corrections)
                if self.doc:
                    self.report.update(hit_review.checklist(self))
                    if self.config.get("review_masks"):
                        self.report["review_mask_count"] = len(self.config["review_masks"])
                if isinstance(self.rules, pseudonyms.ScopedRules):
                    stats = self.rules.summary()
                    if stats["distinct"]:
                        self.report["pseudonyms"] = stats
                if self.terms.extras:
                    confirmed = len(self.terms.extra_seen)
                    self.report["extra_terms"] = {
                        "total": len(self.terms.extras),
                        "seen": confirmed,
                        "unconfirmed": len(self.terms.extras) - confirmed,
                    }
                if self.terms.code_pattern:
                    self.report["code_formats"] = len(self.terms.code_snapshot) + len(
                        self.config.get("code_specs", [])
                    )
                project = self.config.get("project")
                if project and project["version"]:
                    self.report["project_requirements"] = project_rules.summary(project)
                self.verified_digest = candidate_digest
        safe = {
            k: v
            for k, v in self.report.items()
            if k not in {"issues", "locations", "detected", "review_hits"}
        }
        if "timeline" in safe:
            safe["timeline"] = timeline.compact(safe["timeline"])
        if self.doc:
            safe["detected"] = self.inspect()[0]["field_counts"]
        return safe, "副本核验通过" if self.report["passed"] else "需要复核遮挡范围"

    def ask(self):
        if (
            self.doc is not None
            and self.config.get("code_specs")
            and not self.missing
            and not self.scope_error
            and getattr(self.doc, "private_hits", {}).get("业务编码")
            and not getattr(self, "code_explained", False)
        ):
            self.code_explained = True
            return {
                "state": "confirmed",
                "next": "prepare_delivery",
                "detail": "已确认业务编码独立全遮，其余字段依现有规则处理。",
            }, "已核对编号范围，规则齐全"
        if getattr(self, "fixed_fields", False) and not self.missing and not self.scope_error:
            return {"state": "confirmed", "next": "make_preview"}, "字段已全部确认，可直接生成"
        self.asked = True
        return {
            "missing_types": [kind_of(k) for k in self.missing],
            "needs_region": self.need_area,
        }, "已请求补充任务信息"

    def finish(self, answer):
        if self.scope_error:
            self.store.finish(self.jid, self.run, "needs_input", self.scope_error, {})
        elif self.report.get("passed"):
            checked_source(self.store, self.job)
            if parent := self.config.get("rules_source"):
                from backend.workspace.conversation_store import Conversations

                record, _ = Conversations(self.store, initialize=False).output(
                    parent["chat"], parent["id"]
                )
                if record["revision"] != parent["revision"] or record["job"] != self.jid:
                    raise InputError("作为规则依据的版本已变化，请重新核对。")
            if (
                not self.verified_digest
                or not self.target.is_file()
                or checksum(self.target) != self.verified_digest
            ):
                raise InputError("候选文件在核验后发生变化，已停止交付。")
            body = answer or "外发副本已生成并通过核验，可以下载。"
            self.store.finish(
                self.jid,
                self.run,
                "verified",
                body,
                self.report,
                self.target.name,
                self.verified_digest,
            )
            self.committed = True
        elif (
            not self.generated
            and not getattr(self, "delivery_required", False)
            and self.job["output"]
            and self.job["report"].get("passed")
        ):
            previous = self.store.directory(self.jid) / self.job["output"]
            if previous.is_file() and checksum(previous) == self.job["digest"]:
                self.store.finish(
                    self.jid,
                    self.run,
                    "verified",
                    answer or "已查阅任务。",
                    self.job["report"],
                    self.job["output"],
                    self.job["digest"],
                )
            else:
                self.store.finish(
                    self.jid, self.run, "failed", "既有副本摘要不一致，请重新生成。", {}
                )
        elif getattr(self, "read_only", False) and answer:
            self.store.finish(self.jid, self.run, "ready", answer, {})
        elif self.missing or self.need_area:
            if self.doc:
                body = "请补充以下字段的外发规则：" + "、".join(self.missing) + "。"
            else:
                body = (
                    self.report.get("reason")
                    or "当前范围没有检测到可核验的遮挡。可以回复要检查的目标或位置，例如“遮住下半部分”，我会继续处理。"
                )
            self.store.finish(
                self.jid, self.run, "needs_input", body, self.report | {"missing": self.missing}
            )
        elif self.report:
            self.store.finish(
                self.jid,
                self.run,
                "needs_input" if self.rich or self.report.get("residual_names") else "failed",
                self.report.get("reason") or "副本核验失败，请复查输入与规则。",
                self.report,
            )
        elif getattr(self, "delivery_required", False):
            state = "needs_input" if getattr(self, "asked", False) else "failed"
            note = (
                answer
                if state == "needs_input"
                else "这轮尚未产生通过核验的副本，可回复“继续生成”重试。"
            )
            self.store.finish(self.jid, self.run, state, note, {})
        else:
            self.store.finish(self.jid, self.run, "ready", answer or "尚未生成并核验副本。", {})


LABELS = {
    "inspect_sensitive_content": "检查敏感信息",
    "inspect_document_images": "只读检测文档图像",
    "prepare_delivery": "检查要求并准备交付",
    "submit_for_review": "准备并请求人工放行",
    "survey_visual_targets": "按本轮要求检查画面",
    "inspect_asset": "检查文件",
    "inspect_document_part": "检查文档指定部分",
    "inspect_video_timeline": "检查视频时间轴",
    "set_mask_regions": "设置多段补遮区域",
    "set_detection_zones": "限定自动检测区域",
    "lookup_policy": "读取规则",
    "make_preview": "生成副本",
    "verify_preview": "核验输出",
    "request_input": "请求补充",
}
METHODS = {
    "inspect_asset": "inspect",
    "lookup_policy": "policy",
    "make_preview": "generate",
    "verify_preview": "verify",
    "request_input": "ask",
}
LABELS["scan_visual_frame"] = "本地画面检测"
LABELS.update(set_field_rule="调整字段规则", set_visual_scope="调整画面范围")


def execute(
    store,
    jid,
    message,
    runtime,
    *,
    conversation=None,
    read_only=False,
    provider=None,
    user_directives=None,
    field_contract=None,
    fixed_drawing=False,
    fixed_fields=False,
    expected_run=None,
):
    job = store.get(jid)
    if expected_run is not None and job["run"] != expected_run:
        return
    if not store.begin_execution(jid, job["run"], runtime):
        return
    work = None
    try:
        checkpoint()
        work = Work(store, job)
        work.read_only = read_only
        work.provider = provider
        work.user_directives = message if user_directives is None else user_directives
        work.field_contract = field_contract or {}
        work.fixed_drawing = fixed_drawing
        work.fixed_fields = fixed_fields
        work.delivery_required = conversation is not None and not read_only
        if runtime == "sdk":
            scope.validate_subjects(work.user_directives, document=work.doc is not None)
            if read_only:
                work.inspection_directives = work.user_directives
        if runtime == "sdk":
            from backend.agent.file_agent import run_model

            answer = run_model(work, message, conversation=conversation)
        elif read_only:
            work.call("inspect_asset", work.inspect)
            work.call("lookup_policy", work.policy)
            if work.doc:
                summary = (
                    "、".join(f"{k} {v} 项" for k, v in work.doc.fields().items())
                    or "未命中支持的字段"
                )
                answer = (
                    "识别结果："
                    + summary
                    + "。当前规则为"
                    + (work.config.get("active_policy") or job["policy"])["name"]
                    + "。"
                )
            else:
                import re

                at = re.search(r"(\d+(?:\.\d+)?)\s*秒", message)
                second = float(at[1]) if at else 0.0
                result = work.call("scan_visual_frame", lambda: work.scan(second, True, True))
                summary = (
                    "、".join(f"{k} {v} 处" for k, v in result["counts"].items())
                    or "未命中已支持的敏感目标"
                )
                answer = f"检查了第 {second:g} 秒画面，{summary}。"
        else:
            work.call("inspect_asset", work.inspect)
            work.call("lookup_policy", work.policy)
            if work.missing or work.need_area:
                work.call("request_input", work.ask)
            else:
                work.call("make_preview", work.generate)
                work.call("verify_preview", work.verify)
            answer = ""
        checkpoint()
        if work.delivery_required and work.generated and not work.report and not work.scope_error:
            work.call("verify_preview", work.verify)
            answer = ""
        checkpoint()
        work.finish(answer)
    except TurnCancelled:
        store.finish(jid, job["run"], "cancelled", "本轮处理已停止。", {})
        raise
    except Exception as exc:
        # Never place provider responses, credential strings, or uploaded text in receipts.
        note = (
            str(exc)
            if isinstance(exc, InputError)
            else "执行失败（" + type(exc).__name__ + "）。可调整设置后重试。"
        )
        store.event(jid, job["run"], "error", note)
        store.finish(jid, job["run"], "failed", note, {})
        if isinstance(exc, harness.Stop):
            raise
    finally:
        if work is not None and not work.committed and work.run:
            try:
                work.target.unlink(missing_ok=True)
            except OSError:
                logging.warning("未交付候选暂被占用，未能删除。")


def claim(
    store, jid, message, runtime, changes, provider=None, *, expected_run=None, selection=None
):
    if runtime not in ("sdk", "local"):
        raise InputError("未知运行模式。")
    if runtime == "sdk":
        from backend.gateway.model_gateway import configured

        (provider or configured(store)).ensure_ready()
    job = project_rules.current_job(store, store.get(jid))
    checked_source(store, job)
    return store.claim(
        jid,
        runtime,
        message,
        config_for(job, changes),
        job["run"] if expected_run is None else expected_run,
        selection=selection,
    )
