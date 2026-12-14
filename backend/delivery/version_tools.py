"""Conversation-scoped, read-only inspection of previously published files."""

import json
import math
import re
import sqlite3

from backend.rules.policy_catalog import VISION
from backend.workspace.conversation_store import Conversations
from backend.documents.field_rules import (
    ALIASES,
    FIELD_NAMES,
    OPTIONS,
    InputError,
    field_id,
    kind_of,
    rule_for,
)
from backend.media.media_redaction import plate_enabled
from backend.delivery.release_review import STATUS
from backend.rules.term_dictionary import CATEGORIES
from backend.rules.masking_scope import permits_rule
from backend.rules import project_rules
from backend.workspace import file_references as references
from backend.workspace.job_store import Conflict, checksum


COUNTS = (
    "rows",
    "changed",
    "preserved",
    "frames",
    "covered_frames",
    "car_logo_frames",
    "plate_frames",
    "residual_plate_checks",
    "rescan_repaired_frames",
    "base_revision",
    "rules_revision",
    "added_regions",
    "residual_checks",
)
LABELS = {
    "人脸",
    "车牌",
    "车标",
    "手动选区",
    "复扫补遮",
    "敏感文字",
    "二维码",
    "专有词",
    "业务编码",
    *FIELD_NAMES.values(),
}
BLOCKED = {
    **STATUS,
    "review_failed": "该版本已被标记为复核失败，无法下载。",
    "integrity_failed": "该版本文件缺失或与核验摘要不一致，请重新生成。",
    "unavailable": "当前对话无法读取该版本。",
    "unverified": "该版本缺少通过核验的记录，无法下载。",
}


def _numbers(data, keys):
    if not isinstance(data, dict):
        return {}
    return {
        key: data[key]
        for key in keys
        if type(data.get(key)) is int or (type(data.get(key)) is float and math.isfinite(data[key]))
    }


def _visual_settings(config):
    targets = config.get("targets")
    return {
        "face": bool(config.get("face")),
        "plates": plate_enabled(config),
        "car_logo": bool(config.get("car_logo")),
        "require_plate": bool(config.get("require_plate")),
        "ocr": bool(config.get("ocr")),
        "targets": sorted(label for label in LABELS if label in targets)
        if targets is not None
        else None,
        "window": _numbers(config.get("window") or {}, ("start", "end")),
        "regions": [
            _numbers(region, ("x", "y", "w", "h", "start", "end"))
            for region in config.get("regions") or []
        ],
        "search_zones": [
            _numbers(region, ("x", "y", "w", "h", "start", "end"))
            for region in config.get("search_zones") or []
        ],
    }


def _changes(before, after):
    return {
        key: {"before": before.get(key), "after": after.get(key)}
        for key in sorted(before.keys() | after.keys())
        if before.get(key) != after.get(key)
    }


def selected_marks(store, cid, job, step):
    """Read the exact rejected version. A cancelled rework can clear the current job output."""
    with store.connection() as db:
        row = db.execute(
            """SELECT d.id, d.state, d.path, d.digest, a.marks,
                      json_extract(o.evidence,'$.settings.project') AS project
               FROM chat_outputs o
               JOIN delivery_status d ON d.job=o.job AND d.path=o.path AND d.digest=o.digest
               LEFT JOIN review_adjustments a ON a.review=d.id
               WHERE o.chat=? AND o.job=? ORDER BY o.revision DESC LIMIT 1""",
            (cid, job["id"]),
        ).fetchone()
    if (
        not row
        or row["id"] != step["review_id"]
        or row["state"] != "rejected"
        or (not step.get("resume_from") and row["id"] != job["run"])
    ):
        raise InputError("原任务已有新结果，请先核对最新版本。")
    path = store.directory(job["id"]) / row["path"]
    if json.loads(row["project"] or "null") != step["checkpoint"]["project"]:
        raise InputError("退回后项目归属或规则已变化，请确认新的项目要求后重新提交。")
    if not path.is_file() or checksum(path) != row["digest"]:
        raise InputError("退回版本的内容已变化，请重新确认。")
    return json.loads(row["marks"] or "[]")


class DeliveryTools:
    """D references identify published versions. F references identify their source files."""

    def __init__(self, store, chat):
        self.store = store
        self.chats = Conversations(store, initialize=False)
        self.cid = chat.get("id")
        self._sources = {
            jid: ref for ref, jid in references.sources(chat.get("sources", [])).items()
        }
        self._outputs = {}
        self._custom = {}
        seen = set()
        for turn in chat.get("turns", []):
            for item in turn.get("artifacts", []):
                oid = item.get("id")
                if (
                    not oid
                    or oid in seen
                    or item.get("job") not in self._sources
                    or item.get("kind") not in ("document", "image", "video")
                    or type(item.get("revision")) is not int
                ):
                    continue
                seen.add(oid)
                self._outputs[item.get("ref") or f"D{len(seen)}"] = item

    def _reference(self, ref):
        if not isinstance(ref, str) or ref not in self._outputs:
            raise InputError("找不到该版本，请从本对话已有的 D 编号中选择。")
        item = self._outputs[ref]
        return {
            "ref": ref,
            "revision": item["revision"],
            "kind": item["kind"],
            "source": self._sources[item["job"]],
            "review_failed": item.get("review_issue") is not None,
            "review_state": item.get("review_state", "direct"),
        }

    def catalog(self):
        return [self._reference(ref) for ref in self._outputs]

    def review_identifier(self, ref):
        self._reference(ref)
        rid = self._outputs[ref].get("review_id")
        if not rid:
            raise InputError("该版本缺少可核对的交付记录。")
        return rid

    def ref_for(self, output_id):
        for ref, item in self._outputs.items():
            if item["id"] == output_id:
                return ref
        raise InputError("当前对话找不到所选的退回版本，请刷新后重新选择。")

    def _check(self, ref):
        """Always check the current review and bytes, even after a successful inspection."""
        item = self._outputs[ref]
        try:
            with self.store.connection() as db:
                row = db.execute(
                    """SELECT o.evidence, d.state,d.reason,json_array_length(a.marks) AS mark_count
                       FROM chat_outputs o JOIN jobs j ON j.id=o.job
                       LEFT JOIN delivery_status d ON d.job=o.job AND d.path=o.path AND d.digest=o.digest
                        LEFT JOIN review_adjustments a ON a.review=d.id
                       WHERE o.chat=? AND o.id=? AND o.job=? AND j.state!='deleting'""",
                    (self.cid, item["id"], item["job"]),
                ).fetchone()
            if row is None:
                return "unavailable", {}
            evidence = json.loads(row["evidence"])
            if not isinstance(evidence, dict) or not isinstance(evidence.get("report"), dict):
                return "unverified", {}
            item["review_state"] = row["state"]
            if row["state"] == "blocked":
                return "review_failed", evidence
            if row["state"] in ("pending", "rejected", "revoked"):
                if row["state"] == "rejected":
                    evidence["corrections"] = self._corrections(row["reason"], evidence)
                    evidence["mark_count"] = row["mark_count"] or 0
                return row["state"], evidence
            if evidence["report"].get("passed") is not True:
                return "unverified", evidence
            self.chats.output(self.cid, item["id"])
            return "verified", evidence
        except Conflict:
            return "integrity_failed", evidence
        except (KeyError, OSError, sqlite3.Error):
            return "unavailable", {}
        except (TypeError, ValueError):
            return "unverified", {}

    @staticmethod
    def _corrections(reason, evidence):
        """Extract only unambiguous stricter document rules. Free-form review notes stay local."""
        fields = {field_id(key) for key in evidence.get("recognition", {})}
        changes = {}
        for clause in re.split(r"[，,。；;\n]", reason):
            if not permits_rule("redact", clause) or re.search(
                "保留|维持|不变|无需|取消|不应", clause
            ):
                continue
            for kind, aliases in ALIASES.items():
                if kind in fields and any(alias in clause.casefold() for alias in aliases):
                    changes[kind] = "redact"
        return changes

    def revision_request(self, ref):
        self._reference(ref)
        status, evidence = self._check(ref)
        if status != "rejected":
            raise InputError("该版本当前没有待修改的退回意见，请说明要如何调整。")
        item = self._outputs[ref]
        changes = evidence.get("corrections", {})
        if not changes and not evidence.get("mark_count"):
            raise InputError("请根据复核意见说明要调整的具体字段、规则或画面范围。")
        if any(
            other["job"] == item["job"] and other["revision"] > item["revision"]
            for other in self._outputs.values()
        ):
            raise InputError("该文件已有更新版本，请先确认是否仍要应用旧版意见。")
        return item["job"], item["review_id"], changes

    def selected_revision(self, ref, question):
        """The rework button submits a specific source/revision and a matching instruction."""
        self.revision_request(ref)
        info = self.inspect(ref)
        source, version = info["source"], info["revision"]
        message = re.sub(r"\s+", "", question)
        if not re.fullmatch(
            rf"请?(?:按|按照)(?:(?:附件)?{source}第{version}版的?|{ref}的?)?"
            r"(?:退回|复核)?意见(?:重做|重新生成)(?:[，,]生成新版)?[。.!！]?",
            message,
            re.I,
        ):
            raise InputError("该操作仅按所选版本的退回意见重做。其他修改请另行说明。")
        return info["mark_count"]

    def _label(self, target):
        # Arbitrary column headers can contain personal data. Use the same alias across versions.
        if target in FIELD_NAMES or target in VISION:
            return target
        return self._custom.setdefault(target, f"custom_{len(self._custom) + 1}")

    def _rules(self, rules):
        return {
            self._label(key): method
            for key, method in rules.items()
            if method
            in OPTIONS.get(
                kind_of(key[6:]) if key.startswith("field:") else key, OPTIONS["unknown"]
            )
        }

    def _report(self, evidence):
        raw = evidence.get("report", {})
        report = _numbers(raw, COUNTS)
        for key in ("passed", "audio_removed", "plate_detection", "car_logo_detection"):
            if type(raw.get(key)) is bool:
                report[key] = raw[key]
        for key in ("hits", "categories", "rescans", "image_hits", "structure"):
            if key in raw:
                report[key] = _numbers(
                    raw[key],
                    {
                        "pages",
                        "stories",
                        "sections",
                        "sheets",
                        "tables",
                        "hidden_sheets",
                        "slides",
                        "hidden_slides",
                        "text_boxes",
                        "hidden_shapes",
                        "scan_pages",
                    }
                    if key == "structure"
                    else LABELS,
                )
        aliases = raw.get("pseudonyms") or {}
        if aliases.get("scope") in ("当前项目", "当前对话", "当前源文件"):
            report["pseudonyms"] = {
                "scope": aliases["scope"],
                **_numbers(aliases, ("distinct",)),
                "by_type": _numbers(aliases.get("by_type", {}), set(FIELD_NAMES) | {"unknown"}),
            }
        if raw.get("removed"):
            report["removed"] = _numbers(
                raw["removed"],
                {
                    "演讲者备注",
                    "批注",
                    "动画或切换",
                    "超链接",
                    "图片替代文本",
                    "附件",
                    "批注部件",
                    "隐藏文本",
                    "工作表名称",
                    "公式转值",
                    "打印页眉页脚",
                },
            )
        if raw.get("private_hits"):
            report["private_hits"] = _numbers(
                raw["private_hits"], {name + "词" for name in CATEGORIES.values()} | {"业务编码"}
            )
        detected = raw.get("detected", evidence.get("recognition", {}))
        timeline = raw.get("timeline")
        if isinstance(timeline, dict):
            report["timeline"] = {
                "frames_by_target": _numbers(timeline.get("frames_by_target"), LABELS),
                "segments": [
                    {"label": seg["label"], **_numbers(seg, ("start", "end", "frames"))}
                    for seg in (timeline.get("segments") or [])[:16]
                    if isinstance(seg, dict) and seg.get("label") in LABELS
                ],
                **_numbers(timeline, ("duration", "count")),
            }
        if isinstance(detected, dict) and detected:
            counts = {}
            for key, count in detected.items():
                if type(count) is int:
                    label = self._label(field_id(key))
                    counts[label] = counts.get(label, 0) + count
            report["detected"] = counts
        return report

    def inspect(self, ref):
        result = self._reference(ref)
        status, evidence = self._check(ref)
        policy = evidence.get("policy") or {}
        config = evidence.get("settings") or {}
        result.update(
            status=status,
            review_state=self._outputs[ref].get("review_state"),
            corrections=evidence.get("corrections", {}),
            mark_count=evidence.get("mark_count", 0),
            downloadable=status == "verified",
            review_failed=status in ("review_failed", "rejected", "revoked"),
            policy_version=policy.get("version") if type(policy.get("version")) is int else None,
            rule_versions={
                self._label(r["target"]): r["version"]
                for r in evidence.get("knowledge") or []
                if isinstance(r.get("target"), str) and type(r.get("version")) is int
            },
            rules={},
            settings={},
            report=self._report(evidence),
        )
        if result["kind"] == "document":
            overrides = self._rules(config.get("overrides") or {})
            result["settings"] = {"overrides": overrides}
            active = project_rules.effective(policy, config, evidence.get("format"))
            result["rules"] = self._rules(active)
            result["project_requirements"] = project_rules.summary(config.get("project"))
            groups = {}
            for field in evidence.get("recognition", {}):
                method = rule_for(field, active)
                if method in OPTIONS[kind_of(field)]:
                    label = self._label(field_id(field))
                    groups.setdefault(label, set()).add(method)
            # Report the treatment used by each type even for files with exact-column overrides.
            result["effective_methods"] = {key: sorted(values) for key, values in groups.items()}
        elif config:
            result["settings"] = _visual_settings(config)
        return result

    def compare(self, first, second):
        before, after = self.inspect(first), self.inspect(second)
        return {
            "first": before,
            "second": after,
            "same_source": before["source"] == after["source"],
            "rule_changes": _changes(before["rules"], after["rules"]),
            "rule_version_changes": _changes(before["rule_versions"], after["rule_versions"]),
            "setting_changes": _changes(before["settings"], after["settings"]),
            "report_changes": _changes(before["report"], after["report"]),
        }

    def resolve(self, ref):
        self._reference(ref)
        status, _ = self._check(ref)
        if status != "verified":
            raise InputError(BLOCKED[status])
        return self._outputs[ref]["id"]
