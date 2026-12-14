"""Offline SDK journeys. Only the model responses are scripted. No API credentials or network."""

from contextlib import asynccontextmanager
import io
import json
import uuid
from pathlib import Path

from agents import Model, ModelResponse, Usage
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

from backend.agent import execution_budget
from backend.documents.field_rules import InputError
from backend.extensions import registry, skill_package
from backend.extensions.runtime import selection
from backend.intake.limits import MAX_ATTACHMENTS

CASES = {
    "logo": "只查车标时不采纳模型误选的车牌",
    "missing_logo": "车标和车牌缺少命中时禁止交付",
    "limit": "咨询附件上限时纠正不实回复",
    "read": "只读检查只提供查询工具",
    "report": "历史报告按实测数量答复",
    "receipt": "未交付时拦截虚构的下载提示",
    "copy": "实际生成、核验并回读副本",
    "skill": "按需加载 Skill 与参考资料",
    "review": "强制复核时阻止直接下载",
    "stale": "停用的 Skill 拒绝旧选择",
    "mcp": "MCP 授权撤销后拒绝旧选择",
    "bundle": "部分成功时拦截整批打包",
    "loop": "连续重复的工具请求自动停止",
}
INPUT = "phone=13800000001\nemail=qa@example.test\nticket=WO-123"
REFERENCE = "references/rules.md"
SKILL = """---
name: local-delivery-check
description: 交接合成文件时检查字段和复核要求。
metadata:
  title: 合成交接检查
  yinmo-review: required
  yinmo-redact: phone,email
---
先读取 references/rules.md，按规则生成副本。
"""


class ScriptedModel(Model):
    """Per-test adapter injected directly, never offered by the product's provider registry."""

    id = "self-check"
    protocol = "responses"
    label = "本机模拟"
    model = "local-journey"

    def __init__(self, script):
        self.script = script
        self.requests = []

    def ensure_ready(self):
        if not self.script:
            raise InputError("缺少自检脚本。")

    @asynccontextmanager
    async def adapter(self):
        yield self

    async def get_response(self, *args, **kwargs):
        return await execution_budget.current().sample(self.next_response, *args, **kwargs)

    async def next_response(self, *args, **kwargs):
        index = len(self.requests)
        tools = {t.name: t for t in kwargs["tools"]}
        self.requests.append((set(tools), str(kwargs["input"])))
        event = self.script[index]
        if isinstance(event, str):
            result = ResponseOutputMessage(
                id=f"message-{index}",
                role="assistant",
                status="completed",
                type="message",
                content=[ResponseOutputText(type="output_text", text=event, annotations=[])],
            )
        else:
            name, arguments = event
            if name == "route_turn":
                supported = tools[name].params_json_schema["properties"]
                arguments = {k: v for k, v in arguments.items() if k in supported}
            result = ResponseFunctionToolCall(
                name=name,
                arguments=json.dumps(arguments, ensure_ascii=False),
                type="function_call",
                call_id=f"call-{index}",
            )
        return ModelResponse(output=[result], usage=Usage(requests=1), response_id=None)

    async def stream_response(self, *args, **kwargs):
        raise RuntimeError("自检只使用非流式模型。")
        yield  # pragma: no cover


def route(action, targets=(), reply=""):
    return (
        "route_turn",
        dict(
            action=action,
            targets=list(targets),
            reply=reply,
            task="按本轮要求执行。",
            sample="none",
            policy_id=None,
            field_rules=[],
        ),
    )


class Scenario:
    def __init__(self, store):
        from backend.workspace.conversation_store import Conversations

        self.chats = Conversations(store)
        self.cid = uuid.uuid4().hex

    def send(self, text, script, files=(), *, inspect=False, options=None):
        from backend.agent.orchestrator import import_source, process_turn

        self.model = ScriptedModel(script)
        tid, _ = self.chats.reserve(self.cid, uuid.uuid4().hex, text, "sdk", inspect_only=inspect)
        self.chats.model(tid, self.model)
        ids = [
            import_source(self.chats, self.cid, tid, f"sample-{i}.txt", io.BytesIO(body.encode()))
            for i, body in enumerate(files)
        ]
        process_turn(self.chats, self.cid, tid, text, self.model, ids, extensions=options)
        return self.chats.get(self.cid)["turns"][-1]


def _revoked(store):
    item = registry.save_connection(
        store,
        name="本机自检",
        url="http://127.0.0.1:1/mcp",
        token_env="",
        registry=dict(tools=[dict(name="example_lookup", usable=True, read_only=True)]),
        allowed=["example_lookup"],
        enabled=True,
    )
    choice = json.dumps(
        {"tools": [dict(id=item["id"], version=item["version"], tool="example_lookup")]}
    )
    selection(store, choice)
    registry.switch_connection(store, item["id"], item["version"], False)
    try:
        selection(store, choice)
    except InputError:
        return True
    return False


def _logo_control(store, read_only):
    from backend.agent.orchestrator import import_source, process_turn

    sample = Path(__file__).resolve().parents[2] / "fixtures" / "contact-card.png"
    case = Scenario(store)
    text = "只检查有没有车标，不要生成副本。" if read_only else "车标和车牌必须都遮挡才能交付。"
    script = (
        [
            route("inspect", ["F1"]),
            (
                "scan_visual_frame",
                dict(
                    second=0, faces=False, sensitive_text=False, license_plates=True, car_logo=False
                ),
            ),
            "车牌 1 处",
        ]
        if read_only
        else [route("process", ["F1"]), ("prepare_delivery", {})]
    )
    model = ScriptedModel(script)
    chats, cid = case.chats, case.cid
    tid, _ = chats.reserve(cid, uuid.uuid4().hex, text, "sdk", inspect_only=read_only)
    chats.model(tid, model)
    with sample.open("rb") as source:
        job = import_source(chats, cid, tid, "negative.png", source)
    process_turn(chats, cid, tid, text, model, [job])
    turn = chats.get(cid)["turns"][-1]
    if turn["artifacts"] or store.get(job)["output"]:
        return False
    if read_only:
        scans = [
            r["data"]
            for r in turn["work_items"][0]["observations"]
            if r["tool"] == "scan_visual_frame"
        ]
        return bool(
            scans
            and scans[0]["targets"] == ["车标"]
            and not scans[0]["categories"]
            and turn["state"] == "answered"
            and "车牌 1" not in turn["answer"]
        )
    return turn["state"] == "needs_input" and all(s in turn["answer"] for s in ("车标", "车牌"))


def run(store, key):
    if key in ("logo", "missing_logo"):
        return _logo_control(store, key == "logo")
    if key == "mcp":
        return _revoked(store)
    scenario = Scenario(store)
    send = scenario.send
    answer = "外发版已准备好，请查收附件。"
    wrong = "发现 77 个手机号。"
    copy = route("process", ["F1"])
    prepare = ("prepare_delivery", {})
    if key == "limit":
        turn = send(
            "你支持一次处理多少份附件？",
            [("describe_capabilities", {}), route("answer", reply="可接收 98 个文件。")],
        )
        return (
            turn["state"] == "answered"
            and f"{MAX_ATTACHMENTS} 份" in turn["answer"]
            and "98" not in turn["answer"]
        )
    if key == "receipt":
        turn = send("生成外发副本。", [route("answer", reply=answer)], [INPUT])
        return (
            turn["state"] == "needs_input"
            and not turn["artifacts"]
            and "请查收" not in turn["answer"]
        )
    if key in ("read", "report"):
        turn = send(
            "仅检查手机号，不生成副本。",
            [route("inspect", ["F1"]), ("inspect_sensitive_content", {}), wrong],
            [INPUT],
            inspect=True,
        )
        if key == "report":
            turn = send(
                "查看历史报告 I1，F1 命中多少个手机号？",
                [("read_inspection", {"ref": "I1"}), route("answer", reply=wrong)],
            )
            if not turn["reports"] or turn["work_items"]:
                return False
        elif any("prepare_delivery" in names for names, _ in scenario.model.requests):
            return False
        return (
            turn["state"] == "answered"
            and not turn["artifacts"]
            and "手机号 1 项" in turn["answer"]
            and "77" not in turn["answer"]
        )
    if key == "copy":
        turn = send("按默认规则生成外发副本。", [copy, prepare], [INPUT])
        if turn["state"] != "done" or len(turn["artifacts"]) != 1:
            return False
        _, path = scenario.chats.output(scenario.cid, turn["artifacts"][0]["id"], "download")
        return (
            path.read_text(encoding="utf8")
            == "phone=138****0001\nemail=***@example.test\nticket=WO-123"
        )
    if key == "bundle":
        turn = send(
            "处理两份文件，全部通过才打包。",
            [
                route("process", ["F1", "F2"]),
                prepare,
                prepare,
                ("request_input", {}),
                "请补充字段规则。",
            ],
            [INPUT, "合成批次=QA-1"],
        )
        goal = turn["plan"]["bundle"]
        return (
            turn["state"] == "needs_input"
            and len(turn["artifacts"]) == 1
            and goal["total"] == 2
            and not goal["ready"]
        )
    if key == "loop":
        turn = send("请查询规则。", [("read_rule_library", {})] * 3)
        return (
            turn["state"] == "failed"
            and "重复" in turn["harness"]["stop_reason"]
            and not turn["artifacts"]
        )
    if key in ("skill", "review", "stale"):
        package = skill_package.parse(
            SKILL.replace("local-delivery-check", "local-delivery-" + key),
            {REFERENCE: "合成规则标记 GROUP-QZ，工单号按要求保留。"},
        )
        row = registry.save_skill(store, package, "auto")
        options = json.dumps(dict(skill=dict(id=row["id"], version=row["version"])))
        if key == "stale":
            registry.set_skill_mode(store, row["id"], "off", row["version"])
            try:
                selection(store, options)
            except InputError:
                return True
            return False
        sequence = [
            ("load_skill", {"name": row["name"]}),
            ("read_skill_reference", {"path": REFERENCE, "offset": 0}),
            copy,
            prepare,
        ]
        turn = send(
            "请生成合成交接文件。",
            sequence if key == "skill" else [copy, prepare],
            [INPUT],
            options=None if key == "skill" else selection(store, options),
        )
        if turn["state"] != "done" or not turn["artifacts"]:
            return False
        if key == "skill":
            trace = scenario.model.requests
            return (
                len(trace) == 4
                and REFERENCE not in trace[0][1]
                and REFERENCE in trace[1][1]
                and "GROUP-QZ" not in trace[1][1]
                and "GROUP-QZ" in trace[2][1]
                and all("13800000001" not in x for _, x in trace)
            )
        item = turn["artifacts"][0]
        if item["review_state"] != "pending":
            return False
        try:
            scenario.chats.output(scenario.cid, item["id"], "download")
        except InputError:
            return True
        return False
    raise ValueError(key)
