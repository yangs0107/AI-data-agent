"""Optional terminal entry to the same versioned extensions used by chat."""

import json
from pathlib import Path

from backend.documents.field_rules import InputError
from backend.extensions import catalog, registry, runtime, skill_package
from backend.agent.tool_playbooks import BUILTINS


def options(parser, group):
    group.add_argument(
        "--list-extensions", action="store_true", help="查看本机 Skill 和 MCP 授权，不调用模型"
    )
    group.add_argument(
        "--import-skill", type=Path, metavar="FILE", help="把 SKILL.md 或 ZIP 作为手动 Skill 新增"
    )
    group.add_argument("--ask", metavar="QUESTION", help="不附带文件，单独向聊天 Agent 提问")
    parser.add_argument("--skill", metavar="NAME", help="指定本轮已启用的 Skill 标识")
    parser.add_argument(
        "--mcp-tool",
        action="append",
        default=[],
        metavar="SERVICE/TOOL",
        help="本轮授权一项查询，可重复",
    )
    parser.add_argument("--no-auto-skills", action="store_true", help="本轮不匹配自动 Skill")
    parser.add_argument("--inspect-only", action="store_true", help="只读检查，不生成或取回副本")


def validate(parser, args):
    local_action = args.list_extensions or args.import_skill
    use = bool(args.skill or args.mcp_tool or args.no_auto_skills or args.inspect_only)
    if local_action and (use or args.request or args.output):
        parser.error("查看清单或新增 Skill 时请勿同时附加任务要求或输出地址。")
    if args.ask is not None and (not args.ask.strip() or args.request or args.output):
        parser.error("--ask 需要问题正文，不能与 --request 或 --output 同时使用。")
    if args.inspect_only and args.output:
        parser.error("--inspect-only 不生成副本，请去掉 --output。")
    if args.runtime == "local" and (args.ask is not None or use):
        parser.error("指定扩展、单独提问与只读检查使用 --runtime sdk。")


def management(store, args):
    if args.list_extensions:
        print(catalog.describe(store, all_items=True))
        return True
    if not args.import_skill:
        return False
    path = args.import_skill
    if not path.is_file():
        raise InputError("请指定已有的 SKILL.md 或 ZIP。")
    with path.open("rb") as source:
        package = skill_package.unpack(path.name, source.read(skill_package.MAX_IMPORT + 1))
    if package.name in BUILTINS:
        raise InputError("请为自己的 Skill 选择一个不与内置方法重名的标识。")
    item = registry.save_skill(store, package, "manual")
    print(f"已添加手动 Skill · {item['name']} · v{item['version']} · {len(item['files'])} 份资料")
    return True


def choices(store, args):
    values = {"tools": [], "allow_auto": not args.no_auto_skills}
    if args.skill:
        item = next(
            (x for x in registry.skills(store) if x["name"] == args.skill.removeprefix("$")), None
        )
        if not item:
            raise InputError("未找到自定义 Skill，请运行 --list-extensions 核对标识。")
        values["skill"] = {"id": item["id"], "version": item["version"]}
    if args.mcp_tool:
        services = {x["name"]: x for x in registry.connections(store)}
        for request in args.mcp_tool:
            name, sep, tool = request.rpartition("/")
            row = services.get(name)
            if not sep or not tool or not row:
                raise InputError("使用 --mcp-tool 服务名/工具名，先运行 --list-extensions 核对。")
            values["tools"].append({"id": row["id"], "tool": tool, "version": row["version"]})
    return runtime.selection(store, json.dumps(values))
