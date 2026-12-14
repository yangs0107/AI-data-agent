"""Shared limits and context projection for one data-masking turn on OpenAI Agents SDK.

The model chooses domain actions. This host owns references, time, observations,
correction opportunities, and when to stop. Local OCR time is never model time.
"""

import asyncio
import hashlib
import json
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace

from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import InputError


@dataclass(frozen=True)
class Limits:
    # Across the entire user request, including all six possible attachments.
    model_calls: int = 18
    tool_calls: int = 24
    model_seconds: float = 120
    # These narrower limits share the turn budget. They do not add to it.
    router_calls: int = 6
    file_calls: int = 8
    identical_actions: int = 2
    correction_rounds: int = 2
    output_tokens: int = 3072
    context_chars: int = 16000


DEFAULT = Limits()


class Stop(InputError):
    """Safe, user-visible reason to stop the current run. No raw model response."""


def _signature(item):
    text = item.arguments
    try:
        text = json.dumps(
            json.loads(text), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
    except (ValueError, TypeError, RecursionError):
        pass
    return hashlib.sha256((item.name + "\0" + str(text)).encode()).digest()


@dataclass
class Turn:
    limits: Limits = DEFAULT
    model_calls: int = 0
    tool_calls: int = 0
    seconds: float = 0
    reason: str = ""
    stage: str = "router"
    by_stage: Counter = field(default_factory=Counter)
    last: dict = field(default_factory=dict, repr=False)
    # Source-only pixel digests and boxes. Never shared with output verification or later turns.
    source_logos: dict = field(default_factory=dict, repr=False)

    def stop(self, reason):
        self.reason = reason
        raise Stop(reason + "。已停止本轮决策，已核验的副本保留。")

    def allow_queries(self, count):
        """Permit sequential tool feedback, still charged to this turn's total request budget."""
        if count and self.limits.router_calls == DEFAULT.router_calls:
            limit = min(self.limits.model_calls, max(self.limits.router_calls, min(6, count) + 3))
            self.limits = replace(self.limits, router_calls=limit)
        return self.limits.router_calls

    def remaining(self):
        checkpoint()
        if self.model_calls >= self.limits.model_calls:
            self.stop("已达到本轮模型请求上限")
        if self.seconds >= self.limits.model_seconds:
            self.stop("已达到本轮模型等待时限")
        cap = self.limits.router_calls if self.stage == "router" else self.limits.file_calls
        available = cap - self.by_stage[self.stage]
        if available <= 0:
            self.stop(
                "本轮任务判断次数已达上限"
                if self.stage == "router"
                else "当前附件的模型请求次数已达上限"
            )
        return min(self.limits.model_calls - self.model_calls, available)

    async def sample(self, send, *args, **kwargs):
        """Called at the SDK model boundary, before a function call reaches the tools."""
        self.remaining()
        self.model_calls += 1
        self.by_stage[self.stage] += 1
        before = time.monotonic()
        try:
            async with asyncio.timeout(self.limits.model_seconds - self.seconds):
                response = await send(*args, **kwargs)
        except TimeoutError:
            self.stop("模型未在本轮等待时限内返回")
        finally:
            self.seconds += time.monotonic() - before
        checkpoint()
        calls = [item for item in response.output if getattr(item, "type", None) == "function_call"]
        if self.tool_calls + len(calls) > self.limits.tool_calls:
            self.stop("已达到本轮工具调用上限")
        previous, count = self.last.get(self.stage, (None, 0))
        for call in calls:
            signature = _signature(call)
            count = count + 1 if previous == signature else 1
            if count > self.limits.identical_actions:
                self.stop("模型重复提交相同的工具和参数，未取得新进展")
            previous = signature
        self.last[self.stage] = (previous, count)
        self.tool_calls += len(calls)
        return response

    def summary(self):
        return {
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "model_seconds": round(self.seconds, 2),
            "router_calls": self.by_stage["router"],
            "file_calls": self.model_calls - self.by_stage["router"],
            "stop_reason": self.reason,
            "limits": asdict(self.limits),
        }


_CURRENT = ContextVar("masking_harness_turn", default=None)


@contextmanager
def turn(limits=None):
    state = Turn(limits or DEFAULT)
    reset = _CURRENT.set(state)
    try:
        yield state
    finally:
        _CURRENT.reset(reset)


def current():
    return _CURRENT.get()


@contextmanager
def attachment(jid, *, model=True):
    state = current()
    if state is None:
        yield
        return
    old = state.stage
    state.stage = "file:" + jid
    try:
        if model:
            state.remaining()
        yield
    finally:
        state.stage = old


class BoundedModel:
    """Mixin used by both SDK adapters. Runner.run exclusively uses non-streaming sampling."""

    async def get_response(self, *args, **kwargs):
        state = current()
        if not state:
            raise RuntimeError("缺少本轮执行上下文。")
        return await state.sample(super().get_response, *args, **kwargs)


def describe():
    return {
        "runtime": "OpenAI Agents SDK",
        "host": "backend.agent.execution_budget",
        "limits": asdict(DEFAULT),
        "tools": "数据脱敏专用工具",
        "native_codex": False,
    }


def pack_context(payload, prior, by_id):
    """Keep current instructions, bound resources and recent state. Never prune the source history."""
    limit = (current().limits if current() else DEFAULT).context_chars
    history = payload["history"]
    omitted = len(prior) - len(history)

    def size():
        return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    while len(history) > 2 and size() > limit:
        history.pop(0)
        omitted += 1
    if omitted <= 0:
        return 0
    # A compact, deterministic checkpoint. No historical user/assistant prose is promoted
    # to instructions; the router can request the actual turn with search_conversation.
    outcomes = Counter()
    latest = {}
    shown = {row["ref"] for row in payload["files"]}
    for i in range(omitted - 1, -1, -1):
        row = prior[i]
        outcomes[row.get("state", "unknown")] += 1
        if len(latest) >= 8:
            continue
        for item in row.get("work_items", ()):
            ref = by_id.get(item.get("job"))
            if ref in shown and ref not in latest:
                latest[ref] = {
                    "turn_number": i + 1,
                    "action": item.get("action"),
                    "state": item["state"],
                }
            if len(latest) >= 8:
                break
    payload["context_checkpoint"] = {
        "earlier_turns": omitted,
        "outcomes": dict(outcomes),
        "last_file_states": latest,
        "retrieve": "search_conversation",
        "prior_actions_are_authorization": False,
    }
    return omitted


def file_context(prior, jid):
    """Project the history for a single attachment. No competing file's instructions are forwarded."""
    rows = []
    for i in range(len(prior) - 1, -1, -1):
        entry = prior[i]
        work = next((row for row in entry.get("work_items", ()) if row.get("job") == jid), None)
        versions = [v["revision"] for v in entry.get("artifacts", ()) if v.get("job") == jid]
        if work is None and not versions:
            continue
        rows.append(
            {
                "turn": i + 1,
                "state": work["state"] if work else entry.get("state"),
                "action": work.get("action") if work else entry.get("action"),
                "versions": versions[-3:],
                "measured": bool(work and work.get("observations")),
            }
        )
        if len(rows) == 5:
            break
    return (
        json.dumps(list(reversed(rows)), ensure_ascii=False, separators=(",", ":")) if rows else ""
    )
