"""Single registry for the browser checks and local regression runner."""

import argparse
from functools import partial
from importlib import import_module

LOCAL_CASES = (
    "advanced",
    "workspace",
    "project",
    "project-rules",
    "privacy",
    "paste",
    "history",
    "archive",
    "inspect",
    "locations",
    "matches",
    "references",
    "codes",
    "zones",
    "terms",
    "slides",
    "receipts",
    "linkage",
    "business",
    "quality",
    "task-plan",
    "batch-goal",
    "extensions",
)
LIVE_ONLY = (
    "policy-mcp",
    "agent",
    "chat",
    "review",
    "structured",
    "overlay",
    "screen",
    "counts",
    "harness",
)


def parse(argv):
    parser = argparse.ArgumentParser(
        description="本机隔离工作区浏览器验收。只有指定 --live 时使用真实模型。",
        allow_abbrev=False,
    )
    scenario = parser.add_mutually_exclusive_group()
    for name in (*LOCAL_CASES, *LIVE_ONLY):
        scenario.add_argument("--" + name, action="store_const", const=name, dest="name")
    parser.add_argument("--live", action="store_true", help="调用模型 API，可能产生费用")
    parser.add_argument("--full", action="store_true", help="与 --quality 配合运行完整自检")
    options = parser.parse_args(argv)
    options.name = options.name or ("chat" if options.live else "advanced")
    if options.name in LIVE_ONLY and not options.live:
        parser.error(f"--{options.name} 需要显式指定 --live")
    if options.full and options.name != "quality":
        parser.error("--full 只适用于 --quality")
    return options


def scenario_module(name):
    slug = "screening" if name == "screen" else name.replace("-", "_")
    return f"scripts.browser.check_{slug}_ui"


def select(options, app, default):
    if options.name == "advanced":
        return default
    module = import_module(scenario_module(options.name))
    if options.name == "extensions":
        return partial(module.run, app=app, live=options.live)
    if options.name in ("task-plan", "batch-goal"):
        return partial(module.run, app=app)
    if options.name in ("history", "references", "archive") or (
        options.name in ("locations", "matches") and not options.live
    ):
        module.seed(app)
    if options.name == "business" and options.live:
        return module.live
    return module.run
