"""Server-side model profiles. Secret values are never stored in a profile or returned to the UI."""

import asyncio
import json
import os
import re
from dataclasses import asdict, dataclass, replace
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from urllib.parse import urlsplit

from agents import OpenAIChatCompletionsModel, OpenAIResponsesModel, RunConfig, Runner
from openai import AsyncOpenAI
from agents.exceptions import MaxTurnsExceeded
from backend.agent import execution_budget as harness

from backend.agent.cancellation import checkpoint, interruptible
from backend.documents.field_rules import InputError
from backend.workspace.usage_metrics import record_result

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Profile:
    id: str
    label: str
    protocol: str
    model: str
    base_url: str
    key_env: str

    def ensure_ready(self):
        if not os.getenv(self.key_env):
            raise InputError(f"{self.label} 尚未配置，请为服务进程设置 {self.key_env} 并重新启动。")

    @asynccontextmanager
    async def adapter(self):
        """Bind one real SDK model to this profile, scoped to a single agent run."""
        async with AsyncOpenAI(
            api_key=os.environ[self.key_env], base_url=self.base_url, timeout=65, max_retries=0
        ) as client:
            if self.id != "openai":
                client.organization = None
                client.project = None
            factory = ResponsesModel if self.protocol == "responses" else CompatibleModel
            yield factory(model=self.model, openai_client=client)

    def public(self):
        return asdict(self) | {"configured": bool(os.getenv(self.key_env))}

    def validate(self, *, trusted_openai_base=None):
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", self.id):
            raise InputError("接入 ID 使用小写字母、数字、短横线或下划线。")
        if self.protocol not in ("responses", "chat_completions") or not re.fullmatch(
            r"[A-Za-z0-9._:/-]{1,160}", self.model
        ):
            raise InputError("请填写有效的 API 协议和模型 ID。")
        if not self.label.strip() or len(self.label) > 64:
            raise InputError("请填写显示名称。")
        try:
            url = urlsplit(self.base_url)
            port = url.port
        except ValueError as exc:
            raise InputError("请检查接入地址中的主机名和端口。") from exc
        if (
            not url.hostname
            or port == 0
            or any(ch.isspace() for ch in self.base_url)
            or url.username
            or url.password
            or url.query
            or url.fragment
            or len(self.base_url) > 320
            or (
                url.scheme != "https"
                and not (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))
            )
        ):
            raise InputError("接入地址需要 HTTPS，或使用本机回环 HTTP 地址。")
        if self.id == "openai":
            if self.key_env != "OPENAI_API_KEY" or self.base_url.rstrip("/") not in {
                "https://api.openai.com/v1",
                (trusted_openai_base or "").rstrip("/"),
            }:
                raise InputError("OpenAI 凭证仅用于官方地址或服务端已配置的 OPENAI_BASE_URL。")
        elif self.id == "deepseek":
            if (
                self.key_env != "DEEPSEEK_API_KEY"
                or url.netloc != "api.deepseek.com"
                or url.path.rstrip("/") not in ("", "/v1", "/beta")
            ):
                raise InputError("DeepSeek 预设只使用其官方服务地址及 DEEPSEEK_API_KEY。")
        elif not re.fullmatch(r"MASKING_[A-Z0-9_]+_API_KEY", self.key_env):
            raise InputError("自定义服务请使用专属环境变量，例如 MASKING_COMPAT_API_KEY。")
        return self


def profiles(store):
    data = json.loads((ROOT / "model-providers.json").read_text(encoding="utf-8"))
    builtins = {p["id"]: p for p in data["providers"]}
    saved = set()
    with store.connection() as db:
        for row in db.execute("SELECT id,config FROM model_profiles"):
            builtins[row["id"]] = json.loads(row["config"])
            saved.add(row["id"])
    trusted = os.getenv("OPENAI_BASE_URL")
    if (
        "openai" in builtins
        and trusted
        and builtins["openai"]["base_url"].rstrip("/") == "https://api.openai.com/v1"
    ):
        builtins["openai"] = builtins["openai"] | {"base_url": trusted.rstrip("/")}
    if os.getenv("MASKING_AGENT_MODEL") and "openai" in builtins and "openai" not in saved:
        builtins["openai"] = builtins["openai"] | {"model": os.environ["MASKING_AGENT_MODEL"]}
    return {k: Profile(**v).validate(trusted_openai_base=trusted) for k, v in builtins.items()}


def configured(store, pid=None):
    records = profiles(store)
    default = json.loads((ROOT / "model-providers.json").read_text(encoding="utf-8"))["default"]
    key = pid or os.getenv("MASKING_AGENT_PROVIDER") or default
    if key not in records:
        raise InputError("找不到选定的模型接入。")
    return records[key]


def save_profile(store, data):
    item = Profile(**data).validate(trusted_openai_base=os.getenv("OPENAI_BASE_URL"))
    stored = asdict(item)
    if item.id == "openai" and os.getenv("OPENAI_BASE_URL"):
        stored["base_url"] = "https://api.openai.com/v1"
    with store.connection(True) as db:
        db.execute(
            "INSERT INTO model_profiles(id,config) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET config=excluded.config",
            (item.id, json.dumps(stored, ensure_ascii=False)),
        )
    return item.public()


class ResponsesModel(harness.BoundedModel, OpenAIResponsesModel):
    pass


class CompatibleModel(harness.BoundedModel, OpenAIChatCompletionsModel):
    pass


def run_agent(profile, agent, input_data, *, session=None, max_turns=8):
    """Bind BOTH the conversational router and the file worker to the same provider for a turn."""
    checkpoint()
    profile.ensure_ready()

    async def invoke():
        async with profile.adapter() as model:
            state = harness.current()
            settings = replace(
                agent.model_settings,
                max_tokens=min(
                    state.limits.output_tokens,
                    agent.model_settings.max_tokens or state.limits.output_tokens,
                ),
            )
            if profile.protocol == "responses":
                settings = replace(settings, store=False)
            bound = agent.clone(model=model, model_settings=settings)
            return await interruptible(
                Runner.run(
                    bound,
                    input_data,
                    session=session,
                    max_turns=min(max_turns, state.remaining()),
                    run_config=RunConfig(tracing_disabled=True),
                )
            )

    active = harness.current()
    with nullcontext(active) if active else harness.turn() as budget:
        if active is None:
            budget.stage = "file:single"
        try:
            result = asyncio.run(invoke())
        except MaxTurnsExceeded:
            budget.stop("当前任务判断次数已达上限")
        record_result(result)
        return result
