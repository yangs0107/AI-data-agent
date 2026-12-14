"""A validated file plan. Persist only public rule labels alongside each queued job."""

from dataclasses import dataclass
import json

from backend.documents.field_rules import InputError, FIELD_NAMES, RULE_NAMES, kind_of, rule_for
from backend.workspace.usage_metrics import current_turn


@dataclass(frozen=True)
class PlanStep:
    job: str
    action: str

    def contract(self):
        return {
            "goal": "只读检查" if self.action == "inspect" else "生成外发副本",
            "acceptance": "按要求取得实测记录"
            if self.action == "inspect"
            else "核验副本并检查放行状态",
        }


@dataclass(frozen=True)
class TaskPlan:
    steps: tuple[PlanStep, ...]

    @classmethod
    def compile(cls, action, requests):
        steps = tuple(PlanStep(s["job"], s["action"]) for s in requests)
        if len(set(s.job for s in steps)) != len(steps):
            raise InputError("同一附件收到多条任务，请合并后再发送。")
        for step, request in zip(steps, requests):
            if step.action not in ("inspect", "process") or (
                step.action == "process"
                and (
                    action != "process" or (request.get("screening") or {}).get("matched") is False
                )
            ):
                raise InputError("文件动作与本轮处理范围不符，请重新确认。")
        return cls(steps)

    def records(self, tid, requests):
        return [
            (
                tid,
                step.job,
                step.action,
                json.dumps(request | {"plan": step.contract()}, ensure_ascii=False),
            )
            for step, request in zip(self.steps, requests, strict=True)
        ]


def record(work, **values):
    """Keep live steps recoverable across reloads. No source text, names or tool arguments."""
    current = current_turn.get()
    if not current or current[0] is not work.store:
        return
    with work.store.connection(True) as db:
        db.execute(
            """UPDATE chat_work SET request=json_patch(request,?)
            WHERE turn=? AND job=? AND state='running' AND json_type(request,'$.plan')='object'""",
            (json.dumps({"plan": values}, ensure_ascii=False), current[1], work.jid),
        )


def rules(work):
    if work.doc is None:
        labels = [
            title
            for key, title in (
                ("face", "人脸"),
                ("ocr", "文字"),
                ("plates", "车牌"),
                ("car_logo", "车标"),
                ("regions", "指定区域"),
            )
            if work.config.get(key)
        ]
        return ["遮挡 " + "、".join(labels)] if labels else []
    labels = []
    for key in work.doc.fields():
        name = FIELD_NAMES.get(kind_of(key), "自定义字段")
        method = RULE_NAMES.get(rule_for(key, work.rules), "待确认")
        label = name + " · " + method
        if label not in labels:
            labels.append(label)
    return labels[:24]


def progress(work, name):
    if not current_turn.get():
        return
    phase = {
        "inspect_asset": "检查文件",
        "survey_visual_targets": "按本轮范围检查画面",
        "lookup_policy": "核对规则",
        "inspect_sensitive_content": "检测敏感信息",
        "inspect_document_part": "检查指定部分",
        "inspect_document_images": "检查扫描页与图片",
        "scan_visual_frame": "检查指定画面",
        "inspect_video_timeline": "检查时间轴",
        "make_preview": "生成候选副本",
        "verify_preview": "核验副本",
        "request_input": "等待补充",
    }.get(name)
    if phase:
        labels = rules(work)
        if masks := work.config.get("review_masks"):
            labels.append(f"逐项全遮 · {len(masks)} 处")
        record(work, phase=phase, rules=labels, extra_count=len(work.terms.extras))


def attach(turn, source_refs):
    """Project the frozen intent and live release status, including later withdrawals."""
    steps = []
    for item in turn["work_items"]:
        plan = item.pop("_plan", None)
        if not plan:
            continue
        detail = json.loads(plan)
        if item["state"] in ("pending", "approved", "verified", "blocked", "rejected", "revoked"):
            detail["phase"] = {
                "verified": "核验通过",
                "pending": "等待人工复核",
                "approved": "复核已放行",
                "blocked": "已停止交付",
                "rejected": "复核已退回",
                "revoked": "已撤回",
            }[item["state"]]
        if item.get("screening") and item["action"] == "inspect":
            detail.setdefault("decisions", ["按筛选结果仅报告，不生成副本"])
        steps.append(
            dict(
                detail,
                ref=source_refs.get(item["job"], "附件"),
                job=item["job"],
                action=item["action"],
                state=item["state"],
            )
        )
    if steps:
        turn["plan"] = {
            "steps": steps,
            "total": len(steps),
            "completed": sum(s["state"] in ("verified", "approved", "answered") for s in steps),
            "pending": sum(s["state"] == "pending" for s in steps),
            "adjustments": list(
                dict.fromkeys(
                    e["note"]
                    for e in turn["events"]
                    if e["name"]
                    in {
                        "replan_route",
                        "replan_inspection",
                        "replan_resume",
                        "target_mismatch",
                        "review_scope",
                    }
                )
            ),
        }
