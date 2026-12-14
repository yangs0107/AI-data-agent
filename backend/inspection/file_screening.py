"""Use measured categories to bound a model's conditional file plan."""

import re
import time

from backend.intake.limits import MAX_ATTACHMENTS
from backend.inspection import content_inspection as inspection
from backend.rules import project_rules
from backend.inspection import hit_locations as findings
from backend.rules import count_rules
from backend.inspection import value_matching
from backend.workspace import file_references as references
from backend.rules import attachment_terms as extra_terms
from backend.agent.cancellation import checkpoint
from backend.rules import masking_scope
from backend.documents.field_rules import ALIASES, FIELD_NAMES, InputError
from backend.intake.attachment_intake import receive_sources
from backend.agent.model_context import model_text
from backend.delivery.masking_service import Work, config_for
from backend.workspace.job_store import Conflict
from backend.rules.term_dictionary import CATEGORIES

NAMES = set(FIELD_NAMES.values()) | {
    "车牌",
    "车标",
    "人脸",
    "二维码",
    "专有词",
    "业务编码",
    "敏感文字",
}
HINT = re.compile(
    r"筛[选查]|挑出|符合条件|满足条件|含有|包含|命中|检测到|识别出|识别到|检出|只.{0,7}[含带有]|有.{1,25}才|没有.{0,25}(?:略过|跳过|不用|不要)|若.{1,18}有|如果"
)
REQUIRE = re.compile(
    r"(?:仅|只)(?:给|为|对|处理|选择|将|交付|把|在|生成|针对|要|有|需要|那些|实际|同时|检测到|识别到){0,5}"
    r"(?:包含|含|(?<![仅只])有|带有|命中|检查到|识别出|检测到|满足|符合)"
    r"|(?:包含|含有|有|命中|检出|识别到|检测到).{0,36}(?:才|再)(?:给|为|处理|生成|做|执行|制作|交付|脱敏|导出)"
    r"|(?:若|如果).{0,24}(?:有|含|命中|检出|识别到|检测到).{0,18}(?:就|则|才|再)"
)
NEGATIVE = re.compile(r"(?:只|仅)(?:对|为|处理|给|挑选|选择)?(?:不含|不包含|没有|无|未命中)")
TOOL_HELP = """若要求根据实际是否含某类敏感信息来决定处理哪些文件，先用 screen_files 一次检查所有候选，再根据结果提交最终动作。
使用 F 或来自 search_library 的 L。category 填敏感类别本身，any 为命中任一，all 为同时命中，none 为均未命中。
用户委托有条件交付时，screen_files 回传后对 eligible 列出的所有文件选择 route_turn 的 process。
其余自动只报告，不生成。若无符合条件的文件，或用户仅检查，则用 inspect，targets 为本次筛选的全部引用。
用户提出命中数量或范围时也用 screen_files，categories 只选本轮筛选的单一类别，relation 传 any。工具按用户原句核对阈值和比较方式，读取 measurement 后依照 eligible 执行，无法比较时说明原因并追问。文档正文通常按出现次数；要求去重后数量或不同值数量时也使用 screen_files，由本机计算不同值。图片按区域，视频按含目标的帧数。\n筛选条件只说明哪些文件要处理。交付方法仍依用户指令和知识库，不能自动缩小待遮挡的字段。"""
ALIASES_TO_LABELS = {
    alias: FIELD_NAMES[kind] for kind, aliases in ALIASES.items() for alias in aliases
} | {
    **{k: v for k, v in FIELD_NAMES.items()},
    **{v: v for v in NAMES},
    "面部": "人脸",
    "脸部": "人脸",
    "face": "人脸",
    **{alias: "车标" for alias in masking_scope.VISUAL_LABELS["车标"]},
    "plate": "车牌号",
    "qr": "二维码",
    "qr码": "二维码",
    "号牌": "车牌号",
    "实体车牌": "车牌号",
    "私有词": "专有词",
    "工号": "业务编码",
    "内部编码": "业务编码",
}
ALIASES_TO_LABELS["车牌"] = "车牌号"
WORDS = re.compile(
    "|".join(re.escape(k) for k in sorted(ALIASES_TO_LABELS, key=len, reverse=True)), re.I
)


def requested_categories(text):
    """Only use literal subject mentions to check the model-supplied field arguments."""
    return {ALIASES_TO_LABELS[m[0].casefold()] for m in WORDS.finditer(text.casefold())}


def conditional(text):
    return bool(
        (
            REQUIRE.search(text)
            or NEGATIVE.search(text)
            or count_rules.requested(text, requested_categories)
        )
        and requested_categories(text)
    )


def normalize(categories, relation, question):
    fields = {ALIASES_TO_LABELS.get(k.strip().casefold()) for k in categories}
    if None in fields or not fields:
        raise InputError("请用具体的受支持类别说明筛选条件。")
    named = requested_categories(question)
    if not fields <= named:
        raise InputError("筛选类别需要来自本轮用户要求。")
    if relation not in ("any", "all", "none"):
        raise InputError("请确认是任一命中、同时命中还是都不命中。")
    if bool(NEGATIVE.search(question)) != (relation == "none"):
        raise InputError("请核对筛选条件中的肯定或否定。")
    rule = count_rules.parse(question, requested_categories)
    if rule and (fields != {rule.label} or relation == "none"):
        raise InputError("请仅对数量条件中的一个类别进行筛选，relation 使用 any。")
    for clause in re.split(r"[，,。；;\n]", question):
        if not conditional(clause):
            continue
        predicate = re.split(
            r"的(?:附件|文件|清单|资料|表格|生成)|才(?:生成|处理)|就(?:生成|处理)",
            clause,
            maxsplit=1,
        )[0]
        if not rule and count_rules.requested(clause, requested_categories):
            raise InputError(count_rules.COUNT_ERROR)
        specified = requested_categories(predicate)
        if specified and not specified <= fields:
            raise InputError("请完整核对筛选条件中的类别。")
        if len(specified) > 1 and relation != "none":
            if re.search("或者|或|任意|任一", predicate):
                if relation != "any":
                    raise InputError("用户要求任一命中，使用 any。")
            elif re.search("同时|且|都(?:有|含)|全部命中", predicate) and relation != "all":
                raise InputError("用户要求同时命中，使用 all。")
    return sorted(fields)


def categories(result):
    labels = set()
    for item in (
        result.get("field_counts", {}),
        result.get("private_hits", {}),
        result.get("visual_hits", {}),
        result.get("visual", {}).get("categories", {}),
        result.get("timeline", {}).get("frames_by_target", {}),
    ):
        for key, n in item.items():
            if not n:
                continue
            if key in FIELD_NAMES:
                labels.add(FIELD_NAMES[key])
            elif key in NAMES:
                labels.add("车牌号" if key == "车牌" else key)
            elif key in {v + "词" for v in CATEGORIES.values()} or key == "指定词":
                labels.add("专有词")
    if labels - {"工单号", "人脸", "车标", "二维码"}:
        labels.add("敏感文字")
    return labels


def evaluation(observed, requested, relation):
    overlap = observed.intersection(requested)
    if relation == "all":
        matched = len(overlap) == len(requested)
    elif relation == "none":
        matched = not overlap
    else:
        matched = bool(overlap)
    return {
        "categories": requested,
        "relation": relation,
        "found": sorted(overlap),
        "matched": matched,
    }


def requested_text_counts(measured, requested, question):
    """Report exact document counts even when the router chose a presence filter."""
    if measured.get("kind") != "document" or "field_counts" not in measured:
        return {}
    if not re.search(r"多少|几(?:个|项|处|条|次)|数量|计数|统计|次数|总数", question):
        return {}
    if re.search(
        r"去重|不重复|不同的|不同号码|独立号码|几个不同|种不同|内嵌图|仅查图|只查图", question
    ):
        return {}
    labels = set(requested) & requested_categories(question)
    fields = measured["field_counts"]
    return {label: fields.get(key, 0) for key, label in FIELD_NAMES.items() if label in labels}


def note(screen):
    if measured := screen.get("measurement"):
        outcome = "符合" if screen["matched"] else "不符合"
        extra = (
            f"共比较 {measured['comparable']} 项，未纳入 {measured['ignored']} 项。"
            if "distinct" in measured
            else ""
        )
        return (
            f"{measured['scope']}中{measured['label']}命中 {measured['value']} {measured['unit']}，"
            f"{outcome}“{measured['requirement']}”的条件。" + extra
        )
    joiner = "、" if screen["relation"] != "any" else "或"
    names = joiner.join(screen["categories"])
    target = {"any": "含有", "all": "同时含有", "none": "未检出"}[screen["relation"]]
    result = "符合" if screen["matched"] else "不符合"
    measured = "、".join(screen["found"]) or "无"
    counts = screen.get("text_counts")
    if counts:
        return (
            f"{result}“{target}{names}”的条件。正文实测 · "
            + "、".join(f"{label} {n} 项" for label, n in counts.items())
            + "。"
        )
    if logo := screen.get("logo_count"):
        return f"车标 {logo[0]} {logo[1]}。{result}“{target}{names}”的条件。"
    return f"{result}“{target}{names}”的条件，相关命中类别为{measured}。"


def execution_directives(text):
    # Preserve the location and masking directives. Do not mistake the file predicate
    # "only process files containing X" for "only mask X in this file".
    pieces = re.split(r"[，,。；;\n]", text)
    return "，".join(
        part
        for part in pieces
        if not (
            conditional(part)
            and not re.search("全遮|全部遮|保留|代号|[左右上下]|秒|局部|框选", part)
        )
    )


class Selection:
    def __init__(self, store, cid, tid, files, index, allowed, fresh, question, event):
        self.store = store
        self.cid, self.tid = cid, tid
        self.files, self.index, self.allowed = files, index, allowed
        self.fresh, self.question, self.event = set(fresh), question, event
        self.results = {}
        self.criteria = None
        self.bound = {}
        self.comparison = None
        self.extra_sets = []

    def validate_refs(self, refs):
        refs = list(dict.fromkeys(refs))
        if not 1 <= len(refs) <= MAX_ATTACHMENTS:
            raise InputError(f"请一次检查 1 至 {MAX_ATTACHMENTS} 份文件。")
        known = self.files | self.index.refs
        references.validate(model_text(self.question), "F", self.files, refs, event=self.event)
        if not set(refs) <= known.keys() or not set(refs) <= self.allowed | self.index.refs.keys():
            raise InputError("只能筛选本对话中实际可见的 F 或查询得到的 L。")
        if (
            self.fresh
            and not self.fresh.issubset({known[ref] for ref in refs})
            and not re.search(
                r"第[一二三四五六1-6]份|[Ff][0-9]+|仅选|排除|只查其中|只(?:对|查)第", self.question
            )
        ):
            raise InputError("请把这次刚收到的附件都列入检查，按检测结果选择处理范围。")
        return refs, known

    def resolve(self, refs, known):
        checkpoint()
        library = [r for r in refs if r in self.index.refs]
        samples = [r for r in refs if known[r].startswith("sample:")]
        if len(samples) > 1:
            raise InputError("请通过附件栏选择需要同时检查的示例。")
        if self.bound and not set(library + samples) <= self.bound.keys():
            raise InputError("本轮已绑定一批本机文件。请选择已绑定的文件，或在下一轮更改文件。")
        if (library or samples) and not self.bound:
            ids = receive_sources(
                self.store,
                self.cid,
                self.tid,
                existing=[known[r] for r in library],
                sample=known[samples[0]][7:] if samples else None,
                selections=[self.index.selections[r] for r in library],
            )
            self.bound = dict(zip(library + samples, ids, strict=True))
        jobs = {}
        for ref in refs:
            jid = self.bound.get(ref, known[ref])
            job = project_rules.current_job(self.store, self.store.get(jid))
            if job["state"] in ("running", "deleting"):
                raise Conflict("目标文件状态已改变，请稍后重新筛选。")
            applied = extra_terms.references(self.store, jid, self.extra_sets)
            if applied:
                job["config"] = config_for(job, {"extra_terms": applied})
            jobs[ref] = job
        if len({j["id"] for j in jobs.values()}) != len(jobs):
            raise InputError("请不要重复选择同一份附件。")
        return jobs

    def compare(self, refs, labels):
        refs, known = self.validate_refs(refs)
        if self.results:
            raise InputError("本轮已执行条件筛选。请在新一轮单独查询文档同值情况。")
        if self.comparison is not None:
            if (
                set(refs) != set(self.comparison.checks)
                or labels != self.comparison.summary["labels"]
            ):
                raise InputError("请在新一轮更换查重字段或附件。")
            return self.comparison.for_model()
        jobs = self.resolve(refs, known)
        with self.store.connection() as db:
            value_matching.validate_scope(db, list(jobs.values()))
            display_refs = references.source_refs(db, self.cid)

        def works():
            for ref, job in jobs.items():
                checkpoint()
                work = Work(self.store, job)
                work.read_only = True
                work.observer = self.event
                yield ref, work

        started = time.monotonic()
        self.comparison = value_matching.build(works(), labels, display_refs)
        self.event(
            "compare_document_values",
            f"已核对 {len(jobs)} 份正文，发现 {self.comparison.summary['group_count']} 组同值",
            round((time.monotonic() - started) * 1000),
        )
        return self.comparison.for_model()

    def measure(self, refs, categories_requested, relation, draft):
        refs, known = self.validate_refs(refs)
        if self.comparison is not None:
            raise InputError("已完成同值对照，若要按命中数交付请另开一轮。")
        labels = normalize(categories_requested, relation, self.question)
        count_rule = count_rules.parse(self.question, requested_categories)
        token = (frozenset(refs), tuple(labels), relation, tuple(str(s) for s in draft))
        if self.criteria is not None and token != self.criteria:
            raise InputError("本轮已有完整筛选依据，请使用现有结果或补充新要求。")
        checkpoint()
        if not self.results:
            jobs = self.resolve(refs, known)
            observed = {}
            for ref in refs:
                checkpoint()
                job = jobs[ref]
                jid = job["id"]
                if draft:
                    job["config"] = config_for(job, {"code_specs": draft})
                work = Work(self.store, job)
                work.read_only = True
                work.observer = self.event
                if "车标" in labels:
                    masking_scope.validate_subjects(self.question, document=work.kind == "document")
                    work.inspection_directives = "检测车标"
                started = time.monotonic()
                measured = inspection.inspect_content(work)[0]
                screen = evaluation(categories(measured), labels, relation)
                if "车标" in labels:
                    video = job["kind"] == "video"
                    counts = (
                        measured.get("timeline", {}).get("frames_by_target", {})
                        if video
                        else measured.get("visual", {}).get("categories", {})
                    )
                    screen["logo_count"] = [counts.get("车标", 0), "帧" if video else "处"]
                if count_rule:
                    distinct = (
                        value_matching.distinct(work, count_rule.label)
                        if count_rule.distinct
                        else None
                    )
                    screen.update(count_rule.measure(measured, distinct))
                elif counts := requested_text_counts(measured, labels, self.question):
                    screen["text_counts"] = counts
                observed[ref] = dict(
                    job=jid,
                    run=job["run"],
                    scope=job["config"].get("project"),
                    findings=screen,
                    observations=work.readings,
                    locations=findings.collect(work),
                    kind=job["kind"],
                )
                self.event(
                    "screen_files",
                    ref + " · " + note(screen),
                    round((time.monotonic() - started) * 1000),
                )
            self.results = observed
            self.criteria = token
        return self.brief()

    def brief(self):
        return {
            "results": [
                {"ref": ref, "type": r["kind"], **r["findings"]} for ref, r in self.results.items()
            ],
            "eligible": [ref for ref, r in self.results.items() if r["findings"]["matched"]],
            "next": "对实际要求交付的符合项选择 process，其余保留只读检查结果。",
        }

    def guard_plan(self, action, targets, *, process_targets=None, delivery=False):
        # Validate all assignments together, but compare eligibility only to write actions.
        writes = targets if process_targets is None else process_targets
        if action in ("process", "inspect", "resume") and not self.comparison and not self.results:
            try:
                references.validate(
                    model_text(self.question),
                    "F",
                    self.files,
                    targets or [ref for ref, jid in self.files.items() if jid in self.fresh],
                    event=self.event,
                )
            except InputError as exc:
                return str(exc)
        check_values = value_matching.requested(self.question) and not count_rules.requested(
            self.question, requested_categories
        )
        if check_values and action in ("resume", "revise", "overlay"):
            return "请先按附件查询同值情况。"
        if check_values and action in ("process", "inspect") and not self.comparison:
            return "请先调用 compare_document_values。没有对应文档或未明确比较类别时可要求补充。"
        if self.comparison:
            if action == "process" and set(writes) != set(self.comparison.checks):
                return "如需交付，请选择刚才比较的全部文件。"
            return None
        if action in ("resume", "revise", "overlay") and conditional(self.question):
            return "请用 screen_files 对原件 F 筛选，随后选择 process 或 inspect。"
        if action not in ("process", "inspect"):
            return None
        if not self.results:
            if conditional(self.question) and (action == "process" or delivery):
                return "请先用 screen_files 检查所有候选文件，按实测结果决定是否生成。"
            return None
        if delivery and action == "inspect" and self.brief()["eligible"]:
            return (
                "条件交付已有实际命中，请对 eligible 文件提交 process，未命中项会自动保留为只读。"
            )
        if any(t not in self.results for t in targets):
            return "提交的处理范围超出了本次实测的文件。"
        if action == "process" and not set(self.brief()["eligible"]) <= set(writes):
            return "选择 process 时请包含全部 eligible 引用。"
        return None

    def error(self, exc):
        return {"status": "needs_input", "reason": model_text(str(exc))[:200]}
