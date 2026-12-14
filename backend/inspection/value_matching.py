"""Compare normalized values locally. Only group numbers and structural locations survive a turn."""

import csv
import hmac
import io
import json
import re
import secrets
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from backend.inspection import hit_locations as findings
from backend.rules import project_rules
from backend.rules import pseudonyms
from backend.agent.cancellation import checkpoint
from backend.documents.field_rules import EMAIL, FIELD_NAMES, PHONE, InputError, kind_of, normalized
from backend.workspace.job_store import Conflict
from backend.workspace.file_references import source_refs

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_value_reports(
 turn TEXT PRIMARY KEY, overview TEXT NOT NULL, payload BLOB NOT NULL
);
"""
TOPIC = re.compile(
    r"查重|重复|重合|交集|跨(?:文件|表|清单).{0,20}(?:相同|同值)|"
    r"(?:多少|几个|几条).{0,10}(?:不同|唯一|相同|一样)|"
    r"(?:去重|不同值|共同出现|两份.{0,12}都有).{0,18}(?:统计|数量|位置|几|多少|在哪|找出|列出)|"
    r"(?:对比|比对|比较|查找|找出|列出).{0,28}(?:相同|同值|一致的|一样|共同的)|"
    r"(?:有无|是否有|有没有).{0,24}(?:相同|一致|一样)"
)
DELETE_REQUEST = re.compile(
    r"去重后(?:再)?(?:导出|生成|制作|处理|保留|外发)|(?:删除|合并|移除|去掉|删掉|剔除).{0,12}(?:重复|相同的|重复项|多余)|去掉重[复叠]|仅保留一条"
)
ONLY_SOME = re.compile(
    r"(?:仅|只)(?:遮挡|替换|处理|给|为|对|将|把|脱敏|导出|生成|修改|保留|隐藏).{0,18}(?:重复|相同的|重合|交集)|(?:重复|重合).{0,8}才生成"
)


def requested(text):
    clean = re.sub(
        r"重复(?:执行|处理|调用|生成|发送|扫描|核验|检测|脱敏|上传|导出|查询|检查|创建|运行|问|启动|发起|回答|这个步骤)",
        "",
        text,
    )
    return bool(TOPIC.search(clean))


WRITE_REQUEST = re.compile(
    r"(?:生成|交付|制作|导出|给我|输出).{0,10}(?:外发|脱敏|版本|副本|文件)|(?:全遮|全部遮挡|替换为|改成|改为|换成|按知识库处理|按规则处理)"
)
HELP = """用户委托文档查重、按字段求交集或统计不同值时，调用 compare_document_values 一次列出所有参与的 F/L 和明确的类别。不得用各份字段总数推算重复情况。比较只看正文，不比较图片、扫描件、视频或不同项目。相同姓名不能确定为同一个人。
工具成功后，若只做比较、检查或查重报告，调用 route_turn 的 answer。系统会展示真实分组和检查记录，不会产生脱敏副本。另有明确要求给全部参与文件生成外发版时才提交 process。不可去掉重复行。仅针对有重复的行、删除或合并需要说明尚不支持。查旧报告用 read_inspection，再用 answer，不要重扫。"""
MAX_VALUES = 150000
EXCEL_ROWS = 1200
PLACEHOLDER = re.compile(
    r"(?:\*|●|•{2,}|×{3,}|^[xX]{3,}$|…|未填写|暂无|未知|已遮挡|已脱敏|已隐藏|不详|^\s*(?:—+|-+|n/?a|none|null|无)\s*$)",
    re.I,
)
ALLOWED = set(FIELD_NAMES.values())
COLUMNS = ["组号", "类别", "分组范围", "附件编号", "原件位置", "出现次数"]


def value_tokens(work, labels, secret):
    """Yield a per-comparison HMAC or None for a placeholder. Never retain cleartext in the report."""
    for i, (where, hit, source) in enumerate(findings.located_spans(work)):
        if not i % 1000:
            checkpoint()
        if hit.fixed is not None:
            continue
        kind = kind_of(hit.field)
        label = FIELD_NAMES.get(kind)
        if label not in labels:
            continue
        raw = normalized(str(source)[hit.start : hit.end]).strip()
        if (
            not raw
            or PLACEHOLDER.search(raw)
            or (kind == "phone" and not PHONE.fullmatch(raw))
            or (kind == "email" and not EMAIL.fullmatch(raw))
            or (kind == "identity" and re.fullmatch(r"[Xx]+", raw))
        ):
            yield label, where, None
            continue
        token = pseudonyms.canonical(hit.field, raw)
        digest = hmac.digest(secret, (kind + "\0" + token).encode("utf-8"), "sha256")
        yield label, where, digest


def distinct(work, label):
    if work.doc is None or label not in ALLOWED:
        raise InputError("不同值计数支持文档正文中明确的内置字段。")
    values = set()
    valid = ignored = 0
    for _, _, token in value_tokens(work, {label}, secrets.token_bytes(32)):
        if token is None:
            ignored += 1
        else:
            valid += 1
            values.add(token)
        if valid + ignored > MAX_VALUES:
            raise InputError("本次统计值数过多，请拆成更小的文件。")
    return {"distinct": len(values), "comparable": valid, "ignored": ignored}


def may_write(text):
    intent = re.sub(
        r"(?:不要|不用|无需|不必|不允许|暂不|先不|别)(?:重新|再|另行)?(?:给我)?(?:生成|交付|输出|制作|处理|遮挡|脱敏|替换|导出)(?:任何)?(?:版本|副本|文件|外发版)?",
        "",
        text,
    )
    return bool(WRITE_REQUEST.search(intent)) and not (
        DELETE_REQUEST.search(text) or ONLY_SOME.search(text)
    )


def labels_for(requested, mentioned):
    selected = {findings.category(value) for value in requested}
    if not selected or not selected <= ALLOWED or not selected <= mentioned or len(selected) > 4:
        raise InputError("请在这条消息中明确要比较的 1 至 4 个类别，例如手机号、邮箱。")
    return sorted(selected)


def validate_scope(db, jobs):
    scope = None
    sources = set()
    for i, job in enumerate(jobs):
        jid = job["id"]
        if job["kind"] != "document":
            raise InputError("同值检查只支持文档正文，不能根据图片或视频的区域数量判断值是否相同。")
        project_rules.ensure_current(db, jid, job["config"])
        current = db.execute(
            """SELECT s.source,j.run,j.state FROM workspace_sources s JOIN jobs j ON j.id=s.job WHERE s.job=?""",
            (jid,),
        ).fetchone()
        if (
            not current
            or current["state"] in ("running", "deleting")
            or current["run"] != job["run"]
        ):
            raise Conflict("查重期间文件状态发生变化，请重新核对。")
        if current["source"] in sources:
            raise InputError("请不要将同一源文件和它的工作副本当作两份独立清单。")
        sources.add(current["source"])
        value = (job["config"].get("project") or {}).get("id")
        if i and scope != value:
            raise InputError(
                "为保持项目间的隔离，请只比较同一项目的文档，或同一对话中均未归类的文档。"
            )
        scope = value


def _kind(members):
    files = Counter()
    for index, _, n in members:
        files[index] += n
    return ("跨文件" if len(files) > 1 else "文件内"), any(n > 1 for n in files.values())


@dataclass
class Report:
    summary: dict
    groups: list
    checks: dict = field(default_factory=dict, repr=False)

    def page(self, scope="", category="", offset=0, limit=12):
        if scope not in ("", "cross", "within") or type(offset) is not int or offset < 0:
            raise InputError("请使用有效的筛选范围和页码。")
        if category and category not in self.summary["labels"]:
            raise InputError("本报告没有检查该字段。")
        rows, total = [], 0
        for n, (label, members) in enumerate(self.groups, 1):
            if category and label != category:
                continue
            area, within = _kind(members)
            if (scope == "cross" and area != "跨文件") or (scope == "within" and not within):
                continue
            if offset <= total < offset + limit:
                rows.append(
                    {
                        "number": n,
                        "category": label,
                        "scope": area,
                        "within": within,
                        "count": sum(m[2] for m in members),
                        "locations": [
                            {"source": self.summary["sources"][idx], "where": where, "count": count}
                            for idx, where, count in members[:15]
                        ],
                        "other_locations": max(0, len(members) - 15),
                    }
                )
            total += 1
        return {
            "groups": rows,
            "total": total,
            "offset": offset,
            "previous_offset": max(0, offset - limit) if offset else None,
            "next_offset": offset + limit if offset + limit < total else None,
        }

    def rows(self):
        for n, (category, group) in enumerate(self.groups, 1):
            area, _ = _kind(group)
            for idx, where, count in group:
                yield (n, category, area, self.summary["sources"][idx], where, count)

    def csv(self):
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow(COLUMNS)
        writer.writerows(self.rows())
        return out.getvalue().encode("utf-8-sig")

    def for_model(self):
        return self.summary | self.page(limit=5)

    def answer(self, question=""):
        lines = [f"已核对 {len(self.summary['sources'])} 份文档的正文。"]
        for label, item in self.summary["stats"].items():
            text = f"{label}可比较 {item['checked']} 项，共 {item['distinct']} 个不同值。"
            if len(self.summary["sources"]) > 1:
                text += f"其中 {item['cross']} 组跨文件相同，"
            text += f"{item['within']} 组在单份文件内重复。"
            if item["ignored"]:
                text += f"另有 {item['ignored']} 项疑似占位符或格式不完整，未参与比较。"
            lines.append(text)
        if self.groups and findings.TOPIC.search(question):
            for n, (label, group) in enumerate(self.groups[:3], 1):
                items = []
                for idx, where, count in group[:5]:
                    count_label = f"（{count} 次）" if count > 1 else ""
                    items.append(f"{self.summary['sources'][idx]} {where}{count_label}")
                lines.append(
                    f"第 {n} 组{label}在"
                    + "、".join(items)
                    + ("等位置。" if len(group) > 5 else "。")
                )
            if len(self.groups) > 3 or any(len(group) > 5 for _, group in self.groups[:3]):
                lines.append("更多位置见下方同值分组和 CSV。")
        if "姓名" in self.summary["labels"]:
            lines.append("同名不能确定为同一人。")
        return "\n".join(lines)


def build(works, labels, refs):
    """Runs one document at a time. Only short-lived keyed digests link the observations."""
    stats = {
        label: {"checked": 0, "ignored": 0, "distinct": 0, "within": 0, "cross": 0}
        for label in labels
    }
    secret = secrets.token_bytes(32)
    groups = defaultdict(Counter)
    checks = {}
    processed = 0
    for index, (ref, work) in enumerate(works):
        checkpoint()
        work.call("inspect_asset", work.inspect)
        work.call("lookup_policy", work.policy)
        file_count = 0
        for label, where, token in value_tokens(work, labels, secret):
            processed += 1
            if processed > MAX_VALUES:
                raise InputError("一次可比较 15 万个字段值，请缩小文件范围。")
            if token is None:
                stats[label]["ignored"] += 1
                continue
            file_count += 1
            stats[label]["checked"] += 1
            groups[(label, token)][index, where] += 1
        checks[ref] = dict(
            job=work.jid,
            observations=work.readings,
            locations=findings.collect(work),
            total=file_count,
            run=work.job["run"],
            scope=work.job["config"].get("project"),
        )
    public = []
    for i, ((label, _), positions) in enumerate(groups.items()):
        if not i % 1000:
            checkpoint()
        stats[label]["distinct"] += 1
        if len(positions) == 1 and next(iter(positions.values())) == 1:
            continue
        members = [(idx, where, count) for (idx, where), count in positions.items()]
        area, within = _kind(members)
        stats[label]["cross"] += int(area == "跨文件")
        stats[label]["within"] += int(within)
        public.append((label, members))
    public.sort(key=lambda g: (0 if _kind(g[1])[0] == "跨文件" else 1, g[0]))
    summary = {
        "labels": labels,
        "stats": stats,
        "sources": [refs[item["job"]] for item in checks.values()],
        "group_count": len(public),
        "positions": sum(len(g[1]) for g in public),
    }
    return Report(summary, public, checks)


def save(store, cid, tid, report):
    records = list(report.checks.values())
    source_ids = [item["job"] for item in records]
    overview = {k: v for k, v in report.summary.items() if k != "sources"} | {
        "source_ids": source_ids
    }
    payload = zlib.compress(
        json.dumps(report.groups, ensure_ascii=False, separators=(",", ":")).encode(), 3
    )
    with store.connection(True) as db:
        current = source_refs(db, cid)
        jobs = [
            dict(
                id=item["job"], kind="document", run=item["run"], config={"project": item["scope"]}
            )
            for item in records
        ]
        validate_scope(db, jobs)
        if any(jid not in current for jid in source_ids):
            raise Conflict("文件归属发生变化，请重新执行检查。")
        if not db.execute(
            "SELECT 1 FROM chat_turns WHERE id=? AND chat=? AND state='running'", (tid, cid)
        ).fetchone():
            raise Conflict("本次检查不再运行。")
        db.execute(
            "INSERT INTO chat_value_reports VALUES(?,?,?)",
            (tid, json.dumps(overview, ensure_ascii=False), payload),
        )


def public_summary(overview, refs):
    data = json.loads(overview)
    ids = data.pop("source_ids")
    if any(jid not in refs for jid in ids):
        return None
    data["sources"] = [refs[jid] for jid in ids]
    return data


def load(store, cid, tid):
    with store.connection() as db:
        row = db.execute(
            """SELECT r.overview, r.payload FROM chat_value_reports r
             JOIN chat_turns t ON t.id=r.turn WHERE t.id=? AND t.chat=? AND t.state NOT IN ('running','cancelled')""",
            (tid, cid),
        ).fetchone()
        if row is None:
            return None
        overview = public_summary(row["overview"], source_refs(db, cid))
        if overview is None:
            return None
        return Report(overview, json.loads(zlib.decompress(row["payload"])))


def require(store, cid, tid):
    report = load(store, cid, tid)
    if report is None:
        raise KeyError(tid)
    return report
