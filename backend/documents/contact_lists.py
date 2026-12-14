"""Bounded name-list parsing and independent checks of rendered contact and address lines."""

import re

from backend.documents.field_rules import kind_of, normalized

NO_NAME = re.compile(
    r"字段|规则|脱敏|保留|遮|隐去|隐藏|替换|处理|检查|执行|识别|统计|确认|"
    r"是否|怎么|如何|需要|多少|哪些|什么|示例文件|原样|不变|打码|显示|"
    r"请|核验|全部|遮挡|导出|仅|必须|为空|未知|客户清单|无记录|限制|数量|选填|必填|"
    r"手机号|手机|邮件|邮箱|电话|住址|地址|证件|车牌|工单|名单|列表|清单|一列|列名|显示|"
    r"信息|联系方式|隐私|说明|那列|设置|数据|资料|格式|列的|范围|全掩|全挡|有几|不变|^以及|"
    r"知识库|允许|匿名|查看|依旧|还是|以前|原来|用星|星号|列出|原值|换成|原文|照旧|"
    r"能否|使用|可见|修改|导入|跟随|不改|清除|应该|保护|匹配|删除|应用|示范|默认|该怎么|提取"
)
NAME_BREAK = re.compile(
    r"前台|回访|来访|联系|登记|记录|备注|日期|时间|部门|单位|公司|岗位|职位|订单|"
    r"服务|正常|业务|客户|项目|无须|无需|负责|申请|收货|签收|今天|明天|昨天|"
    r"稍后|后续|其他|待办|完成|安排|跟进|经办|地址|座机|固话|分机|传真|号码|"
    r"谢谢|来电|接听|现场|上午|下午|晚上|本次|明早|^已|^未|^待|^请|^共|^可|^不|^如|^并|^按|^需|"
    r"会员|预约|到店|急件|暂缺|收件|通知|回电|暂无|待定|同意|拒绝|"
    r"(?:部|组|处室|中心|门店|分店|团队|办公室|分局|专员|经理|主管|工作室|分行)$|"
    r"^(?:上海|北京|广州|深圳|重庆|天津|杭州|成都|武汉|西安|南京|苏州|香港|澳门)$"
)
LATIN = r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’-]{0,29}(?:[ .-][A-Za-zÀ-ÖØ-öø-ÿ'’-]{1,30}){1,3}"
CJK = r"[\u3400-\u9fff·•\u200b-\u200f\u2060\ufeff]{2,24}?"
ROLE_NOTE = r"[ \t　]*[（(](?:主|备|主联|备用|主要|次要|主联系人|备选|代收|家属|同事|本人|紧急|代签|首选|助理|监护人|代理人|签收|先生|女士|primary|backup|alternate)[）)]"
DIVIDER = r"(?:[、,，/／;；&＆]|和|及|以及|\r?\n)"
END = r"(?=$|[\s,，;；。|、/／&＆（()）【】]|和|及|以及|等人)"
# A role note is kept between masked spans. Never interpret its words as another name.
NAME_NEXT = re.compile(
    rf"(?:{ROLE_NOTE})?[ \t　]*{DIVIDER}[ \t　]*(?P<name>{CJK}|{LATIN}){END}", re.I
)
ROLE_AT_END = re.compile(ROLE_NOTE + r"$", re.I)


def list_item(name):
    if re.fullmatch(LATIN, name):
        words = name.split()
        return all(w[:1].isupper() for w in words) and not re.search(
            r"\b(?:Team|Sales|Support|Office|Department|Group|Marketing|Service|Manager|Ltd|Inc|Company|Customer|Phone|Email|Address|Mobile)\b",
            name,
            re.I,
        )
    return (
        2 <= len(name) <= (12 if "·" in name or "•" in name else 4)
        and kind_of(name) == "unknown"
        and not NO_NAME.search(name)
        and not NAME_BREAK.search(name)
    )


def following_names(text, pos, limit):
    """Accept a sequence only until a different field, role, status or department starts."""
    while match := NAME_NEXT.match(text, pos, limit):
        if not list_item(normalized(match["name"])):
            break
        yield match.span("name")
        pos = match.end()


# Start again from the rendered file. No recognition spans or source values are required.
REVIEW_LABEL = re.compile(
    r"(?:姓名|联系人(?:名单|列表)?|名字|收件人|收货人|经办人|申请人|持卡人|负责人|参会人(?:员|名单)?|"
    r"(?i:\b(?:name|contact[ _]name|full[ _]name|real_name|customer_name|employee_name|passenger_name)))"
    r"[ \t]*(?:\((?:必填|选填)\)[ \t]*)?(?:[:=为是叫][ \t]*)?"
)
REVIEW_VALUE = re.compile(rf"(?:\*{{2,}}|〔[^〕\r\n]{{1,80}}〕|{CJK}|{LATIN}){END}")
REVIEW_DELIMITER = re.compile(rf"(?:{ROLE_NOTE})?[ \t]*{DIVIDER}[ \t]*", re.I)


def reviewed_groups(text):
    for label in REVIEW_LABEL.finditer(text):
        group = []
        pos = label.end()
        while match := REVIEW_VALUE.match(text, pos):
            if not match[0].startswith(("*", "〔")) and not list_item(match[0]):
                break
            group.append(match)
            divider = REVIEW_DELIMITER.match(text, match.end())
            if not divider:
                break
            pos = divider.end()
        if len(group) > 1:
            yield group


def residual_name_list(candidate, field=None):
    if not isinstance(candidate, str) or not re.search(r"[、,，/／;；&＆和及\n]", candidate):
        return False
    if field and kind_of(field) == "name":
        candidate = "姓名：" + candidate
    return any(
        not item[0].startswith(("*", "〔"))
        for group in reviewed_groups(normalized(candidate))
        for item in group
    )


# Continue an address across punctuation only when the next part also looks geographic.
ADDRESS_SUFFIX = re.compile(
    r"(?:(?:省|自治区|自治州|市|县|区|乡|镇|街道|街|村|路|弄|巷|大道|小区|大厦|楼|室|号|栋|座|幢|园区|单元|层|门|苑|里|园|组|院|厅)"
    r"(?:之?[A-Za-z\d-]{1,12})?|(?:[A-Za-z0-9]{1,6}[-#])?[0-9]{2,5}室?)$"
)
ADDRESS_PART = re.compile(
    r"[ \t]*[,，、][ \t]*(?P<body>[\u3400-\u9fffA-Za-z0-9# ·()（）/-]{1,80})(?=$|[,，、；;。| \t\r\n])"
)
STOP_ADDRESS = re.compile(
    r"电话|邮箱|手机|工单|车牌|注意|部门|预约|收件|收货|提醒|联系|请|备注|公司|订单|客户|发货|回访|日期|时间|配送|寄出|^已|^未|^待"
)


def address_end(text, start, stop):
    pos = start
    for _ in range(8):
        next_part = ADDRESS_PART.match(text, pos, stop)
        if not next_part:
            break
        value = normalized(next_part["body"]).rstrip()
        if STOP_ADDRESS.search(value) or not ADDRESS_SUFFIX.search(value):
            break
        pos = next_part.start("body") + len(next_part["body"].rstrip())
    return pos
