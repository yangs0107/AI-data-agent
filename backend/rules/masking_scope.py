"""Validate a model's proposed geometry against the user's own words, independently of intent routing."""

import re

from backend.documents.field_rules import LOOKUP, OPTIONS, InputError, kind_of, normalized

NUMBER = r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)"
RANGE = re.compile(
    rf"第?\s*({NUMBER})\s*(?:秒钟?|s)?\s*(?:至|到|[-~～—–])\s*第?\s*({NUMBER})\s*(?:秒钟?|s)", re.I
)
REGIONS = {
    "upper": ("上半", "上部", "上方", "顶部"),
    "lower": ("下半", "下部", "下方", "底部"),
    "left": ("左半", "左侧", "左边", "左方"),
    "right": ("右半", "右侧", "右边", "右方"),
    "top_left": ("左上",),
    "top_right": ("右上",),
    "bottom_left": ("左下",),
    "bottom_right": ("右下",),
}
FULL = re.compile(
    r"(?:整[个幅张]?(?:画面|图片|图像)|全屏)(?:都|完全|全部|整体|直接|给我|用黑色)*\s*(?:遮住|遮挡|遮掉|涂黑|盖黑|打码)"
    r"|(?:遮住|遮挡|涂黑|盖黑|打码)\s*(?:整个画面|整幅画面|整张图片|全屏)(?:[。！？,，、；\s]|$)"
)


def seconds(value):
    try:
        return float(value)
    except ValueError:
        pass
    nums = dict(zip("零一二三四五六七八九", range(10))) | {"两": 2}
    total = part = 0
    for ch in value:
        if ch in ("百", "十"):
            total += (part or 1) * (100 if ch == "百" else 10)
            part = 0
        else:
            part = nums[ch]
    return float(total + part)


TREATMENTS = {
    "pseudonym": r"一致(?:的)?(?:代号|代称|编码|标识|编号|替换)|相同(?:的)?(?:代号|编码|标识|编号)|同一(?:个)?(?:代号|编码|标识|编号)|稳定(?:的)?(?:代号|编码|标识)|(?:换|替换|改|映射|转)[成为作]?(?:同一个|相同的|一致的)?代号|同号同码|假名化|伪名化",
    "redact": (
        r"(?:全部|完全|全都|全|整体|都|彻底)(?:要|用星号|用\*+|给我)?"
        r"(?:遮|挡|隐|打码|掩|抹|替换)|(?:遮住|隐藏|打码)(?:整个|全部)|完全移除"
        r"|(?:用|改为|替换成|替换为)\s*\*{3,}"
    ),
    "email_domain": r"域名|@后",
    "phone_edges": r"(?:前|首)[三3]|中间[四4]位",
    "last_four": r"(?:后|末)[四4]",
    "keep": r"保留原|保留工单|保留(?:即可|不变|一下|就行)?$|原样|不改|不变|不要遮|不用遮|不要脱敏|无需脱敏",
}


_ALIASES = re.compile("|".join(re.escape(x) for x in sorted(LOOKUP, key=len, reverse=True)))


def _specific_field(field, fields, words):
    """Prefer an explicitly named column to a shared type, e.g. 收件人手机 over 手机."""
    peers = {k.casefold() for k in fields if kind_of(k) == kind_of(field)}
    exact = {k for k in peers if k and k in words}
    if len(peers) > 1 and exact:
        precise = {k for k in exact if not any(k != other and k in other for other in exact)}
        if field.casefold() not in precise:
            return False
    mentioned = {LOOKUP[m.group()] for m in _ALIASES.finditer(words)}
    mentioned.update(
        k.casefold() for k in fields if kind_of(k) == "unknown" and k.casefold() in words
    )
    if not mentioned:
        return None
    return kind_of(field) in mentioned or field.casefold() in mentioned


def permits_rule(method, text, field=None, fields=()):
    """Check a proposed tool argument against the user's words, never the model's paraphrase."""
    pattern = TREATMENTS.get(method)
    if not pattern:
        return False
    for raw in re.split(r"[,。;!?\n]", normalized(text)):
        clause = raw.strip()
        named_keep = (
            method == "keep"
            and field
            and re.search(
                r"保留(?:此列|该列|" + re.escape(field) + r")(?:即可|不变|一下|就行)?$",
                clause,
                re.I,
            )
        )
        if not (named_keep or re.search(pattern, clause)):
            continue
        if (
            method == "redact"
            and re.search(TREATMENTS["pseudonym"], clause)
            and not re.search(r"遮挡|全遮|全隐", clause)
        ):
            continue
        if method == "last_four" and re.search(r"(?:前|首)[三3]|中间[四4]位", clause):
            continue
        if re.search(
            r"不(?:要|用|能|再|可|准|必|需(?:要)?)?(?:保留|留|使用)|(?:禁止|取消|无需|别)(?:再)?保留",
            clause,
        ):
            continue
        if method != "keep" and re.search(r"不要|不用|不能|禁止|无需|不必|别遮|取消", clause):
            continue
        if method == "keep" and re.search(
            r"只(?:保)?留|仅(?:保)?留|域名|[前首后末中间][三四34]|全(?:部)?遮", clause
        ):
            continue
        if field:
            named = _specific_field(field, fields, clause.casefold())
            if named is False:
                continue
            if (
                method == "keep"
                and named is None
                and len(fields) > 1
                and not re.search("全部|一律|所有|都|其余|其他", clause)
            ):
                continue
        return True
    return False


def explicit_field_choices(text, fields):
    """Pin clear, named treatments even if a proposed model plan omits an override."""
    choices = {}
    for clause in re.split(r"[,。;!?\n]", normalized(text)):
        if not clause or re.search("是否|能否|如果|可以吗|假设|示例说明|例如|询问|想了解", clause):
            continue
        if not any(re.search(p, clause) for p in TREATMENTS.values()):
            continue
        if not _ALIASES.search(clause.casefold()) and not any(k in clause for k in fields):
            continue
        for key in fields:
            if _specific_field(key, fields, clause.casefold()) is not True:
                continue
            allowed = [m for m in OPTIONS[kind_of(key)] if permits_rule(m, clause, key, fields)]
            if len(allowed) == 1:
                choices[key] = allowed[0]
    return choices


def restore_defaults(text):
    """A whole-document reset must be explicit; a single column must not reset its siblings."""
    for clause in re.split(r"[,。;!?\n]", normalized(text)):
        if re.search("不必|不要|不需要|不用|如何|是否|如果|能否", clause):
            continue
        if _ALIASES.search(clause.casefold()) and not re.search("全部字段|所有字段|整份", clause):
            continue
        if re.search(
            r"(?:恢复|重置|还原|改回)(?:到|为|成|全部字段|所有字段|整份|原来|的|知识库|本次|文件|所有|全部)*"
            r"(?:默认|标准外发|原始规则|知识库规则)"
            r"|(?:取消|清除|撤销)(?:先前|刚才|之前|本次|上次|上轮|上一轮|自定义|临时|全部|所有|额外|的|字段)*(?:规则|设置|调整|覆盖)"
            r"|(?:就按|改为按|改按|改用|遵循)(?:当前)?项目(?:的)?(?:要求|规则)",
            clause,
        ):
            return True
    return False


def positive_clauses(text):
    return [
        c
        for c in re.split(r"[，,。；;！？!?\n]|(?=但不要|不要遮|并保留)", text)
        if not re.search(r"不要|不用|禁止|别遮|不必|不能|无需|清除|取消|不允许|别把|别涂", c)
        and not re.search(
            r"^(?:请|并|要)?保留|(?:不改|不动|照旧|原样保留|保持原样|保留原样|保持不变|保留)$",
            c.strip(),
        )
    ]


def requested_times(text, duration):
    pairs = [(seconds(a), seconds(b)) for a, b in RANGE.findall(text)]
    for m in re.finditer(rf"((?<!当)前|最后|末尾|(?<!然)后)\s*({NUMBER})\s*秒", text):
        n = seconds(m[2])
        pairs.append((0.0, n) if m[1] == "前" else (max(0.0, duration - n), duration))
    return pairs


def plate_required(text):
    return any(
        "车牌" in clause
        and re.search(r"遮|打码|脱敏|抹去|涂黑|模糊|盖住", clause)
        and not re.search(r"如果|若有|如有|未必|可能|可选|保留|没有|不含|无车牌|不遮", clause)
        for clause in positive_clauses(text)
    )


def validate(text, area, start, end, duration):
    clauses = positive_clauses(text)
    if area == "full" and not any(FULL.search(c) for c in clauses):
        raise InputError(
            "全片检测只说明时长。整幅涂黑需要用户明确指定遮住整个画面；自动检测请选择 auto。"
        )
    if area in REGIONS and not any(term in c for c in clauses for term in REGIONS[area]):
        raise InputError("固定选区与用户指定的位置不匹配。")
    pairs = requested_times(text, duration)
    if start is None and end is None:
        if pairs:
            raise InputError("本次明确指定了时段，请按指定起止秒设置处理范围。")
        return {}
    lo = 0.0 if start is None else start
    hi = duration if end is None else end
    if not any(abs(a - lo) < 0.02 and abs(b - hi) < 0.02 for a, b in pairs):
        raise InputError(
            "用户未指定这个起止时间。处理整段请将两个秒数都设为 null，以文件的实际时间轴为准。"
        )
    return {"start": lo, "end": hi}


BOXES = {
    "full": (0, 0, 1, 1),
    "upper": (0, 0, 1, 0.5),
    "lower": (0, 0.5, 1, 0.5),
    "left": (0, 0, 0.5, 1),
    "right": (0.5, 0, 0.5, 1),
    "top_left": (0, 0, 0.5, 0.5),
    "top_right": (0.5, 0, 0.5, 0.5),
    "bottom_left": (0, 0.5, 0.5, 0.5),
    "bottom_right": (0.5, 0.5, 0.5, 0.5),
}
AUTO_TARGETS = re.compile(
    "自动检测|自动识别|全局检测|同时识别|车标|汽车标志|汽车标识|车辆品牌标志|汽车品牌标志|汽车 *logo|车辆 *logo|车身 *logo|car[ _-]?logo|人脸|脸部|面部|车牌|号牌|二维码|手机|邮箱|电子邮件|身份证|证件号|姓名|文字|敏感信息|OCR|车架|VIN|银行卡|地址|座机|固定电话|专有词",
    re.I,
)


def manual_only(text):
    """Restrict explicit local redactions to their chosen position unless more targets were requested."""
    return not any(
        AUTO_TARGETS.search(c) and not re.search("保留|不动|沿用原", c)
        for c in positive_clauses(text)
    )


VISUAL_LABELS = {
    "业务编码": ("业务编码", "内部编码", "内部编号", "员工编号"),
    "敏感文字": ("敏感文字", "文字信息", "所有文字", "文字", "ocr", "文本"),
    "人脸": ("人脸", "脸部", "面部"),
    "车牌": ("车牌", "号牌"),
    "车标": (
        "车标",
        "汽车标志",
        "汽车标识",
        "汽车品牌标志",
        "车辆品牌标志",
        "汽车logo",
        "汽车 logo",
        "车辆logo",
        "车辆 logo",
        "车身logo",
        "车身 logo",
        "car_logo",
        "car logo",
        "carlogo",
        "car-logo",
    ),
    "手机号": ("手机号", "手机号码", "手机", "移动电话"),
    "邮箱": ("邮箱", "电子邮件"),
    "证件号": ("身份证", "证件号"),
    "二维码": ("二维码", "qr码"),
    "姓名": ("姓名",),
    "详细地址": ("地址", "住址"),
    "座机号": ("座机", "固话", "固定电话"),
    "车架号": ("车架号", "vin"),
    "银行卡号": ("银行卡", "信用卡"),
    "专有词": ("专有词", "私有词", "专用词"),
}
MASK_ACTION = re.compile(
    r"遮|打码|脱敏|盖住|抹去|模糊|处理|隐去|隐藏|涂黑|识别|检测|检查|查找|扫描|统计|马赛克"
)
PRESERVE = re.compile(
    r"保留|不动|不变|不改|不打码|不处理|不遮|不需要|不必|别遮|不要|不用|跳过|禁止"
)


def targeted_positions(text):
    """An object inside an area is a detection constraint, not a request to black out the area."""
    for clause in positive_clauses(text):
        if not AUTO_TARGETS.search(clause):
            continue
        if re.search(r"整[块片]|全部涂黑|整块遮|全局检测|另外|同时对全", clause):
            continue
        if any(word in clause for variants in REGIONS.values() for word in variants):
            return True
    return False


def partial_item(text):
    return bool(
        re.search(
            r"(?:手机号|电话号码|手机号码|邮箱|人脸|车牌号码|车标|证件号)的(?:左|右|上|下)半", text
        )
    )


def mentions_logo(text):
    return any(word in text.lower() for word in VISUAL_LABELS["车标"])


def validate_subjects(text, *, document=False):
    """Never let a specific unsupported subject silently select the generic detectors."""
    lower = text.lower()
    if mentions_logo(lower):
        if document and "车标" not in target_constraints(text)[1]:
            raise InputError("车标定位仅支持图片和视频。请先将文档中的目标画面导出为图片。")
        if re.search(
            r"(?:宝马|大众|奔驰|比亚迪|奥迪|特斯拉|丰田|本田|bmw|指定品牌|哪个品牌|什么品牌).{0,6}(?:车标|logo)|车标.{0,8}(?:品牌|厂商)",
            lower,
        ):
            raise InputError("当前只能定位通用车标，不能按品牌筛选。请确认是否处理所有车标。")
    if document:
        return
    remaining = lower
    for name in sorted(VISUAL_LABELS["车标"], key=len, reverse=True):
        remaining = remaining.replace(name, "车标")
    remaining = re.sub(r"(?:车身|车窗|轮毂|后视镜)(?:上|中|内)?的?(?=车标)", "", remaining)
    for clause in re.split(r"[，,。；;！!？?\n]", remaining):
        if PRESERVE.search(clause):
            continue
        if re.search(
            r"logo|徽标|商标|水印|印章|纹身|车轮|轮毂|车窗|后视镜|行人全身|整辆车|车身|条形码|条码|签名|指纹|眼睛|眉毛",
            clause,
        ):
            raise InputError(
                "有指定目标缺少可用的自动识别工具。请明确类别或手动画出需要遮挡的区域。"
            )
        # Ignore the file reference when testing for an unsupported object.
        subject = re.sub(
            r"(?:这张|这段|这份|该)?(?:图片|照片|视频|图像|画面|图)(?:里|中|上)(?:的)?", "", clause
        )
        # Unknown objects in an exclusive instruction cannot fall back to default masking.
        if re.search(
            r"(?:只|仅|单独)(?:给|将|把|需|要|对|请|帮我)*.{0,16}(?:遮|打码|马赛克|模糊)", clause
        ):
            if (
                not any(w in subject for words in VISUAL_LABELS.values() for w in words)
                and not re.search(
                    r"区域|范围|选区|位置|角|上半|下半|左半|右半|左侧|右侧|顶部|底部|整幅|画面|全屏|整张|指定词|敏感|秒|分钟|[fFdD]\d|附件|文件|图片|视频",
                    subject,
                )
                and not mentions_logo(lower)
            ):
                raise InputError("无法确定只需遮挡的目标，请指定支持的类别或手动画框。")


def target_constraints(text):
    """Enforce literal ‘only’ and ‘preserve’ constraints after the Agent chooses its tools."""
    included, excluded = set(), set()
    only = False
    for clause in re.split(r"[,，;；。！？!?\n]|(?=但只|但仅|不要遮|只遮|仅遮|保留)", text.lower()):
        matches = {k for k, words in VISUAL_LABELS.items() if any(word in clause for word in words)}
        if not matches:
            continue
        if PRESERVE.search(clause) and not re.search("不要漏|不能漏|不允许漏", clause):
            excluded.update(matches)
        elif MASK_ACTION.search(clause) or ("车标" in matches and re.search("只|仅|单独", clause)):
            included.update(matches)
            only |= bool(re.search(r"只(?!读)|仅|单独|其余不动|其他不变", clause))
    return included if only else set(), excluded - included


_OPTIONAL_TARGET = re.compile(
    r"如果|若有|如有|如发现|如检测|若检测|未必|可能|可选|没有|不含|无须|不必|不存在|有的话|有就|能识别到|能检测到|有则"
)
_STRICT_MASK = re.compile(
    r"遮|打码|脱敏|隐去|抹去|模糊|马赛克|盖住|涂黑|隐藏|务必|确保|不能漏|不允许漏|不可漏|必须"
)
_EITHER = re.compile(r"或者|任选|任一|二选一")


def required_visual_targets(text):
    """Require concrete user-named subjects, without requiring every optional detector to fire."""
    required = set()
    if not text:
        return required
    for sentence in re.split(r"[。；;！？!?\n]", text.lower()):
        for part in re.split(
            r"[,，](?=(?:并|但|请|只|要|需|另外|尽量|如果|若|如有|有则|无须|不要|保留|不|别|其余|其他|遮|给|将|把|打码|对))|(?=并保留|但保留|但不要|不要遮)",
            sentence,
        ):
            if (
                _OPTIONAL_TARGET.search(part)
                or _EITHER.search(part)
                or (PRESERVE.search(part) and not re.search("不要漏|不能漏|不允许漏|不可漏", part))
            ):
                continue
            if not _STRICT_MASK.search(part):
                continue
            for label, words in VISUAL_LABELS.items():
                if label in ("敏感文字", "专有词"):
                    continue
                if label == "手机号":
                    matched = re.search(
                        r"手机(?:号码?|(?=[和及与、，,的]|$))|移动电话|电话号(?:码)?|联系电话|手机号码",
                        part,
                    )
                else:
                    matched = any(word in part for word in words)
                if matched:
                    required.add(label)
    if mentions_logo(text):
        only, keep = target_constraints(text)
        if (
            "车标" in only
            and "车标" not in keep
            and "处理" in text
            and not _OPTIONAL_TARGET.search(text)
        ):
            required.add("车标")
    return required


def confirm_visual_targets(report, text, *, require_plate=False):
    required = required_visual_targets(text)
    if require_plate:
        required.add("车牌")
    if not required:
        return
    confirmed = {k for k, n in report.get("categories", {}).items() if n}
    if report.get("plate_frames") or "车牌号" in confirmed:
        confirmed.add("车牌")
    missing = sorted(required - confirmed)
    report.update(required_targets=sorted(required), missing_targets=missing)
    if missing:
        message = (
            "当前范围未定位到委托中指定的"
            + "、".join(missing)
            + "。请确认画面位置或提供更清晰的原件。"
        )
        report.update(passed=False, reason=report.get("reason") or message)


def check_targets(text, config):
    requested, excluded = target_constraints(text)
    if not requested and not excluded:
        return
    from backend.media.ocr_detection import TARGETS

    active = set()
    if config.get("face"):
        active.add("人脸")
    if config.get("plates"):
        active.add("车牌")
    if config.get("car_logo"):
        active.add("车标")
    scanned = set(config.get("targets") or TARGETS) if config.get("ocr") else set()
    if "敏感文字" in excluded and scanned - {"二维码"}:
        raise InputError("本轮要求保留文字，请关闭文字检测。")
    if "敏感文字" in requested:
        if not scanned - {"二维码"}:
            raise InputError("本轮要求检测敏感文字，请选择文字检测类别。")
        requested.discard("敏感文字")
        requested.update(scanned - {"车牌号"})
        if "车牌号" in scanned and not config.get("plates"):
            requested.add("车牌")
    active.update(scanned)
    if "车牌号" in active:
        active.discard("车牌号")
        active.add("车牌")
    if excluded & active:
        raise InputError(
            "本次要求保留" + "、".join(sorted(excluded & active)) + "，请关闭对应检测。"
        )
    if requested and requested != active:
        raise InputError("本次只允许处理" + "、".join(sorted(requested)) + "，请逐项核对检测设置。")


def requested_areas(text, duration):
    """Read literal screen positions only after the model classified this as a visual operation."""
    clauses = [
        part
        for whole in positive_clauses(text)
        for part in re.split(r"以及|接着|然后|和|及(?=第)|再(?=第)", whole)
    ]
    result = []
    all_times = requested_times(text, duration)
    for clause in clauses:
        if re.search("保持原|原来.*保留|无需改|不动|保留$|不变$", clause):
            continue
        areas = [key for key, phrases in REGIONS.items() if any(p in clause for p in phrases)]
        areas.sort(
            key=lambda key: min(clause.index(term) for term in REGIONS[key] if term in clause)
        )
        if not areas:
            continue
        pairs = requested_times(clause, duration)
        if not pairs and len(all_times) == 1:
            pairs = all_times
        if len(areas) == len(pairs) > 1:
            result.extend((key, *pair) for key, pair in zip(areas, pairs))
            continue
        for key in areas:
            for span in pairs or [(0, None)]:
                result.append((key, *span))
    return result


def manual_region(area, window):
    x, y, w, h = BOXES[area]
    return dict(x=x, y=y, w=w, h=h, start=window.get("start", 0), end=window.get("end"))


def validate_positions(text, regions, duration, *, detection=False):
    expected = requested_areas(text, duration)
    if not expected or not (detection or manual_only(text)):
        return

    def same(region, spec):
        key, start, end = spec
        return (
            all(abs(region[k] - v) < 0.00001 for k, v in zip(("x", "y", "w", "h"), BOXES[key]))
            and abs(region["start"] - start) < 0.02
            and abs(
                (region["end"] if region["end"] is not None else duration)
                - (end if end is not None else duration)
            )
            < 0.02
        )

    if not all(any(same(r, request) for r in regions) for request in expected) or not all(
        any(same(r, request) for request in expected) for r in regions
    ):
        raise InputError(
            "选区与本次要求的位置或时段不一致。多个位置请用 set_mask_regions 一次提交全部选区。"
        )


def check_delivery(text, config, duration):
    """Check the actual settings even when the model skips set_visual_scope."""
    regions = config.get("regions", [])
    zones = config.get("search_zones", [])
    if partial_item(text):
        raise InputError("当前按完整识别框遮挡。只遮某一个目标的一部分时，请在文件工作区手动框选。")
    validate_subjects(text)
    check_targets(text, config)
    if targeted_positions(text):
        if not zones or regions:
            raise InputError("本轮要求在指定区域识别目标，请限定检测区域，不要整块遮挡。")
        validate_positions(text, zones, duration, detection=True)
        return
    if zones and not re.search("沿用|保持原|同上|和之前一样", text):
        raise InputError("本轮没有指定局部检测范围，请重新确定检测位置。")
    validate_positions(text, regions, duration)
    if (
        requested_areas(text, duration)
        and manual_only(text)
        and any(config.get(k) for k in ("face", "plates", "ocr", "car_logo"))
    ):
        raise InputError("本轮只要求遮挡指定位置，请关闭额外的自动检测。")
    if any(r["w"] >= 0.99 and r["h"] >= 0.99 for r in regions):
        if not any(FULL.search(c) for c in positive_clauses(text)):
            raise InputError("本轮未要求整幅涂黑，请重新设置画面范围。")
    if not requested_times(text, duration):
        return
    ranges = list(regions)
    if config["face"] or config["ocr"] or config.get("plates") or config.get("car_logo"):
        ranges.append(config.get("window") or {})
    for span in ranges:
        validate(text, "auto", span.get("start"), span.get("end"), duration)
