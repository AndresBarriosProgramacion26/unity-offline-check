#!/usr/bin/env python3
"""Compile Unity HLSL and ShaderLab offline with dxc or fxc, without Unity.

This is a fast pre-push check (about a second) for typos, wrong types and undeclared names in
shaders under Assets/. Errors name the real `.shader` or `.hlsl` file and line.

How it works:
- A `.shader` file is cut into its HLSLPROGRAM/CGPROGRAM blocks. Each block gets the HLSLINCLUDE or
  CGINCLUDE blocks that come before it in the same or an enclosing scope, with `#line` directives so
  the compiler reports the `.shader` file's own line numbers. Unity-only `#pragma` lines are blanked.
- Each block is compiled for its `#pragma vertex` and `#pragma fragment` entry points, in two keyword
  variants: every multi_compile/shader_feature set at its first option, and every set at its last.
- URP includes come from stand-in headers in shader_stubs/ (see Core.hlsl). The real URP library
  is not used: it needs Unity's own compiler setup, and a clean checkout has no Library/.
- A `.hlsl` file is compiled inside every `.shader` that includes it, directly or through another
  `.hlsl`, because these files rely on names their includer declares. An `.hlsl` file no `.shader`
  includes is compiled on its own after the URP Core header.

The compiler is found from UNITY_SHADER_COMPILER (a path, or `none` to skip), then dxc/fxc on PATH,
then macOS Homebrew and Vulkan SDK locations, then the newest Windows SDK under /mnt/c/Program Files (x86)/Windows Kits/10/bin/*/x64/ (from WSL).
With no compiler it prints a notice and exits 0, unless --require-compiler is given.

Exit codes: 0 all compiled (or skipped with no compiler); 1 a shader failed; 2 no compiler with
--require-compiler, or a bad argument.

Usage:
    python3 scripts/offline_shader_compile.py --project /path/to/unity --check-all [--require-compiler]
    python3 scripts/offline_shader_compile.py --project /path/to/unity path/to/MyShader.shader ...
"""
from __future__ import annotations

import argparse
import concurrent.futures
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from sarif_report import result as sarif_result, write_report

ROOT = Path(__file__).resolve().parents[1]
STUBS = ROOT / "shader_stubs"
WINDOWS_KITS = Path("/mnt/c/Program Files (x86)/Windows Kits/10/bin")
DEFAULT_UNITY_VERSION = "60003"
SOURCE_SUFFIXES = (".shader", ".hlsl")


def project_unity_version(root: Path) -> str:
    try:
        settings = (root / "ProjectSettings" / "ProjectVersion.txt").read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return DEFAULT_UNITY_VERSION
    match = re.search(r"(?m)^[ \t]*m_EditorVersion:[ \t]*(\d+)\.(\d+)\.\d+[a-zA-Z0-9]*[ \t]*$", settings)
    return "".join(match.groups()) if match else DEFAULT_UNITY_VERSION


def default_unity_root() -> Path:
    cwd = Path.cwd()
    if (cwd / "Assets").is_dir():
        return cwd
    if (cwd / "unity" / "Assets").is_dir():
        return cwd / "unity"
    return cwd

BLOCK_START = {"HLSLINCLUDE": ("include", "ENDHLSL", "hlsl"), "HLSLPROGRAM": ("program", "ENDHLSL", "hlsl"),
               "CGINCLUDE": ("include", "ENDCG", "cg"), "CGPROGRAM": ("program", "ENDCG", "cg")}
BLOCK_RE = re.compile(r"\b(HLSLINCLUDE|HLSLPROGRAM|CGINCLUDE|CGPROGRAM)\b")
PRAGMA_RE = re.compile(r"^[ \t]*#[ \t]*pragma[ \t]+(\w+)(.*)$", re.M)
KEYWORD_PRAGMA_RE = re.compile(r"^(multi_compile|shader_feature|dynamic_branch)(_local)?(_vertex|_fragment)?$")
INCLUDE_RE = re.compile(r'^[ \t]*#[ \t]*include(?P<pragmas>_with_pragmas)?[ \t]+"(?P<path>[^"]+)"', re.M)
# Pragmas the HLSL compilers understand; every other #pragma is Unity's and is blanked.
KEEP_PRAGMAS = {"warning", "pack_matrix", "once", "def"}
# multi_compile shortcuts that add keywords to the variant with everything on.
SHORTCUT_KEYWORDS = {"multi_compile_instancing": ["INSTANCING_ON"]}


@dataclass
class Block:
    kind: str          # "include" or "program"
    lang: str          # "hlsl" or "cg"
    line: int          # 1-based line of the HLSLPROGRAM/HLSLINCLUDE keyword
    text: str          # the body between the keyword and its END keyword
    scope: tuple       # (start, end) offsets of the braces enclosing the block
    offset: int


@dataclass
class Job:
    source: Path               # the file whose block (or which standalone .hlsl) is compiled
    line: int                  # its block's line, 0 for a standalone .hlsl
    stage: str                 # "vertex" or "fragment"
    entry: str
    target: int                # #pragma target times 10
    keywords: tuple
    unit_text: str
    include_dirs: list = field(default_factory=list)
    unit_path: Path | None = None


def display(path: Path) -> str:
    path = Path(path)
    for base in (ROOT, Path.cwd()):
        try:
            return path.resolve().relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
    return path.as_posix()


# ---------------------------------------------------------------- compiler discovery

def is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower()
    except OSError:
        return False


def _version_key(name: str):
    return tuple(int(part) if part.isdigit() else 0 for part in name.split("."))


def find_compiler(explicit: str | None = None) -> tuple[Path | None, str]:
    """Returns (compiler path or None, how it was found or why none was)."""
    env = explicit or os.environ.get("UNITY_SHADER_COMPILER", "").strip()
    source = "--compiler" if explicit else "UNITY_SHADER_COMPILER"
    if env:
        if env.lower() in ("none", "off", "0"):
            return None, f"{source}={env}"
        found = shutil.which(env) or (env if Path(env).is_file() else None)
        if found:
            return Path(found), source
        return None, f"{source}={env} is not a file"
    for name in ("dxc", "dxc.exe", "fxc", "fxc.exe"):
        found = shutil.which(name)
        if found:
            return Path(found), "PATH"
    if sys.platform == "darwin":
        for prefix in (Path("/opt/homebrew"), Path("/usr/local")):
            candidate = prefix / "bin" / "dxc"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate, "Homebrew"
        sdk_roots = [Path.home() / "VulkanSDK", Path("/Applications/VulkanSDK")]
        sdk = os.environ.get("VULKAN_SDK", "").strip()
        candidates = [Path(sdk) / "bin" / "dxc"] if sdk else []
        for root in sdk_roots:
            if root.is_dir():
                candidates.extend(sorted(root.glob("*/macOS/bin/dxc"),
                                         key=lambda p: _version_key(p.parents[2].name), reverse=True))
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate, "Vulkan SDK"
    if WINDOWS_KITS.is_dir():
        try:
            versions = sorted((p for p in WINDOWS_KITS.iterdir() if p.name[:1].isdigit()),
                              key=lambda p: _version_key(p.name), reverse=True)
        except OSError:
            versions = []
        for name in ("dxc.exe", "fxc.exe"):
            for version in versions:
                candidate = version / "x64" / name
                if candidate.is_file():
                    return candidate, f"Windows SDK {version.name}"
    return None, "no dxc or fxc on PATH" + (" or in the Windows SDK" if is_wsl() else "")


class PathMapper:
    """Converts paths for a Windows compiler run from WSL, and its messages back."""

    WIN_PATH_RE = re.compile(r"(\\\\wsl(?:\.localhost|\$)\\[^\\\s:]+|[A-Za-z]:)((?:\\[^\\\s:()\"']+)+)")

    def __init__(self, windows: bool):
        self.windows = windows
        self.unc_prefix = None
        if windows:
            try:
                out = subprocess.run(["wslpath", "-w", "/"], capture_output=True, text=True, timeout=5).stdout.strip()
                self.unc_prefix = out.rstrip("\\")
            except (OSError, subprocess.SubprocessError):
                pass
            if not self.unc_prefix:
                self.unc_prefix = "\\\\wsl.localhost\\" + os.environ.get("WSL_DISTRO_NAME", "Ubuntu")

    def to_compiler(self, path: Path) -> str:
        path = Path(path).resolve()
        if not self.windows:
            return str(path)
        parts = path.parts
        if len(parts) > 2 and parts[1] == "mnt" and len(parts[2]) == 1:
            return parts[2].upper() + ":\\" + "\\".join(parts[3:])
        return self.unc_prefix + "\\" + "\\".join(parts[1:])

    def from_compiler(self, text: str) -> str:
        if not self.windows:
            return text

        def repl(match):
            head, rest = match.group(1), match.group(2)
            segments = [s for s in rest.split("\\") if s]
            if head.endswith(":"):
                posix = Path("/mnt", head[0].lower(), *segments)
            else:
                posix = Path("/", *segments)
            return display(posix)

        return self.WIN_PATH_RE.sub(repl, text)


# ---------------------------------------------------------------- ShaderLab parsing

def _blank(text: str) -> str:
    """Keeps newlines, so offsets and line numbers still match."""
    return re.sub(r"[^\n]", " ", text)


class ShaderError(ValueError):
    def __init__(self, path: Path | None, line: int | None, message: str):
        self.path = path
        self.line = line
        self.message = message
        location = display(path) if path else ""
        if line is not None:
            location = f"{location}:{line}" if location else f"line {line}"
        super().__init__(f"{location}: {message}")


def parse_shader(text: str, path: Path | None = None) -> list[Block]:
    """Finds the HLSL/CG blocks and the brace scope each one sits in."""
    blocks: list[Block] = []
    stack: list[int] = []
    scopes: dict[int, int] = {}       # open-brace offset -> close-brace offset
    pending: list[tuple[int, int]] = []  # (block index, open-brace offset or -1)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == '"':
            j = i + 1
            while j < n and text[j] not in '"\n':
                j += 1
            i = j + 1
            continue
        if c == "{":
            stack.append(i)
        elif c == "}":
            if stack:
                scopes[stack.pop()] = i
        elif c in "HC":
            match = BLOCK_RE.match(text, i)
            if match and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
                kind, end_word, lang = BLOCK_START[match.group(1)]
                end_re = re.compile(r"\b" + end_word + r"\b")
                end = end_re.search(text, match.end())
                if not end:
                    raise ShaderError(path, text.count("\n", 0, i) + 1, f"{match.group(1)} has no {end_word}")
                blocks.append(Block(kind, lang, text.count("\n", 0, i) + 1, text[match.end():end.start()],
                                    (0, n), i))
                pending.append((len(blocks) - 1, stack[-1] if stack else -1))
                i = end.end()
                continue
        i += 1
    for index, open_brace in pending:
        if open_brace >= 0:
            blocks[index].scope = (open_brace, scopes.get(open_brace, n))
    return blocks


def program_pragmas(body: str):
    """Returns (entry points by stage, target x10, [keyword option lists])."""
    entries: dict[str, str] = {}
    target = 35
    keyword_sets: list[list[str]] = []
    for match in PRAGMA_RE.finditer(body):
        name, args = match.group(1), match.group(2).split("//")[0].split()
        if name in ("vertex", "fragment") and args:
            entries[name] = args[0]
        elif name == "target" and args:
            try:
                target = int(round(float(args[0]) * 10))
            except ValueError:
                pass
        elif KEYWORD_PRAGMA_RE.match(name):
            options = [a for a in args if not re.fullmatch(r"_+", a)]
            if len(options) < len(args) or name.startswith("shader_feature") or name.startswith("dynamic_branch"):
                options = [None] + options  # "_" (or a lone shader_feature keyword) allows "none"
            if options:
                keyword_sets.append(options)
        elif name in SHORTCUT_KEYWORDS:
            keyword_sets.append([None] + SHORTCUT_KEYWORDS[name])
    return entries, target, keyword_sets


def keyword_variants(keyword_sets) -> list[tuple]:
    first = tuple(sorted(k for k in (opts[0] for opts in keyword_sets) if k))
    last = tuple(sorted(k for k in (opts[-1] for opts in keyword_sets) if k))
    return [first] if first == last else [first, last]


def strip_unity_pragmas(body: str) -> str:
    return PRAGMA_RE.sub(lambda m: m.group(0) if m.group(1) in KEEP_PRAGMAS else "", body)


def line_directive(line: int, path: Path) -> str:
    return f'#line {line} "{display(path)}"\n'


# ---------------------------------------------------------------- include graph

def resolve_include(name: str, from_file: Path, include_dirs: list[Path]) -> Path | None:
    for base in [from_file.parent, *include_dirs]:
        candidate = base / name
        if candidate.is_file():
            return candidate.resolve()
    return None


def transitive_includes(path: Path, include_dirs: list[Path], seen=None) -> set[Path]:
    seen = set() if seen is None else seen
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return seen
    for match in INCLUDE_RE.finditer(text):
        found = resolve_include(match["path"], path, include_dirs)
        if found and found not in seen:
            seen.add(found)
            transitive_includes(found, include_dirs, seen)
    return seen


# ---------------------------------------------------------------- jobs

URP_CORE = "Packages/com.unity.render-pipelines.universal/ShaderLibrary/Core.hlsl"


def expand(text: str, path: Path, first_line: int, include_dirs: list[Path], depth: int = 0,
           *, pragmas: list[str] | None = None) -> str:
    """Strips Unity pragmas and pastes every resolvable #include in, as a preprocessor would, with #line
    directives so the compiler reports each file's own path and line. One self-contained file per compile
    keeps a Windows compiler from probing include folders over WSL's slow file share. An include that
    does not resolve is left for the compiler to report.

    Collect program pragmas in source order, descending only through #include_with_pragmas.
    Ordinary includes contribute code but cannot introduce Unity keywords."""
    if depth > 32:
        raise ShaderError(path, None, "includes nest more than 32 deep")
    out = [line_directive(first_line, path)]
    for number, line in enumerate(text.split("\n"), start=first_line):
        if PRAGMA_RE.match(line):
            if pragmas is not None:
                pragmas.append(line)
            line = strip_unity_pragmas(line)
        match = INCLUDE_RE.match(line)
        found = resolve_include(match["path"], path, include_dirs) if match else None
        if found is None:
            out.append(line + "\n")
            continue
        out.append(expand(found.read_text(encoding="utf-8", errors="replace"), found, 1, include_dirs,
                          depth + 1, pragmas=pragmas if match["pragmas"] else None))
        out.append("\n" + line_directive(number + 1, path))
    return "".join(out)


def shader_jobs(path: Path, include_dirs: list[Path]) -> list[Job]:
    """One job per stage for a program's first keyword variant, and one more for its last variant (the
    fragment stage when there is one). Any one compile type-checks every function in the program, so
    the second variant needs only one stage to catch its errors."""
    text = path.read_text(encoding="utf-8", errors="replace")
    blocks = parse_shader(text, path)
    dirs = [path.parent, *include_dirs]
    jobs: list[Job] = []
    for block in blocks:
        if block.kind != "program":
            continue
        includes = [inc for inc in blocks
                    if inc.kind == "include" and inc.lang == block.lang and inc.offset < block.offset
                    and inc.scope[0] <= block.offset <= inc.scope[1]]
        unit = ""
        if block.lang == "cg":
            # Unity adds its built-in variables to CG blocks; the URP Core stand-in is the nearest match.
            unit += expand(f'#include "{URP_CORE}"', path, block.line, dirs)
        pragmas = []
        for inc in includes:
            unit += expand(inc.text, path, inc.line, dirs, pragmas=pragmas) + "\n"
        unit += expand(block.text, path, block.line, dirs, pragmas=pragmas) + "\n"
        entries, target, keyword_sets = program_pragmas("\n".join(pragmas))
        if not entries:
            raise ShaderError(path, block.line, "program has no #pragma vertex or #pragma fragment")
        variants = keyword_variants(keyword_sets)
        for index, keywords in enumerate(variants):
            stages = [s for s in ("vertex", "fragment") if s in entries]
            for stage in (stages if index == 0 else stages[-1:]):
                jobs.append(Job(path, block.line, stage, entries[stage], target, keywords, unit, [path.parent]))
    return jobs


def standalone_hlsl_job(path: Path, include_dirs: list[Path]) -> Job:
    dirs = [path.parent, *include_dirs]
    unit = (expand(f'#include "{URP_CORE}"', path, 1, dirs)
            + expand(path.read_text(encoding="utf-8", errors="replace"), path, 1, dirs)
            + '\n#line 1 "offline_shader_compile_entry"\n'
            "float4 UnityOfflineCheckFragment() : SV_Target { return 0; }\n")
    return Job(path, 0, "fragment", "UnityOfflineCheckFragment", 35, (), unit, [path.parent])


def compiler_kind(compiler: Path) -> str:
    return "fxc" if compiler.name.lower().startswith("fxc") else "dxc"


def build_command(job: Job, compiler: Path, mapper: PathMapper, include_dirs: list[Path], out: Path,
                  unity_version: str = DEFAULT_UNITY_VERSION) -> list[str]:
    kind = compiler_kind(compiler)
    defines = ["SHADER_API_D3D11", f"UNITY_VERSION={unity_version}", f"SHADER_TARGET={job.target}",
               "SHADER_STAGE_VERTEX" if job.stage == "vertex" else "SHADER_STAGE_FRAGMENT",
               *job.keywords]
    dirs = [*job.include_dirs, *include_dirs]
    if kind == "fxc":
        profile = ("vs_5_0" if job.stage == "vertex" else "ps_5_0")
        # /Gec: Unity compiles with fxc's backwards compatibility, which lets globals use `half`.
        cmd = [str(compiler), "/nologo", "/Od", "/Gec", "/T", profile, "/E", job.entry, "/Fo", mapper.to_compiler(out)]
        for d in defines:
            cmd += ["/D", d if "=" in d else d + "=1"]
        for d in dirs:
            cmd += ["/I", mapper.to_compiler(d)]
    else:
        profile = ("vs_6_0" if job.stage == "vertex" else "ps_6_0")
        # HLSL 2018 is the language Unity's compilers accept (implicit casts, vector logic operators).
        # -Od: the check wants the front end's errors, and skipping the optimizer halves the time.
        cmd = [str(compiler), "-nologo", "-HV", "2018", "-no-warnings", "-Od", "-T", profile, "-E", job.entry,
               "-Fo", mapper.to_compiler(out)]
        for d in defines:
            cmd += ["-D", d if "=" in d else d + "=1"]
        for d in dirs:
            cmd += ["-I", mapper.to_compiler(d)]
    cmd.append(mapper.to_compiler(job.unit_path))
    return cmd


FXC_LOCATION_RE = re.compile(r"^(.*?)\((\d+),(\d+)(?:-\d+)?\): ", re.M)
ERROR_LINE_RE = re.compile(r"^(\S.*?):(\d+):(\d+): ((?:fatal )?error\b.*)$", re.M)


_USE_INIT_LAUNCHER = False


def run_compiler(cmd: list[str]) -> subprocess.CompletedProcess:
    """Runs the compiler. WSL runs a Windows .exe through binfmt_misc's WSLInterop entry; when that entry is
    missing (exec fails with ENOEXEC) the same launch works through WSL's /init, which takes the program's
    path and then its argv[0]."""
    global _USE_INIT_LAUNCHER
    kwargs = dict(capture_output=True, text=True, errors="replace", timeout=120)
    if not _USE_INIT_LAUNCHER:
        try:
            return subprocess.run(cmd, **kwargs)
        except OSError as exc:
            if exc.errno != errno.ENOEXEC or not cmd[0].lower().endswith(".exe") or not Path("/init").exists():
                raise
            _USE_INIT_LAUNCHER = True
    return subprocess.run(["/init", cmd[0], Path(cmd[0]).name, *cmd[1:]], **kwargs)


WSL_LAUNCH_ERROR_RE = re.compile(r"UtilAcceptVsock|accept4 failed|WSL ERROR:|WSLInterop", re.I)


def run_job(job: Job, compiler: Path, mapper: PathMapper, include_dirs: list[Path], out: Path,
            unity_version: str = DEFAULT_UNITY_VERSION):
    cmd = build_command(job, compiler, mapper, include_dirs, out, unity_version)
    last_code, last_text = 1, ""
    for attempt in range(3):
        try:
            proc = run_compiler(cmd)
        except (OSError, subprocess.SubprocessError) as exc:
            last_code, last_text = 1, f"could not run {compiler}: {exc}"
            if attempt < 2:
                time.sleep(0.25 * (attempt + 1))
                continue
            return job, last_code, last_text
        text = mapper.from_compiler((proc.stderr or "") + ("" if proc.returncode == 0 else proc.stdout or ""))
        text = FXC_LOCATION_RE.sub(lambda m: f"{m.group(1)}:{m.group(2)}:{m.group(3)}: ", text)
        last_code, last_text = proc.returncode, text.strip()
        if last_code == 0 or not WSL_LAUNCH_ERROR_RE.search(last_text) or attempt == 2:
            return job, last_code, last_text
        time.sleep(0.25 * (attempt + 1))
    return job, last_code, last_text


def job_label(job: Job) -> str:
    where = f"{display(job.source)}:{job.line}" if job.line else f"{display(job.source)} (standalone)"
    keys = " ".join(job.keywords) or "no keywords"
    return f"{where} {job.stage} {job.entry} [{keys}]"


# ---------------------------------------------------------------- main

def discover(unity_root: Path, assets_subdir: Path = Path("Assets")) -> list[Path]:
    scan = unity_root / assets_subdir
    if not scan.is_dir():
        return []
    return sorted(p.resolve() for p in scan.rglob("*") if p.suffix in SOURCE_SUFFIXES and p.is_file())


def include_roots(unity_root: Path) -> list[Path]:
    # "Assets/..." includes resolve from the Unity project; "Packages/..." from the stand-ins.
    return [unity_root, STUBS]


def compile_errors(failures):
    for job, output in failures:
        matches = ERROR_LINE_RE.findall(output)
        if not matches:
            yield display(job.source), None, None, output or "compiler exited without diagnostics"
        for path, line, column, message in matches:
            yield path, int(line), int(column), message


def structured_errors(root, covered, errors):
    def project_path(path):
        return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()

    paths = {display(p): project_path(p) for p in covered}
    diagnostics = []
    for path, line, column, message in errors:
        file = paths.get(path) or (project_path(Path(path)) if path else None)
        diagnostics.append((file, line, column, message))
    return paths, list(dict.fromkeys(diagnostics))


def print_json(status, compiler, root, covered=(), errors=()):
    paths, diagnostics = structured_errors(root, covered, errors)
    print(json.dumps({
        "status": status,
        "compiler": compiler_kind(compiler) if compiler else None,
        "files": sorted(paths.values()),
        "errors": [
            {"file": file, "line": line, "column": column, "message": message}
            for file, line, column, message in diagnostics
        ],
    }))


SHADER_RULES = {"shader-error": "Offline shader compilation or source validation failed"}


def print_sarif(status, compiler, root, covered=(), errors=()):
    _, diagnostics = structured_errors(root, covered, errors)
    results, notifications = [], []
    if status == "skipped":
        notifications.append(("warning", "No offline shader compiler was available; checks were skipped."))
    for file, line, column, message in diagnostics:
        if not file:
            notifications.append(("error", message))
            continue
        path = Path(file)
        if not path.is_absolute():
            # JSON diagnostics use project-relative paths when possible. A compiler
            # can also report a path relative to the current working directory.
            if (root / path).exists() or not path.exists():
                path = root / path
        results.append(sarif_result("shader-error", message, path, line, column))
    write_report("unity-offline-check shaders", SHADER_RULES, results, notifications,
                 successful=not any(level == "error" for level, _ in notifications))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", type=Path, help=".shader or .hlsl files to compile")
    parser.add_argument("--check-all", action="store_true",
                        help="compile every .shader and .hlsl under the assets directory (default with no paths)")
    parser.add_argument("--require-compiler", action="store_true",
                        help="fail (exit 2) when no dxc or fxc is found, instead of skipping")
    parser.add_argument("--compiler", help="compiler path (overrides UNITY_SHADER_COMPILER and discovery)")
    parser.add_argument("--project", "--unity-root", dest="project", type=Path, default=None,
                        help="the Unity project folder holding Assets/ (default: . or ./unity)")
    parser.add_argument("--assets-subdir", type=Path, default=Path("Assets"),
                        help="directory under --project to scan for shaders (default: Assets)")
    parser.add_argument("--jobs", type=int, default=None,
                        help="compiler processes to run at once (default: 4 for WSL Windows .exe, else up to 8)")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true",
                        help="report status, compiler, files and error locations as JSON instead of text")
    output.add_argument("--sarif", action="store_true",
                        help="report errors as SARIF 2.1.0 instead of text")
    parser.add_argument("--list-files", action="store_true",
                        help="print the .shader and .hlsl files found under the assets directory and exit; "
                             "needs no compiler")
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-v", "--verbose", action="store_true", help="list every compile")
    verbosity.add_argument("-q", "--quiet", action="store_true",
                           help="print only errors and the final result line")
    args = parser.parse_args(argv)
    if args.list_files and (args.paths or args.json or args.sarif):
        parser.error("--list-files cannot be combined with file paths or --json or --sarif")
    report = print_sarif if args.sarif else print_json
    structured = args.json or args.sarif
    start = time.monotonic()
    unity_root = (args.project if args.project is not None else default_unity_root()).resolve()

    if args.list_files:
        for p in discover(unity_root, args.assets_subdir):
            print(p.relative_to(unity_root).as_posix() if p.is_relative_to(unity_root) else p.as_posix())
        return 0

    compiler, how = find_compiler(args.compiler)
    if compiler is None:
        if structured:
            if args.require_compiler:
                report("failed", None, unity_root, errors=[(None, None, None, f"no shader compiler ({how})")])
                return 2
            report("skipped", None, unity_root)
            return 0
        if args.require_compiler:
            print(f"offline_shader_compile: FAILED: no shader compiler ({how}) and --require-compiler was given.",
                  file=sys.stderr)
            return 2
        notice = f"offline_shader_compile: skipped, no shader compiler ({how})."
        if not args.quiet:
            notice += " Install the Windows SDK (dxc.exe) or set UNITY_SHADER_COMPILER to dxc/fxc to check shaders offline."
        print(notice)
        return 0

    all_files = discover(unity_root, args.assets_subdir)
    if args.paths:
        requested = []
        for p in args.paths:
            if p.suffix not in SOURCE_SUFFIXES or not p.is_file():
                message = f"not a .shader or .hlsl file: {p}"
                if structured:
                    report("failed", compiler, unity_root, errors=[(str(p), None, None, message)])
                else:
                    print(f"offline_shader_compile: {message}", file=sys.stderr)
                return 2
            requested.append(p.resolve())
        candidates = sorted(set(all_files) | {p for p in requested if p.suffix == ".shader"})
    else:
        requested = list(all_files)
        candidates = all_files

    unity_version = project_unity_version(unity_root)
    roots = include_roots(unity_root)
    shaders = [p for p in candidates if p.suffix == ".shader"]
    includes_of = {s: transitive_includes(s, [s.parent, *roots]) for s in shaders}

    # Which .shader files to compile, and which .hlsl files have no .shader to be compiled in.
    to_compile: set[Path] = set()
    standalone: list[Path] = []
    for p in requested:
        if p.suffix == ".shader":
            to_compile.add(p)
            continue
        users = [s for s in shaders if p in includes_of[s]]
        if users:
            to_compile.update(users)
        else:
            standalone.append(p)
    covered = set(to_compile) | set(standalone)
    for s in to_compile:
        covered |= {f for f in includes_of[s] if f.suffix == ".hlsl" and STUBS not in f.parents}

    try:
        jobs: list[Job] = []
        for s in sorted(to_compile):
            jobs += shader_jobs(s, roots)
        jobs += [standalone_hlsl_job(p, roots) for p in standalone]
    except ShaderError as exc:
        if structured:
            report("failed", compiler, unity_root, errors=[(str(exc.path), exc.line, None, exc.message)])
        else:
            print(f"offline_shader_compile: FAILED: {exc}", file=sys.stderr)
        return 1

    mapper = PathMapper(windows=compiler.suffix.lower() == ".exe" and is_wsl())
    default_jobs = 4 if mapper.windows else min(8, os.cpu_count() or 4)
    workers = max(1, args.jobs if args.jobs is not None else default_jobs)
    failures = []
    with tempfile.TemporaryDirectory(prefix="offline_shader_compile_") as tmp:
        tmp_path = Path(tmp)
        for index, job in enumerate(jobs):
            job.unit_path = tmp_path / f"unit_{index}.hlsl"
            job.unit_path.write_text(job.unit_text, encoding="utf-8")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run_job, job, compiler, mapper, roots, tmp_path / f"unit_{i}.bin", unity_version)
                       for i, job in enumerate(jobs)]
            for future in futures:
                job, code, output = future.result()
                if args.verbose and not structured:
                    print(("ok   " if code == 0 else "FAIL ") + job_label(job))
                if code != 0:
                    failures.append((job, output))

    if structured:
        report("failed" if failures else "passed", compiler, unity_root, covered, compile_errors(failures))
        return int(bool(failures))

    gap = "" if args.quiet else "\n"
    shown: set[str] = set()
    for job, output in failures:
        errors = {match[:3] for match in ERROR_LINE_RE.findall(output)}
        key = output if not errors else repr(sorted(errors))
        if key in shown:
            continue
        shown.add(key)
        print(f"{gap}== {job_label(job)}\n{output}", file=sys.stderr)

    n_shader = sum(1 for p in covered if p.suffix == ".shader")
    n_hlsl = len(covered) - n_shader
    elapsed = time.monotonic() - start
    summary = (f"{len(covered)} files ({n_shader} .shader, {n_hlsl} .hlsl), {len(jobs)} compiles with "
               f"{compiler_kind(compiler)} ({display(compiler) if compiler.is_absolute() else compiler}, {how}) "
               f"in {elapsed:.2f}s")
    if failures:
        print(f"{gap}offline_shader_compile: FAILED: {len(failures)} of {len(jobs)} compiles; {summary}", file=sys.stderr)
        if not args.quiet:  # the errors above already name these locations; --quiet keeps FAILED as the last line
            locations = sorted({f"{m[0]}:{m[1]}" for _, out in failures for m in ERROR_LINE_RE.findall(out)})
            for loc in locations:
                print(f"  error at {loc}", file=sys.stderr)
        return 1
    print(f"offline_shader_compile: all passed: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
