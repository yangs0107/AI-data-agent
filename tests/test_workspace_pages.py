import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.delivery.masking_service import claim, execute
from backend.gateway.http_server import make_app


class WorkspacePages(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = make_app(self.temp.name)
        self.c = TestClient(self.app, base_url="http://127.0.0.1:8001")
        self.c.__enter__()

    def tearDown(self):
        self.c.__exit__(None, None, None)
        self.temp.cleanup()

    def upload(self, name="c.txt", body="手机号=13800000001"):
        result = self.c.post("/api/jobs", files={"file": (name, body.encode())})
        self.assertEqual(result.status_code, 201, result.text)
        return result.json()["id"]

    def test_rule_edits_are_versioned_and_apply_to_new_files(self):
        first = self.upload()
        rule = next(r for r in self.c.get("/api/knowledge").json() if r["target"] == "phone")
        changed = rule | {"method": "redact", "description": "整体遮挡"}
        self.assertEqual(self.c.put("/api/knowledge/" + rule["id"], json=changed).status_code, 200)
        self.assertEqual(self.c.put("/api/knowledge/" + rule["id"], json=changed).status_code, 422)
        second = self.upload()
        for jid, method in [(first, "phone_edges"), (second, "redact")]:
            self.assertEqual(
                self.c.get("/api/jobs/" + jid).json()["policy"]["rules"]["phone"], method
            )
        rule = next(r for r in self.c.get("/api/knowledge").json() if r["target"] == "phone")
        self.c.put("/api/knowledge/" + rule["id"], json=rule | {"enabled": False})
        third = self.upload()
        self.assertNotIn("phone", self.c.get("/api/jobs/" + third).json()["policy"]["rules"])
        result = self.c.post(
            "/api/knowledge", json={"name": "业务字段", "target": "内线", "method": "redact"}
        )
        self.assertEqual(result.status_code, 201)
        custom = self.upload(body="内线=客户说明 13800000001")
        self.assertEqual(
            self.c.get("/api/jobs/" + custom).json()["policy"]["rules"]["field:内线"], "redact"
        )
        store = self.app.state.store
        claim(store, custom, "执行", "local", {})
        execute(store, custom, "执行", "local")
        self.assertEqual(
            self.c.get("/api/jobs/" + custom + "/download").content, "内线=***".encode()
        )

    def test_projects_scenes_and_real_results(self):
        j = self.upload()
        project = self.c.post("/api/projects", json={"name": "验收"}).json()["id"]
        self.c.post("/api/projects/assign", json={"ids": [j], "project": project})
        store = self.app.state.store
        claim(store, j, "确定执行", "local", {})
        execute(store, j, "确定执行", "local")
        snapshot = self.c.get("/api/portal").json()
        self.assertEqual(snapshot["files"][0]["project_name"], "验收")
        self.assertEqual(
            self.c.get(snapshot["outputs"][0]["url"]).content, "手机号=138****0001".encode()
        )
        self.c.put("/api/scenes/document", json={"enabled": False})
        self.assertEqual(
            self.c.post("/api/jobs", files={"file": ("b.txt", b"phone=13800000001")}).status_code,
            422,
        )
        self.assertEqual(self.c.get(snapshot["outputs"][0]["url"]).status_code, 200)

    def test_disabled_custom_rule_waits_even_if_value_contains_a_phone(self):
        name = "列" * 80
        result = self.c.post(
            "/api/knowledge", json={"name": "自定义", "target": name, "method": "redact"}
        )
        self.assertEqual(result.status_code, 201)
        rule = self.c.get("/api/knowledge").json()[-1]
        result = self.c.put("/api/knowledge/" + rule["id"], json=rule | {"enabled": False})
        self.assertEqual(result.status_code, 200)
        jid = self.upload("customer.csv", name + "\n来电13800000001")
        store = self.app.state.store
        claim(store, jid, "执行", "local", {})
        execute(store, jid, "执行", "local")
        self.assertEqual(store.get(jid)["state"], "needs_input")
        self.assertEqual(self.c.get("/api/jobs/" + jid + "/download").status_code, 409)

    def test_failed_run_without_conversation_has_no_receipt_link(self):
        auto = self.app.state.automations
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            run = auto.submit("contact-template", "manual-test", manual=True)
            self.assertTrue(run)
            for _ in range(100):
                task = next(t for t in auto.items() if t["id"] == "contact-template")
                last = task["history"][0]
                if last["state"] == "failed":
                    break
                time.sleep(0.02)
            self.assertEqual(last["state"], "failed")
            self.assertFalse(last["turn"])
            self.assertTrue(last["note"])

    def test_mcp_protocol(self):
        headers = {"Accept": "application/json, text/event-stream"}

        def call(method, params, seq):
            r = self.c.post(
                "/integrations/mcp",
                headers=headers | {"Mcp-Method": method},
                json={"jsonrpc": "2.0", "id": seq, "method": method, "params": params},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("error", r.json())
            return r.json()["result"]

        hello = call(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "qa", "version": "1"},
            },
            1,
        )
        headers["MCP-Protocol-Version"] = hello["protocolVersion"]
        self.assertEqual(
            {t["name"] for t in call("tools/list", {}, 2)["tools"]}, {"list_rules", "task_status"}
        )
        result = call("tools/call", {"name": "list_rules", "arguments": {}}, 3)
        self.assertFalse(result.get("isError", False))

    def test_automation_triggers_share_the_agent_and_deduplicate(self):
        from backend.workspace import automation

        def fake(chats, cid, tid, prompt, profile, sources):
            self.assertEqual(len(sources), 1)
            chats.finish(cid, tid, "需要补充规则", "needs_input")

        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"}),
            patch.object(automation, "process_turn", side_effect=fake) as routed,
        ):

            def task(trigger, **extra):
                r = self.c.post(
                    "/api/automations",
                    json={
                        "name": "验收",
                        "prompt": "生成外发版",
                        "trigger": trigger,
                        "kind": "document",
                        **extra,
                    },
                )
                self.assertEqual(r.status_code, 201, r.text)
                return r.json()["id"]

            tid = task("upload")
            j = self.upload()
            self.app.state.automations.uploaded(j)
            self.c.put("/api/automations/" + tid + "/enabled", json={"enabled": False})
            self.upload()
            manual = task("manual")
            self.assertEqual(self.c.post("/api/automations/" + manual + "/run").status_code, 202)
            once = task("once", due=time.time() + 1)
            for _ in range(100):
                tasks = {t["id"]: t for t in self.c.get("/api/automations").json()}
                if all(
                    tasks[k]["history"] and tasks[k]["history"][0]["state"] == "needs_input"
                    for k in (tid, manual, once)
                ):
                    break
                time.sleep(0.08)
            self.assertEqual(routed.call_count, 3)
            self.assertEqual(len(tasks[tid]["history"]), 1)
            self.assertEqual(tasks[once]["enabled"], 0)
            self.assertTrue(tasks[once]["fired"])
            self.assertTrue(tasks[manual]["history"][0]["turn"])
            self.assertEqual(len(self.c.get("/api/jobs?sources_only=true").json()), 4)
            self.assertEqual(len(self.c.get("/api/jobs").json()), 5)
            self.assertEqual(
                self.c.get("/api/chats/" + tasks[manual]["history"][0]["chat"]).status_code, 200
            )
