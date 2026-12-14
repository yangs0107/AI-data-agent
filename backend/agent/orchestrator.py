"""Dispatch each user turn through the SDK before selecting, claiming, or transforming a file."""

from pathlib import Path

from backend.intake.limits import MAX_ATTACHMENTS
from backend.agent.intent_parser import SAMPLES, disclosure_safe, only_inspection
from backend.agent import file_instructions as directives
from backend.inspection import hit_locations as findings
from backend.inspection import value_matching
from backend.workspace import file_references as references
from backend.rules import attachment_terms as extra_terms
from backend.agent import execution_budget as harness
from backend.agent import authorization, goal_verifier, batch_goal
from backend.extensions import runtime as extensions_runtime
from backend.agent import resume
from backend.inspection.inspection_report import inspection_reply
from backend.inspection import content_inspection
from backend.agent.cancellation import TurnCancelled, checkpoint
from backend.workspace.conversation_store import unfinished, questions
from backend.delivery.version_tools import DeliveryTools, selected_marks
from backend.agent.task_router import ConflictingDecision, decide
from backend.documents.field_rules import (
    InputError,
    kind_of,
    OPTIONS,
    RULE_NAMES,
    FIELD_NAMES,
    rule_for,
)
from backend.agent.file_agent import run_model
from backend.rules.masking_scope import (
    validate_subjects,
    permits_rule,
    explicit_field_choices,
    restore_defaults,
)
from backend.delivery.masking_service import Work, claim, config_for, create_job, execute, rules_for
from backend.intake.attachment_intake import receive_sources
from backend.rules.term_dictionary import model_context
from backend.agent.model_context import named_context, model_text
from backend.rules import project_rules
from backend.quality import quality_routes as quality
from backend.inspection import file_screening as screening

ROOT = Path(__file__).resolve().parents[2]


def import_source(chats, cid, tid, name, stream, sample_kind=None, origin=None, policy="standard"):
    jid = create_job(chats.store, name, stream, policy, origin=origin)
    if sample_kind:
        with chats.store.connection(True) as c:
            c.execute(
                "UPDATE jobs SET meta=json_set(meta,'$.sample_kind',?) WHERE id=?",
                (sample_kind, jid),
            )
    chats.add_source(cid, tid, jid)
    return jid


def attach_sample(chats, chat, tid, kind, policy):
    for source in reversed(chat["sources"]):
        if source.get("sample_kind") == kind:
            return source["id"]
    filename = SAMPLES[kind]
    with (ROOT / "fixtures" / filename).open("rb") as stream:
        return import_source(chats, chat["id"], tid, filename, stream, kind, policy=policy)


def _suggestions(fields):
    if not fields:
        return []
    key = fields[0]
    return [f"{key}{RULE_NAMES[method]}，请继续。" for method in OPTIONS[kind_of(key)]]


def _missing_in_scope(store, ids, policy):
    missing = []
    for jid in ids:
        job = project_rules.current_job(store, store.get(jid))
        if job["kind"] == "document":
            rules = (
                project_rules.effective(policy, job["config"], job["ext"])
                if policy
                else rules_for(job)
            )
            missing.extend(k for k in job["meta"]["fields"] if not rule_for(k, rules))
    return missing


def _resolve_sources(chats, chat, tid, plan, refs, new_sources, default_policy):
    if set(plan.targets) - refs.keys():
        raise InputError("请确认要处理哪一份附件，可以直接告诉我文件名。")
    targets = list(dict.fromkeys(plan.targets))
    if len(targets) > MAX_ATTACHMENTS:
        raise InputError(
            f"本次选中的附件超过 {MAX_ATTACHMENTS} 份，请按项目、文件格式或日期缩小范围。"
        )
    library = [ref for ref in targets if ref.startswith("L")]
    prepared = plan.value_report.checks if plan.value_report else plan.screening
    if prepared:
        instructions = {item.target: item for item in plan.instructions}
        return {item["job"]: instructions.get(ref) for ref, item in prepared.items()}, {
            prepared[ref]["job"]: marker
            for ref, marker in plan.library_selections.items()
            if ref in prepared
        }
    attached = {}
    if library:
        jobs = receive_sources(
            chats.store,
            chat["id"],
            tid,
            existing=[refs[ref] for ref in library],
            selections=list(plan.library_selections.values()),
        )
        attached = dict(zip(library, jobs, strict=True))
    instructions = {item.target: item for item in plan.instructions}
    resolved = {}
    samples = {}
    for alias in targets:
        jid = attached.get(alias, refs[alias])
        instruction = instructions.get(alias)
        if jid.startswith("sample:"):
            samples[jid[7:]] = instruction
            continue
        resolved[jid] = instruction
    if plan.sample != "none" and not new_sources and plan.action != "resume":
        samples.setdefault(plan.sample, None)
    for kind, instruction in samples.items():
        if not any(s["id"] in resolved and s.get("sample_kind") == kind for s in chat["sources"]):
            jid = attach_sample(chats, chat, tid, kind, default_policy)
            resolved[jid] = instruction
    return resolved or dict.fromkeys(new_sources), {
        attached[ref]: marker for ref, marker in plan.library_selections.items() if ref in attached
    }


def _build_steps(chats, chat, plan, selected, question, prior, fresh, policy_id):
    # Persist only a bounded task description, field decisions and the user's redacted requirements.
    pending = []
    if fresh:
        for old in reversed(prior):
            if old.get("action") == "cancel_pending" or old["scope"] or old["attachments"]:
                break
            if old["state"] in ("waiting_file", "needs_input"):
                pending.append(old)
    pending.reverse()
    instructions = "\n".join([*[old["question"] for old in pending], question])
    scoped = directives.per_file(instructions, chat, selected, fresh)
    terms_by_job = extra_terms.by_job(chats.store, chat.get("extra_sets", []), selected)
    previous_rules = [rule for old in pending for rule in old.get("field_rules", [])]
    outstanding = unfinished(chat)
    steps = []
    for jid, assignment in selected.items():
        spec = assignment or plan
        rules = [rule.model_dump() for rule in spec.field_rules]
        step = {
            "job": jid,
            "action": spec.action,
            "task": disclosure_safe(spec.task or question)[:4000],
            "directives": disclosure_safe(scoped.get(jid, instructions))[-8000:],
            "scoped": jid in scoped,
            "policy_id": assignment.policy_id if assignment else policy_id,
            "field_rules": previous_rules + rules,
            "individual": bool(assignment),
            "extra_terms": terms_by_job[jid],
        }
        formats = [item for p in pending for item in p.get("code_proposals", [])]
        for p in prior:
            if jid in p.get("scope", ()) and p["action"] == "inspect":
                formats.extend(p.get("code_proposals", []))
        for code in plan.code_specs:
            if (
                not assignment
                or len(selected) == 1
                or code["prefix"].casefold() in step["task"].casefold()
            ):
                formats.append(code)
        if formats:
            step["code_specs"] = formats
        if plan.action == "resume":
            if jid not in outstanding:
                raise InputError("这份附件没有待继续的任务，请确认要处理的版本。")
            step = resume.restore(chats, outstanding[jid][1], step)
        if (not assignment or jid in scoped) and restore_defaults(scoped.get(jid, question)):
            step.update(
                reset_rules=True,
                directives=disclosure_safe(scoped.get(jid, question)),
                task="恢复字段的默认规则，再执行本轮委托。"
                + disclosure_safe(scoped.get(jid, question)),
                field_rules=rules,
                policy_id=policy_id,
            )
        if jid in scoped and only_inspection(scoped[jid]):
            step.update(action="inspect", task="只做检查。" + disclosure_safe(scoped[jid]))
        steps.append(step)
    if any(not any(code in s.get("code_specs", []) for s in steps) for code in plan.code_specs):
        raise InputError("没有确定各个业务编码规则适用的附件，请说明对应的文件和前缀。")
    return steps


def _selections(job, step):
    choices = {}
    fields = job["meta"].get("fields", {})
    for spec in step["field_rules"]:
        for key in fields:
            kind = kind_of(key)
            if key == spec["field"] or (
                kind != "unknown" and kind in (spec["field"], kind_of(spec["field"]))
            ):
                if not permits_rule(spec["method"], step["directives"], key, fields):
                    continue
                if spec["method"] not in OPTIONS[kind]:
                    raise InputError("此字段不支持这项规则，请补充处理方式。")
                choices[key] = spec["method"]
    if not step.get("individual") or step.get("scoped"):
        choices.update(explicit_field_choices(step["directives"], fields))
    return choices


def _confirmed_steps(chats, chat, reply):
    """Turn a reply to the current outstanding field list into a bounded continuation."""
    pending = unfinished(chat)
    steps = []
    for jid, answers in reply["selections"].items():
        if jid not in pending or pending[jid][1] != reply["turn"]:
            raise InputError("待补充文件已变化，请刷新对话后再操作。")
        _, tid, item = pending[jid]
        groups = item.get("questions", [])
        job = chats.store.get(jid)
        if (
            not groups
            or job["state"] != "needs_input"
            or groups != questions(job["report"].get("missing", []), job["ext"])
        ):
            raise InputError("处理要求或文件已变化，请以最近一次检查记录为准。")
        if len(groups) != len(answers):
            raise InputError("请为选中的每个字段指定处理方式。")
        choices = {}
        for group, method in zip(groups, answers, strict=True):
            if method not in group["options"]:
                raise InputError("所选方式不适用于该字段，请重新选择。")
            choices.update(dict.fromkeys(group["names"], method))
        step = resume.load(chats, tid, jid)
        # The selected policy is already part of the claimed job's config.
        step["checkpoint"]["policy_version"] = None
        step.update(
            action="process",
            task="用户已逐项确认本文件的待补充字段。沿用当前已生效的规则，生成并核验副本。",
            directives="",
            field_rules=[],
            policy_id=None,
            individual=True,
            confirmed=choices,
            answer_run=job["run"],
        )
        steps.append(step)
    return steps


def _verified_detail(job):
    """Describe a single batch member from its verified bytes, not the worker's view of other files."""
    report = job["report"]
    zone_note = ""
    if extra := report.get("extra_terms"):
        zone_note = f"已检测到 {extra['seen']}/{extra['total']} 个指定词。"
    if zones := report.get("zone_checks"):
        zone_note += f"仅在 {len(zones)} 个指定区域内识别目标。"
        if missed := sum(not item["covered"] for item in zones):
            zone_note += f"其中 {missed} 个区域未命中，请复核选区边缘。"
    if job["kind"] == "video":
        if report.get("car_logo_frames"):
            zone_note += f"车标已遮挡 {report['car_logo_frames']} 帧。"
        return (
            zone_note
            + f"已核验 {report['frames']} 帧，其中 {report['covered_frames']} 帧含遮挡，已移除音轨。"
        )
    if job["kind"] == "image":
        return (
            zone_note
            + "已核验遮挡区域，"
            + "，".join(f"{k} {v} 处" for k, v in report["hits"].items())
            + "。"
        )
    structure = report.get("structure", {})
    facts = []
    if structure.get("sheets"):
        facts.append(
            f"已核验 {structure['sheets']} 张工作表（含 {structure['hidden_sheets']} 张隐藏表）"
        )
    if structure.get("pages"):
        facts.append(f"已核验 {structure['pages']} 页，副本为图像型 PDF")
    if structure.get("stories"):
        facts.append(f"已核验正文及相关页眉页脚，共 {structure['stories']} 个部分")
    if structure.get("slides"):
        facts.append(
            f"已核验 {structure['slides']} 张幻灯片（含 {structure['hidden_slides']} 张隐藏页），副本保留可编辑文本和表格"
        )
    facts.append(f"按规则处理 {report['changed']} 项")
    if report.get("rules_revision"):
        facts.append(f"沿用第 {report['rules_revision']} 版的字段规则并应用本次调整")
    if not structure:
        facts.insert(0, "已生成并核验副本")
    applied = []
    effective = rules_for(job)
    column_kinds = [kind_of(k) for k in report.get("detected", {})]
    for key, count in report.get("detected", {}).items():
        kind = kind_of(key)
        method = rule_for(key, effective)
        if kind in FIELD_NAMES and kind != "reference" and method in RULE_NAMES and count:
            label = key if column_kinds.count(kind) > 1 else FIELD_NAMES[kind]
            detail = f"{label}{RULE_NAMES[method]}"
            if detail not in applied:
                applied.append(detail)
    if applied:
        facts.append("、".join(applied))
    if report.get("image_hits"):
        facts.append(f"图像区域遮挡 {sum(report['image_hits'].values())} 处")
    if report.get("code_formats"):
        facts.append(f"文本业务编码命中 {report.get('private_hits', {}).get('业务编码', 0)} 处")
    if aliases := report.get("pseudonyms"):
        facts.append(f"{aliases['distinct']} 个不同值在{aliases['scope']}内使用一致代号")
    if any(
        kind_of(k) == "reference" and rule_for(k, rules_for(job)) == "keep"
        for k in report.get("detected", {})
    ):
        facts.append("已保留工单号")
    return zone_note + "，".join(facts) + "。"


def _run_file(chats, cid, tid, job, step, profile, policies, history, note):
    store = chats.store
    jid = job["id"]
    if step.get("resume_from"):
        resume.check_current(store, step)
        note("resume_contract", "已重新核对上次的文件、项目和处理约束。")
    task = step["task"]
    if not step.get("drawing"):
        validate_subjects(step["directives"], document=job["kind"] == "document")
    active_terms = extra_terms.references(store, jid)
    if active_terms:
        note("bind_private_terms", "已将本机指定词绑定到当前附件，遮挡要求与其他字段一同核验")
    if step.get("value_comparison"):
        current = project_rules.current_job(store, job)
        if job["run"] != step.get("compared_run") or current["config"].get("project") != step.get(
            "compared_project"
        ):
            raise InputError("同值检查后的文件状态或项目要求已改变，请重新检查。")
    if assessment := step.get("screening"):
        if step["action"] == "inspect":
            return "answered", screening.note(assessment) + "本次只保留检查记录。", []
        if not assessment["matched"]:
            raise InputError("此文件没有通过筛选，不会生成副本。")
        current = project_rules.current_job(store, job)
        if job["run"] != step["screened_run"] or current["config"].get("project") != step.get(
            "screened_project"
        ):
            raise InputError("筛选后源文件状态或项目要求已变化，请再次检查。")
    if step["individual"]:
        task += "\n本轮仅对当前附件应用本条要求，忽略其他附件的指示。"
        if step.get("scoped"):
            task += "\n当前附件的原始要求：" + step["directives"]
    else:
        task += "\n用户原始要求：" + step["directives"]
    if step["action"] == "inspect":
        bound = project_rules.current_job(store, job)
        if step.get("skill"):
            bound["config"] = config_for(bound, {"skill_contract": step["skill"]})
        if step.get("code_specs") or active_terms:
            bound["config"] = config_for(
                bound, {"code_specs": step.get("code_specs"), "extra_terms": active_terms}
            )
        work = Work(store, bound)
        work.read_only = True
        work.inspection_directives = step["directives"]
        work.observer = note
        work.provider = profile
        work.require_measurement = True
        work.inspection_progress = lambda detail: chats.update_item(tid, jid, "running", detail)
        try:
            if step.get("measure_locally"):
                work.call(
                    "inspect_sensitive_content", lambda: content_inspection.inspect_content(work)
                )
                if gap := content_inspection.required_observation(work):
                    raise InputError(gap)
            else:
                run_model(work, task, conversation=history)
        finally:
            checkpoint()
            chats.inspection(tid, jid, work.readings, findings.collect(work))
        return "answered", inspection_reply(work), []
    changes = {"extra_terms": active_terms} if active_terms else {}
    if step.get("skill"):
        changes["skill_contract"] = step["skill"]
    elif not (
        step.get("review_id")
        or step.get("confirmed")
        or step.get("base")
        or step.get("resume_from")
    ):
        changes["skill_contract"] = None
    if step.get("code_specs"):
        changes["code_specs"] = step["code_specs"]
    if "base" in step:
        parent, _ = chats.output(cid, step["base"]["id"])
        if parent["job"] != jid or parent["kind"] not in ("image", "video"):
            raise InputError("补遮版本和当前附件不一致。")
        changes.update(
            base=step["base"],
            regions=step["drawing"],
            search_zones=[],
            face=False,
            ocr=False,
            plates=False,
            car_logo=False,
            require_plate=False,
            targets=None,
            window=None,
        )
    elif job["config"].get("base"):
        # A new source operation starts on the original; only overlay uses a prior output.
        disabled = {r["target"] for r in job["policy"].get("knowledge", []) if not r["enabled"]}
        changes.update(
            base=None,
            regions=[],
            search_zones=[],
            face="visual:face" not in disabled,
            ocr=True,
            plates="visual:plates" not in disabled,
            car_logo="visual:car_logo" not in disabled,
            require_plate=False,
            targets=None,
            window=None,
        )
    if job["kind"] == "document":
        pid = step["policy_id"]
        changes["document_settings"] = None
        version = (
            None
            if step.get("reset_rules") or step.get("review_id") or step.get("confirmed")
            else directives.selected_revision(step["directives"])
        )
        if version:
            directives.check_version_target(step["directives"], chats.get(cid), jid)
            changes["document_settings"] = directives.document_settings(chats, cid, job, version)
            note(
                "use_document_revision", f"已核对第 {version} 版，沿用当时的规则并保留当前项目约束"
            )
            pid = None
        if step.get("reset_rules"):
            changes["reset_rules"] = True
            note("restore_defaults", "根据本轮明确要求恢复原字段规则，继续执行项目要求")
        if pid is not None:
            if pid not in policies:
                raise InputError("请确认要采用的知识库规则。")
            changes["active_policy"] = policies[pid]
        if step.get("confirmed"):
            if job["run"] != step["answer_run"]:
                raise InputError("原任务版本已更新，请重新核对字段。")
            changes["choices"] = step["confirmed"]
        else:
            changes["choices"] = _selections(job, step)
        if step.get("review_id"):
            marks = selected_marks(store, cid, job, step)
            rules = rules_for(job)
            # Rewriting unchanged aliases as field-specific rules changes prose boundaries.
            # The claimed config already contains the current rules; only apply actual edits.
            changes["choices"] = {
                key: method
                for key, method in changes["choices"].items()
                if rule_for(key, rules) != method
            }
            if marks:
                changes["review_masks"] = marks
            elif not changes["choices"] and not step.get("resume_from"):
                raise InputError("原版本已采用这些规则，请说明还要修改哪些字段。")
    checkpoint()
    runtime = "local" if step.get("fixed_review") and step.get("review_id") else "sdk"
    run = claim(
        store,
        jid,
        task,
        runtime,
        changes,
        provider=profile,
        expected_run=job["run"],
        selection=step.get("selection") if not job["run"] else None,
    )
    try:
        chats.bind_run(tid, jid, run)
        execute(
            store,
            jid,
            task,
            runtime,
            conversation=history,
            provider=profile,
            user_directives=step["directives"],
            field_contract=changes.get("choices"),
            fixed_drawing=bool(step.get("drawing")),
            fixed_fields=bool(
                step.get("confirmed") or step.get("review_id") or changes.get("document_settings")
            ),
            expected_run=run,
        )
    except (TurnCancelled, harness.Stop):
        raise
    except Exception:
        store.finish(jid, run, "failed", "文件处理已中断，可重试。", {})
        raise
    final = store.get(jid)
    if final["run"] != run:
        raise InputError("该文件正在另一项任务中更新，请确认结果版本。")
    if final["state"] == "verified":
        chats.publish(cid, tid, final)
        with store.connection() as db:
            status = db.execute(
                "SELECT state FROM delivery_status WHERE job=? AND path=?", (jid, final["output"])
            ).fetchone()
        if status and status["state"] == "pending":
            if (final["config"].get("skill_contract") or {}).get("constraints", {}).get("review"):
                return "pending", "副本已核验。所用 Skill 要求逐份复核，放行后才能下载。", []
            if count := (final["report"].get("extra_terms") or {}).get("unconfirmed"):
                return "pending", f"有 {count} 个指定词未确认命中，副本已转人工复核。", []
            return "pending", "已生成副本并通过自动核验，请前往交付复核。", []
        return "verified", _verified_detail(final), []
    return final["state"], final["progress"], final["report"].get("missing", [])


def _execute_steps(chats, cid, tid, steps, profile, policies, history, note, comparison=None):
    states, answers, missing = [], [], []
    made_pdf = False
    for step in steps:
        checkpoint()
        jid = step["job"]
        chats.update_item(
            tid, jid, "running", "正在检查附件" if step["action"] == "inspect" else "正在准备处理"
        )
        name = "附件"
        try:
            job = chats.store.get(jid)
            name = job["filename"]
            context = history.get(jid, "") if isinstance(history, dict) else history
            with harness.attachment(
                jid, model=not (step.get("screening") and step["action"] == "inspect")
            ):
                state, answer, fields = _run_file(
                    chats, cid, tid, job, step, profile, policies, context, note
                )
            missing.extend(fields)
            made_pdf |= job["ext"] == "pdf" and state in ("pending", "verified")
        except (TurnCancelled, harness.Stop):
            raise
        except InputError as exc:
            state, answer = "needs_input", str(exc)
        except (KeyError, FileNotFoundError):
            state, answer = "failed", "找不到原文件，请重新添加。"
        except Exception as exc:
            state, answer = "failed", f"处理未完成（{type(exc).__name__}），可单独重试。"
        chats.update_item(tid, jid, state, answer)
        states.append(state)
        if len(steps) == 1 or (
            state not in ("verified", "pending")
            and not (
                step.get("screening")
                and state == "answered"
                and not step["screening"].get("text_counts")
            )
        ):
            answers.append((name + "：\n" if len(steps) > 1 else "") + answer)
    suggestions = _suggestions(missing)
    if "failed" in states:
        state = "failed"
        suggestions.append("只重试上次失败的附件。")
    elif "needs_input" in states:
        state = "needs_input"
    elif "verified" in states or "pending" in states:
        state = "done"
    else:
        state = "answered"
        suggestions = ["按刚才的检查结果，生成核验过的外发版。"]
    screened = [s["screening"] for s in steps if s.get("screening")]
    if screened and not any(s["matched"] for s in screened):
        suggestions = []
    if len(steps) > 1:
        counts = {
            "verified": "已交付",
            "pending": "待复核",
            "answered": "已检查",
            "needs_input": "待补充",
            "failed": "失败",
        }
        summary = "，".join(
            f"{label} {states.count(status)} 份"
            for status, label in counts.items()
            if status in states
        )
        if "pending" in states:
            summary += "。请到交付复核查看待放行版本"
        if screened:
            matched = sum(bool(s["matched"]) for s in screened)
            totals = [f"已检查 {len(screened)} 份，符合条件 {matched} 份"]
            for key, label in counts.items():
                if key != "answered" and key in states:
                    totals.append(f"{label} {states.count(key)} 份")
            summary = "，".join(totals)
            if "pending" in states:
                summary += "。请到交付复核查看待放行版本"
            if not matched:
                summary += "。未生成副本，可导出检查报告查看各文件的实际命中"
        if made_pdf:
            summary += "。PDF 副本采用图像页，已移除可复制的原文字层"
        with chats.store.connection() as db:
            keyed = db.execute(
                """SELECT 1 FROM chat_outputs WHERE turn=? AND
                json_extract(evidence,'$.report.pseudonyms.distinct')>0 LIMIT 1""",
                (tid,),
            ).fetchone()
        if keyed:
            summary += "。同字段同值使用一致代号，限同一项目。未归类的文件限当前对话"
        answers.insert(0, summary + "。")
    if comparison:
        answers.insert(0, comparison.answer())
    if any(s.get("bundle_goal") for s in steps):
        with chats.store.connection() as db:
            status, _ = batch_goal.status(db, cid, tid)
        if status:
            note(
                "verify_batch" if status["complete"] else "defer_bundle",
                batch_goal.describe(status),
            )
            answers.append("按约定，所有目标文件核验并放行后才可整批打包。")
    chats.finish(cid, tid, "\n\n".join(answers), state, suggestions)


def _dispatch(
    chats,
    cid,
    tid,
    question,
    profile,
    new_sources,
    revision_target,
    drawing,
    field_reply,
    on_processing=None,
    selected_source=None,
    require_bundle=False,
):
    store = chats.store

    def note(name, detail, ms=0):
        chats.event(tid, name, detail, ms)

    chat = chats.get(cid)
    if authorization.cancel_pending(question) and not (field_reply or drawing or revision_target):
        chats.plan(tid, "cancel_pending")
        note("cancel_pending", "已停止继承此前等待中的文件要求、字段调整和临时指定词。")
        text = "已取消此前未完成的委托，后续上传不会沿用等待中的要求。已登记的文件和交付版本保留。"
        if new_sources:
            text += "本轮附件仅已接收，请另发新的处理要求。"
        chats.finish(cid, tid, text, "answered")
        return
    extensions = extensions_runtime.current()
    if extensions:
        question = extensions.start(
            question, chat, new_sources, bool(field_reply or drawing or revision_target)
        )
    goal = goal_verifier.Goal.from_text(question)
    chat["query_only"] = goal.query and not (field_reply or drawing or revision_target)
    selected_ref = None
    if selected_source:
        selected_ref = next((s["ref"] for s in chat["sources"] if s["id"] == selected_source), None)
        if not selected_ref:
            raise InputError("命令行选中的原件已移除，请重新选择。")
        chat["selected_source"] = selected_ref
    chat["extra_sets"] = extra_terms.pending(chat, tid, new_sources)
    extra_terms.prepare(store, chat, chat["extra_sets"], new_sources)
    chat["extra_count"] = sum(
        t.get("extra_count", 0) for t in chat["turns"] if t["id"] in chat["extra_sets"]
    )
    inspect_only = next(t["inspect_only"] for t in chat["turns"] if t["id"] == tid)
    if extensions and extensions.readonly:
        inspect_only = True
    if inspect_only:
        chat["inspect_only"] = True
        note("inspect_only", "本轮仅检查，不生成、取回副本或触发上传任务")
        if field_reply or drawing or revision_target:
            raise InputError("当前消息只允许检查，不执行修改。")
    if field_reply:
        steps = _confirmed_steps(chats, chat, field_reply)
        if extensions:
            extensions.bind_steps(steps)
        chats.plan(tid, "process", steps)
        note("confirm_field_rules", f"已核对用户为 {len(steps)} 份文件补充的字段规则")
        _execute_steps(chats, cid, tid, steps, profile, {}, "", note)
        return
    if drawing:
        deliveries = DeliveryTools(store, chat)
        drawing_ref = deliveries.ref_for(drawing["output"])
        deliveries.resolve(drawing_ref)
        chat["selected_drawing"] = {"ref": drawing_ref, "regions": len(drawing["regions"])}
    if revision_target:
        deliveries = DeliveryTools(store, chat)
        ref = deliveries.ref_for(revision_target)
        chat["mark_count"] = deliveries.selected_revision(ref, question)
        chat["selected_revision"] = ref
    plan, refs = decide(store, chat, tid, question, new_sources, note, profile)
    checkpoint()
    if extensions:
        if plan.action not in ("clarify", "await_file"):
            extensions.check()
        if extensions.readonly:
            inspect_only = True
        if extensions.binding and plan.action in ("revise", "overlay", "deliver"):
            raise InputError("历史副本不应用新的 Skill。请移除 Skill 或从原件重新生成。")
    initial_action = plan.action
    if not (drawing or revision_target):
        plan = goal.constrain(plan, question, chat, new_sources, refs, note)
    repair_inspection = initial_action == "answer" and plan.action == "inspect"
    if (
        not new_sources
        and plan.action == "process"
        and not (drawing or revision_target)
        and goal_verifier.CONTINUE.search(question)
        and not plan.screening
        and not plan.value_report
    ):
        pending = unfinished(chat)
        if pending:
            if not plan.targets or any(refs.get(r) not in pending for r in plan.targets):
                raise InputError("请指明上次未完成的附件编号，已交付文件不会自动重做。")
            plan = plan.model_copy(update={"action": "resume"})
            note("replan_resume", "已找到未完成的委托，恢复原任务约束后继续。")
    if selected_ref and plan.action in ("inspect", "process", "resume"):
        named = references.specified(model_text(question), "F") or {selected_ref}
        if not plan.targets and len(named) == 1 and not (set(new_sources) - {selected_source}):
            plan = plan.model_copy(update={"targets": [selected_ref]})
        if selected_ref not in named or set(plan.targets) != named or plan.sample != "none":
            raise InputError(
                f"请核对要处理的原件 {selected_ref}。如需同时处理其他附件，请一并列出 F 编号。"
            )
    if chat.get("extra_count") and plan.action in ("revise", "overlay", "deliver"):
        raise InputError("新增指定词需要从原附件生成。请选中原件后再提交此要求。")
    if plan.evaluation:
        if (
            inspect_only
            or new_sources
            or drawing
            or revision_target
            or quality.requested_mode(question) != plan.evaluation
            or not hasattr(store, "quality")
        ):
            raise InputError("请单独发出明确的快速自检或完整自检要求，无需上传文件。")
        chats.plan(tid, "quality")
        note("start_local_self_check", "只在临时工作区使用内置合成资料，自检不会处理业务文件")
        result = store.quality.in_conversation(plan.evaluation, tid)
        if result["state"] not in ("done", "issues"):
            chats.finish(cid, tid, result["problem"] or "自检未完成。", "failed")
        else:
            count = result["total"] - result["passed"]
            summary = f"本机{quality.suite.EXECUTION[plan.evaluation]}已完成，{result['total']} 个合成样例中通过 {result['passed']} 个。"
            if count:
                summary += f"有 {count} 项需要核查。"
            note("quality_report", summary)
            chats.finish(cid, tid, summary + "这些对照不代表实际业务文件已通过复核。", "answered")
        return
    if plan.code_specs:
        chats.code_proposal(tid, plan.code_specs)
    if inspect_only and plan.action == "process":
        # Validate the bound separately from the provider's schema handling.
        plan = plan.model_copy(
            update={
                "action": "inspect",
                "task": "检查附件中的敏感类别、数量和规则缺口。不得生成副本。",
                "instructions": [],
                "field_rules": [],
                "policy_id": None,
            }
        )
    if inspect_only and plan.action not in ("answer", "inspect", "clarify", "await_file"):
        raise InputError("本轮仅检查，未获授权执行其它操作。")
    if drawing:
        if plan.action not in ("process", "overlay"):
            raise InputError("没有取得补遮委托，请重新选择要修改的版本。")
        plan = plan.model_copy(
            update={"action": "overlay", "targets": [drawing_ref], "field_rules": []}
        )
    use_marks = False
    if revision_target:
        use_marks = plan.action == "clarify" and bool(chat.get("mark_count"))
        if plan.action not in ("revise", "process") and not use_marks:
            raise InputError("请确认这份退回版本需要修改的字段和具体要求。")
        if use_marks:
            note("review_scope", "已核对用户勾选的位置，按固定复核要求在本机生成并核验。")
        # The selected card, not a model-generated alias, fixes the file and the allowed edits.
        plan = plan.model_copy(update={"action": "revise", "targets": [ref], "field_rules": []})
    if plan.value_report and plan.action == "inspect":
        report = plan.value_report
        rows = list(report.checks.values())
        terms_by_job = extra_terms.by_job(store, chat["extra_sets"], [row["job"] for row in rows])
        chats.plan(
            tid,
            "inspect",
            [
                dict(job=row["job"], action="inspect", extra_terms=terms_by_job[row["job"]])
                for row in rows
            ],
        )
        for row in rows:
            checkpoint()
            chats.inspection(tid, row["job"], row["observations"], row["locations"])
            chats.update_item(tid, row["job"], "answered", f"正文可比较 {row['total']} 项。")
        value_matching.save(store, cid, tid, report)
        answer = report.answer(question)
        if value_matching.DELETE_REQUEST.search(question) or value_matching.ONLY_SOME.search(
            question
        ):
            answer += "\n仅生成查重报告。当前不合并、删除或单独处理重复行。"
        elif not inspect_only and value_matching.may_write(question):
            answer += "\n本轮仅完成检查，未生成脱敏副本。"
        choices = []
        if report.summary["group_count"]:
            refs_text = "、".join(report.summary["sources"])
            fields = "、".join(report.summary["labels"])
            choices = [f"给 {refs_text} 生成外发版。{fields}用一致代号，其他字段按知识库处理。"]
        chats.finish(cid, tid, answer, "answered", choices)
        return
    chats.remember_rules(tid, [r.model_dump() for r in plan.field_rules])
    if plan.action in ("answer", "await_file", "deliver", "clarify"):
        chats.plan(tid, plan.action)
    if plan.action in ("answer", "await_file"):
        if plan.comparison:
            chats.comparison(tid, plan.comparison)
        state = "answered" if plan.action == "answer" else "waiting_file"
        answer = goal.answer(store, chat, question, plan, note)
        if plan.action == "answer" and plan.report_ids:
            chats.link_reports(cid, tid, plan.report_ids)
        chats.finish(cid, tid, answer or "请补充你希望交付的结果。", state)
        return
    if plan.action in ("deliver", "revise", "overlay") and not (drawing or revision_target):
        references.validate(
            model_text(question),
            "D",
            {r["ref"] for r in DeliveryTools(store, chat).catalog()},
            plan.targets,
            event=note,
        )
    if plan.action == "deliver":
        tools = DeliveryTools(store, chat)
        ids = [tools.resolve(ref) for ref in dict.fromkeys(plan.targets)]
        if not ids:
            raise InputError("请说明需要取回哪份文件的哪个版本。")
        checkpoint()
        chats.reuse(cid, tid, ids)
        note("reuse_deliveries", f"重新核对了 {len(ids)} 份原有副本的摘要与复核状态")
        chats.finish(cid, tid, plan.reply or f"已核验并取回 {len(ids)} 份历史副本。", "done")
        return
    policies = {p["id"]: p for p in store.policies()}
    named = [p["id"] for p in policies.values() if p["name"] in question]
    chosen = named[0] if len(named) == 1 else plan.policy_id
    sample_policy = chosen if chosen in policies else "standard"
    if plan.action == "clarify":
        pending_files = list(new_sources)
        linked = {ref[7:] for ref in refs.values() if ref.startswith("sample:")}
        if not pending_files and len(linked) == 1:
            pending_files.append(attach_sample(chats, chat, tid, linked.pop(), sample_policy))
        if pending_files:
            chats.scope(tid, pending_files)
        state = "needs_input" if pending_files or chat["sources"] else "waiting_file"
        fields = _missing_in_scope(store, pending_files, policies.get(chosen))
        chats.finish(cid, tid, plan.reply or "请补充处理要求。", state, _suggestions(fields))
        return
    if plan.action == "overlay":
        oid = DeliveryTools(store, chat).resolve(plan.targets[0])
        parent, _ = chats.output(cid, oid)
        if parent["kind"] not in ("image", "video"):
            raise InputError("只有图片和视频支持按画面位置补遮。")
        revision = parent["revision"]
        areas = drawing["regions"] if drawing else []
        request = (
            f"保留第 {revision} 版原有遮挡，按用户提交的 {len(areas)} 个选区补遮，生成并核验新版。"
            if areas
            else disclosure_safe(question)
        )
        step = {
            "job": parent["job"],
            "action": "process",
            "task": request,
            "directives": request,
            "base": {"id": oid, "revision": revision, "chat": cid},
            "drawing": areas,
            "individual": True,
            "policy_id": None,
            "field_rules": [],
        }
        chats.plan(tid, "process", [step])
        note("overlay_source", f"已核对第 {revision} 版的放行状态与摘要，本轮沿用其遮挡。")
        _execute_steps(chats, cid, tid, [step], profile, policies, "", note)
        return
    if plan.action == "revise":
        jid, review_id, changes = DeliveryTools(store, chat).revision_request(plan.targets[0])
        requirements = (
            "，".join(FIELD_NAMES[k] + "全部遮挡" for k in changes) or "对复核勾选的位置全部遮挡"
        )
        step = {
            "job": jid,
            "review_id": review_id,
            "fixed_review": use_marks,
            "action": "process",
            "policy_id": None,
            "individual": True,
            "task": "按复核意见生成新版。" + requirements + "，其他字段沿用现有处理规则。",
            "directives": requirements,
            "field_rules": [{"field": k, "method": v} for k, v in changes.items()],
        }
        chats.plan(tid, "process", [step])
        note("apply_review", "已核对最新退回版本，应用修改要求：" + requirements)
        _execute_steps(chats, cid, tid, [step], profile, policies, "", note)
        return
    if not plan.screening and not plan.value_report:
        references.validate(
            model_text(question),
            "F",
            refs,
            plan.targets or [ref for ref, jid in refs.items() if jid in new_sources],
            event=note,
        )
    selected, selections = _resolve_sources(
        chats, chat, tid, plan, refs, new_sources, sample_policy
    )
    if not selected:
        chats.finish(cid, tid, "请附上要处理的文件，或把原文粘贴到这里。", "waiting_file")
        return
    prior = [t for t in chat["turns"] if t["id"] != tid and t["state"] != "running"]
    steps = _build_steps(chats, chat, plan, selected, question, prior, new_sources, chosen)
    measurements = {item["job"]: item for item in plan.screening.values()}
    compared = (
        {row["job"]: row for row in plan.value_report.checks.values()} if plan.value_report else {}
    )
    for step in steps:
        if repair_inspection and not goal_verifier.SCOPED.search(question):
            step["measure_locally"] = True
        if prior_value := compared.get(step["job"]):
            step.update(
                value_comparison=True,
                compared_run=prior_value["run"],
                compared_project=prior_value["scope"],
            )
        if item := measurements.get(step["job"]):
            findings = item["findings"]
            step.update(
                screening=findings, screened_run=item["run"], screened_project=item["scope"]
            )
            if not findings["matched"] or plan.action == "inspect":
                step["action"] = "inspect"
            elif item["kind"] in ("image", "video"):
                step["directives"] = screening.execution_directives(step["directives"])
        if step["job"] in selections:
            step["selection"] = selections[step["job"]]
    action = "process" if any(step["action"] == "process" for step in steps) else "inspect"
    if extensions:
        extensions.bind_steps(steps)
    skill_bundle = bool(
        extensions and extensions.binding and extensions.binding["constraints"]["bundle"]
    )
    batch_goal.bind(question, tid, steps, new_sources, required=skill_bundle or require_bundle)
    if any(s.get("bundle_goal") for s in steps):
        note("bundle_goal", "打包范围已锁定，全部核验并放行后才能下载整批文件。")
    chats.plan(tid, action, steps)
    for jid, item in measurements.items():
        chats.inspection(tid, jid, item["observations"], item.get("locations"))
    if plan.value_report:
        for jid, row in compared.items():
            checkpoint()
            chats.inspection(tid, jid, row["observations"], row["locations"])
        value_matching.save(store, cid, tid, plan.value_report)
    if on_processing and not inspect_only:
        for step in steps:
            if step["action"] == "process":
                checkpoint()
                on_processing(step["job"])
    history = {step["job"]: harness.file_context(prior, step["job"]) for step in steps}
    _execute_steps(chats, cid, tid, steps, profile, policies, history, note, plan.value_report)


@harness.turn()
def process_turn(
    chats,
    cid,
    tid,
    question,
    profile,
    new_sources,
    *,
    revision_target=None,
    drawing=None,
    field_reply=None,
    on_processing=None,
    selected_source=None,
    extensions=None,
    require_bundle=False,
):
    try:
        with (
            chats.running(tid),
            model_context(chats.store, cid),
            named_context(chats.store, cid),
            extensions_runtime.runtime(chats, tid, extensions),
        ):
            _dispatch(
                chats,
                cid,
                tid,
                question,
                profile,
                new_sources,
                revision_target,
                drawing,
                field_reply,
                on_processing,
                selected_source,
                require_bundle,
            )
    except TurnCancelled:
        chats.finish(cid, tid, "已停止。", "cancelled")
    except harness.Stop as exc:
        chats.event(tid, "turn_limit", str(exc))
        with chats.store.connection() as db:
            unfinished_items = db.execute(
                "SELECT 1 FROM chat_work WHERE turn=? AND state IN ('queued','running','failed') LIMIT 1",
                (tid,),
            ).fetchone()
        chats.finish(
            cid,
            tid,
            str(exc),
            "failed",
            ["只继续处理上次未完成的附件。"] if unfinished_items else [],
        )
    except ConflictingDecision as exc:
        chats.event(tid, "goal_guard", str(exc))
        chats.finish(cid, tid, str(exc), "failed")
    except InputError as exc:
        chats.finish(cid, tid, str(exc), "needs_input")
    except Exception as exc:
        reason = f"模型或工具调用未完成（{type(exc).__name__}）。请检查模型配置后重试。"
        chats.finish(cid, tid, reason, "failed")
