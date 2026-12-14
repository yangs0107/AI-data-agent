import io
import tempfile
import unittest

from backend.agent.intent_parser import CUE, delivery_name, disclosure_safe, paste
from backend.documents.field_rules import DEFAULT, InputError
from backend.documents.text_detection import RecognizedDocument, spans
from backend.delivery.masking_service import create_job
from backend.workspace.job_store import Store


class FieldRecognition(unittest.TestCase):
    def test_inline_identifiers_are_removed_before_dispatch(self):
        text = "请处理 13800000001，邮箱 alice@example.test，车牌沪A12345，联系地址：示范路1号。"
        safe = disclosure_safe(text)
        self.assertEqual(
            safe, "请处理 〈手机号〉，邮箱 〈邮箱〉，车牌〈车牌号〉，联系地址：〈详细地址〉。"
        )
        self.assertEqual(disclosure_safe(safe), safe)
        self.assertNotIn("13800000001", paste(text)[0])
        self.assertNotIn("13800000001", delivery_name("测试13800000001.docx", ".docx", 3))
        self.assertEqual(
            disclosure_safe("姓名：全部遮挡，邮箱：只保留域名"), "姓名：全部遮挡，邮箱：只保留域名"
        )

    def test_paste_preserves_leading_unknown_rows_and_original_newlines(self):
        raw = "备注=样例\r\n姓名=测试甲\r\n电话=13800000001"
        question, file = paste(raw)
        self.assertEqual((question, file[1]), (CUE, raw))
        self.assertEqual(paste("姓名=测试人"), (CUE, ("粘贴的清单.txt", "姓名=测试人")))
        self.assertEqual(paste("ｌｉｎ＠ｅｘａｍｐｌｅ．ｔｅｓｔ")[0], CUE)
        self.assertIsNone(paste("坐席姓名：全部遮挡，手机号：保留前三后四")[1])

    def test_folding_preserves_original_offsets_and_protected_identifiers(self):
        text = "提示：\u200b１３８－００００－０００１ 与 139\u20600000\u200b1111；工单号 13900001111。"
        hits = spans(text)
        self.assertEqual(
            [text[p.start : p.end] for p in hits],
            ["１３８－００００－０００１", "139\u20600000\u200b1111", "13900001111"],
        )
        doc = RecognizedDocument(text.encode(), "txt")
        out = doc.make(DEFAULT)
        self.assertTrue(doc.verify(out, DEFAULT)["passed"])
        self.assertIn("138-****-0001 与 139****1111；工单号 13900001111。", out.decode())

    def test_financial_and_vehicle_data(self):
        text = "银行卡 4111 1111 1111 1111，VIN LSVAB123456789012；座机 021-55550000。"
        doc = RecognizedDocument(text.encode(), "txt")
        self.assertEqual(doc.fields(), {"银行卡号": 1, "车架号": 1, "座机号": 1})
        out = doc.make(DEFAULT)
        self.assertTrue(doc.verify(out, DEFAULT)["passed"])
        self.assertEqual(out.decode(), "银行卡 ***************1111，VIN ***；座机 ***。")
        self.assertEqual(spans("商品编码 4111111111111112"), [])
        self.assertEqual(len(spans("工单号 4111111111111111")), 1)
        self.assertEqual(spans("工单号 4111111111111111")[0].field, "工单号")

    def test_single_labeled_field_may_be_followed_by_work_order(self):
        raw = "手机号码：13800000001，参考工单13900001111"
        doc = RecognizedDocument(raw.encode(), "txt")
        self.assertEqual(doc.make(DEFAULT).decode(), "手机号码：138****0001，参考工单13900001111")
        self.assertFalse(doc.verify(raw.encode(), DEFAULT)["passed"])

    def test_disabled_rule_is_not_recreated_after_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            rules = DEFAULT.copy()
            rules.pop("bank")
            store.save_policy("standard", "测试", rules, 1)
            store = Store(folder)
            jid = create_job(
                store, "test.txt", io.BytesIO("银行卡号=4111111111111111".encode()), "standard"
            )
            snapshot = store.get(jid)["policy"]
            self.assertNotIn("bank", snapshot["rules"])
            doc = RecognizedDocument("银行卡号=4111111111111111".encode(), "txt")
            with self.assertRaises(InputError):
                doc.make(snapshot["rules"])

    def test_contextual_consent_words_stay_instructions(self):
        examples = [
            "姓名还是按知识库。",
            "联系人允许匿名查看。",
            "请检查工作区里有多少姓名字段。",
            "姓名用星号代替，工单号保留。",
            "请把客户姓名和手机号全部遮挡。",
            "联系人信息要脱敏，地址暂时不要改。",
            "姓名照旧",
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(paste(text), (text, None))
                self.assertEqual(disclosure_safe(text), text)

    def test_irregular_formats_are_removed_before_model_contact_and_do_not_modify_neighboring_text(
        self,
    ):
        for source, raw, kind in (
            ("客户姓名 测试甲，手机 13800000001", "测试甲", "姓名"),
            ("用户信息：客户姓名：测试甲；邮箱 qa@example.test", "测试甲", "姓名"),
            ("请检查这行的姓名和地址：合成甲 样例路8号", "合成甲", "详细地址"),
            ("回访电话 008613800000001", "008613800000001", "手机号"),
            ("请核对沪 A·12345 车", "沪 A·12345", "车牌号"),
            ("联系电话 021 5555 0000 转 168", "021 5555 0000 转 168", "座机号"),
            ("联系地址在上海市测试路12号，请联系 13800000001", "测试路", "详细地址"),
            ("客户证件 110101 19900101 001X", "110101", "证件号"),
        ):
            with self.subTest(source=source):
                safe = disclosure_safe(source)
                self.assertNotIn(raw, safe)
                self.assertIn("〈" + kind + "〉", safe)
                self.assertEqual(disclosure_safe(safe), safe)
                self.assertNotIn(raw, paste(source)[0])
