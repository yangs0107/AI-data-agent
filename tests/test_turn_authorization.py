"""Current-turn scope must survive common wording changes and incorrect model choices."""

import itertools
import unittest

from backend.agent import authorization, file_instructions
from backend.agent.intent_parser import only_inspection
from backend.documents.field_rules import InputError
from backend.inspection.file_screening import requested_categories
from backend.rules import attachment_terms, count_rules
from backend.workspace import file_references


class TurnAuthorization(unittest.TestCase):
    def test_capability_or_state_is_not_an_instruction_to_process(self):
        for question in (
            "你可以做什么工作？",
            "我只是想了解一下你的本事，具体能帮上哪些忙？",
            "请具体列出你能做的三种工作和各自能处理的文件类型。只回答，不执行任何任务。",
            "你能处理视频吗？",
            "你能帮我处理视频吗？",
            "你能帮我处理Excel吗？",
            "支持哪些文件格式？",
            "你能帮我干什么？先不要处理文件。",
        ):
            with self.subTest(question=question):
                self.assertTrue(authorization.capability_question(question))
                self.assertTrue(authorization.query_only(question))
                self.assertFalse(authorization.requires_inspection(question))
        for question in (
            "请查一下工作区现在有几份副本正在等待人工复核？",
            "知识库有哪些规则？",
            "上次任务完成了吗？",
            "上次检查报告里有多少手机号？",
            "D2 现在可以下载吗？",
            "F1 的文件是否可以下载？",
            "还有多少待人工复核的文件？",
            "统计工作区里有多少份待审核文件。",
            "查询供应商外发项目有哪些字段必须全遮，是否需要人工复核？先不要处理。",
            "最新一版的处理状态是什么？",
            "如何取消上一轮任务？",
        ):
            with self.subTest(question=question):
                self.assertTrue(authorization.query_only(question))
                self.assertFalse(authorization.capability_question(question))
                self.assertFalse(authorization.requires_inspection(question))
        for request in (
            "你可以做什么工作？再帮我生成这张图片的外发版。",
            "比较 D1 和 D2 后把两份文件打包给我。",
            "把上次的副本重新发给我，不要重新生成。",
            "先查一下工作区有几份未处理文件，再为它们全部生成脱敏副本。",
            "上次的任务继续处理。",
            "只继续上次未完成的附件。",
            "能否帮我生成 F1 外发版？",
            "请直接下载 F1 的现有副本。",
            "F1 的文件是否可以下载？能的话直接发给我。",
            "只处理出现至少 2 次手机号的文件。",
            "确认提交字段规则，按待处理附件的规则继续。",
            "请重新取回 D1 和 D2，不用生成新文件。",
            "先只检查，第二份脱敏后送审。",
            "请按知识库生成外发版。",
        ):
            with self.subTest(request=request):
                self.assertFalse(authorization.capability_question(request))
                self.assertFalse(authorization.query_only(request))
                self.assertFalse(only_inspection(request))

    def test_explicit_measurements_require_real_tools(self):
        for question in (
            "只检查 F1，报告手机号有几项，不要生成。",
            "仅检查这个附件里实际命中的手机号数量。",
            "请只统计命中数。",
            "这份文件有几个手机号？",
            "这里有哪些敏感信息？",
            "只检查整段视频，逐帧查手机号。",
            "重新检查上次的附件，看看有多少手机号。",
        ):
            with self.subTest(question=question):
                self.assertFalse(authorization.query_only(question))
                self.assertTrue(authorization.requires_inspection(question))
        for request in (
            "先检查，有命中才生成，未命中仅报告。",
            "查询上次的报告，不用再检查。",
            "给我看看 D1 的检查结果。",
            "请按检查结果生成外发版。",
            "只检查规则。",
            "查一下待复核副本的数量。",
        ):
            with self.subTest(request=request):
                self.assertFalse(authorization.requires_inspection(request))

    def test_negation_does_not_hide_a_later_positive_action(self):
        for question in (
            "仅检查，请勿生成文件。",
            "仅检查是否需要脱敏。",
            "只看有哪些敏感信息，不做脱敏。",
            "只统计命中数。",
            "只查不改。",
            "仅做识别，不能生成文件。",
            "仅做检查，不要对文档做任何修改。",
            "只分析，不做任何处理。",
            "这次仅检查，生成文件的事以后再说。",
            "先别改动文件，只看一下哪些内容要遮挡。",
            "先告诉我能不能处理，不要动原文件，不生成副本。",
            "仅检查命中位置，导出检查报告，别生成副本。",
            "只检查，不要全遮。",
        ):
            with self.subTest(question=question):
                self.assertTrue(only_inspection(question))
        for positive in (
            "F1 仅检查，请勿生成文件。F2 生成副本。",
            "只需要检查后直接脱敏。",
            "只检查手机号，然后生成副本。",
            "不生成第二版，只要把第一版发给我。",
            "不要生成，取回 D2。",
            "第一份只检查第二份生成外发版",
            "只有命中才生成，没命中不要处理。",
        ):
            with self.subTest(positive=positive):
                self.assertFalse(only_inspection(positive))

    def test_cancellation_is_explicit_and_stops_inheritance(self):
        for cancellation in (
            "撤销刚才的要求，换个任务。",
            "请取消之前的任务。",
            "上一次的委托作废吧。",
            "放弃待处理任务。",
        ):
            self.assertTrue(authorization.cancel_pending(cancellation), cancellation)
        for other in (
            "之前的要求保留。",
            "不要取消上一个任务。",
            "如何撤销刚才的要求？",
            "上次的任务取消了吗？",
            "撤回第一版的放行。",
            "取消上一轮的字段调整，改为只留后四位。",
        ):
            self.assertFalse(authorization.cancel_pending(other), other)
        old = dict(id="old", state="waiting_file", scope=[], attachments=[], extra_count=1)
        barrier = dict(
            id="barrier", action="cancel_pending", state="answered", scope=[], attachments=[]
        )
        current = dict(id="now", extra_count=1)
        self.assertEqual(
            attachment_terms.pending({"turns": [old, current]}, "now", ["upload"]), ["old", "now"]
        )
        self.assertEqual(
            attachment_terms.pending({"turns": [old, barrier, current]}, "now", ["upload"]), ["now"]
        )

    def test_explicit_exclusion_never_expands_the_requested_set(self):
        for kind, action in (("F", "处理"), ("D", "取回")):
            keys = [f"{kind}{i}" for i in range(1, 5)]
            for phrase in (
                "只处理 F1 和 F2，其他文件不要处理。",
                "F1 和 F2 要处理，其余先别动。",
                "仅处理 F1 和 F2，F3 不用处理。",
                "只处理 F1、F2，跳过 F3 和 F4。",
            ):
                text = phrase.replace("F", kind).replace("处理", action)
                for count in range(1, len(keys) + 1):
                    for chosen in itertools.combinations(keys, count):
                        with self.subTest(text=text, chosen=chosen):
                            if list(chosen) == keys[:2]:
                                file_references.validate(text, kind, keys, chosen)
                            else:
                                with self.assertRaises(InputError):
                                    file_references.validate(text, kind, keys, chosen)
        file_references.validate(
            "处理 F1，其余文件仅检查。", "F", keys + ["F1", "F2"], ["F1", "F2"]
        )

    def test_count_boundaries_never_reverse_on_a_negated_expression(self):
        for phrase, values in (
            ("没有超过2次", [0, 1, 2]),
            ("不应低于2次", [2, 3]),
            ("不能超过两次", [0, 1, 2]),
            ("不得低于２次", [2, 3]),
            ("不满2次", [0, 1]),
        ):
            rule = count_rules.parse("只处理手机号出现" + phrase + "的文件。", requested_categories)
            self.assertEqual([i for i in range(4) if rule.check(i)], values)
        for phrase in ("等于2次以内", "不是不超过2次", "不是恰好2次"):
            with self.assertRaises(InputError):
                count_rules.parse("只处理手机号出现" + phrase + "的文件。", requested_categories)

    def test_explicit_common_clause_resets_only_the_file_assignment(self):
        chat = {
            "sources": [{"id": "a", "filename": "left.txt"}, {"id": "b", "filename": "right.txt"}]
        }
        for phrase in (
            "共同",
            "两个文件都",
            "两份文件都",
            "每一份",
            "两个附件都",
            "两份资料都",
            "两个文件均",
            "两份均",
        ):
            text = (
                f"第一份额外遮挡“雾凇蓝桥”，第二份额外遮挡“黎光航站”，{phrase}额外遮挡“群星测绘”。"
            )
            _, batch = attachment_terms.extract(text)
            with self.subTest(phrase=phrase):
                self.assertEqual(
                    attachment_terms._assign(batch.template, 0, chat, ["a", "b"]),
                    {"a": [0], "b": [1], "*": [2]},
                )
                groups = file_instructions.per_file(text, chat, {"a": None, "b": None}, ["a", "b"])
                self.assertIn("群星测绘", groups["a"])
                self.assertIn("群星测绘", groups["b"])
                self.assertNotIn("黎光航站", groups["a"])
                self.assertNotIn("雾凇蓝桥", groups["b"])
