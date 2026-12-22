#!/usr/bin/env python3
"""Writes throwaway .csproj files that compile every asmdef under unity/Assets against Unity's own DLLs.

Called by scripts/offline_unity_compile.sh. Standard library only. It never writes inside the repository.

    generate_projects.py --project unity --cache CACHE --out WORK --stubs scripts/offline_unity_compile

It makes two passes, as Unity itself compiles the game twice:
  editor  every assembly, with UNITY_EDITOR and the test defines (what the editor and the test runner use)
  player  the Windows player's assemblies: no Editor assemblies, no tests, no UNITY_EDITOR, no UnityEditor DLLs
Each pass gets a folder under WORK with one csproj per assembly and an all.csproj that references them all.
"""
import argparse, glob, json, os, re, sys
from graphlib import CycleError, TopologicalSorter
from xml.sax.saxutils import escape, quoteattr

PLAYER_PLATFORMS = {"WindowsStandalone64", "Standalone"}
EDITOR_ONLY = {"Editor"}
ASM_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
DEFINE_SYMBOL_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def validate_asm_name(name, source):
    """Ensure an .asmdef assembly name is a safe identifier with no path traversal or XML characters."""
    if not isinstance(name, str) or not ASM_NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"invalid assembly name {name!r} in {source}")
    return name


def validate_define_symbol(symbol, source):
    """Ensure a preprocessor define symbol is a valid C# identifier."""
    if not isinstance(symbol, str) or not DEFINE_SYMBOL_RE.fullmatch(symbol):
        raise ValueError(f"invalid define symbol {symbol!r} in {source}")
    return symbol


def safe_csproj_path(proj_root, name):
    """Compute a .csproj path under proj_root and verify it cannot escape proj_root."""
    root = os.path.abspath(proj_root)
    candidate = os.path.abspath(os.path.join(root, name, name + ".csproj"))
    if os.path.commonpath([root, candidate]) != root or candidate == root:
        raise ValueError(f"assembly output path for {name!r} escapes {root}")
    return candidate


def link_path(f, root):
    """The path a source file shows under its project: relative to the assembly's root when it sits inside it,
    otherwise its file name. os.path.relpath raises ValueError on Windows when the two are on different drives
    (the repository's stubs on W: and the cache on C:), and such a file is outside the root too."""
    try:
        rel = os.path.relpath(f, root)
    except ValueError:
        return os.path.basename(f)
    return os.path.basename(f) if rel.startswith("..") else rel


def unity_version_defines():
    out = ["UNITY_5_3_OR_NEWER", "UNITY_5_4_OR_NEWER", "UNITY_5_5_OR_NEWER", "UNITY_5_6_OR_NEWER"]
    for year, minors in ((2017, 4), (2018, 4), (2019, 4), (2020, 3), (2021, 3), (2022, 3)):
        out.append("UNITY_%d_OR_NEWER" % year)
        out += ["UNITY_%d_%d_OR_NEWER" % (year, m) for m in range(1, minors + 1)]
    out.append("UNITY_6000_0_OR_NEWER")
    out += ["UNITY_6000_%d_OR_NEWER" % m for m in range(0, 4)]
    out.append("UNITY_6000_OR_NEWER")
    return out


BASE_DEFINES = unity_version_defines() + [
    "UNITY_STANDALONE", "UNITY_STANDALONE_WIN", "ENABLE_MONO", "ENABLE_INPUT_SYSTEM",
    "UNITY_ASSERTIONS", "DEBUG", "TRACE"]
EDITOR_DEFINES = ["UNITY_EDITOR", "UNITY_EDITOR_64", "UNITY_EDITOR_WIN", "UNITY_INCLUDE_TESTS", "UNITY_TESTS_FRAMEWORK"]

HEADER = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>netstandard2.1</TargetFramework>
    <LangVersion>9.0</LangVersion>
    <!-- Unity never passes an assembly's references on to the assemblies that reference it, so neither may we:
         a test asmdef that forgets Unity.InputSystem must fail here as it fails in Unity. -->
    <DisableTransitiveProjectReferences>true</DisableTransitiveProjectReferences>
    <AssemblyName>{name}</AssemblyName>
    <RootNamespace>{name}</RootNamespace>
    <AllowUnsafeBlocks>{unsafe}</AllowUnsafeBlocks>
    <GenerateAssemblyInfo>false</GenerateAssemblyInfo>
    <EnableDefaultCompileItems>false</EnableDefaultCompileItems>
    <Nullable>disable</Nullable>
    <ImplicitUsings>disable</ImplicitUsings>
    <TreatWarningsAsErrors>false</TreatWarningsAsErrors>
    <NoWarn>$(NoWarn);CS0618;CS0649;CS0414;CS0169;CS0067;CS8981;CS1591;CS0109;CS0108;CS0660;CS0661;NU1701;NETSDK1138</NoWarn>
    <DefineConstants>{defines}</DefineConstants>
    <OutputPath>{outdir}</OutputPath>
    <AppendTargetFrameworkToOutputPath>false</AppendTargetFrameworkToOutputPath>
    <ProduceReferenceAssembly>false</ProduceReferenceAssembly>
  </PropertyGroup>
"""


class Asm:
    def __init__(self, name, root, data=None, kind="project", path=None):
        self.name, self.root, self.data, self.kind, self.path = name, root, data or {}, kind, path
        self.refs = []          # asm names
        self.dlls = []          # extra precompiled dll paths
        self.includes = []      # (dir, [excluded dirs]) or explicit file globs
        self.excludes = []
        self.files = []
        self.unsafe = bool(self.data.get("allowUnsafeCode", False))
        self.engine = not self.data.get("noEngineReferences", False)
        self.editor = False
        self.defines = []
        self.stub_only = False


def read_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--cache", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--stubs", required=True)
    a = ap.parse_args()
    project, cache, out, stubs = [os.path.abspath(p) for p in (a.project, a.cache, a.out, a.stubs)]
    assets = os.path.join(project, "Assets")
    managed = os.path.join(cache, "Managed")
    pkg_is = os.path.join(cache, "inputsystem", "package")
    pkg_tf = os.path.join(cache, "test-framework")
    nunit = os.path.join(cache, "nunit.framework.dll")
    newtonsoft = os.path.join(managed, "Newtonsoft.Json.dll")

    # --- packages the project has, for versionDefines -------------------------------------------
    manifest_path = os.path.join(project, "Packages", "manifest.json")
    manifest = read_json(manifest_path).get("dependencies", {}) if os.path.isfile(manifest_path) else {}
    packages = set(manifest) | {"Unity"}

    # --- find project asmdefs and asmrefs -------------------------------------------------------------------
    asmdefs, asmrefs = [], []
    for dirpath, dirnames, filenames in os.walk(assets):
        dirnames[:] = [d for d in dirnames if not d.endswith("~") and not d.startswith(".")]
        for fn in filenames:
            if fn.endswith(".asmdef"):
                asmdefs.append(os.path.join(dirpath, fn))
            elif fn.endswith(".asmref"):
                asmrefs.append(os.path.join(dirpath, fn))
    guid_to_name = {}
    project_asms = {}
    folder_owners = {}
    assembly_assets = {}

    def register_folder(path, asm):
        folder = os.path.dirname(path)
        if folder in assembly_assets:
            raise ValueError(f"multiple assembly assets in {folder}: {assembly_assets[folder]} and {path}")
        assembly_assets[folder] = path
        folder_owners[folder] = asm

    for path in asmdefs:
        data = read_json(path)
        if not isinstance(data, dict):
            raise ValueError(f"expected JSON object in {path}")
        name = validate_asm_name(data.get("name"), path)
        vds = data.get("versionDefines", [])
        if not isinstance(vds, list):
            raise ValueError(f"invalid versionDefines in {path}")
        for vd in vds:
            if not isinstance(vd, dict):
                raise ValueError(f"invalid versionDefines entry {vd!r} in {path}")
            validate_define_symbol(vd.get("define"), path)
        if name in project_asms:
            raise ValueError(
                f"duplicate assembly name {name!r}: {project_asms[name].path} and {path}"
            )
        asm = Asm(name, os.path.dirname(path), data, path=path)
        register_folder(path, asm)
        project_asms[asm.name] = asm
        meta = path + ".meta"
        if os.path.exists(meta):
            m = re.search(r"guid:\s*([0-9a-f]{32})", open(meta, encoding="utf-8").read())
            if m:
                guid_to_name[m.group(1)] = asm.name
    def resolve(ref):
        if ref.startswith("GUID:"):
            return guid_to_name.get(ref[5:], ref)
        return ref

    for path in asmrefs:
        data = read_json(path)
        ref = data.get("reference") if isinstance(data, dict) else None
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError(f"{path}: expected a non-empty assembly reference")
        target = project_asms.get(resolve(ref))
        if target is None:
            raise ValueError(f"{path}: unknown assembly definition {ref!r}")
        register_folder(path, target)

    # Walk parents first: the nearest asmdef or asmref overrides an inherited owner.
    # Code with no owner goes into Assembly-CSharp(-Editor), as Unity does.
    loose, loose_editor = [], []
    for dirpath, dirnames, filenames in os.walk(assets):
        dirnames[:] = [d for d in dirnames if not d.endswith("~") and not d.startswith(".")]
        owner = folder_owners.setdefault(dirpath, folder_owners.get(os.path.dirname(dirpath)))
        for fn in filenames:
            if not fn.endswith(".cs"):
                continue
            p = os.path.join(dirpath, fn)
            if owner is not None:
                owner.files.append(p)
            elif os.sep + "Editor" + os.sep in p[len(assets):] + os.sep:
                loose_editor.append(p)
            else:
                loose.append(p)
    for asm in project_asms.values():
        asm.files.sort()

    summary = {"passes": []}
    for pass_name in ("editor", "player"):
        is_editor_pass = pass_name == "editor"
        pdir = os.path.join(out, pass_name)
        os.makedirs(pdir, exist_ok=True)
        defines = list(BASE_DEFINES) + (EDITOR_DEFINES if is_editor_pass else [])

        def constraint_ok(constraints):
            for c in constraints or []:
                c = c.strip()
                if not c:
                    continue
                neg = c.startswith("!")
                has = c.lstrip("!") in defines
                if has == neg:
                    return False
            return True

        def platform_ok(d):
            inc, exc = d.get("includePlatforms", []), d.get("excludePlatforms", [])
            if is_editor_pass:
                return (not inc or "Editor" in inc) and "Editor" not in exc
            if inc and not (set(inc) & PLAYER_PLATFORMS):
                return False
            return not (set(exc) & PLAYER_PLATFORMS)

        included = {}
        for name, asm in project_asms.items():
            d = asm.data
            if not platform_ok(d) or not constraint_ok(d.get("defineConstraints")):
                continue
            included[name] = asm

        # third-party assemblies built from Unity's own sources
        thirdparty = {}
        if os.path.isdir(pkg_is):
            isys = Asm("Unity.InputSystem", pkg_is, {"allowUnsafeCode": True}, "package")
            isys.files = sorted(
                p for p in glob.glob(os.path.join(pkg_is, "InputSystem", "**", "*.cs"), recursive=True)
                if "/Editor/" not in p.replace(os.sep, "/")[len(pkg_is):] + "/"
                and "/Plugins/UI/" not in p.replace(os.sep, "/") and "/Plugins/InputForUI/" not in p.replace(os.sep, "/"))
            isys.files.append(os.path.join(stubs, "InputSystemUiStub.cs"))
            isys.defines = ["UNITY_INPUT_SYSTEM_ENABLE_PHYSICS", "UNITY_INPUT_SYSTEM_PLATFORM_SCROLL_DELTA",
                            "UNITY_INPUT_SYSTEM_INPUT_MODULE_SCROLL_DELTA", "UNITY_INPUT_SYSTEM_PLATFORM_POLLING_FREQUENCY"]
            thirdparty[isys.name] = isys
        tr = Asm("UnityEngine.TestRunner", pkg_tf, {}, "package")
        tr.files = sorted(glob.glob(os.path.join(pkg_tf, "UnityEngine.TestRunner", "**", "*.cs"), recursive=True))
        tr.dlls = [nunit]
        etr = Asm("UnityEditor.TestRunner", pkg_tf, {}, "package")   # stubbed: editor test runner API
        etr.files = [os.path.join(stubs, "EmptyAssembly.cs")]
        etr.editor = True
        etr.refs = ["UnityEngine.TestRunner"]
        burst_stub = Asm("Unity.Burst", stubs, {}, "stub")
        burst_stub.files = [os.path.join(stubs, "UnityBurstStub.cs")]
        collections_stub = Asm("Unity.Collections", stubs, {}, "stub")
        collections_stub.files = [os.path.join(stubs, "UnityCollectionsStub.cs")]
        math_stub = Asm("Unity.Mathematics", stubs, {}, "stub")
        math_stub.files = [os.path.join(stubs, "UnityMathematicsStub.cs")]
        urp_core = Asm("Unity.RenderPipelines.Core.Runtime", stubs, {}, "stub")
        urp_core.files = [os.path.join(stubs, "EmptyAssembly.cs")]
        urp = Asm("Unity.RenderPipelines.Universal.Runtime", stubs, {}, "stub")
        urp.files = [os.path.join(stubs, "UrpStubs.cs")]
        urp.refs = ["Unity.RenderPipelines.Core.Runtime"]
        thirdparty.update({x.name: x for x in (burst_stub, collections_stub, math_stub, urp_core, urp)})
        for package, source in (
            ("Unity.AI.Navigation", "UnityNavigationStub.cs"),
            ("Unity.Addressables", "UnityAddressablesStub.cs"),
            ("Unity.Cinemachine", "UnityCinemachineStub.cs"),
            ("Unity.Localization", "UnityLocalizationStub.cs"),
            ("Unity.Netcode.Runtime", "UnityNetcodeStub.cs"),
            ("Unity.ResourceManager", "UnityResourceManagerStub.cs"),
            ("Unity.TextMeshPro", "UnityTextMeshProStub.cs"),
            ("Unity.Splines", "UnitySplinesStub.cs"),
            ("Unity.Timeline", "UnityTimelineStub.cs"),
        ):
            stub = Asm(package, stubs, {}, "stub")
            stub.files = [os.path.join(stubs, source)]
            if package == "Unity.Addressables":
                stub.refs = ["Unity.ResourceManager"]
            elif package == "Unity.Splines":
                stub.refs = ["Unity.Mathematics"]
            thirdparty[package] = stub
        if is_editor_pass:
            thirdparty.update({x.name: x for x in (tr, etr)})
            if "Unity.InputSystem" in thirdparty and os.path.isdir(os.path.join(pkg_is, "Tests", "TestFixture")):
                tf = Asm("Unity.InputSystem.TestFramework", pkg_is, {"allowUnsafeCode": True}, "package")
                tf.files = sorted(glob.glob(os.path.join(pkg_is, "Tests", "TestFixture", "**", "*.cs"), recursive=True))
                tf.refs = ["Unity.InputSystem", "UnityEngine.TestRunner"]
                tf.dlls = [nunit]
                thirdparty[tf.name] = tf
        thirdparty = {n: x for n, x in thirdparty.items()}

        unity_dlls = sorted(glob.glob(os.path.join(managed, "UnityEngine", "*.dll")))
        if not is_editor_pass:
            unity_dlls = [d for d in unity_dlls if not os.path.basename(d).startswith("UnityEditor.")]

        problems = []

        proj_root = os.path.join(pdir, "proj")

        def csproj_path(name):
            # one folder per project: projects that share a folder share an obj/ folder and break each other
            return safe_csproj_path(proj_root, name)

        def version_defines(asm):
            out_defs = []
            for vd in asm.data.get("versionDefines", []):
                if vd.get("name") in packages or vd.get("name", "").startswith("com.unity.modules."):
                    out_defs.append(validate_define_symbol(vd.get("define"), asm.path or asm.name))
            return out_defs

        def write_csproj(asm, refs, dlls, engine, editor_asm, files, extra_defines):
            d = defines + extra_defines
            if asm.kind == "package":
                # Unity's packages are built from their Runtime sources only, so their editor-only code
                # (which needs the packages' Editor folders) is left out
                d = [x for x in d if not x.startswith("UNITY_EDITOR")]
            d = sorted(set(d))
            outdir = os.path.join(pdir, "bin", asm.name)
            lines = [HEADER.format(
                name=escape(asm.name),
                unsafe=str(asm.unsafe).lower(),
                defines=escape(";".join(d)),
                outdir=escape(outdir),
            )]
            lines.append("  <ItemGroup>")
            for f in files:
                lines.append("    <Compile Include=%s Link=%s />" % (quoteattr(f), quoteattr(os.path.join(asm.name, link_path(f, asm.root)))))
            lines.append("  </ItemGroup>")
            lines.append("  <ItemGroup>")
            if engine:
                for dll in unity_dlls:
                    lines.append("    <Reference Include=%s><HintPath>%s</HintPath><Private>false</Private></Reference>" % (quoteattr(os.path.basename(dll)[:-4]), escape(dll)))
            for dll in dlls:
                lines.append("    <Reference Include=%s><HintPath>%s</HintPath><Private>false</Private></Reference>" % (quoteattr(os.path.basename(dll)[:-4]), escape(dll)))
            for r in refs:
                lines.append("    <ProjectReference Include=%s />" % quoteattr(csproj_path(r)))
            lines.append("  </ItemGroup>")
            lines.append("</Project>")
            out_csproj = csproj_path(asm.name)
            os.makedirs(os.path.dirname(out_csproj), exist_ok=True)
            with open(out_csproj, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")

        names_built = set()
        all_asms = dict(included)
        all_asms.update(thirdparty)
        references = {
            name: [resolve(r) for r in asm.data.get("references", [])]
            if asm.kind == "project" else asm.refs
            for name, asm in all_asms.items()
        }
        project_refs = {
            name: [r for r in refs if r in all_asms]
            for name, refs in references.items()
        }
        try:
            TopologicalSorter(project_refs).prepare()
        except CycleError as exc:
            # graphlib reports edges from prerequisites to dependants.
            cycle = " -> ".join(reversed(exc.args[1]))
            raise ValueError(f"cyclic assembly references in {pass_name} pass: {cycle}") from exc

        def build(asm):
            refs, dlls = project_refs[asm.name], list(asm.dlls)
            if asm.kind == "project":
                d = asm.data
                for r in references[asm.name]:
                    if r in all_asms:
                        continue
                    if r in project_asms:
                        problems.append("%s references %s, which does not apply to the %s pass" % (asm.name, r, pass_name))
                    else:
                        problems.append("%s references %s, which this script does not know (add it to generate_projects.py)" % (asm.name, r))
                for p in d.get("precompiledReferences", []):
                    if p == "nunit.framework.dll":
                        dlls.append(nunit)
                    elif p == "Newtonsoft.Json.dll":
                        dlls.append(newtonsoft)
                    elif p.startswith("Mono.Cecil"):
                        pass
                    else:
                        found = glob.glob(os.path.join(assets, "**", p), recursive=True)
                        if found:
                            dlls.append(found[0])
                        else:
                            problems.append("%s wants %s, which was not found under Assets" % (asm.name, p))
                if not d.get("overrideReferences", False):
                    dlls.append(newtonsoft)  # Unity auto-references the project's Newtonsoft package
                extra = version_defines(asm)
            else:
                extra = list(asm.defines)
            dlls = list(dict.fromkeys(dlls))
            write_csproj(asm, refs, dlls, asm.engine, asm.editor, asm.files, extra)

        for asm in list(all_asms.values()):
            build(asm)
            names_built.add(asm.name)

        # code outside any asmdef
        extra_asms = []
        autoref = [n for n, x in included.items() if x.data.get("autoReferenced", True)]
        for nm, files, ed in (("Assembly-CSharp", loose, False), ("Assembly-CSharp-Editor", loose_editor, True)):
            if files and (is_editor_pass or not ed):
                a_ = Asm(nm, assets, {"allowUnsafeCode": False})
                write_csproj(a_, [n for n in autoref if is_editor_pass or True], [newtonsoft], True, ed, files, [])
                extra_asms.append(nm)
                names_built.add(nm)

        with open(os.path.join(pdir, "all.csproj"), "w", encoding="utf-8") as fh:  # its own folder is pdir; obj/ is not shared
            fh.write(HEADER.format(
                name=escape("all_" + pass_name),
                unsafe="false",
                defines="",
                outdir=escape(os.path.join(pdir, "bin", "all")),
            ))
            fh.write("  <ItemGroup>\n")
            for n in sorted(names_built):
                fh.write("    <ProjectReference Include=%s />\n" % quoteattr(csproj_path(n)))
            fh.write("  </ItemGroup>\n</Project>\n")
        summary["passes"].append({"name": pass_name, "dir": pdir,
                                  "project_assemblies": sorted(n for n in names_built if n in included or n in extra_asms),
                                  "problems": problems})
    with open(os.path.join(out, "summary.json"), "w") as fh:
        json.dump(summary, fh, indent=1)
    for p in summary["passes"]:
        for prob in p["problems"]:
            print("note (%s pass): %s" % (p["name"], prob))


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
