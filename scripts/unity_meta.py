#!/usr/bin/env python
"""Check, and optionally write, Unity .meta files under Assets/.

Unity gives every asset and folder a .meta file holding its GUID. Headless agents and CI runners
cannot run Unity locally, so a file added without a .meta would get a random GUID in each CI run or
on another developer's machine. This tool generates missing .meta files with deterministic GUIDs
derived from the relative path and an optional namespace.

    python3 scripts/unity_meta.py --assets /path/to/Assets        # list missing and orphaned .meta files
    python3 scripts/unity_meta.py --assets /path/to/Assets --fix  # write missing ones (never overwrites existing)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from sarif_report import result as sarif_result, write_report

DEFAULT_IGNORED = {"StreamingAssets/data", "StreamingAssets/data.meta"}


def default_assets_dir() -> Path:
    cwd = Path.cwd()
    if (cwd / "Assets").is_dir():
        return cwd / "Assets"
    if (cwd / "unity" / "Assets").is_dir():
        return cwd / "unity" / "Assets"
    return cwd / "Assets"

FOLDER = """fileFormatVersion: 2
guid: {guid}
folderAsset: yes
DefaultImporter:
  externalObjects: {{}}
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

SCRIPT = """fileFormatVersion: 2
guid: {guid}
MonoImporter:
  externalObjects: {{}}
  serializedVersion: 2
  defaultReferences: []
  executionOrder: 0
  icon: {{instanceID: 0}}
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

ASMDEF = """fileFormatVersion: 2
guid: {guid}
AssemblyDefinitionImporter:
  externalObjects: {{}}
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

# Fill in the type-specific file ID now and leave {guid} for meta_text().
_NATIVE_FORMAT = """fileFormatVersion: 2
guid: {guid}
NativeFormatImporter:
  externalObjects: {{}}
  mainObjectFileID: %d
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

NATIVE = _NATIVE_FORMAT % 11400000
MATERIAL = _NATIVE_FORMAT % 2100000
ANIMATION_CLIP = _NATIVE_FORMAT % 7400000
ANIMATOR_CONTROLLER = _NATIVE_FORMAT % 9100000

DEFAULT = """fileFormatVersion: 2
guid: {guid}
DefaultImporter:
  externalObjects: {{}}
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

TEXT = """fileFormatVersion: 2
guid: {guid}
TextScriptImporter:
  externalObjects: {{}}
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

SHADER = """fileFormatVersion: 2
guid: {guid}
ShaderImporter:
  externalObjects: {{}}
  defaultTextures: []
  nonModifiableTextures: []
  preprocessorOverride: 0
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

SHADER_INCLUDE = """fileFormatVersion: 2
guid: {guid}
ShaderIncludeImporter:
  externalObjects: {{}}
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

# Model formats share the native importer. Keep object remaps empty: the
# sub-assets and their names are not known until Unity reads the source file.
MODEL = """fileFormatVersion: 2
guid: {guid}
ModelImporter:
  serializedVersion: 22200
  internalIDToNameTable: []
  externalObjects: {{}}
  meshes:
    globalScale: 1
    meshCompression: 0
    addColliders: 0
    useFileUnits: 1
    useFileScale: 1
  importAnimation: 1
  userData:
  assetBundleName:
  assetBundleVariant:
"""

# "script" points to ShaderGraphImporter.cs in com.unity.shadergraph,
# not to the graph asset or to a generated project GUID.
SHADER_GRAPH = """fileFormatVersion: 2
guid: {guid}
ScriptedImporter:
  internalIDToNameTable: []
  externalObjects: {{}}
  serializedVersion: 2
  userData:
  assetBundleName:
  assetBundleVariant:
  script: {{fileID: 11500000, guid: 625f186215c104763be7675aa2d941aa, type: 3}}
"""

AUDIO = """fileFormatVersion: 2
guid: {guid}
AudioImporter:
  externalObjects: {{}}
  serializedVersion: 7
  defaultSettings:
    serializedVersion: 2
    loadType: 0
    sampleRateSetting: 0
    sampleRateOverride: 44100
    compressionFormat: 1
    quality: 1
    conversionMode: 0
    preloadAudioData: 0
  platformSettingOverrides: {{}}
  forceToMono: 0
  normalize: 1
  loadInBackground: 0
  ambisonic: 0
  3D: 1
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

# The font family is embedded in the font file and can differ from its filename.
FONT = """fileFormatVersion: 2
guid: {guid}
TrueTypeFontImporter:
  externalObjects: {{}}
  serializedVersion: 4
  fontSize: 16
  forceTextureCase: -2
  characterSpacing: 0
  characterPadding: 1
  includeFontData: 1
  fontNames: []
  fallbackFontReferences: []
  customCharacters:
  fontRenderingMode: 0
  ascentCalculationMode: 1
  useLegacyBoundsCalculation: 0
  shouldRoundAdvanceValue: 1
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

PREFAB = """fileFormatVersion: 2
guid: {guid}
PrefabImporter:
  externalObjects: {{}}
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

# Unity writes a DefaultImporter for scenes; this alias keeps the mapping explicit.
SCENE = DEFAULT

# Unity 2022.3 defaults for a regular (non-sprite) texture. Newer editors upgrade serializedVersion
# on import without changing the GUID.
TEXTURE = """fileFormatVersion: 2
guid: {guid}
TextureImporter:
  internalIDToNameTable: []
  externalObjects: {{}}
  serializedVersion: 12
  mipmaps:
    mipMapMode: 0
    enableMipMap: 1
    sRGBTexture: 1
    linearTexture: 0
    fadeOut: 0
    borderMipMap: 0
    mipMapsPreserveCoverage: 0
    alphaTestReferenceValue: 0.5
    mipMapFadeDistanceStart: 1
    mipMapFadeDistanceEnd: 3
  bumpmap:
    convertToNormalMap: 0
    externalNormalMap: 0
    heightScale: 0.25
    normalMapFilter: 0
    flipGreenChannel: 0
  isReadable: 0
  streamingMipmaps: 0
  streamingMipmapsPriority: 0
  vTOnly: 0
  ignoreMipmapLimit: 0
  grayScaleToAlpha: 0
  generateCubemap: 6
  cubemapConvolution: 0
  seamlessCubemap: 0
  textureFormat: 1
  maxTextureSize: 2048
  textureSettings:
    serializedVersion: 2
    filterMode: 1
    aniso: 1
    mipBias: 0
    wrapU: 0
    wrapV: 0
    wrapW: 0
  nPOTScale: 1
  lightmap: 0
  compressionQuality: 50
  spriteMode: 0
  spriteExtrude: 1
  spriteMeshType: 1
  alignment: 0
  spritePivot: {{x: 0.5, y: 0.5}}
  spritePixelsToUnits: 100
  spriteBorder: {{x: 0, y: 0, z: 0, w: 0}}
  spriteGenerateFallbackPhysicsShape: 1
  alphaUsage: 1
  alphaIsTransparency: 0
  spriteTessellationDetail: -1
  textureType: 0
  textureShape: 1
  singleChannelComponent: 0
  flipbookRows: 1
  flipbookColumns: 1
  maxTextureSizeSet: 0
  compressionQualitySet: 0
  textureFormatSet: 0
  ignorePngGamma: 0
  applyGammaDecoding: 0
  swizzle: 50462976
  cookieLightType: 0
  platformSettings:
  - serializedVersion: 3
    buildTarget: DefaultTexturePlatform
    maxTextureSize: 2048
    resizeAlgorithm: 0
    textureFormat: -1
    textureCompression: 1
    compressionQuality: 50
    crunchedCompression: 0
    allowsAlphaSplitting: 0
    overridden: 0
    ignorePlatformSupport: 0
    androidETC2FallbackOverride: 0
    forceMaximumCompressionQuality_BC6H_BC7: 0
  spriteSheet:
    serializedVersion: 2
    sprites: []
    outline: []
    physicsShape: []
    bones: []
    spriteID: 
    internalID: 0
    vertices: []
    indices: 
    edges: []
    weights: []
    secondaryTextures: []
    nameFileIdTable: {{}}
  mipmapLimitGroupName: 
  pSDRemoveMatte: 0
  userData: 
  assetBundleName: 
  assetBundleVariant: 
"""

BY_SUFFIX = {".cs": SCRIPT, ".asmdef": ASMDEF, ".asmref": ASMDEF, ".asset": NATIVE,
             ".json": TEXT, ".txt": TEXT, ".md": TEXT, ".csv": TEXT,
             ".shader": SHADER, ".hlsl": SHADER_INCLUDE, ".shadergraph": SHADER_GRAPH,
             ".fbx": MODEL, ".obj": MODEL, ".blend": MODEL,
             ".ogg": AUDIO, ".wav": AUDIO, ".mp3": AUDIO,
             ".ttf": FONT, ".otf": FONT,
             ".anim": ANIMATION_CLIP, ".controller": ANIMATOR_CONTROLLER,
             ".mat": MATERIAL, ".prefab": PREFAB, ".unity": SCENE,
             ".png": TEXTURE, ".jpg": TEXTURE, ".jpeg": TEXTURE, ".tga": TEXTURE, ".psd": TEXTURE,
             ".tif": TEXTURE, ".tiff": TEXTURE, ".exr": TEXTURE}


def guid_for(rel: str, namespace: str = "unity-offline-check") -> str:
    return hashlib.md5(f"{namespace}:{rel}".encode("utf-8")).hexdigest()


def skipped(rel: str, ignored: set[str] | None = None) -> bool:
    parts = rel.split("/")
    if any(p.startswith(".") or p.endswith("~") for p in parts):
        return True
    active_ignored = DEFAULT_IGNORED if ignored is None else ignored
    return any(rel == i or rel.startswith(i + "/") for i in active_ignored)


def scan(assets: Path | None = None, ignored: set[str] | None = None) -> tuple[list[Path], list[Path]]:
    """Return (assets missing a .meta, .meta files with no asset)."""
    assets_dir = (assets or default_assets_dir()).resolve()
    missing, orphans = [], []
    if not assets_dir.is_dir():
        return missing, orphans
    names = {p.relative_to(assets_dir).as_posix() for p in assets_dir.rglob("*")}
    for rel in sorted(names):
        if skipped(rel, ignored):
            continue
        path = assets_dir / rel
        if path.suffix == ".meta":
            if rel[:-5] not in names or not path.with_suffix("").exists():
                orphans.append(path)
        elif rel + ".meta" not in names or not path.with_name(path.name + ".meta").exists():
            missing.append(path)
    return missing, orphans


def duplicate_guids(assets: Path, ignored: set[str]) -> dict[str, list[str]]:
    paths = {}
    for meta in sorted(assets.rglob("*.meta")):
        if skipped(meta.relative_to(assets).as_posix(), ignored) or meta.is_symlink() or not meta.is_file():
            continue
        with meta.open(encoding="utf-8-sig", errors="replace") as source:
            for line in source:
                match = re.fullmatch(r"guid:\s*([0-9a-fA-F]{32})\s*", line)
                if match:
                    paths.setdefault(match[1].lower(), []).append(_display(meta, assets.parent))
                    break
    return {guid: files for guid, files in paths.items() if len(files) > 1}


def meta_text(path: Path, assets: Path | None = None, namespace: str = "unity-offline-check") -> str:
    assets_dir = (assets or default_assets_dir()).resolve()
    rel = path.resolve().relative_to(assets_dir).as_posix()
    template = FOLDER if path.is_dir() else BY_SUFFIX.get(path.suffix.lower(), DEFAULT)
    return template.format(guid=guid_for(rel, namespace=namespace))


def _display(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


META_RULES = {
    "missing-meta": "Unity asset has no .meta file",
    "orphaned-meta": "Unity .meta file has no asset",
    "duplicate-guid": "Unity .meta GUID is shared by multiple assets",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check and generate Unity .meta files offline.")
    parser.add_argument("--assets", type=Path, default=None,
                        help="Path to the Unity Assets directory (default: ./Assets or ./unity/Assets)")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Report missing, orphaned, and fixed paths as JSON")
    output.add_argument("--sarif", action="store_true", help="Report remaining findings as SARIF 2.1.0")
    parser.add_argument("--delete-orphans", action="store_true",
                        help="Delete orphaned .meta files except possible case-only renames")
    parser.add_argument("--fix", action="store_true",
                        help="Write missing .meta files using deterministic GUIDs")
    parser.add_argument("--namespace", default="unity-offline-check",
                        help="Namespace prefix for deterministic GUID hashing (default: unity-offline-check)")
    parser.add_argument("--ignore", action="append", default=[],
                        help="Relative path prefix under Assets/ to ignore (repeatable)")
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="Print only problems and the final result line (no effect with --json)")
    args = parser.parse_args(argv)

    assets_dir = (args.assets if args.assets is not None else default_assets_dir()).resolve()
    if not assets_dir.is_dir():
        message = f"unity_meta: Assets directory not found: {assets_dir}"
        if args.sarif:
            write_report("unity-offline-check meta", META_RULES, [], [("error", message)], successful=False)
        else:
            print(message, file=sys.stderr)
        return 2

    root = assets_dir.parent
    ignored = set(DEFAULT_IGNORED) | {item.strip("/") for item in args.ignore if item.strip("/")}
    missing, orphans = scan(assets_dir, ignored)
    removed = []
    if args.delete_orphans:
        asset_names = {p.as_posix().casefold() for p in assets_dir.rglob("*")}
        retained = []
        for meta in orphans:
            asset = meta.with_suffix("")
            if (asset.as_posix().casefold() in asset_names or asset.exists() or asset.is_symlink()
                    or meta.is_symlink() or not meta.is_file() or not meta.resolve().is_relative_to(assets_dir)):
                retained.append(meta)
                continue
            display = _display(meta, root)
            try:
                meta.unlink()
            except OSError as exc:
                print(f"could not remove {display}: {exc}", file=sys.stderr)
                retained.append(meta)
                continue
            removed.append(display)
            if not (args.json or args.sarif or args.quiet):
                print(f"removed {display}")
        orphans = retained
    fixed = []
    if args.fix:
        orphan_names = {p.as_posix().casefold() for p in orphans}
        still_missing = []
        for path in missing:
            meta = Path(str(path) + ".meta")
            if meta.as_posix().casefold() in orphan_names:
                still_missing.append(path)  # Preserve the existing GUID for a case-only rename.
                continue
            try:
                with meta.open("x", encoding="utf-8", newline="\n") as output:
                    output.write(meta_text(path, assets_dir, namespace=args.namespace))
            except FileExistsError:
                still_missing.append(path)
                continue
            fixed.append(_display(meta, root))
            if not (args.json or args.sarif or args.quiet):
                print(f"wrote {_display(path, root)}.meta")
        missing = still_missing
    duplicates = duplicate_guids(assets_dir, ignored)
    if args.sarif:
        results = [
            sarif_result("missing-meta", "Missing .meta: " + _display(path, root), path)
            for path in missing
        ] + [
            sarif_result("orphaned-meta", "Orphaned .meta: " + _display(path, root), path)
            for path in orphans
        ] + [
            sarif_result("duplicate-guid", f"Duplicate GUID {guid}: {', '.join(files)}", root / file)
            for guid, files in duplicates.items() for file in files
        ]
        write_report("unity-offline-check meta", META_RULES, results)
        return int(bool(results))
    if args.json:
        print(json.dumps({
            **({"removed": removed} if args.delete_orphans else {}),
            "missing": [_display(path, root) for path in missing],
            "orphans": [_display(path, root) for path in orphans],
            "fixed": fixed,
            **({"duplicate_guids": duplicates} if duplicates else {}),
        }))
        return int(bool(missing or orphans or duplicates))
    for guid, files in duplicates.items():
        print(f"duplicate GUID {guid}: {', '.join(files)}")
    for path in missing:
        print(f"missing .meta: {_display(path, root)}")
    for path in orphans:
        print(f"orphaned .meta (its asset is gone): {_display(path, root)}")
    wrote = f"; wrote {len(fixed)} with --fix" if fixed else ""
    if missing or orphans or duplicates:
        if duplicates:
            wrote += f"; {len(duplicates)} duplicate GUID(s)"
        if (missing or orphans) and not args.quiet:
            print("Correct case-only .meta renames, delete true orphans, then re-run with --fix")
        print(f"unity_meta: FAILED: {len(missing)} missing, {len(orphans)} orphaned .meta file(s){wrote}")
        return 1
    print(f"unity_meta: all passed: no missing or orphaned .meta files{wrote}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
