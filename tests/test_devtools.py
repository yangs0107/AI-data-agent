"""The guide must be reproducible and local checks must not pick a live scenario."""

import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts import run_checks, sync_guide, ui_cases


class LocalChecks(unittest.TestCase):
    def test_local_matrix_excludes_live_and_remote_configuration(self):
        all_cases = list(run_checks.cases(full=True, release=True, guide=True))
        self.assertTrue(set(ui_cases.LOCAL_CASES).issubset(dict(all_cases)))
        for name, args in all_cases:
            self.assertNotIn("--live", args)
            if args[0] == "scripts/check_browser.py":
                self.assertEqual(ui_cases.parse(args[1:]).name, name)
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "example",
                "MASKING_DATA_DIR": "other",
                "DEEPSEEK_API_KEY": "example",
                "MASKING_AGENT_PROVIDER": "x",
                "PYTHONOPTIMIZE": "2",
            },
        ):
            env = run_checks.isolated_environment("qa")
        self.assertEqual(env["MASKING_DATA_DIR"], "qa")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("DEEPSEEK_API_KEY", env)
        self.assertNotIn("MASKING_AGENT_PROVIDER", env)
        self.assertNotIn("PYTHONOPTIMIZE", env)

    def test_browser_flags_fail_on_ambiguous_or_incorrect_invocations(self):
        self.assertEqual(ui_cases.parse([]).name, "advanced")
        self.assertEqual(ui_cases.parse(["--live"]).name, "chat")
        with contextlib.redirect_stderr(io.StringIO()):
            for flags in (
                ["--full"],
                ["--workspace", "--quality"],
                ["--agent"],
                ["--scr"],
                ["--unknown"],
            ):
                with self.subTest(flags=flags), self.assertRaises(SystemExit):
                    ui_cases.parse(flags)
        for name in ui_cases.LIVE_ONLY:
            self.assertTrue(ui_cases.parse(["--live", "--" + name]).live)

    def test_browser_registry_resolves_every_scenario(self):
        from importlib.util import find_spec

        for name in (*ui_cases.LOCAL_CASES, *ui_cases.LIVE_ONLY):
            if name == "advanced":
                continue
            with self.subTest(name=name):
                self.assertIsNotNone(find_spec(ui_cases.scenario_module(name)))


class Guide(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp) / "demo_1"
        self.root.mkdir()
        for folder in sync_guide.FOLDERS:
            (self.root / folder).mkdir(exist_ok=True)
        for name in (*sync_guide.BOOT, "README.md", "验收记录.md"):
            (self.root / name).write_text("example", encoding="utf-8")
        (self.root / "frontend" / "abc.js").write_text("example " + chr(96) * 4, encoding="utf-8")
        data = self.root / ".local"
        data.mkdir()
        (data / "private.py").write_text("private-test", encoding="utf-8")
        self.files = sync_guide.source_files(self.root)
        self.original = (
            "# 指南\n\n## 执行链路\n\n[示例](./demo_1/start.py)\n\n## 附录\n\n"
            + sync_guide.SNAPSHOT
        )

    def test_links_and_nested_fences_and_idempotence(self):
        result, n = sync_guide.render(self.original, self.root, self.files)
        self.assertEqual(n, 1)
        self.assertEqual(sync_guide.render(result, self.root, self.files)[0], result)
        self.assertEqual(result.count(sync_guide.OPEN), len(sync_guide.BOOT) + 1)
        self.assertNotIn("private-test", result)
        self.assertIn(chr(96) * 5 + "javascript", result)
        self.assertIn("(#learn-loop)", result)
        with self.assertRaises(ValueError):
            sync_guide.render(
                self.original.replace("/start.py", "/missing.py"), self.root, self.files
            )
        with self.assertRaises(ValueError):
            sync_guide.render(self.original.replace(sync_guide.SNAPSHOT, ""), self.root, self.files)
        with self.assertRaises(ValueError):
            sync_guide.check_links("[坏链接](#gone)", self.root)

    def test_detect_drift_between_local_and_shipped_code(self):
        path = self.root / "test.zip"
        with ZipFile(path, "w") as pack:
            for name in (*sync_guide.BOOT, "README.md", "验收记录.md", "frontend/abc.js"):
                pack.write(self.root / name, name)
        sync_guide.check_release(path, self.root, self.files)
        (self.root / "frontend" / "abc.js").write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError):
            sync_guide.check_release(path, self.root, self.files)
