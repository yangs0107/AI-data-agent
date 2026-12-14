"""Local intent checks over the current instruction, after separating any pasted files.

Only positive matches constrain the host. A negative match never authorizes a write.
"""

import re
from backend.extensions import catalog as extension_catalog

# A quoted file or template name should not count as a verb or a cancellation.
_LITERAL = re.compile(r'“[^”\n]*”|‘[^’\n]*’|「[^」\n]*」|"[^"\n]*"')
_SPLIT = re.compile(r"[，,。；;\n？?！!]+")
_READ = re.compile(
    r"(?:只|仅)(?:做|需(?:要)?|想|进行|帮我)?(?:查看|看一看|看下|看|检查|分析|扫描|识别|检测|核查|"
    r"查一下|查一查|查清楚?|查|统计|计数|盘点|报告|询问|问|回答)"
)
_WRITE_VERB = (
    r"(?:生成|交付|制作|执行|运行|修改|改动|处理|导出|重做|下载|另存|取回|重发|发给|打包|"
    r"脱敏|打码|遮挡|遮住|补遮|加遮|全遮|全挡|送审)"
)
_NO_WRITE = re.compile(
    r"(?:不要|不用|不必|无需|不需要|不想|不打算|不要求|(?<![分识区类特鉴个])别|禁止|暂缓|"
    r"暂时不|暂不|先不|不允许|请勿|勿|不得|不能|不)"
    r"\s*(?:再|重新|直接|实际|自动|给我|进行|真的|马上|立刻|继续)?\s*"
    r"(?:对(?:原件|原文件|文件|文档|附件|资料))?(?:(?:做|进行)(?:任何)?)?"
    rf"{_WRITE_VERB}(?:\s*(?:或者|或|、)\s*{_WRITE_VERB})*"
    r"(?:\s*(?:任何|新的?|可供?下载的?|外发的?|已)){0,4}"
    r"(?:\s*(?:脱敏|打码|遮挡|处理)(?:后|过)?的?)?"
)
# A question about what *would* be masked is not itself a request to mask.
_ABOUT_ACTION = re.compile(
    rf"(?:能不能|可不可以|是否(?:还)?(?:能|可以|需要|要)?|(?:哪些|什么)(?:字段|内容|位置|信息)(?:需要|要|应))"
    rf"\s*{_WRITE_VERB}|(?:需要|要)(?:脱敏|遮挡|打码)的(?:字段|内容|位置|信息)|"
    rf"{_WRITE_VERB}(?:文件|副本|外发版)?(?:的事)?(?:以后|之后|稍后)再说"
)
_ACTION = re.compile(
    r"(?:生成|导出|下载|取回)(?!检查报告)|交付|制作|执行|修改|重做|另存|打包|重发|遮挡|遮住|打码|马赛克|只遮(?!挡|住)|仅遮(?!挡|住)|发给|补遮|加遮|送审|"
    r"继续(?!检查|统计|扫描)|重试|续做|按意见|确认提交|全遮|全挡|沿用.{0,6}规则|恢复默认|替换为|替换成|换成代号|"
    r"(?<!待)处理(?!过|前|结果|方式|规则|范围|情况|记录|要求|状态|进度)|"
    r"脱敏(?!规则|要求|方案|结果|报告|效果|平台|情况|范围|助手|方法|前|后|工作)"
)


def _positive_action(text):
    remaining = _READ.sub("", _NO_WRITE.sub("", text))
    return bool(_ACTION.search(_ABOUT_ACTION.sub("", remaining)))


def only_inspection(text):
    """Lock explicit read-only requests while preserving mixed and conditional actions."""
    text = _LITERAL.sub("", text)
    if _positive_action(text):
        return False
    return bool(_READ.search(text) or _NO_WRITE.search(text) or requires_inspection(text))


_PREVIOUS = r"(?:刚才|前面|之前|此前|上(?:一)?(?:个|条|轮|次)|原来|先前|等待上传|待处理|未完成|待执行|待补充)"
_ORDER = rf"(?:{_PREVIOUS}(?:的)?)?(?:脱敏|处理|生成)?(?:任务|委托|请求|要求|指令|操作|计划|安排)"
_CANCEL = re.compile(
    rf"^(?:请|帮我|先|现在|我想|我决定){{0,3}}(?:(?:撤销|取消|作废|放弃|清除|忽略)(?:掉)?{_ORDER}"
    rf"|(?:把|将)?{_ORDER}(?:先|都|全部)?(?:撤销|取消|作废|放弃|算了|不要了|不做了))"
    r"(?:掉|吧|了)?$"
)


def cancel_pending(text):
    """Distinguish an explicit cancellation from a question or a release withdrawal."""
    text = _LITERAL.sub("", text)
    return any(
        _CANCEL.fullmatch(re.sub(r"\s+", "", part)) for part in re.split("[，,。；;！!\n]", text)
    )


_CAPABILITY = re.compile(
    r"(?:你|助手|平台|工作台|系统)?(?:都|具体|还)?(?:可以|能|会|能够|可)(?:帮我|帮忙)?"
    r"(?:做|处理|支持|完成|干|帮上)?(?:什么|哪些|哪几种|啥|哪类)|"
    r"你(?:能|可以)做的.{0,10}(?:工作|事情|任务)|"
    r"(?:你|助手|平台|工作台|系统|你的|本产品)(?:有|都有哪些|的)?(?:什么|哪些)?(?:功能|能力|本事)|"
    r"(?:可|能)?支持(?:哪些|什么|哪几种|哪类)|(?:能处理|支持)的文件类型|"
    r"(?:你|平台|工作台|系统)(?:是否支持|支持.{1,12}吗)|"
    r"(?:你|平台|系统)?(?:可以|能|能否|能不能|是否能|是否可以|会|支持)(?:帮我|帮忙)?(?:处理|识别|脱敏|检查)?\s*"
    r"(?:图片|视频|文档|表格|文件|手机号|邮箱|PDF|Excel|Word)\s*(?:吗|么|嘛|$)",
    re.I,
)
_QUERY = re.compile(
    r"(?:如何|怎么|能否|可不可以|怎样|为什么|是否|哪些|多少|几份|几个|什么|能不能|吗|么|呢|[?？])"
    r"|(?:查一下|查查|查一查|查询|只查|告诉我|介绍|统计|看看|列出|查看|有无|有没有|数量|总数)"
)
_STATUS = re.compile(
    r"工作区|文件库|项目.{0,15}哪些字段|待(?:人工)?复核|需要人工复核|未复核|待审|复核队列|待处理|是否放行|进度|状态|审批|撤回|规则|知识库|"
    r"设置|配置|自检结果|检查报告|处理结果|操作记录|用量|工作原理|上(?:一)?(?:个|轮|次)任务|"
    r"(?:[FfDd]\d+|文件|副本).{0,15}(?:下载|外发|放行)|(?:如何|怎么|怎样)(?:取消|撤销|撤回|处理|修改|使用|生成|脱敏)|"
    r"(?:交付|脱敏|生成|处理)(?:完了|完成|好|完|了吗|成功)"
)
_HISTORY = re.compile(r"历史|上(?:一)?(?:次|轮)|之前|刚才|刚刚|已保存|已有|原检查|[IiDd]\d+")
_MEASURE = re.compile(
    r"检查(?!报告|结果|记录|方法|流程|规则)|扫描(?!页)|识别|检测|核查|统计|计数|盘点|查重|实测|"
    r"(?:含有|包含|命中|检出|敏感信息).{0,15}(?:数量|多少|几项|几个|[?？])|"
    r"(?:多少|哪些|几项|几条)敏感信息|"
    r"(?:多少|有几(?:条|个|项|处|帧)|哪些).{0,12}(?:手机号|电话|邮箱|字段|号码|姓名|车牌|车标|地址|证件)|"
    r"(?:手机号|电话|邮箱|字段|号码|姓名|车牌|车标|地址|证件).{0,12}(?:多少|几条|几个|有哪些|在哪|数量|次数)"
)


def _question_only(text, pattern):
    """Do not turn a second clause with an explicit action into part of a question."""
    found = False
    for part in _SPLIT.split(_LITERAL.sub("", text)):
        if pattern.search(part):
            found = True
            if re.search(
                r"(?:并且|并|然后|接着|再帮我|接下来|同时|顺便).{0,8}" + _WRITE_VERB, part
            ):
                return False
        elif _positive_action(part):
            return False
    return found


_LIMIT = re.compile(
    r"(?:一次|每次|一轮|每轮|同时|单次|一条消息|单轮|每条消息|最多|上限|限制).{0,18}"
    r"(?:几(?:份|个)|多少|上限|限制|最多|\d+\s*[个份]).{0,10}(?:附件|文件|资料|文档|材料)|"
    r"(?:附件|文件|资料|文档|材料).{0,18}(?:数量上限|数量限制|最多|上限|一次.{0,8}(?:多少|几))|"
    r"(?:最多|能|可以).{0,8}(?:多少|几[个份]).{0,8}(?:附件|文件|文档)"
)
_ADVICE = re.compile(
    r"(?:介绍|解释|说明|了解|讲讲|说说|咨询|请教).{0,20}(?:工作|用途|能力|支持|功能|服务|做什么|原理|做法|流程)|"
    r"(?:你|平台|助手|系统)(?:是|都)?(?:怎么|怎样|如何)(?:工作|运行|处理)|"
    r"(?:你|平台|助手|系统)(?:能|可以|会|支持|能不能|能否|是否可以)(?!帮我|帮忙|给我|现在|直接).{1,30}(?:吗|么|嘛|不|[?？])\s*$"
)
_DISCUSS = re.compile(
    r"(?:刚才|上次|此前|之前|刚刚|前面|上(?:一)?(?:份|次|轮|版)|[FD]\d+).{0,28}"
    r"(?:使用|用过|用了|怎么|怎样|如何|为什么|什么|谁|哪些工具|哪个|好了吗|完成了吗|了没|放行|进度|发生了|做了)|"
    r"(?:刚才|上次|此前|之前|刚刚|前面|上一版).{0,6}(?:是|你|助手)?(?:谁|怎么|为什么)|"
    r"(?:解释|复述|介绍|说明|回顾|总结|想了解).{0,26}(?:之前|刚才|上次|上一版|过程|工具|理由|原因|步骤)|"
    r"(?:这轮|这次|本次|本轮|我)?(?:只|仅)(?:做|想|需|想要)?(?:解释|说明|咨询|了解|看结果|讨论|分析原因)|"
    r"(?:请勿|不用|不必|不要|先不|暂不|禁止).{0,8}(?:动手|再做|改动|修改|实际操作|执行|生成|处理|重做|出文件)|"
    r"(?:先等一下|等我确认|还没确认|先暂停|先停一下|先别动|先不要动)"
)
_INQUIRE = re.compile(
    r"(?:为什么|怎样|如何|怎么|什么原因|谁|哪一步|哪些工具|完成了吗|好了吗|了没|做了什么|是否|了解|解释|说明|回顾|总结|流程|操作过程)"
)


def limit_question(text):
    return bool(
        _LIMIT.search(text)
        and re.search(r"上限|限制|多少|几份|几个|[？?]|吗|能否|最多", text)
        and not re.search(
            r"(?:请|帮我|给我|直接).{0,12}(?:处理|生成|打包|检查|遮挡).{0,5}\d+份", text
        )
    )


def discussion_only(text):
    """Separate a request to explain previous work from a new assignment."""
    text = _LITERAL.sub("", text)
    if (
        (_MEASURE.search(text) or _READ.search(text))
        and not _INQUIRE.search(text)
        and not re.search(r"只看结果|仅看结果|只做说明|只听解释", text)
    ):
        return False
    found = False
    for clause in _SPLIT.split(text):
        clause = clause.strip()
        if not clause:
            continue
        if _DISCUSS.search(clause) and (
            _INQUIRE.search(clause)
            or _NO_WRITE.search(clause)
            or re.search(r"再做|暂停|先等|先别动|先不要动|只看结果|确认|动手|实际操作", clause)
        ):
            if re.search(
                r"(?:并且|并|然后|接着|再帮我|接下来|同时|顺便).{0,8}" + _WRITE_VERB, clause
            ):
                return False
            found = True
        elif _positive_action(clause):
            return False
    return found


def capability_question(text):
    if limit_question(text):
        return not any(
            _positive_action(part) and not _LIMIT.search(part) for part in _SPLIT.split(text)
        )
    return _question_only(text, _CAPABILITY) or _question_only(text, _ADVICE)


def query_only(text):
    """Pure capability, progress, rule or prior-result questions."""
    if extension_catalog.question(text) or capability_question(text) or discussion_only(text):
        return True
    if re.search(
        r"(?:能否|可以|请|能不能)(?:帮我|帮忙|给我|直接)(?:生成|取回|下载|打包|重做|修改)", text
    ):
        return False
    if not _QUERY.search(text) or re.search(
        r"(?:重新|再次|实际)(?:检查|扫描|检测|测量)|(?:检查|扫描|检测|统计)(?:一下)?(?:本次|这份|这个|附件|文件|表格|文档|图像|视频|[Ff]\d+)",
        text,
    ):
        return False
    # Keep explicit requests to generate a file or retrieve an existing version executable.
    if _positive_action(text) and not re.search(
        r"如何|怎么|为什么|是否|能否|能不能|(?:可以|可|能)下载吗|处理完|处理好|生成了吗|生成进度|需要人工复核|哪些字段必须全遮",
        text,
    ):
        return False
    return _question_only(text, _STATUS)


def requires_inspection(text):
    """A fresh measurement needs tool evidence. History and workspace answers do not."""
    if query_only(text) or _positive_action(text):
        return False
    if _HISTORY.search(text) and not re.search(
        r"(?<!不要)(?<!不用)(?<!无需)(?:重新|再次|实际|全新)(?:检查|扫描|检测|测量)", text
    ):
        return False
    if re.search(
        r"(?:只|仅)?(?:查|检查|查询|核对)(?:一下)?(?:文件|附件|当前|项目)?(?:的)?规则", text
    ):
        return False
    return bool(
        _MEASURE.search(text)
        or re.search(r"(?:有没有|有无|是否有).{0,5}车标|车标.{0,5}(?:有几|几处|有吗)", text)
    )
