#!/usr/bin/env python3
"""Verify vendored pdfcadcore and repo_context_builder_core.py stay in sync.

FC is canonical for the shared core. Reviewed host variants are pinned to exact
bytes below. This script rejects drift and never replaces a pinned variant.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = SCRIPT_DIR / "pdfcadcore_sync_manifest.json"

REPO_CORE_DIRS: Dict[str, Path] = {
    "FC": Path(r"C:\1PDF-Importer-FreeCAD") / "PDFVectorImporter" / "pdfcadcore",
    "BL": Path(r"C:\1PDF-Importer-Blender") / "pdf_vector_importer" / "pdfcadcore",
    "LC": Path(r"C:\1PDF-Importer-LibreCAD") / "pdfcadcore",
}

REPO_CONTEXT_BUILDER_PATHS: Tuple[Path, ...] = (
    Path(r"C:\1 Structural_Steel_Shapes_App") / "repo_context_builder_core.py",
    Path(r"C:\1BlueCollar-Website") / "repo_context_builder_core.py",
    Path(r"C:\1PDF-Importer-SketchUp") / "repo_context_builder_core.py",
    Path(r"C:\1PDF-Importer-Blender") / "repo_context_builder_core.py",
    Path(r"C:\1PDF-Importer-FreeCAD") / "repo_context_builder_core.py",
    Path(r"C:\1PDF-Importer-LibreCAD") / "repo_context_builder_core.py",
)

# The checker itself ships as three byte-identical copies (FC canonical +
# BL/LC) and drifted twice on 2026-06-09 under concurrent edits, so it is in
# its own manifest exactly like repo_context_builder_core.py (board Q-09-c).
# Workflow: edit FC's copy, Copy-Item to BL/LC, then --write-manifest.
SELF_NAME = "pdfcadcore_sync_check.py"
SELF_COPY_PATHS: Tuple[Path, ...] = (
    Path(r"C:\1PDF-Importer-FreeCAD") / SELF_NAME,
    Path(r"C:\1PDF-Importer-Blender") / SELF_NAME,
    Path(r"C:\1PDF-Importer-LibreCAD") / SELF_NAME,
)

# Preserve existing host-specific text fidelity. Every exception is pinned to
# exact reviewed bytes, never a filename-only exemption. --fix must not copy
# FC over these specialized implementations. Update hashes only after review.
KNOWN_DIVERGENCES: Dict[str, Dict[str, str]] = {
    # Reviewed Blender clipping, embedded-font identity, delivery reporting and
    # source extraction at 64c2357; these preserve host-native proof/readiness.
    # import_report.py re-pinned 2026-12-04 for the canonical damaged-PDF
    # warning (build_pdf_repair_note), added to the variant unchanged.
    "BL": {
        "drawing_clips.py": "7b13698500ca6d0c9c0e0242a136c61333c6a9c9b26bc198b41e29425af14e6b",
        "embedded_fonts.py": "f5608470f7ef93b6555b2635e87debfe4941e54badcd8295a62c944a1de4b2e4",
        "import_report.py": "9cef2dccacba853d683baa0e9d091e9b30f4a8b1d98d36d50f0cdcd1237b792e",
        "primitive_extractor.py": "4c6ce01b197cedff5a42b3905a6da01322651e3f1af8538d419df4dbd2bcbed5",
    },
    # Reviewed LibreCAD source/legacy-runtime behavior plus the truthful text
    # delivery summary at be7ba5d; no 3D host report is replaced by these bytes.
    # 2026-12-04: fitz_loader.py is canonical again (an owner-password-only
    # PDF opens without a password and is no longer refused), and
    # import_report.py is re-pinned for the canonical damaged-PDF warning.
    "LC": {
        "drawing_clips.py": "85478ab862e03ac1c787812f6d4e228859852e4d2c802597cb50bf633e1d4403",
        "import_report.py": "960b96279db4e76592a1b605038b058863e52c007fd0557431a538e41ca1d15c",
        "primitives.py": "bc11864654b03fcdccb2b794b1db1e07e1a005b7665feb392d959dddd5ef6b51",
        "primitive_extractor.py": "a6f5a53b255bdbee26c12d2a40adad340ea33ccd145606548d2fa25e4a2fb631",
    },
}


def sha256_file(path: Path) -> str:
    """Hash file content with line endings normalized (CRLF -> LF).

    The repos store LF via .gitattributes, but local tools sometimes leave
    CRLF working copies while CI checkouts are LF. Hashing normalized bytes
    keeps the manifest stable across both, so EOL churn can never read as
    core drift (same lesson as the corpus-level checker, 2026-06-08).
    """
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest().lower()


def load_manifest() -> Dict[str, str]:
    if not MANIFEST_PATH.is_file():
        raise SystemExit(f"Missing manifest: {MANIFEST_PATH}")
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return {str(k): str(v).lower() for k, v in data.items()}


def detect_local_repo() -> Optional[str]:
    if (SCRIPT_DIR / "PDFVectorImporter" / "pdfcadcore").is_dir():
        return "FC"
    if (SCRIPT_DIR / "pdf_vector_importer" / "pdfcadcore").is_dir():
        return "BL"
    if (SCRIPT_DIR / "pdfcadcore").is_dir() and (SCRIPT_DIR / "dxf_builder.py").is_file():
        return "LC"
    return None


def local_core_dir(repo: str) -> Path:
    """Return the detected checkout's core, never a same-host main checkout."""
    if repo == "FC":
        return SCRIPT_DIR / "PDFVectorImporter" / "pdfcadcore"
    if repo == "BL":
        return SCRIPT_DIR / "pdf_vector_importer" / "pdfcadcore"
    if repo == "LC":
        return SCRIPT_DIR / "pdfcadcore"
    raise ValueError(f"unknown repository code: {repo}")


def iter_core_files(core_dir: Path) -> Iterable[Path]:
    for path in sorted(core_dir.glob("*.py")):
        if path.name.startswith("."):
            continue
        yield path


def build_manifest(
    source_repo: str,
    core_dir: Path,
    previous: Dict[str, str],
) -> Dict[str, str]:
    """Refresh canonical hashes without silently repinning host variants.

    A single-host checkout cannot derive FC's bytes from a specialized file.
    Preserve its existing canonical reference, and require the reviewed host
    bytes to match before any manifest is written. FC itself remains canonical.
    """
    overrides = KNOWN_DIVERGENCES.get(source_repo, {})
    manifest: Dict[str, str] = {}
    present = set()
    for path in iter_core_files(core_dir):
        name = path.name
        present.add(name)
        actual = sha256_file(path)
        if name in overrides:
            if actual != overrides[name]:
                raise ValueError(f"{source_repo}/{name}: reviewed variant changed; refusing to repin")
            canonical = previous.get(name, "")
            if (len(canonical) != 64
                    or any(character not in "0123456789abcdef" for character in canonical)):
                raise ValueError(f"{source_repo}/{name}: canonical hash is missing or invalid")
            manifest[name] = canonical
        else:
            manifest[name] = actual
    missing = sorted(set(overrides) - present)
    if missing:
        raise ValueError(f"{source_repo}: reviewed variant files are missing: {', '.join(missing)}")
    return manifest


def check_repo_core(
    repo: str,
    core_dir: Path,
    manifest: Dict[str, str],
    fix: bool,
    canonical_dir: Path,
) -> List[str]:
    errors: List[str] = []
    overrides = KNOWN_DIVERGENCES.get(repo, {})

    if not core_dir.is_dir():
        return [f"{repo}: missing core directory {core_dir}"]

    for name in sorted(set(overrides) - set(manifest)):
        errors.append(f"{repo}: reviewed variant not listed in canonical manifest: {name}")

    for path in iter_core_files(core_dir):
        name = path.name
        if name not in manifest:
            errors.append(f"{repo}: unexpected core file not in manifest: {name}")
            continue

        actual = sha256_file(path)
        expected = overrides.get(name, manifest[name])
        if actual == expected:
            continue

        errors.append(
            f"{repo}/{name}: hash mismatch (expected {expected[:12]}..., got {actual[:12]}...)"
        )
        if fix and repo != "FC" and name not in overrides:
            src = canonical_dir / name
            if src.is_file():
                shutil.copy2(src, path)
                print(f"FIXED: copied canonical {name} -> {path}")

    # A manifest file absent from the embedded copy is drift too — without
    # this, a newly added core module can silently never ship to a host.
    present = {p.name for p in iter_core_files(core_dir)}
    for name in sorted(set(manifest) - present - {"repo_context_builder_core.py", SELF_NAME}):
        errors.append(f"{repo}: missing core file listed in manifest: {name}")
        if fix and repo != "FC" and name not in overrides:
            src = canonical_dir / name
            if src.is_file():
                shutil.copy2(src, core_dir / name)
                print(f"FIXED: copied canonical {name} -> {core_dir / name}")

    return errors


def check_repo_context_builder(
    manifest: Dict[str, str],
    paths: Optional[Iterable[Path]] = None,
) -> List[str]:
    key = "repo_context_builder_core.py"
    if key not in manifest:
        return [f"manifest missing {key}"]

    expected = manifest[key]
    existing: List[Tuple[Path, str]] = []
    for path in paths if paths is not None else REPO_CONTEXT_BUILDER_PATHS:
        if path.is_file():
            existing.append((path, sha256_file(path)))

    if not existing:
        print(f"SKIP: no {key} files found (single-repo checkout?)")
        return []

    unique = {digest for _, digest in existing}
    if len(unique) == 1 and unique.pop() == expected:
        print(f"OK: {key} in sync across {len(existing)} repos")
        return []

    errors: List[str] = []
    for path, digest in existing:
        if digest != expected:
            errors.append(
                f"{path}: hash mismatch (expected {expected[:12]}..., got {digest[:12]}...)"
            )
    if len(unique) > 1:
        errors.append(f"{key}: cross-repo drift among {len(existing)} copies")
    return errors


def check_self_copies(
    manifest: Dict[str, str],
    paths: Optional[Iterable[Path]] = None,
) -> List[str]:
    """The checker guards its own copies (board Q-09-c).

    In a single-repo CI checkout only the local copy exists; comparing it
    against the manifest still catches a copy that was edited without
    re-propagating from FC and regenerating the manifest.
    """
    if SELF_NAME not in manifest:
        return [f"manifest missing {SELF_NAME} (rerun --write-manifest)"]
    expected = manifest[SELF_NAME]
    candidates = {p.resolve() for p in paths} if paths is not None else {
        Path(__file__).resolve()
    }
    if paths is None:
        candidates.update(p.resolve() for p in SELF_COPY_PATHS if p.is_file())
    errors: List[str] = []
    seen = 0
    for path in sorted(candidates):
        if not path.is_file():
            continue
        seen += 1
        digest = sha256_file(path)
        if digest != expected:
            errors.append(
                f"{path}: sync-check copy drift "
                f"(expected {expected[:12]}..., got {digest[:12]}...)"
            )
    if not errors:
        print(f"OK: {SELF_NAME} in sync across {seen} {'copy' if seen == 1 else 'copies'}")
    return errors


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Copy canonical FC files into drifted BL/LC copies (local dev only).",
    )
    parser.add_argument(
        "--write-manifest",
        action="store_true",
        help="Rewrite pdfcadcore_sync_manifest.json from canonical FC pdfcadcore.",
    )
    parser.add_argument(
        "--skip-cross-repo",
        action="store_true",
        help="Only validate the current repo against the manifest.",
    )
    args = parser.parse_args(argv)

    local_repo = detect_local_repo()
    if args.skip_cross_repo and local_repo:
        canonical_dir = local_core_dir(local_repo)
    else:
        canonical_dir = (
            local_core_dir("FC") if local_repo == "FC" else REPO_CORE_DIRS["FC"]
        )
    if args.write_manifest:
        source_repo = local_repo if args.skip_cross_repo and local_repo else "FC"
        try:
            previous = load_manifest() if MANIFEST_PATH.is_file() else {}
            manifest = build_manifest(source_repo, canonical_dir, previous)
        except ValueError as error:
            print(f"MANIFEST NOT WRITTEN: {error}")
            return 1
        rcb = SCRIPT_DIR / "repo_context_builder_core.py"
        if rcb.is_file():
            manifest["repo_context_builder_core.py"] = sha256_file(rcb)
        manifest[SELF_NAME] = sha256_file(Path(__file__).resolve())
        MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote manifest: {MANIFEST_PATH}")
        if not args.skip_cross_repo:
            for repo, core_dir in REPO_CORE_DIRS.items():
                if repo == "FC":
                    continue
                repo_root = core_dir.parents[1] if repo == "BL" else core_dir.parent
                dest_manifest = repo_root / "pdfcadcore_sync_manifest.json"
                if repo_root.is_dir():
                    dest_manifest.write_text(
                        json.dumps(manifest, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    print(f"Copied manifest -> {dest_manifest}")
        return 0

    manifest = load_manifest()
    errors: List[str] = []

    if local_repo:
        core_dir = local_core_dir(local_repo)
        errors.extend(check_repo_core(local_repo, core_dir, manifest, args.fix, canonical_dir))
    else:
        print("WARN: could not detect local repo layout")

    if not args.skip_cross_repo:
        for repo, core_dir in REPO_CORE_DIRS.items():
            if local_repo and repo == local_repo:
                continue
            if core_dir.is_dir():
                errors.extend(check_repo_core(repo, core_dir, manifest, args.fix, canonical_dir))

    if args.skip_cross_repo:
        errors.extend(
            check_repo_context_builder(
                manifest,
                (SCRIPT_DIR / "repo_context_builder_core.py",),
            )
        )
        errors.extend(check_self_copies(manifest, (Path(__file__).resolve(),)))
    else:
        errors.extend(check_repo_context_builder(manifest))
        errors.extend(check_self_copies(manifest))

    if errors:
        print("DRIFT DETECTED:")
        for err in errors:
            print(f"  - {err}")
        return 1

    print("ALL IN SYNC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
