"""Versioned workspace rules applied to new file snapshots."""

import json
import uuid
from backend.documents.field_rules import FIELD_NAMES, OPTIONS, PRESETS, InputError, kind_of
from backend.rules.project_rules import SCHEMA as PROJECT_SCHEMA

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_rules(id TEXT PRIMARY KEY,target TEXT UNIQUE NOT NULL,name TEXT NOT NULL,
 method TEXT NOT NULL,enabled INTEGER NOT NULL,version INTEGER NOT NULL,description TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS workspace_scenes(kind TEXT PRIMARY KEY,enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS file_projects(job TEXT PRIMARY KEY,project TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS file_origins(job TEXT PRIMARY KEY,source TEXT NOT NULL);
CREATE VIEW IF NOT EXISTS workspace_sources AS SELECT j.id AS job,COALESCE(original.id,j.id) AS source
 FROM jobs j LEFT JOIN file_origins o ON o.job=j.id LEFT JOIN jobs original ON original.id=o.source AND original.state!='deleting';
"""
VISION = {
    "visual:car_logo": (
        "道路影像 · 车标",
        "用 YOLO11 exp4 定位通用汽车车标，命中时遮挡并独立复扫。",
    ),
    "visual:plates": ("道路影像 · 车牌", "可见车牌按帧定位并遮挡，导出后复扫。"),
    "visual:face": ("道路影像 · 人脸", "识别画面中的人脸并遮挡，核验导出帧。"),
}
DESCRIPTIONS = {
    "pseudonym": "可编辑文档按字段值生成一致代号，同项目可跨文件关联。未归类时限定于当前对话或独立源文件。图片和 PDF 仍按区域遮挡。",
    "phone_edges": "大陆手机号保留前三位和后四位，中间四位替换为 ****。",
    "email_domain": "常见邮箱的用户名替换为 ***，保留域名。",
    "last_four": "仅保留末四位，其余字符遮挡。",
    "redact": "将字段值整体遮挡。",
    "keep": "保留字段原值。",
}


def init_catalog(c):
    c.executescript(SCHEMA + PROJECT_SCHEMA)
    # Seed each new built-in field once. Subsequent restarts must respect disabled rules.
    registered = {r[0] for r in c.execute("SELECT target FROM workspace_rules")}
    additions = [
        field for field in ("bank", "address", "landline", "vin") if field not in registered
    ]
    if additions:
        for pid, _, defaults in PRESETS:
            row = c.execute("SELECT rules FROM policies WHERE id=?", (pid,)).fetchone()
            rules = json.loads(row["rules"])
            custom = {kind_of(k[6:]) for k in rules if k.startswith("field:")}
            new_rules = {
                field: defaults[field]
                for field in additions
                if field not in rules and field not in custom
            }
            if not new_rules:
                continue
            rules.update(new_rules)
            c.execute(
                "UPDATE policies SET rules=?,version=version+1 WHERE id=?",
                (json.dumps(rules, ensure_ascii=False), pid),
            )
    standard = json.loads(c.execute("SELECT rules FROM policies WHERE id='standard'").fetchone()[0])
    seeds = []
    groups = {
        "phone": "联系方式",
        "email": "联系方式",
        "landline": "联系方式",
        "address": "联系方式",
        "name": "个人信息",
        "identity": "个人信息",
        "reference": "业务标识",
        "bank": "金融信息",
        "plate": "车辆信息",
        "vin": "车辆信息",
    }
    for k, label in FIELD_NAMES.items():
        name = groups[k] + " · " + label
        method = standard.get(k) or OPTIONS[k][0]
        seeds.append((k, k, name, method, int(k in standard), 1, DESCRIPTIONS[method]))
    seeds.extend((k, k, n, "cover", 1, 1, d) for k, (n, d) in VISION.items())
    c.executemany("INSERT OR IGNORE INTO workspace_rules VALUES(?,?,?,?,?,?,?)", seeds)


def apply_snapshot(c, policy, kind, config):
    setting = c.execute("SELECT enabled FROM workspace_scenes WHERE kind=?", (kind,)).fetchone()
    if setting is not None and not setting["enabled"]:
        raise InputError("此类文件的新任务已暂停，可在 Agent 工作后台的场景管理中启用。")
    rows = [dict(r) for r in c.execute("SELECT * FROM workspace_rules ORDER BY rowid")]
    policy["knowledge"] = [r for r in rows if (r["target"] in VISION) == (kind != "document")]
    if kind != "document":
        for r in rows:
            if r["target"] in VISION and not r["enabled"]:
                config[r["target"].split(":")[1]] = False


def save_rule(store, data, rid=None):
    name = data.name.strip()
    target = data.target.strip()
    if not name or not target:
        raise InputError("请填写规则名称及适用字段。")
    if target not in VISION and target not in FIELD_NAMES:
        if kind_of(target) != "unknown":
            target = kind_of(target)
        else:
            target = "field:" + target.removeprefix("field:").strip()
            if not 6 < len(target) <= 86:
                raise InputError("字段名长度须为 1 至 80 个字符。")
    methods = ["cover"] if target in VISION else OPTIONS.get(target, OPTIONS["unknown"])
    if data.method not in methods:
        raise InputError("该字段不支持所选处理方式。")
    with store.connection(True) as c:
        if rid:
            row = c.execute("SELECT * FROM workspace_rules WHERE id=?", (rid,)).fetchone()
            if row is None:
                raise KeyError(rid)
            if row["version"] != data.version:
                raise InputError("规则版本已变更，请刷新。")
            if row["target"] != target:
                raise InputError("已有规则的适用目标不可更改。")
        elif c.execute("SELECT 1 FROM workspace_rules WHERE target=?", (target,)).fetchone():
            raise InputError("该目标已有规则，请编辑已有条目。")
        key = rid or uuid.uuid4().hex
        desc = data.description.strip() or DESCRIPTIONS.get(data.method, "遮挡并复核指定区域。")
        c.execute(
            """INSERT INTO workspace_rules VALUES(?,?,?,?,?,1,?)
          ON CONFLICT(id) DO UPDATE SET name=excluded.name,method=excluded.method,enabled=excluded.enabled,
          description=excluded.description,version=workspace_rules.version+1""",
            (key, target, name, data.method, data.enabled, desc),
        )
        if target not in VISION:
            rules = json.loads(
                c.execute("SELECT rules FROM policies WHERE id='standard'").fetchone()[0]
            )
            if data.enabled:
                rules[target] = data.method
            else:
                rules.pop(target, None)
            c.execute(
                "UPDATE policies SET rules=?,version=version+1 WHERE id='standard'",
                (json.dumps(rules, ensure_ascii=False),),
            )
    return key
