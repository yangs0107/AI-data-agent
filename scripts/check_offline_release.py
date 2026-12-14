"""Black-box acceptance of the shipping ZIP on Windows x64, with outside workspaces and outbound sockets denied."""

import json
import os
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from urllib.request import Request, urlopen
from zipfile import ZipFile

BASE = Path(__file__).resolve().parents[1]
GUARD = r"""
import os,sys,ipaddress
from pathlib import Path
old=os.path.normcase(os.path.abspath(os.environ["QA_ORIGINAL_WORKSPACE"]))+os.sep
denied=[]
def audit(event,args):
    if event=="socket.connect":
        address=args[1]
        if isinstance(address,tuple):
            host=address[0]
            if host not in ('localhost','::1','127.0.0.1'):
                denied.append(event);raise PermissionError('external network disabled in acceptance')
    if event in ('open','ctypes.dlopen') and args and isinstance(args[0],str):
        path=os.path.normcase(os.path.abspath(args[0]))
        if path.startswith(old):
            denied.append(event);raise PermissionError('source workspace disabled in acceptance')
sys.addaudithook(audit)
import start
target=start.prepare()
import agents,uvicorn,onnxruntime,rapidocr,av,cv2,openpyxl,docx,pptx,xlsxwriter,pypdfium2,mcp,yaml,httpx2,jsonschema
for mod in (agents,uvicorn,onnxruntime,rapidocr,av,cv2,openpyxl,docx,pptx,xlsxwriter,pypdfium2,mcp,yaml,httpx2,jsonschema):
    assert Path(mod.__file__).resolve().is_relative_to(start.ROOT),mod.__name__
from backend.gateway.http_server import app
import threading
def stop_when_done():
    import time
    while not (start.ROOT/'acceptance.done').is_file(): time.sleep(.15)
    server.should_exit=True
server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=int(sys.argv[1]),log_level='error'))
threading.Thread(target=stop_when_done,daemon=True).start()
server.run()
assert not denied,denied
"""


def check_extensions(req, base):
    """Prove a relocated copy reads SKILL.md and runs a real local MCP session."""

    def post(path, body):
        return json.loads(
            req(path, json.dumps(body, ensure_ascii=False).encode(), "application/json")
        )

    catalogue = json.loads(req("/api/extensions"))
    assert (
        len(catalogue["builtins"]) == 3 and not catalogue["skills"] and not catalogue["connections"]
    )
    assert b"SKILL.md" in req("/static/extensions/skill-editor.js")
    package = post(
        "/api/skills",
        dict(
            source="---\nname: offline-review\ndescription: 便携验收\nmetadata:\n  yinmo-mode: inspect\n---\n仅检查附件。\n"
        ),
    )
    assert package["constraints"]["mode"] == "inspect"
    assert b"offline-review" in req("/api/skills/" + package["id"] + "/export?format=md")
    url = base + "/integrations/mcp"
    listing = post("/api/mcp/discover", {"url": url})
    tool = next(t for t in listing["tools"] if t["name"] == "list_rules")
    binding = post(
        "/api/mcp/connections",
        {
            "url": url,
            "name": "离线清单",
            "allowed": ["list_rules"],
            "fingerprints": {"list_rules": tool["fingerprint"]},
        },
    )
    result = post(
        "/api/mcp/connections/" + binding["id"] + "/test",
        {"version": binding["version"], "tool": "list_rules", "arguments": {}},
    )
    assert result["text"] and not result["truncated"]
    assert json.loads(req("/api/extensions"))["activity"][0]["status"] == "ok"
    print("portable Skill import, ZIP-free export and MCP discovery/call passed", flush=True)


def main():
    bundle = BASE / "发布" / "AI-data-agent-2.3.0-windows-x64.zip"
    with tempfile.TemporaryDirectory(prefix="yinmo-standalone-") as tmp:
        root = Path(tmp) / "新位置" / "demo_1"
        with ZipFile(bundle) as z:
            assert z.testzip() is None
            assert not any(
                set(Path(n).parts) & {".local", ".git", "__pycache__"} for n in z.namelist()
            )
            z.extractall(root)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(os.environ)
        for key in (
            "OPENAI_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENAI_BASE_URL",
            "MASKING_DATA_DIR",
            "MASKING_AGENT_MODEL",
            "PYTHONPATH",
            "PYTHONHOME",
        ):
            env.pop(key, None)
        env.update(
            PATH=str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32"),
            MASKING_OCR_MODEL_DIR="Z:/absent-original-models",
            QA_ORIGINAL_WORKSPACE=str(BASE.parent.parent),
            PIP_NO_INDEX="1",
            HTTP_PROXY="http://127.0.0.1:9",
            HTTPS_PROXY="http://127.0.0.1:9",
            NO_PROXY="localhost,127.0.0.1",
        )
        base = f"http://127.0.0.1:{port}"

        def req(path, data=None, ctype=None):
            headers = {"Content-Type": ctype} if ctype else {}
            with urlopen(Request(base + path, data=data, headers=headers), timeout=15) as r:
                return r.read()

        with (root / "acceptance.log").open("w", encoding="utf-8") as log:
            proc = subprocess.Popen(
                [str(root / "offline/python/python.exe"), "-X", "utf8", "-c", GUARD, str(port)],
                cwd=root,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                until = time.monotonic() + 160
                while True:
                    if proc.poll() is not None:
                        raise RuntimeError("portable startup failed")
                    try:
                        info = json.loads(req("/api/info"))
                        break
                    except OSError:
                        if time.monotonic() > until:
                            raise
                        time.sleep(0.3)
                assert info["workspace_type"] == "yinmo-chat" and not info["sdk_available"]
                assert b"/static/chat/chat.js" in req("/")
                assert info["version"] == "2.3"
                check_extensions(req, base)
                quality = json.loads(req("/api/quality"))
                assert quality["release"]["build"] == quality["build"]
                assert quality["release"]["passed"] == quality["release"]["total"]
                assert not quality["items"]
                run = json.loads(req("/api/quality/runs", b'{"mode":"quick"}', "application/json"))
                limit = time.monotonic() + 120
                while True:
                    assessment = json.loads(req("/api/quality/runs/" + run["id"]))
                    if assessment["state"] not in ("queued", "running"):
                        break
                    if time.monotonic() > limit:
                        raise TimeoutError("offline diagnostics")
                    time.sleep(0.2)
                assert assessment["state"] == "done", assessment.get("problem")
                assert (
                    assessment["checked"]
                    == assessment["passed"]
                    == sum(quality["modes"]["quick"]["groups"].values())
                )
                assert not json.loads(req("/api/jobs"))
                print("offline self-check", assessment["passed"], "cases", flush=True)
                from urllib.error import HTTPError

                try:
                    req(
                        "/api/chats/" + uuid.uuid4().hex + "/turns",
                        ("client_key=" + uuid.uuid4().hex + "&text=hello").encode(),
                        "application/x-www-form-urlencoded",
                    )
                except HTTPError as exc:
                    assert exc.code == 422
                else:
                    raise AssertionError("无模型时不应伪装完成聊天")
                code = json.dumps(
                    dict(name="合成供应商", prefix="SUP-", alphabet="digits", width=6)
                ).encode("utf-8")
                rule = json.loads(req("/api/code-rules", code, "application/json"))
                assert rule["version"] == 1 and "prefix" not in rule
                uploads = {
                    "jsonl": (
                        b'{"user":{"phone":"13800000001","vendor":"SUP-098765"}}\r\n\r\n{"email":"qa@example.test"}\r\n',
                        b'{"user":{"phone":"138****0001","vendor":"***"}}\r\n\r\n{"email":"***@example.test"}\r\n',
                    ),
                    "tsv": (
                        "姓名\t手机号\t工单号\r\n合成人\t13800000001\t13900001111\r\n".encode(
                            "gbk"
                        ),
                        "姓名\t手机号\t工单号\r\n***\t138****0001\t13900001111\r\n".encode("gbk"),
                    ),
                }
                for kind in ("document", *uploads, "image", "video", "xlsx", "docx", "pptx", "pdf"):
                    if kind in uploads:
                        boundary = uuid.uuid4().hex
                        headers = (
                            f"--{boundary}\r\n"
                            f'Content-Disposition: form-data; name="file"; filename="service.{kind}"\r\n'
                            "Content-Type: application/octet-stream\r\n\r\n"
                        ).encode("ascii")
                        body = headers + uploads[kind][0] + f"\r\n--{boundary}--\r\n".encode()
                        response = json.loads(
                            req("/api/jobs", body, f"multipart/form-data; boundary={boundary}")
                        )
                    else:
                        response = json.loads(
                            req("/api/samples/" + kind + "?face=true&ocr=true&plates=true", b"")
                        )
                    path = "/api/jobs/" + response["id"]
                    req(path + "/execute", b"{}", "application/json")
                    limit = time.monotonic() + 180
                    while True:
                        job = json.loads(req(path))
                        if job["state"] != "running":
                            break
                        if time.monotonic() > limit:
                            raise TimeoutError(kind)
                        time.sleep(0.25)
                    assert job["state"] == "verified", job["progress"]
                    data = req(path + "/download")
                    report = job["report"]
                    if kind in uploads:
                        assert report["passed"] and data == uploads[kind][1], kind
                    elif kind in ("xlsx", "docx", "pptx", "pdf"):
                        layout = json.loads(req(path + "/preview?layout=true"))
                        assert layout["type"] == kind and report["passed"]
                        if kind == "pptx":
                            assert (
                                layout["total"] == 3 and report["structure"]["hidden_slides"] == 1
                            )
                            assert json.loads(req(path + "/preview?layout=true&page=3"))["hidden"]
                        if kind == "pdf":
                            assert data.startswith(b"%PDF-") and report["verified_pages"] == 2
                            assert req(path + "/preview?page=2").startswith(b"\x89PNG")
                        else:
                            assert data.startswith(b"PK") and b"138****0001" in req(
                                path + "/preview"
                            )
                    elif kind == "document":
                        assert (
                            b"138****0001" in data
                            and b"***@example.test" in data
                            and b"13900001111" in data
                        )
                    else:
                        assert (
                            report["plate_detection"]
                            and report["residual_plate_checks"] == report["frames"]
                        )
                        assert (
                            report["car_logo_detection"]
                            and report["rescans"]["车标"] == report["frames"]
                        )
                        assert report["hits"].get("敏感文字", 0) > 0
                        if kind == "video":
                            assert (
                                report["covered_frames"] == report["frames"] == 24
                                and report["audio_removed"]
                            )
                    print(
                        kind,
                        {
                            k: report[k]
                            for k in ("passed", "changed", "frames", "verified_pages")
                            if k in report
                        },
                        len(data),
                        "bytes",
                        flush=True,
                    )
                assert json.loads(req("/api/operations"))["total"] == 0
                (root / "acceptance.done").touch()
                assert proc.wait(timeout=25) == 0
            except BaseException:
                log.flush()
                print(
                    (root / "acceptance.log").read_text(encoding="utf-8", errors="replace")[-2000:]
                )
                raise
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=15)
        print(
            "Fresh copy passed with embedded Python, local wheels and bundled ONNX models; offline tools use no cloud key, system Python or original workspace."
        )


if __name__ == "__main__":
    main()
