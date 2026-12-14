"""The model can make a bad proposal. Only observable work may be reported or packaged."""

import unittest

from backend.agent import authorization, batch_goal
from backend.documents.field_rules import DEFAULT, InputError
from backend.documents.text_detection import TextDetector, edit_value, residual_name_list
from backend.media.ocr_detection import text_regions, text_types
from backend.rules import masking_scope


class IntentAndEvidence(unittest.TestCase):
    def test_presence_filter_also_answers_document_count_question(self):
        from backend.inspection import file_screening

        facts = {"kind": "document", "field_counts": {"phone": 2}, "visual_hits": {"手机号": 1}}
        words = "若工具返回其他编号，只检查 F1 中有几个手机号和几个邮箱。"
        requested = ["手机号", "邮箱"]
        counts = file_screening.requested_text_counts(facts, requested, words)
        self.assertEqual(counts, {"手机号": 2, "邮箱": 0})
        screen = file_screening.evaluation({"手机号"}, requested, "any")
        answer = file_screening.note(screen | {"text_counts": counts})
        self.assertIn("手机号 2 项", answer)
        self.assertIn("邮箱 0 项", answer)
        self.assertFalse(
            file_screening.requested_text_counts(facts, requested, "筛选含有手机号的文件。")
        )
        self.assertFalse(
            file_screening.requested_text_counts(facts, requested, "有几个不同的手机号？")
        )
        self.assertFalse(file_screening.requested_text_counts({"kind": "image"}, requested, words))

    def test_question_does_not_delegate_a_new_job(self):
        for phrase in (
            "介绍一下你能提供的服务。",
            "你可以分析客户回访表吗？",
            "请用三句话介绍一下你的主要用途。",
            "我上一份清单弄好了吗？",
            "我只想了解上次用了哪些工具。",
            "刚才为什么要把手机号码遮住？",
            "这轮只做说明，请勿生成文件。",
            "本次只看结果，不用再做。",
            "先等一下，现在先不要改动任何文件。",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(authorization.query_only(phrase))
        for action in (
            "使用刚才的原件重新生成。",
            "你能帮我生成一份文件吗？",
            "请再生成一份外发版。",
            "请按默认规则给 F1 重做。",
            "只统计号码，先不要生成副本。",
        ):
            self.assertFalse(authorization.query_only(action), action)

    def test_full_set_and_partial_delivery_phrases(self):
        for phrase in (
            "处理三份附件，三份均核验通过后再打包。",
            "凑齐三份才打包。",
            "先分别生成外发版，三份都成功后再打包。",
            "只要有一份没通过就别打包。",
            "核验通过后一起打包，缺一不可。",
            "全部核验通过后，才能生成压缩包。",
            "打包前请确认每份均已放行。",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(batch_goal.requires_all(phrase))
        for phrase in (
            "不用等全部通过，先打包已完成的附件。",
            "只打包成功项。",
            "能先完成的先交付。",
            "所有文件都处理，不要打包。",
        ):
            self.assertFalse(batch_goal.requires_all(phrase), phrase)

    def test_bundle_cannot_silently_shrink(self):
        jobs = ["one", "two"]
        steps = [{"job": job, "action": "process"} for job in jobs]
        with self.assertRaisesRegex(InputError, "整批 3 份"):
            batch_goal.bind("凑齐三份再打包", "turn", steps, jobs)
        batch_goal.bind("按默认规则生成", "turn", steps, jobs, required=True)
        self.assertEqual(steps[1]["bundle_goal"]["jobs"], jobs)
        with self.assertRaises(InputError):
            batch_goal.bind(
                "处理，全部通过再打包", "turn", [{"job": "one", "action": "process"}], jobs
            )


class ContactLayout(unittest.TestCase):
    def test_labels_and_continuations(self):
        for source, expected in (
            ("联系人名单：演示甲 / 演示乙", "联系人名单：*** / ***"),
            ("收件人：齐样（主）、陆演（代收）", "收件人：***（主）、***（代收）"),
            ("负责人：苏演，客服部", "负责人：***，客服部"),
            ("收货地址：演示市，模拟区，测试街 66 号，前台签收", "收货地址：***，前台签收"),
            (
                "送达地址：演示市试验路88号，3幢202室；工单号：13900001111",
                "送达地址：***；工单号：13900001111",
            ),
            ("Full Name: Example Alpha / Example Beta", "Full Name: *** / ***"),
        ):
            with self.subTest(source=source):
                hits = TextDetector().prose(source)
                self.assertEqual(edit_value(source, hits, DEFAULT), expected)
                self.assertFalse(residual_name_list(expected))

    def test_independent_review_of_rendered_lists(self):
        for output in (
            "联系人名单：*** / 合成乙",
            "姓名：***（主）、合成乙（备）",
            "Full name: *** / Example Beta",
        ):
            self.assertTrue(residual_name_list(output), output)
        for output in ("联系人：***，销售部", "联系人：***，售后组", "联系人：***，已核实"):
            self.assertFalse(residual_name_list(output), output)


class VisualDelivery(unittest.TestCase):
    def test_ocr_uses_neighboring_key_without_turning_the_date_into_a_phone(self):
        polygons = [
            [(0, 0), (56, 0), (56, 17), (0, 17)],
            [(118, 0), (242, 0), (242, 17), (118, 17)],
        ]
        for value in ("12000000601", "1000000601"):
            regions = text_regions(polygons, ["手机号：", value], ["手机号"])
            self.assertEqual(len(regions), 1)
            self.assertGreater(regions[0][0], 56)
            self.assertEqual(regions[0][-1], "敏感文字|手机号")
        for key, value in (
            ("手机号：", "2026-12-12"),
            ("工单号：", "13900001111"),
            ("证件号：", "l"),
            ("手机号：", "服务日期2026-12-12"),
        ):
            self.assertFalse(text_regions(polygons, [key, value]), (key, value))
        self.assertIn("手机号", text_types("手机号：12000000601"))

    def test_skipped_target_does_not_get_credit_for_a_different_hit(self):
        for request in (
            "只遮挡图片的手机号和邮箱，请生成副本。",
            "请按知识库生成副本，确保手机号和邮箱全部遮挡。",
            "请遮住邮箱、手机号",
        ):
            report = {"passed": True, "categories": {"邮箱": 1, "手动选区": 1}}
            masking_scope.confirm_visual_targets(report, request)
            self.assertFalse(report["passed"], request)
            self.assertEqual(report["missing_targets"], ["手机号"])
            self.assertIn("手机号", report["reason"])

    def test_optional_and_preserved_targets_do_not_become_required(self):
        for text in (
            "请按默认规则生成图片",
            "只遮挡邮箱，保留手机号",
            "只遮挡邮箱，如有手机号也遮挡",
            "如果有手机号请遮挡",
        ):
            report = {"passed": True, "categories": {"邮箱": 1}}
            masking_scope.confirm_visual_targets(report, text)
            self.assertTrue(report["passed"], text)
