import argparse
import os
import uuid
from pathlib import Path
from contextlib import ExitStack
from starlette.datastructures import UploadFile
from backend.delivery.masking_service import claim, create_job, execute
from backend.workspace.job_store import Store, checksum
from backend.delivery.release_review import require_release
from backend.documents.field_rules import InputError
from backend.gateway import cli_extensions


def _agent_turn(args, store, profile):
    from backend.agent.orchestrator import process_turn
    from backend.workspace.conversation_store import Conversations
    from backend.intake.request_parser import reserve_draft
    from backend.intake.attachment_intake import receive_sources

    choices = cli_extensions.choices(store, args)
    chats = Conversations(store)
    prior = None
    if args.resume:
        store.get(args.resume)
        with store.connection() as db:
            prior = db.execute(
                "SELECT chat FROM chat_sources WHERE job=?", (args.resume,)
            ).fetchone()
    cid = prior["chat"] if prior else uuid.uuid4().hex
    unlinked_job = args.resume if prior is None else None
    with ExitStack() as streams:
        files = []
        if args.file:
            stream = streams.enter_context(args.file.open("rb"))
            files.append(UploadFile(stream, filename=args.file.name))
        tid, _, draft = reserve_draft(
            chats,
            cid,
            uuid.uuid4().hex,
            args.ask
            or args.request
            or ("请只读检查上传的附件。" if args.inspect_only else "按规则生成并核验外发副本。"),
            len(files) + bool(args.resume),
            filenames=[f.filename for f in files],
            inspect_only=args.inspect_only,
        )
        try:
            chats.model(tid, profile)
            new = receive_sources(
                store,
                cid,
                tid,
                files,
                pasted=draft.pasted,
                additional=draft.additional,
                policy=args.policy,
                ocr=args.ocr,
                attach=unlinked_job,
            )
        except Exception as exc:
            chats.finish(
                cid, tid, str(exc) if isinstance(exc, InputError) else "接收附件失败。", "failed"
            )
            raise
    if args.resume or new:
        print("任务编号", args.resume or new[0])
    else:
        print("会话编号", cid)
    process_turn(
        chats,
        cid,
        tid,
        draft.question,
        profile,
        new,
        selected_source=args.resume,
        extensions=choices,
    )
    turn = next(t for t in chats.get(cid)["turns"] if t["id"] == tid)
    print(turn["state"], turn["answer"])
    for event in turn.get("extensions", []):
        print(
            event["kind"],
            event["label"],
            "v" + str(event["version"]),
            event["tool"],
            event["status"],
        )
    if args.output and turn["artifacts"]:
        try:
            _, source = chats.output(cid, turn["artifacts"][0]["id"], "download")
        except InputError as exc:
            raise SystemExit(str(exc)) from exc
        with args.output.open("xb") as dest:
            dest.write(source.read_bytes())
    if turn["state"] == "failed":
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description="隐墨脱敏工作台命令行")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", type=Path)
    group.add_argument("--resume")
    parser.add_argument("--policy", default="standard")
    parser.add_argument("--runtime", choices=["sdk", "local"], default="sdk")
    parser.add_argument("--provider")
    parser.add_argument("--request")
    parser.add_argument("--ocr", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--output", type=Path)
    cli_extensions.options(parser, group)
    args = parser.parse_args()
    cli_extensions.validate(parser, args)
    store = Store(
        os.getenv("MASKING_DATA_DIR") or Path(__file__).resolve().parents[2] / ".local" / "data"
    )
    try:
        if cli_extensions.management(store, args):
            return
    except InputError as exc:
        parser.error(str(exc))
    if args.runtime == "local" and args.request:
        parser.error("自然语言请使用 --runtime sdk；--runtime local 是按已选参数执行的离线工具。")
    if args.runtime == "sdk":
        from backend.gateway.model_gateway import configured

        profile = configured(store, args.provider)
        profile.ensure_ready()
        _agent_turn(args, store, profile)
        return
    if args.file:
        with args.file.open("rb") as stream:
            jid = create_job(store, args.file.name, stream, args.policy, ocr=args.ocr)
    else:
        jid = args.resume
    print("任务编号", jid)
    msg = "按已选参数执行离线处理。"
    run = claim(store, jid, msg, "local", {})
    execute(store, jid, msg, "local", expected_run=run)
    job = store.get(jid)
    print(job["state"], job["progress"])
    for event in job["events"]:
        if event["run"] == job["run"]:
            print(event["name"], event["note"])
    if args.output and job["state"] == "verified":
        source = store.directory(jid) / job["output"]
        if checksum(source) != job["digest"]:
            raise SystemExit("副本核验摘要不一致")
        try:
            with store.connection(True) as c:
                require_release(c, jid, job["output"], job["digest"], "download")
        except InputError as exc:
            raise SystemExit(str(exc)) from exc
        with args.output.open("xb") as dest:
            dest.write(source.read_bytes())
    if job["state"] == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except InputError as exc:
        raise SystemExit(str(exc)) from exc
