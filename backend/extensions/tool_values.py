"""Keep synthetic lookups useful while withholding recognized private values from MCP."""

import json
import re

from backend.agent.model_context import model_text
from backend.documents.field_rules import FIELD_NAMES, InputError, kind_of


def _screen(value, field=""):
    if isinstance(value, dict):
        return {model_text(key): _screen(v, key) for key, v in value.items()}
    if isinstance(value, list):
        return [_screen(v, field) for v in value]
    if type(value) not in (str, int, float):
        return value
    raw = str(value)
    cleaned = model_text(raw)
    if cleaned != raw:
        return cleaned
    # Field labels in a JSON object do not look like prose to the ordinary recognizer.
    # Never treat arbitrary keys such as tool.name, policy.name or address_type as people.
    key = kind_of(field)
    if key == "name" and field.casefold() != "name" and raw.strip():
        return "〈姓名〉"
    if (
        key == "address"
        and field.casefold() != "address_type"
        and re.search(r"[0-9路街址区号巷弄楼]", raw)
    ):
        return "〈详细地址〉"
    if (
        key in ("phone", "identity", "bank", "landline", "vin", "plate")
        and len(re.sub(r"\D", "", raw)) >= 5
    ):
        return "〈" + FIELD_NAMES[key] + "〉"
    return value


def validated_arguments(arguments):
    if not isinstance(arguments, dict):
        raise InputError("参数需要使用 JSON 对象。")
    if _screen(arguments) != arguments:
        raise InputError("工具参数含有敏感原值，未向服务发送。请使用合成参数或不含个人信息的代号。")


def response_for_model(text):
    try:
        decoded = json.loads(text)
    except (ValueError, RecursionError):
        return model_text(text)
    if isinstance(decoded, (list, dict)):
        return json.dumps(_screen(decoded), ensure_ascii=False, separators=(",", ":"))
    return model_text(text)
