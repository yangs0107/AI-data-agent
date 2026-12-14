"""Transactional staging for browser attachments and previously registered source files."""

import io
from contextlib import ExitStack
from pathlib import Path

from backend.rules import attachment_terms as extra_terms
from backend.agent.cancellation import checkpoint
from backend.agent.intent_parser import SAMPLES
from backend.documents.field_rules import InputError
from backend.delivery.masking_service import create_job
from backend.workspace.job_store import Conflict
from backend.workspace.file_library import validate_selection

BASE = Path(__file__).resolve().parents[2]


class _PendingUploads:
    """Let create_job parse and stage each file before acquiring the shared write lock."""

    def __init__(self, store, rollback):
        self.store = store
        self.directory = store.directory
        self.rollback = rollback
        self.jobs = []

    def create(self, jid, filename, kind, ext, *args, **kwargs):
        staged = self.store.prepare_job(jid, filename, kind, ext, *args, **kwargs)
        folder = self.directory(jid)
        self.rollback.callback(folder.rmdir)
        self.rollback.callback((folder / ("source." + ext)).unlink, missing_ok=True)
        self.jobs.append(staged)

    def commit(self, cid, tid, sample, selections, additional, attach):
        ids = []
        if not (self.jobs or additional or attach):
            return ids
        with self.store.connection(True) as c:
            plan = c.execute(
                """SELECT p.cancelling,t.state FROM chat_plans p JOIN chat_turns t
                          ON t.id=p.turn WHERE t.id=? AND t.chat=?""",
                (tid, cid),
            ).fetchone()
            if not plan or plan["cancelling"] or plan["state"] != "running":
                raise Conflict("已取消本轮附件接收。")
            validate_selection(c, selections)
            if attach:
                row = c.execute("SELECT state FROM jobs WHERE id=?", (attach,)).fetchone()
                if not row or row["state"] == "deleting":
                    raise InputError("原文件已移除，请重新添加。")
                c.execute("INSERT INTO chat_sources VALUES(?,?,?)", (cid, attach, tid))
                ids.append(attach)
            for index, staged in enumerate(self.jobs, 1):
                jid = staged.jid
                try:
                    self.store.insert_job(c, staged)
                except InputError as exc:
                    raise InputError(f"第 {index} 个附件未通过检查。{exc}") from exc
                c.execute("INSERT INTO chat_sources VALUES(?,?,?)", (cid, jid, tid))
                ids.append(jid)
            if sample:
                c.execute(
                    "UPDATE jobs SET meta=json_set(meta,'$.sample_kind',?) WHERE id=?",
                    (sample, ids[-1]),
                )
            if additional:
                extra_terms.save_in_turn(c, cid, tid, additional)
        return ids


def receive_sources(
    store,
    cid,
    tid,
    files=(),
    existing=(),
    pasted=None,
    sample=None,
    *,
    selections=(),
    additional=(),
    policy="standard",
    ocr=None,
    attach=None,
):
    with ExitStack() as rollback:
        batch = _PendingUploads(store, rollback)
        for index, f in enumerate(files, 1):
            try:
                create_job(batch, f.filename or "附件", f.file, policy, ocr=ocr)
            except InputError as exc:
                raise InputError(f"第 {index} 个附件未通过检查。{exc}") from exc
        for ref in existing:
            checkpoint()
            try:
                j = store.get(ref)
                if j["state"] == "deleting":
                    raise InputError("此文件正在清理。")
                with (store.directory(ref) / ("source." + j["ext"])).open("rb") as stream:
                    create_job(batch, j["filename"], stream, "standard", origin=ref)
            except (KeyError, FileNotFoundError) as exc:
                raise InputError("选择的已有附件已移除，请重新选择。") from exc
        for name, text in pasted or ():
            create_job(batch, name, io.BytesIO(text.encode("utf-8")), policy)
        if sample:
            name = SAMPLES[sample]
            with (BASE / "fixtures" / name).open("rb") as stream:
                create_job(batch, name, stream, "standard")
        new = batch.commit(cid, tid, sample, selections, additional, attach)
        rollback.pop_all()
        return new
