"""Batch CLI for PDF -> DXF conversion."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .cli import _print_stderr, _safe_print
from .exporters.dxf_exporter import (
    DxfExportOptions,
    degraded_text_item_lines,
    degraded_text_items,
    export_to_dxf,
    searchable_text_warning_line,
)
from .core.document import pdf_repair_warning_line
from .importer import run_import


def _collect_pdfs(root: Path, recursive: bool) -> list[Path]:
    if recursive:
        return sorted(p for p in root.rglob("*.pdf") if p.is_file())
    return sorted(p for p in root.glob("*.pdf") if p.is_file())


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Batch-convert PDF vectors to LibreCAD-ready DXF.")
    p.add_argument("input_dir", help="Directory containing PDF files")
    p.add_argument("output_dir", help="Directory to write DXF files")
    p.add_argument("--mode", default="auto",
                   choices=["auto", "vector", "raster", "hybrid"],
                   help="Import mode (BCS-ARCH-001)")
    p.add_argument(
        "--text-mode",
        default="text",
        choices=["text", "labels", "3d_text", "glyphs", "geometry", "raster"],
        help="Text rendering (orthogonal to --mode)",
    )
    p.add_argument("--pages", default="all", help="Page spec (default: all)")
    p.add_argument("--dxf-version", default="R2010",
                   choices=["R12", "R2000", "R2004", "R2007", "R2010", "R2013", "R2018"],
                   help="Target DXF version (default: R2010)")
    p.add_argument("--page-arrangement", default="spread",
                   choices=["spread", "compact", "touch", "overlay"],
                   help="Multi-page placement mode (default: spread = 20%% gap)")
    p.add_argument("--page-gap-ratio", type=float, default=0.02,
                   help="Gap ratio used when --page-arrangement=compact")
    p.add_argument("--recursive", action="store_true", help="Include subfolders")
    p.add_argument("--json", default=None, help="Write aggregate JSON report")
    p.add_argument(
        "--self-test",
        action="store_true",
        help="Verify all bundled runtime dependencies and exit",
    )
    return p


def main() -> int:
    if sys.argv[1:] == ["--self-test"]:
        from .runtime_self_test import run_runtime_self_test

        return run_runtime_self_test()

    args = build_parser().parse_args()
    root = Path(args.input_dir).expanduser().resolve()
    out_root = Path(args.output_dir).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"Input directory not found: {root}")
    out_root.mkdir(parents=True, exist_ok=True)

    pdfs = _collect_pdfs(root, recursive=args.recursive)
    if not pdfs:
        raise SystemExit(f"No PDF files found under: {root}")

    aggregate = {
        "root": str(root),
        "output_dir": str(out_root),
        "mode": args.mode,
        "text_mode": args.text_mode,
        "total": len(pdfs),
        "passed": 0,
        "degraded": 0,
        "failed": 0,
        "warnings": 0,
        "results": [],
    }

    for pdf in pdfs:
        rel = pdf.relative_to(root)
        out_dxf = out_root / rel.with_suffix(".dxf")
        out_dxf.parent.mkdir(parents=True, exist_ok=True)
        overrides = {
            "pages": args.pages,
            "import_text": True,
            "text_mode": args.text_mode,
        }
        run = None
        try:
            run = run_import(str(pdf), mode=args.mode, overrides=overrides)
            export = export_to_dxf(
                run.extraction,
                str(out_dxf),
                DxfExportOptions(
                    dxf_version=args.dxf_version,
                    include_text=run.config.text_mode != "none",
                    text_mode=run.config.text_mode,
                    include_images=True,
                    map_dashes=bool(run.config.map_dashes),
                    page_arrangement=args.page_arrangement,
                    page_gap_ratio=max(0.0, float(args.page_gap_ratio or 0.0)),
                    provenance_opts=run.config,
                ),
            )
            # A batch writes no import report per PDF, so a visible clipped fill
            # that was left out is said here: in the record and on stderr.
            clip_fill_delivery = run.extraction.clip_fill_delivery()
            clip_fill_warning = run.extraction.clip_fill_warning(
                see="See clip_fill_delivery in the batch report." if args.json
                else "Run the batch with --json for the clip_fill_delivery records."
            )
            clip_fill_warnings = clip_fill_delivery["dropped"] + clip_fill_delivery["approximated"]
            if clip_fill_warning:
                _print_stderr(f"{rel}: {clip_fill_warning}")
            # Text a font delivered as raw glyph codes. A batch rewrites those
            # characters from an external reference face like any other run, so
            # it says so here too; a recovered span is stated and only an
            # unproven one warns.
            glyph_code_delivery = run.extraction.glyph_code_delivery()
            glyph_code_warning = run.extraction.glyph_code_warning(
                see="See text_glyph_codes in the batch report." if args.json
                else "Run the batch with --json for the text_glyph_codes records."
            )
            glyph_code_warnings = int(glyph_code_delivery["unproven"])
            if glyph_code_warning:
                _print_stderr(f"{rel}: {glyph_code_warning}")
            # A degraded text item never costs the sheet (the DXF is written), but
            # such a sheet is DEGRADED, never passed, and the batch exits non-zero.
            degraded = degraded_text_items(export.text_deliveries)
            for line in degraded_text_item_lines(degraded["items"], degraded["total"]):
                _print_stderr(f"{rel}: {line}")
            # A lost hidden search-text companion is a warning; the sheet still passes.
            search_text = export.searchable_text_companions
            search_text_warning = searchable_text_warning_line(
                search_text,
                see="See searchable_text_companions in the batch report." if args.json
                else "Run the batch with --json for the searchable_text_companions records.",
            )
            if search_text_warning:
                _print_stderr(f"{rel}: {search_text_warning}")
            # A damaged PDF MuPDF had to repair: written, but part of the
            # drawing may be missing.
            pdf_repair_warning = pdf_repair_warning_line(run.extraction)
            if pdf_repair_warning:
                _print_stderr(f"{rel}: WARNING: {pdf_repair_warning}")
            warnings = (
                clip_fill_warnings + int(degraded["total"])
                + int(search_text["failed"]) + int(search_text["mismatch"])
                + glyph_code_warnings + (1 if pdf_repair_warning else 0)
            )
            aggregate["degraded" if degraded["total"] else "passed"] += 1
            aggregate["warnings"] += warnings
            aggregate["results"].append({
                "pdf": str(pdf),
                "dxf": export.output_path,
                "status": "DEGRADED" if degraded["total"] else "PASS",
                "text_items_degraded": degraded["total"],
                "mode": args.mode,
                "text_mode": args.text_mode,
                "entities": export.entity_count,
                "images": export.image_count,
                "warnings": warnings,
                "clip_fill_delivery": clip_fill_delivery,
                "text_glyph_codes": glyph_code_delivery,
                "searchable_text_companions": search_text,
                "pdf_repaired": bool(pdf_repair_warning),
            })
        except Exception as exc:  # noqa: BLE001
            aggregate["failed"] += 1
            aggregate["results"].append({
                "pdf": str(pdf),
                "status": "FAIL",
                "mode": args.mode,
                "text_mode": args.text_mode,
                "error": str(exc),
            })
        finally:
            if run is not None:
                run.close()

    _safe_print(
        json.dumps(
            {k: v for k, v in aggregate.items() if k != "results"},
            indent=2,
            allow_nan=False,
        )
    )

    if args.json:
        out = Path(args.json).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(aggregate, indent=2, allow_nan=False), encoding="utf-8"
        )
        _safe_print(f"Wrote report: {out}")

    # A DEGRADED sheet is uncertified exactly as a FAIL sheet is: scripts that spot
    # uncertified sheets by a non-zero exit code keep working.
    return 0 if aggregate["failed"] == 0 and aggregate["degraded"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
