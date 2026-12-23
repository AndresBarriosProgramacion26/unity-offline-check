# unity-offline-check

Fast, license-free compile and hygiene checks for **Unity C#**, **URP/HLSL shaders**, and **`.meta` GUIDs** — built for **AI coding agents** (Claude Code, Codex, Cursor, Gemini CLI) and **Linux/WSL CI runners** without opening the Unity Editor.

---

## Why This Exists

If you run AI coding agents on a Unity repo in Linux or WSL, you hit the same three walls constantly:

1. **Agents break C# without knowing it** — missing `using` directives, wrong API signatures, forgotten `.asmdef` references, or `UnityEditor` code leaking into Player builds. Running the full Unity Editor on every commit is slow and needs a license.
2. **Agents break shaders silently** — typos, mismatched HLSL types, or keyword variant bugs don't surface until Unity imports the `.shader` minutes later.
3. **Headless commits miss `.meta` files** — Unity assigns random GUIDs on each developer's PC or CI run when a `.cs` or `.asset` file is committed without its `.meta`.

`unity-offline-check` catches all three in **seconds** with zero Unity license required.

---

## What's Included

| Check | Script | How it works | Typical Speed |
| :--- | :--- | :--- | :--- |
| **1. Unity C# Compile** | `scripts/offline_unity_compile.sh` | Pulls Unity's managed DLLs + Input System + Test Framework from a `unityci/editor` Docker image once, caches them locally, generates throwaway `.csproj` files for every `.asmdef`, and builds **both Editor and Player** targets via `.NET 8` (`netstandard2.1`, C# 9). | ~2–5s (after first cache) |
| **2. HLSL / ShaderLab Check** | `scripts/offline_shader_compile.py` | Splits `.shader` files into `HLSLPROGRAM`/`CGPROGRAM` blocks (with `#line` directives so errors point to your real `.shader` line), strips Unity-only `#pragma`s, and compiles vertex/fragment stages across keyword variants using `dxc`/`fxc` and lightweight URP stubs (`shader_stubs/`). | ~1s |
| **3. `.meta` Hygiene & Fix** | `scripts/unity_meta.py` | Scans `Assets/` for missing or orphaned `.meta` files and generates missing `.meta` files using deterministic MD5 GUIDs derived from the relative path. | <0.2s |

---

## Quickstart

Clone the repo or copy it into your Unity project's `tools/` directory:

```bash
git clone https://github.com/gocolts12/unity-offline-check.git
```

### Run individual checks

```bash
# Review orphans before deleting them. Case-only renames are preserved.
# ./unity-offline-check meta --project /path/to/your-unity-project --delete-orphans --json
# The removed array lists deleted metadata paths.

# 1. Check for missing or orphaned .meta files (and optionally --fix them)
./unity-offline-check meta --project /path/to/your-unity-project
./unity-offline-check meta --project /path/to/your-unity-project --fix

# 2. Check all .shader and .hlsl files under Assets/
./unity-offline-check shaders --project /path/to/your-unity-project

# 3. Compile-check all Unity C# assemblies (Editor + Player passes)
./unity-offline-check csharp --project /path/to/your-unity-project
```

### Windows (PowerShell)

Windows developers without WSL or Git Bash can use the native wrapper, which takes the same commands and options:

```powershell
.\unity-offline-check.ps1 meta --project C:\path\to\your-unity-project
.\unity-offline-check.ps1 all --project C:\path\to\your-unity-project
```

`meta` and `shaders` need Python 3.10+. `csharp` runs `scripts/offline_unity_compile.sh`, so it needs bash (Git for Windows or WSL) in addition to Docker and .NET 8.

### Run all 3 checks together

```bash
./unity-offline-check all --project /path/to/your-unity-project

# Compact output for agent and CI logs: only errors and each check's final PASS/FAIL line
./unity-offline-check all --project /path/to/your-unity-project --quiet
```

---

## GitHub Action

Any Unity repo can run the checks in CI with the composite action at the root of this repo:

```yaml
jobs:
  unity-offline-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: gocolts12/unity-offline-check@main
        with:
          command: all        # meta, shaders, csharp, or all (default: all)
          project: unity      # Unity project folder holding Assets/ (default: .)
          # image-tag: ubuntu-2022.3.62f1-base-3   # optional GameCI tag for the csharp check
```

| Input | Default | Description |
| :--- | :--- | :--- |
| `command` | `all` | `meta`, `shaders`, `csharp`, or `all`. `all` runs every check and fails if any of them fails. |
| `project` | `.` | Unity project folder holding `Assets/`, relative to the workspace. |
| `image-tag` | script default | GameCI `unityci/editor` tag used by the `csharp` check. |

The action runs the same scripts as the CLI, so the [requirements](#requirements) below apply to the runner. `ubuntu-latest` already has `python3`, `docker`, and the .NET 8 SDK. It has no `dxc`/`fxc`, so the shader check is skipped unless you install one and set `UNITY_SHADER_COMPILER` in the job's `env`.

---

## SARIF reports for GitHub Code Scanning

Run from the repository root so report locations match checked-in files. The `meta` and `shaders`
subcommands support `--sarif`, writing one SARIF 2.1.0 document to stdout. Redirect each check into
its own report. The usual exit codes still apply.

```bash
./unity-offline-check meta --project ./unity --sarif > meta.sarif
./unity-offline-check shaders --project ./unity --sarif > shaders.sarif
```

For GitHub Actions, set the optional `sarif-directory` input. The action writes a separate
`meta.sarif` and/or `shaders.sarif` under that directory. With `command: all`, C# checking still
runs normally, with text output; C# SARIF is not supported. Upload the directory even if the
offline check finds problems:

```yaml
permissions:
  contents: read
  security-events: write
steps:
  - uses: actions/checkout@v4
  - uses: gocolts12/unity-offline-check@main
    with:
      command: all
      project: unity
      sarif-directory: sarif-reports
  - uses: github/codeql-action/upload-sarif@v4
    if: always()
    with:
      sarif_file: sarif-reports
```

Code Scanning must be available in the repository, and the workflow must have permission to upload
results. A compiler skip is recorded as an execution notification; an absent required compiler still
exits 2. Use `--sarif` instead of `--json`, and invoke individual subcommands when writing reports
from the CLI.

---

## pre-commit

Any Unity repo using [`pre-commit`](https://pre-commit.com/) can run `.meta` and shader checks automatically before committing by adding this repo to `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/gocolts12/unity-offline-check
    rev: main  # pin to a commit SHA or release tag
    hooks:
      - id: unity-meta-check
        # args: [--project, unity]  # optional if Assets/ is not at ./Assets or ./unity/Assets
      # - id: unity-meta-fix        # optional: generate missing .meta files instead of only checking
      - id: unity-shader-check
        # args: [--require-compiler]  # optional: fail if dxc/fxc is not installed
```

| Hook ID | Description | Runs on |
| :--- | :--- | :--- |
| `unity-meta-check` | Checks for missing or orphaned `.meta` files under `Assets/`. | Changes under `Assets/` |
| `unity-meta-fix` | Generates missing `.meta` files with deterministic GUIDs (`meta --fix`). | Changes under `Assets/` |
| `unity-shader-check` | Compile-checks staged `.shader` and `.hlsl` files offline with `dxc` or `fxc`. | Staged `.shader` and `.hlsl` files |

The hooks auto-detect `./Assets` or `./unity/Assets`; pass `args: [--project, path/to/unity]` if your Unity project lives elsewhere. `unity-shader-check` skips cleanly when no `dxc`/`fxc` compiler is installed unless you add `args: [--require-compiler]`.

---

## Requirements

- **`.meta` check:** Python 3.10+ (standard library only)
- **Shader check:** `dxc` or `fxc` on `PATH`, `UNITY_SHADER_COMPILER=/path/to/dxc`, or Windows SDK `dxc.exe`/`fxc.exe` (auto-discovered from WSL under `/mnt/c/Program Files (x86)/Windows Kits/10/bin/*/x64/`). Pass `--require-compiler` to fail in CI if no compiler is present.
- **C# compile check:** `.NET 8 SDK` (`dotnet`), `python3`, and `docker` (only needed on the first run to populate `$UNITY_OFFLINE_CACHE`, default `~/.cache/unity-offline-check/<image-tag>`).

### Useful Flags & Environment Variables

- `UNITY_OFFLINE_CACHE`: Override the extracted GameCI assembly cache directory.
- `--image-tag TAG`: Override the GameCI `unityci/editor` Docker image tag (default: `ubuntu-6000.3.28f1-base-3`).
- `UNITY_SHADER_COMPILER`: Explicit path to `dxc` or `fxc` (or `none` to skip).
- `-q`, `--quiet`: Print only errors and each check's final PASS/FAIL line. Progress messages, section headers, and hints are left out. Every command takes it, `all` included, and so does each script in `scripts/`. It cannot be combined with `--verbose`.
- `--assets-subdir`: Subdirectory under `--project` to scan for shaders (default: `Assets`).
- `csharp --json`: Write a single JSON object to stdout after both builds. It contains `status` (`passed` or `failed`), `image_tag`, and `passes.editor` and `passes.player`, each with an `assemblies` count and a list of distinct compiler `errors`. Diagnostics and the `--keep` path go to stderr. Exit codes remain 0 for success, 1 for compiler errors, and 2 for setup failures (no summary).
- `shaders --json`: Write one JSON object to stdout with `status` (`passed`, `failed`, or `skipped`), `compiler` (`dxc`, `fxc`, or `null`), `files` (sorted paths, relative to the project when possible), and `errors`. Each error has a `file`, `line`, `column`, and `message`. Unknown locations are `null`. Repeated diagnostics across stages and variants appear once. Exit codes stay the same (0 for success or a skip, 1 for shader errors, 2 for invalid input or a missing required compiler).
- `shaders --list-files`: Print the `.shader` and `.hlsl` files found under `--project` and `--assets-subdir`, one per line and relative to the project when possible, then exit without compiling. No `dxc` or `fxc` is needed. It cannot be combined with file paths or `--json`.
- `meta --json`: Print paths in a JSON object. `missing` lists assets without metadata, `orphans` lists metadata without assets, and `fixed` lists the metadata files written by `--fix`. When multiple files share a GUID, `duplicate_guids` maps each repeated GUID to its metadata paths. The command exits with status 1 if any issues remain.
- `--namespace`: Prefix used when hashing deterministic `.meta` GUIDs (default: `unity-offline-check`).

---

## Use with AI Coding Agents (`CLAUDE.md` / `AGENTS.md`)

Drop a quick instruction into your repo's `AGENTS.md` or `CLAUDE.md`:

```markdown
Before committing any Unity C#, shader, or Asset changes:
1. Run `python3 path/to/unity-offline-check/scripts/unity_meta.py --assets unity/Assets --fix`
2. Run `python3 path/to/unity-offline-check/scripts/offline_shader_compile.py --project unity`
3. Run `path/to/unity-offline-check/scripts/offline_unity_compile.sh --project unity`
```

---

## Roadmap & Contributions Wanted

This project is intentionally modular so anyone can contribute missing stubs or profiles in 15 minutes! Check out our [`good first issue`](https://github.com/gocolts12/unity-offline-check/issues?q=is%3Aopen+label%3A%22good+first+issue%22) tickets and [CONTRIBUTING.md](CONTRIBUTING.md):

- Unity **2022.3 LTS** and **Unity 6.x** tested image profiles
- Expanded **URP**, **HDRP**, and **Built-in RP** shader stubs (`Shadows.hlsl`, `DeclareDepthTexture.hlsl`, `UnityCG.cginc`)
- Common UPM package C# stubs (**Cinemachine**, **Addressables**, **Netcode for GameObjects**, **TextMeshPro**)
- Native **PowerShell** wrapper (`unity-offline-check.ps1`) and macOS `dxc` discovery

---

## License

MIT — see [LICENSE](LICENSE).
