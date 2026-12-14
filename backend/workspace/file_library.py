"""Read-only project discovery for the Agent and the file library. IDs never enter model inputs."""

from collections import Counter
from datetime import date, datetime

from backend.agent.intent_parser import disclosure_safe
from backend.agent.model_context import file_label, project_label
from backend.rules import project_rules

# A read-only lookup may create a temporary copy of a source. Prefer the most recent
# actual processing attempt over copies that have never been claimed.
SOURCE_ROWS = """
WITH attempts AS (
  SELECT w.source,j.id AS latest,j.updated,j.runtime,j.state,
         row_number() OVER(
           PARTITION BY w.source
           ORDER BY (j.state='running') DESC, (j.run!='') DESC, (j.id=w.source AND j.run='') DESC,
                    j.updated DESC,j.rowid DESC
         ) AS priority
  FROM workspace_sources w JOIN jobs j ON j.id=w.job WHERE j.state!='deleting'
)
SELECT s.id,s.filename,s.kind,s.ext,s.created,a.updated,a.runtime,
       CASE WHEN a.state='verified' AND d.state NOT IN ('direct','approved') THEN d.state
            WHEN a.state='verified' AND d.state IS NULL THEN 'blocked'
            ELSE a.state END AS state,
       p.id AS project,p.name AS project_name
  FROM attempts a JOIN jobs s ON s.id=a.source JOIN jobs j ON j.id=a.latest
  LEFT JOIN delivery_status d ON d.job=j.id AND d.path=j.output AND d.digest=j.digest
  LEFT JOIN file_projects fp ON fp.job=s.id LEFT JOIN projects p ON p.id=fp.project
 WHERE a.priority=1 AND s.state!='deleting' ORDER BY s.created DESC,s.rowid DESC
"""


def sources(db):
    return [dict(r) for r in db.execute(SOURCE_ROWS)]


def selection(row, requirements):
    """Only the local dispatcher sees this binding. The model receives an L reference."""
    return {
        "source": row["id"],
        "project": row["project"],
        "state": row["state"],
        "updated": row["updated"],
        "requirements": requirements.get(row["project"], {}).get("version", 0),
    }


def validate_selection(db, expected):
    if not expected:
        return
    from backend.workspace.job_store import Conflict

    wanted = {s["source"] for s in expected}
    rules = project_rules.all_settings(db)
    current = {r["id"]: selection(r, rules) for r in sources(db) if r["id"] in wanted}
    if any(current.get(item["source"]) != item for item in expected):
        raise Conflict("查询后文件的状态、项目归属或要求已变化，未按旧清单执行。请重新查询文件库。")


def _date(value):
    return datetime.fromtimestamp(value).date()


class WorkspaceIndex:
    """A stable, turn-local snapshot. Each L reference is bound to a single source."""

    def __init__(self, store):
        self.store = store
        self.projects = {}
        self.local_names = {}
        self._files = None
        self.refs = {}
        self.selections = {}
        self.reverse = {}

    def load(self):
        if self._files is not None:
            return self._files
        with self.store.connection() as db:
            db.execute("BEGIN")
            self.projects["P0"] = {"id": None, "name": "未归类"}
            self.requirements = project_rules.all_settings(db)
            for i, row in enumerate(db.execute("SELECT id,name FROM projects ORDER BY rowid"), 1):
                self.projects[f"P{i}"] = {"id": row["id"], "name": project_label(row["name"])}
                self.local_names[row["id"]] = disclosure_safe(row["name"])
            self._files = sources(db)
        return self._files

    def _project(self, query):
        if not query or not query.strip() or query.strip() in ("全部", "全部项目", "all"):
            return None
        query = query.strip()
        if query in self.projects:
            return self.projects[query]
        matched = [p for p in self.projects.values() if p["name"].casefold() == query.casefold()]
        if not matched:
            matched = [
                p
                for p in self.projects.values()
                if query.casefold() in self.local_names.get(p["id"], p["name"]).casefold()
            ]
        if len(matched) != 1:
            raise ValueError("项目名不唯一或未找到，请查询项目清单后确认。")
        return matched[0]

    def overview(self):
        files = self.load()
        by_project = {p["id"]: Counter() for p in self.projects.values()}
        for item in files:
            by_project[item["project"]][item["state"]] += 1
        items = []
        for ref, project in self.projects.items():
            counts = by_project[project["id"]]
            if ref == "P0" and not counts:
                continue
            items.append(
                {
                    "ref": ref,
                    "name": project["name"],
                    "files": sum(counts.values()),
                    "status": dict(counts),
                    "requirements": project_rules.summary(self.requirements.get(project["id"])),
                }
            )
        return {
            "today": date.today().isoformat(),
            "source_count": len(files),
            "project_count": len(self.projects) - 1,
            "by_kind": dict(Counter(f["kind"] for f in files)),
            "projects": items[:80],
            "truncated": len(items) > 80,
        }

    def _reference(self, item):
        jid = item["id"]
        if jid not in self.reverse:
            ref = f"L{len(self.refs) + 1}"
            self.refs[ref] = jid
            self.selections[ref] = selection(item, self.requirements)
            self.reverse[jid] = ref
        return self.reverse[jid]

    def search(
        self, *, filename="", project="", kind="", ext="", state="", since="", until="", limit=6
    ):
        files = self.load()
        try:
            group = self._project(project)
            start = date.fromisoformat(since) if since else date.min
            end = date.fromisoformat(until) if until else date.max
        except ValueError:
            return {"error": "请核对项目名或日期，日期格式为 YYYY-MM-DD。", "items": []}
        if end < start:
            return {"error": "截止日期早于起始日期。", "items": []}
        token = filename.strip().casefold()
        ext = ext.lower().lstrip(".")
        selected = []
        for item in files:
            if group and item["project"] != group["id"]:
                continue
            if kind and kind != "all" and item["kind"] != kind:
                continue
            if state and state != "all" and item["state"] != state:
                continue
            if ext and ext != "all" and item["ext"] != ext:
                continue
            if (
                token
                and token not in disclosure_safe(item["filename"]).casefold()
                and token not in file_label(item["filename"]).casefold()
            ):
                continue
            if not start <= _date(item["created"]) <= end:
                continue
            selected.append(item)
        too_many = len(selected) > limit
        rows = []
        for item in selected[:limit]:
            rows.append(
                {
                    "ref": None if too_many else self._reference(item),
                    "name": file_label(item["filename"]),
                    "kind": item["kind"],
                    "format": item["ext"],
                    "state": item["state"],
                    "project": project_label(item["project_name"]),
                    "requirements": project_rules.summary(self.requirements.get(item["project"])),
                    "uploaded": _date(item["created"]).isoformat(),
                }
            )
        result = {
            "matched": len(selected),
            "items": rows,
            "by_state": dict(Counter(i["state"] for i in selected)),
        }
        if too_many:
            result["clarify"] = (
                "匹配文件超过本轮上限，请缩小日期、名称或格式范围。预览清单不能作为完整的处理范围。"
            )
        return result
