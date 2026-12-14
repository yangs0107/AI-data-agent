"""Answer local extension questions without contacting a connector or exposing its configuration."""

import re


TOPIC = re.compile(r"(?i:skills?|mcp)|技能|自定义扩展|扩展中心|外部工具|已连接的工具|扩展列表")
HOW = re.compile(
    r"怎么|如何|在哪|哪里|怎样|能否|支持|教我|介绍|说明|流程|方法|配置|添加|导入|新建|安装|接入|设置|启停|停用|删除|编辑"
)
LIST = re.compile(
    r"有哪些|有几个|有几项|多少|清单|列表|列出|查看|可用|启用了|当前|已安装|已启用|已授权|盘点|我有|有什么|有没有|可以用哪些"
)
TASK = re.compile(
    r"(?:用|按|调用|根据).{0,18}(?:查询|调用|生成|处理|制作|遮挡|检查|导出|打包)|(?:帮我|请|立即|直接|并|随后|然后).{0,8}(?:处理|生成|脱敏|执行|重做|下载)"
)
MODES = {"auto": "自动匹配", "manual": "手动选择", "off": "已停用"}


def question(text):
    if not TOPIC.search(text):
        return False
    if TASK.search(text) and not re.match(
        r"^(?:怎么|如何|能否|请问如何|我想知道|教我|在哪里|怎样)", text.strip()
    ):
        return False
    return bool(HOW.search(text) or LIST.search(text))


def inventory(store):
    """No URL, authentication setting, reference text, server response or tool arguments."""
    from backend.agent.tool_playbooks import BUILTINS
    from backend.extensions import registry

    return dict(
        builtins=[p.summary()["title"] for p in BUILTINS.values()],
        skills=[
            {k: s[k] for k in ("name", "title", "mode", "version")} for s in registry.skills(store)
        ],
        services=[
            {k: s[k] for k in ("name", "enabled", "allowed", "version")}
            for s in registry.connections(store)
        ],
    )


def describe(store, text="", *, all_items=False):
    catalog = inventory(store)
    show_skills = bool(re.search(r"(?i:skills?)|技能", text))
    show_mcp = bool(re.search(r"(?i:mcp)|工具", text))
    if all_items or not (show_skills or show_mcp):
        show_skills = show_mcp = True
    lines = []
    limit = 100 if all_items else 12
    if show_skills:
        items = catalog["skills"]
        ready = sum(x["mode"] != "off" for x in items)
        lines.append(
            f"内置 {len(catalog['builtins'])} 个 Skill，按附件类型加载。自定义 {len(items)} 个，已启用 {ready} 个。"
        )
        for row in items[:limit]:
            lines.append(
                f"• {row['title']}（"
                + "$"
                + f"{row['name']}，v{row['version']}，{MODES[row['mode']]}）"
            )
        if len(items) > limit:
            lines.append("其余条目可在 Skills 页面搜索。")
        if HOW.search(text) or not items:
            lines.append(
                "在能力中心打开 Skills，选择新建或导入 SKILL.md、ZIP。保存后可在聊天的“扩展”中选用，或在消息开头输入 $标识 和任务说明。"
            )
    if show_mcp:
        services = catalog["services"]
        count = sum(bool(row["enabled"]) for row in services)
        permitted = sum(len(row["allowed"]) for row in services if row["enabled"])
        lines.append(
            f"已配置 {len(services)} 个 MCP 服务，其中 {count} 个启用，共授权 {permitted} 个可选工具。"
        )
        for row in services[:limit]:
            label = "启用" if row["enabled"] else "停用"
            names = "、".join(row["allowed"]) or "尚未授权工具"
            lines.append(f"• {row['name']}（v{row['version']}，{label}） · {names}")
        if len(services) > limit:
            lines.append("其余服务可在 MCP 集成页面搜索。")
        if HOW.search(text) or not services:
            lines.append(
                "在 MCP 集成中添加 Streamable HTTP 服务，发现并确认只读工具后保存。先用合成参数测试，再在聊天中选择本轮工具。"
            )
        lines.append("以上是本机配置。本轮未连接外部服务，实时可用性请通过“测试工具”核对。")
    return "\n".join(lines)


def verified(store, text, note):
    note("verify_extensions", "已核对本工作区的 Skill 和 MCP 授权清单，未发起外部查询。")
    return describe(store, text)
