"""Bind router decisions to this user turn, then resolve verifiable facts locally."""

from dataclasses import dataclass
import re

from backend.intake.limits import MAX_ATTACHMENTS
from backend.agent import authorization
from backend.extensions import catalog as extension_catalog
from backend.delivery.release_review import settings
from backend.documents.field_rules import InputError
from backend.workspace import file_references
from backend.inspection import report_answer

REVIEW_COUNT = re.compile(
    r"待(?:人工)?复核|等待(?:人工)?复核|待审(?:核|批)?|未复核|复核队列|需要人工复核"
)
QUANTITY = re.compile(r"多少|几份|几个|几条|数量|统计|总数|数目|有无|有没有")
RECEIPT_CLAIM = re.compile(
    r"(?:副本|外发版|文件|交付物|压缩包).{0,12}(?:准备好|就绪|可供下载|生成完毕|制作完成)|"
    r"(?:请|可)查收(?:附件|文件|副本|外发版)|下载链接.{0,5}(?:如下|在此|见下方)|"
    r"(?:已|完成|成功).{0,16}(?:生成|处理完|脱敏|核验通过|通过核验|交付|放行|打包|可下载)|"
    r"(?:已经|现已|可以|可直接|请点击|即可|现在可)下载|(?:副本|文件).{0,12}(?:已就绪|可下载)|"
    r"\[[^\]]*\]\([^)]+\)|/api/.+download"
)
MEASUREMENT_CLAIM = re.compile(
    r"(?:发现|检出|命中|识别到|查到|检查了).{0,8}\d|(?:共|共有)\s*\d+\s*(?:个|项|条|处|帧)"
)
CONTINUE = re.compile(r"继续|续做|接着|重试|接续|接上")
SCOPED = re.compile(
    r"第.{1,5}(页|秒|行|列|张表)|时段|区域|角落|局部|位置|只查正文|扫描页|仅查正文|内嵌|左半|右半|上半|下半|单元格|查重|重复|相同"
)
CAPABILITIES = (
    f"我能帮你做三类工作。每轮最多接收 {MAX_ATTACHMENTS} 份资料。\n"
    "1. 检查文档和表格。支持 TXT、CSV、TSV、JSON、JSONL、XLSX、DOCX、PPTX 和 PDF，"
    "可按字段统计命中数、定位记录并生成检查报告。\n"
    "2. 处理图片和视频。支持 PNG、JPEG、WebP 和 MP4、MOV、WebM、MKV，可按范围或时段识别人脸、车牌、通用车标与文字。视频输出为静音 MP4。\n"
    "3. 生成并核验脱敏副本。可按项目规则处理附件、比较历史版本、提交人工复核并打包已放行的文件。"
)


def review_snapshot(store):
    with store.connection() as db:
        db.execute("BEGIN")
        mode = settings(db)
        counts = {
            row["state"]: row["n"]
            for row in db.execute(
                """SELECT d.state,count(*) AS n FROM delivery_status d JOIN jobs j ON j.id=d.job
               WHERE j.state!='deleting' GROUP BY d.state"""
            )
        }
    return dict(manual_review=mode["enabled"], counts=counts, pending=counts.get("pending", 0))


def review_question(text):
    return bool(
        REVIEW_COUNT.search(text)
        and QUANTITY.search(text)
        and not re.search(
            "项目|近.{0,4}天|今天|昨日|本周|上周|这批|这个对话|本次|本轮|视频|图片|文档", text
        )
    )


def version_status(store, chat, question, note):
    """Check the current release decision without reissuing files."""
    from backend.delivery.version_tools import BLOCKED, DeliveryTools

    if not re.search("下载|外发|放行|复核状态|退回|撤回", question):
        return None
    requested = file_references.specified(question, "D")
    originals = file_references.specified(question, "F")
    if not (requested or originals):
        return None
    tools = DeliveryTools(store, chat)
    if not requested:
        requested = {r["ref"] for r in tools.catalog() if r["source"] in originals}
        if not requested:
            return "指定原件还没有可核对的交付版本。"
    lines = []
    for ref in sorted(requested, key=lambda name: int(name[1:])):
        facts = tools.inspect(ref)
        state = (
            "核验通过，当前允许下载。"
            if facts["downloadable"]
            else BLOCKED.get(facts["status"], "当前不可下载。")
        )
        lines.append(f"{ref} · {state}")
    note("verify_answer", "已重新核对指定版本与当前放行状态。")
    return "\n".join(lines)


def capability_answer(text, reply):
    """Keep a useful answer. Never return a meta-acknowledgement of an invisible message."""
    if authorization.limit_question(text):
        from backend.intake.limits import description

        return description()
    if "车标" in text and ("支持" in text or "能" in text or "可以" in text):
        return CAPABILITIES + "\n车标按通用图形定位，与车牌分开检测。目前不区分汽车品牌。"
    if not reply or RECEIPT_CLAIM.search(reply):
        return CAPABILITIES
    topics = re.findall(
        r"文档|图片|图像|视频|规则|检查|核验|复核|PDF|Excel|CSV|MP4|PNG|表格", reply, re.I
    )
    if len(set(topics)) < 2 or re.search("已.{0,5}(介绍|列出|说明).{0,9}(能力|三种|工作)", reply):
        return CAPABILITIES
    if "三种" in text and len(set(topics)) < 3:
        return CAPABILITIES
    return reply


def consultation_fallback(chat, question):
    """Use recorded actions only if the model offered an invalid file operation."""
    if re.search(r"暂停|先等|请勿|不要|先不|不用|不必|再做|先别|别动|禁止", question):
        return "已保持原样。本轮没有修改文件，也没有生成副本。"
    for turn in reversed(chat["turns"]):
        if turn["state"] == "running" or not turn.get("work_items"):
            continue
        action = {"inspect": "只读检查", "process": "处理附件", "resume": "继续未完成任务"}.get(
            turn["action"], "处理任务"
        )
        status = {
            "answered": "已有检查结果",
            "done": "已完成",
            "failed": "未完成",
            "needs_input": "待补充",
            "cancelled": "已停止",
        }.get(turn["state"], "见原任务")
        outputs = [a["ref"] for a in turn.get("artifacts", []) if a.get("ref")]
        line = f"最近一次文件任务为{action}，{status}。"
        if outputs:
            line += "登记的版本为 " + "、".join(outputs) + "。"
        tools = list(
            dict.fromkeys(
                e["name"]
                for e in turn.get("events", [])
                if e["name"] not in ("agent_decision", "model_request", "context_window")
            )
        )
        if tools and re.search(r"工具|步骤|过程|为什么|如何|怎么", question):
            line += "\n原任务记录了 " + "、".join(tools[:8]) + "。可展开该轮的工具记录核对。"
        return line + "\n本轮仅查询，没有重新处理原件。"
    return "本轮仅查询，没有执行文件操作。请说明需要核对的记录或具体问题。"


@dataclass(frozen=True)
class Goal:
    capabilities: bool
    query: bool
    measure: bool
    queue_count: bool

    @classmethod
    def from_text(cls, text):
        capabilities = authorization.capability_question(text)
        query = capabilities or authorization.query_only(text)
        return cls(
            capabilities,
            query,
            authorization.requires_inspection(text),
            review_question(text) and query,
        )

    def constrain(self, plan, question, chat, fresh, refs, note):
        """Use original user text and bound identifiers. Do not adopt a model-invented scope."""
        if self.query and (plan.action not in ("answer", "clarify") or plan.evaluation):
            note("goal_guard", "本轮是咨询，已取消模型提出的文件操作。")
            plan = type(plan)(
                action="answer",
                targets=[],
                policy_id=None,
                sample="none",
                task="",
                reply="本轮只查询，未执行文件操作。请说明想了解的内容。",
            )
        if plan.action == "answer" and not plan.comparison and not plan.evaluation:
            ids = report_answer.select_reports(chat, question, plan.report_ids)
            if ids != plan.report_ids:
                note("read_inspection", "已按问题中的检查编号补查本机报告。")
                plan = plan.model_copy(update={"report_ids": ids})
        if (
            self.measure
            and plan.action == "answer"
            and not (
                plan.report_ids
                or plan.comparison
                or plan.value_report
                or plan.screening
                or plan.evaluation
            )
        ):
            named = file_references.specified(question, "F")
            available = [r for r, j in refs.items() if r.startswith("F") and j in fresh]
            if not available and len(chat["sources"]) == 1:
                available = list(file_references.sources(chat["sources"]))
            targets = [r for r in refs if r in named] if named else available
            if (
                not targets
                or len(targets) > MAX_ATTACHMENTS
                or named - set(targets)
                or (
                    not named
                    and len(targets) > 1
                    and not re.search(r"所有|全部|每份|这[几两三四五六]份", question)
                )
            ):
                raise InputError("还没有取得实测结果，请明确要检查的附件编号和范围。")
            note("replan_inspection", "答复缺少实测依据，改为对明确指定的文件只读检查。")
            plan = type(plan)(
                action="inspect",
                reply="",
                task=question,
                targets=targets,
                policy_id=None,
                sample="none",
            )
        return plan

    def answer(self, store, chat, question, plan, note):
        if (
            self.query
            and "mcp_tool" not in plan.read_tools
            and extension_catalog.question(question)
        ):
            return extension_catalog.verified(store, question, note)
        if self.capabilities:
            summary = capability_answer(question, plan.reply)
            note("verify_answer", "已核对工作台能力清单，未执行文件操作。")
            return summary
        if self.queue_count:
            facts = review_snapshot(store)
            note("verify_answer", "按本机复核队列的当前状态核对答复。")
            mode = "已开启" if facts["manual_review"] else "已关闭"
            return f"工作区当前有 {facts['pending']} 份副本待人工复核。全局逐份复核{mode}。"
        if plan.comparison:
            return plan.reply
        if plan.report_ids:
            return report_answer.history_answer(store, chat, question, plan, note)
        if self.query:
            verified = version_status(store, chat, question, note)
            if verified:
                return verified
        if self.query and not plan.reply:
            return consultation_fallback(chat, question)
        if RECEIPT_CLAIM.search(plan.reply):
            raise InputError("本轮没有已核验的交付凭据，未生成或取回副本。请明确需要的附件或版本。")
        if MEASUREMENT_CLAIM.search(plan.reply) and not (
            plan.read_tools
            & {
                "workspace_overview",
                "operation_summary",
                "mcp_tool",
                "search_library",
                "inspect_delivery",
                "review_overview",
                "quality_results",
                "search_conversation",
            }
        ):
            raise InputError("没有可核对的实测记录，请指定待查文件或已有检查报告。")
        return plan.reply
