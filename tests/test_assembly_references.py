import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

GENERATOR = Path(__file__).resolve().parents[1] / "scripts/offline_unity_compile/generate_projects.py"
CORE_GUID = "0123456789abcdef0123456789abcdef"


class AssemblyReferencesTest(unittest.TestCase):
    def generate(self, assets):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for path, content in assets.items():
                file = root / "Assets" / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(json.dumps(content) if isinstance(content, dict) else content, encoding="utf-8")
            out = root / "out"
            result = subprocess.run(
                [sys.executable, GENERATOR, "--project", root, "--cache", root / "cache",
                 "--out", out, "--stubs", root / "stubs"],
                capture_output=True, text=True,
            )
            sources = {
                (p.relative_to(out).parts[0], p.stem): {
                    Path(element.attrib["Include"]).relative_to(root / "Assets").as_posix()
                    for element in ET.parse(p).findall(".//Compile")
                    if Path(element.attrib["Include"]).is_relative_to(root / "Assets")
                }
                for p in out.glob("*/proj/*/*.csproj")
            }
            return result, sources

    def test_name_and_guid_references_with_nested_assembly_boundaries(self):
        result, sources = self.generate({
            "Core/Core.asmdef": {"name": "Core"},
            "Core/Core.asmdef.meta": f"guid: {CORE_GUID}\n",
            "Core/Original.cs": "class Original {}",
            "Parent/Parent.asmdef": {"name": "Parent"},
            "Parent/Keep.cs": "class Keep {}",
            "Parent/Redirect/Name.asmref": {"reference": "Core"},
            "Parent/Redirect/Child/Moved.cs": "class Moved {}",
            "Parent/Redirect/Nested/Nested.asmdef": {"name": "Nested"},
            "Parent/Redirect/Nested/Nested.cs": "class Nested {}",
            "Elsewhere/Guid.asmref": {"reference": f"GUID:{CORE_GUID}"},
            "Elsewhere/Extra.cs": "class Extra {}",
            "Elsewhere/Back/Parent.asmref": {"reference": "Parent"},
            "Elsewhere/Back/Returned.cs": "class Returned {}",
            "Loose.cs": "class Loose {}",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        for pass_name in ("editor", "player"):
            self.assertEqual(sources[pass_name, "Core"], {
                "Core/Original.cs", "Parent/Redirect/Child/Moved.cs", "Elsewhere/Extra.cs",
            })
            self.assertEqual(sources[pass_name, "Parent"], {"Parent/Keep.cs", "Elsewhere/Back/Returned.cs"})
            self.assertEqual(sources[pass_name, "Nested"], {"Parent/Redirect/Nested/Nested.cs"})
            self.assertEqual(sources[pass_name, "Assembly-CSharp"], {"Loose.cs"})

    def test_reference_inherits_editor_only_target(self):
        result, sources = self.generate({
            "Editor/Core.asmdef": {"name": "Core", "includePlatforms": ["Editor"]},
            "Extra/Core.asmref": {"reference": "Core"},
            "Extra/OnlyInEditor.cs": "class OnlyInEditor {}",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sources["editor", "Core"], {"Extra/OnlyInEditor.cs"})
        self.assertNotIn(("player", "Core"), sources)
        self.assertNotIn(("player", "Assembly-CSharp"), sources)

    def test_reports_invalid_or_missing_target_instead_of_compiling_loose_source(self):
        for data, error in [
            ({}, "expected a non-empty assembly reference"),
            ({"reference": "Unknown"}, "unknown assembly definition 'Unknown'"),
        ]:
            with self.subTest(data=data):
                result, sources = self.generate({
                    "Bad/Bad.asmref": data, "Bad/Wrong.cs": "class Wrong {}",
                })
                self.assertEqual(result.returncode, 1)
                self.assertIn("Bad.asmref", result.stderr)
                self.assertIn(error, result.stderr)
                self.assertEqual(sources, {})

    def test_reports_two_assembly_assets_in_one_folder(self):
        result, _ = self.generate({
            "Same/A.asmdef": {"name": "A"}, "Same/B.asmref": {"reference": "A"},
        })
        self.assertEqual(result.returncode, 1)
        self.assertIn("A.asmdef", result.stderr)
        self.assertIn("B.asmref", result.stderr)
