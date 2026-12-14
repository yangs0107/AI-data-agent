"""Shared limits for parsing, routing and presenting an intake request."""

MAX_ATTACHMENTS = 6
MAX_MESSAGE = 64000
MAX_INSTRUCTIONS = 4000


def description():
    return (
        f"每轮最多接收 {MAX_ATTACHMENTS} 份资料，上传的附件、选中的已有文件、示例和粘贴的文本块合并计数。"
        f"单条消息最多 {MAX_MESSAGE:,} 字符，其中处理要求最多 {MAX_INSTRUCTIONS:,} 字。"
        "超过附件上限请分批发送。"
    )
