import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GENERATOR = Path(__file__).resolve().parents[1] / "scripts/offline_unity_compile/generate_projects.py"
B_GUID = "0123456789abcdef0123456789abcdef"


class AssemblyCyclesTest(unittest.TestCase):
    def generate(self, assemblies):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name, data in assemblies.items():
                path = root / "Assets" / name / f"{name}.asmdef"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({"name": name, **data}), encoding="utf-8")
                if name == "B":
                    path.with_suffix(".asmdef.meta").write_text(f"guid: {B_GUID}\n", encoding="utf-8")
            out = root / "out"
            result = subprocess.run(
                [sys.executable, GENERATOR, "--project", root, "--cache", root / "cache",
                 "--out", out, "--stubs", root / "stubs"],
                capture_output=True, text=True,
            )
            files = {p.relative_to(out).as_posix(): p.read_text(encoding="utf-8")
                     for p in out.rglob("*.csproj")}
            return result, files

    def test_reports_cycle_with_guid_reference(self):
        result, files = self.generate({
            "A": {"references": [f"GUID:{B_GUID}"]},
            "B": {"references": ["C"]},
            "C": {"references": ["A"]},
            "D": {"references": ["A"]},
        })
        self.assertEqual(result.returncode, 1)
        self.assertRegex(
            result.stderr,
            r"error: cyclic assembly references in editor pass: (A -> B -> C -> A|B -> C -> A -> B|C -> A -> B -> C)\n",
        )
        self.assertEqual(files, {})

    def test_reports_self_reference(self):
        result, _ = self.generate({"A": {"references": ["A"]}})
        self.assertEqual(result.returncode, 1)
        self.assertIn("cyclic assembly references in editor pass: A -> A", result.stderr)

    def test_reports_cycle_only_in_player_pass(self):
        result, files = self.generate({
            "A": {"references": ["B"]},
            "B": {"references": ["A"], "excludePlatforms": ["Editor"]},
        })
        self.assertEqual(result.returncode, 1)
        self.assertIn("cyclic assembly references in player pass:", result.stderr)
        self.assertFalse(any(path.startswith("player/") for path in files))

    def test_shared_dependency_is_not_a_cycle(self):
        result, files = self.generate({
            "A": {"references": ["B", "C"]},
            "B": {"references": ["D"]},
            "C": {"references": ["D"]},
            "D": {},
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        for pass_name in ("editor", "player"):
            self.assertIn(f"{pass_name}/all.csproj", files)
            self.assertIn("B.csproj", files[f"{pass_name}/proj/A/A.csproj"])
