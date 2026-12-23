"""Validate the SARIF format without Unity, a real compiler or network access."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import unity_meta
import offline_shader_compile as shader


class SarifTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = Path.cwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.tmp.name)
        self.assets = Path("nested project/Assets")
        self.assets.mkdir(parents=True)

    def report(self, check, args, status):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(check([*args, "--sarif"]), status)
        log = json.loads(stdout.getvalue())
        self.assertEqual(log["version"], "2.1.0")
        self.assertEqual(log["$schema"], "https://json.schemastore.org/sarif-2.1.0.json")
        self.assertEqual(len(log["runs"]), 1)
        run = log["runs"][0]
        ids = {rule["id"] for rule in run["tool"]["driver"]["rules"]}
        for result in run["results"]:
            self.assertIn(result["ruleId"], ids)
            self.assertEqual(result["level"], "error")
            self.assertTrue(result["message"]["text"])
            location = result["locations"][0]["physicalLocation"]
            self.assertEqual(location["artifactLocation"]["uriBaseId"], "%SRCROOT%")
            self.assertIn("%SRCROOT%", run["originalUriBaseIds"])
        return run

    def test_meta_missing_orphan_duplicate_and_fix(self):
        (self.assets / "missing #1.cs").touch()
        (self.assets / "orphan.cs.meta").touch()
        for name in ("a", "b"):
            (self.assets / (name + ".txt")).touch()
            (self.assets / (name + ".txt.meta")).write_text(
                "fileFormatVersion: 2\nguid: " + "a" * 32 + "\n", encoding="utf-8"
            )
        args = ["--assets", str(self.assets)]
        run = self.report(unity_meta.main, args, 1)
        found = {(r["ruleId"], r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"])
                 for r in run["results"]}
        self.assertEqual(found, {
            ("missing-meta", "nested%20project/Assets/missing%20%231.cs"),
            ("orphaned-meta", "nested%20project/Assets/orphan.cs.meta"),
            ("duplicate-guid", "nested%20project/Assets/a.txt.meta"),
            ("duplicate-guid", "nested%20project/Assets/b.txt.meta"),
        })
        self.assertTrue(run["invocations"][0]["executionSuccessful"])
        fixed = self.report(unity_meta.main, [*args, "--fix", "--delete-orphans"], 1)
        self.assertEqual({r["ruleId"] for r in fixed["results"]}, {"duplicate-guid"})
        (self.assets / "b.txt.meta").write_text(
            "fileFormatVersion: 2\nguid: " + "b" * 32 + "\n", encoding="utf-8"
        )
        self.assertEqual(self.report(unity_meta.main, args, 0)["results"], [])

    def test_meta_missing_assets_is_execution_failure(self):
        run = self.report(unity_meta.main, ["--assets", "not-present"], 2)
        self.assertEqual(run["results"], [])
        invocation = run["invocations"][0]
        self.assertFalse(invocation["executionSuccessful"])
        self.assertIn("Assets directory not found", invocation["toolExecutionNotifications"][0]["message"]["text"])

    def test_shader_locations_deduplicate_and_include_project_path(self):
        source = self.assets / "Sample shader.shader"
        source.write_text("HLSLPROGRAM\n#pragma vertex vert\n#pragma fragment frag\nENDHLSL\n",
                          encoding="utf-8")
        def fail(job, *args):
            return job, 1, f"{source.resolve()}:3:5: error: invalid identifier"

        with patch.object(shader, "find_compiler", return_value=(Path("dxc"), "test")), \
             patch.object(shader, "run_job", side_effect=fail):
            run = self.report(shader.main, ["--project", str(self.assets.parent), "--verbose"], 1)
        self.assertEqual(len(run["results"]), 1)
        result = run["results"][0]
        self.assertEqual(result["ruleId"], "shader-error")
        location = result["locations"][0]["physicalLocation"]
        self.assertEqual(location["artifactLocation"]["uri"], "nested%20project/Assets/Sample%20shader.shader")
        self.assertEqual(location["region"], {"startLine": 3, "startColumn": 5})

    def test_shader_skip_required_compiler_and_source_parse_error(self):
        args = ["--project", str(self.assets.parent), "--compiler", "none"]
        skipped = self.report(shader.main, args, 0)
        self.assertEqual(skipped["results"], [])
        self.assertEqual(skipped["invocations"][0]["toolExecutionNotifications"][0]["level"], "warning")
        required = self.report(shader.main, [*args, "--require-compiler"], 2)
        self.assertEqual(required["results"], [])
        self.assertFalse(required["invocations"][0]["executionSuccessful"])
        (self.assets / "Broken.shader").write_text("\nHLSLPROGRAM\n", encoding="utf-8")
        with patch.object(shader, "find_compiler", return_value=(Path("dxc"), "test")):
            broken = self.report(shader.main, ["--project", str(self.assets.parent)], 1)
        physical = broken["results"][0]["locations"][0]["physicalLocation"]
        self.assertEqual(physical["region"], {"startLine": 2})

    def test_formats_are_mutually_exclusive(self):
        for check in (unity_meta.main, shader.main):
            with self.assertRaises(SystemExit) as raised, patch("sys.stderr", new_callable=io.StringIO):
                check(["--json", "--sarif"])
            self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
