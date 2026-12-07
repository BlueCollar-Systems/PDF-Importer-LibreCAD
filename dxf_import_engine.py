# -*- coding: utf-8 -*-
# dxf_import_engine.py -- Pipeline orchestrator: PDF -> pdfcadcore -> DXF
# Copyright (c) 2024-2026 BlueCollar Systems -- BUILT. NOT BOUGHT.
# Licensed under the MIT License. See LICENSE for details.
"""
Top-level conversion pipeline.  Ties together PyMuPDF extraction,
pdfcadcore recognition, and ezdxf DXF building.
"""
from __future__ import annotations

import copy
import gc
from dataclasses import asdict
import hashlib
import json
import marshal
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional
import uuid

import ezdxf
from ezdxf import bbox as ezdxf_bbox
from ezdxf.math import Matrix44

# Ensure project root is importable
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from pdfcadcore.import_config import ImportConfig
from conversion_control import (
    ActivePageCancelled, ImportStopped, check_cancel, ensure_output_is_not_source,
)
from librecad_runtime import resolve_librecad_runtime_binding
from librecad_pdf_importer.dxf_framing import (
    finite_bounds,
    frame_modelspace,
    sheet_bounds,
    union_bounds,
)
from librecad_pdf_importer.ink_color import rule_identity as ink_rule_identity
from librecad_pdf_importer.checkpoint_linetypes import load_checkpoint_resources
from librecad_pdf_importer.native_text_styles import preserve_native_text_styles


class ResumeMismatchError(RuntimeError):
    """Existing certified work belongs to a different source or option set."""


class ConversionCancelled(RuntimeError):
    """User cancellation after preserving every already-certified page."""

    def __init__(self, completed_pages: int, total_pages: int, output_path: str):
        self.completed_pages = int(completed_pages)
        self.total_pages = int(total_pages)
        self.output_path = str(output_path)
        super().__init__(
            f"Conversion cancelled. Certified pages were kept: "
            f"{self.completed_pages}/{self.total_pages}. Resume with the same PDF and options."
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _engine_sha256() -> str:
    """Identify loose-source or frozen engine bytes without assuming ``__file__`` exists."""
    source_path = Path(__file__).resolve()
    if source_path.is_file():
        return _sha256(source_path)
    loader = globals().get("__loader__")
    get_code = getattr(loader, "get_code", None)
    code = get_code(__name__) if callable(get_code) else None
    if code is None:
        raise RuntimeError("Cannot establish conversion-engine identity for resume safety.")
    return hashlib.sha256(marshal.dumps(code)).hexdigest()


def _dxf_asset_inventory(dxf_path: Path, containment_root: Path) -> list[dict[str, str]]:
    """Hash every external image needed to reopen *dxf_path* safely."""
    drawing = Path(dxf_path).resolve()
    root = Path(containment_root).resolve()
    document = ezdxf.readfile(drawing)
    inventory: list[dict[str, str]] = []
    for definition in document.objects.query("IMAGEDEF"):
        raw_path = Path(str(definition.dxf.filename))
        asset = raw_path.resolve() if raw_path.is_absolute() else (drawing.parent / raw_path).resolve()
        if not asset.is_relative_to(root):
            raise RuntimeError(f"DXF image asset escapes its conversion directory: {asset}")
        if not asset.is_file():
            raise FileNotFoundError(f"DXF image asset is missing: {asset}")
        inventory.append(
            {
                "file": asset.relative_to(root).as_posix(),
                "sha256": _sha256(asset),
            }
        )
    return sorted(inventory, key=lambda item: item["file"])


def _asset_inventory_matches(records: object, containment_root: Path) -> bool:
    if not isinstance(records, list):
        return False
    root = Path(containment_root).resolve()
    for record in records:
        if not isinstance(record, dict):
            return False
        relative = record.get("file")
        expected = record.get("sha256")
        if not isinstance(relative, str) or not isinstance(expected, str):
            return False
        asset = (root / relative).resolve()
        if not asset.is_relative_to(root) or not asset.is_file() or _sha256(asset) != expected:
            return False
    return True


def _resume_options_identity(
    config: ImportConfig,
    dxf_version: str,
    librecad_executable: Optional[str] = None,
    searchable_text: bool = True,
    editable_text: bool = False,
) -> tuple[str, dict]:
    from pdf2dxf import __version__
    from dxf_text_builder import installed_font_rule_identity, native_text_pen_rule_identity

    librecad_binding = resolve_librecad_runtime_binding(librecad_executable)
    payload = {
        "importer_version": str(__version__),
        "engine_sha256": _engine_sha256(),
        "dxf_version": str(dxf_version),
        "searchable_text": bool(searchable_text),
        # Pages certified as exact outlines are never mixed with pages
        # delivered as editable LibreCAD-font text, or the other way round.
        "editable_text": bool(editable_text),
        # A page checkpoint written under another ink rule is never resumed:
        # the rule lives in the exporter, which the engine hash does not cover.
        "ink_color_rule": ink_rule_identity(),
        # Exact contour rules are bound independently of spacing compatibility.
        "installed_font_rule": installed_font_rule_identity(),
        # Editable native TEXT pens: pages made under one source-pen rule are
        # never assembled with pages made under another.
        "native_text_pen_rule": native_text_pen_rule_identity(),
        "librecad_runtime_binding": librecad_binding.identity_payload(),
        "config": asdict(config),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest(), payload


def _selected_page_indices(input_path: str, config: ImportConfig) -> list[int]:
    from pdfcadcore.fitz_loader import safe_open
    from page_selection import validate_page_indices

    with safe_open(input_path) as document:
        page_count = len(document)
    configured = getattr(config, "pages", None)
    if configured is None:
        return list(range(page_count))
    return validate_page_indices(configured, page_count)


def _load_checkpoint_modelspace(source: Any, target: Any) -> list[dict]:
    """Load isolated page resources and retain native font and pen bindings."""
    with preserve_native_text_styles(source, target):
        return load_checkpoint_resources(source, target)


def _append_checkpoint(source, target, checkpoint: Path, output: Path, next_top, drawing_bounds, pen_warnings):
    target_msp = target.modelspace()
    delivered_asset_root = output.with_name(f"{output.stem}_assets") / "resume"
    for image_definition in source.objects.query("IMAGEDEF"):
        raw_path = Path(str(image_definition.dxf.filename))
        source_asset = (
            raw_path.resolve()
            if raw_path.is_absolute()
            else (checkpoint.parent / raw_path).resolve()
        )
        if not source_asset.is_file():
            raise FileNotFoundError(
                f"Certified checkpoint image asset is missing: {source_asset}"
            )
        delivered_asset_root.mkdir(parents=True, exist_ok=True)
        delivered_asset = delivered_asset_root / (
            _sha256(source_asset) + source_asset.suffix.lower()
        )
        if delivered_asset.is_file():
            if _sha256(delivered_asset) != _sha256(source_asset):
                raise RuntimeError(
                    f"Resume image digest collision: {delivered_asset.name}"
                )
        else:
            shutil.copy2(source_asset, delivered_asset)
        image_definition.dxf.filename = os.path.relpath(
            delivered_asset,
            output.parent,
        ).replace("\\", "/")
    before = {entity.dxf.handle for entity in target_msp}
    # The hidden search-text companions certify nothing visual, so they must
    # not size a page either: ezdxf measures a frozen TEXT like any entity,
    # and every later page would be stacked somewhere else because of them.
    hidden_layers = {
        str(layer.dxf.name)
        for layer in source.layers
        if str(layer.dxf.name).endswith("TEXT_SEARCH") and layer.is_frozen()
    }
    source_extents = ezdxf_bbox.extents(
        (
            entity
            for entity in source.modelspace()
            if str(entity.dxf.layer) not in hidden_layers
        ),
        fast=False,
    )
    # The page exporter saves the sheet as the checkpoint's extents, which
    # preserves whitespace and blank pages. Placement keeps every visible
    # entity clear of the neighbouring pages (frozen search companions
    # never size anything); what is framed is decided by sheet_bounds.
    source_msp = source.modelspace()
    saved_extents = finite_bounds(source_msp.dxf.extmin, source_msp.dxf.extmax)
    page_bounds = saved_extents
    if source_extents.has_data:
        page_bounds = union_bounds(page_bounds, finite_bounds(
            source_extents.extmin, source_extents.extmax))
    if page_bounds is None:
        page_bounds = (0.0, 0.0, 1.0, 1.0)
    framed_bounds = sheet_bounds(saved_extents, page_bounds)
    offset_y = 0.0 if next_top is None else next_top - page_bounds[3]
    for warning in _load_checkpoint_modelspace(source, target):
        pen_warnings.append({"checkpoint": checkpoint.name, **warning})
    added = [entity for entity in target_msp if entity.dxf.handle not in before]
    if offset_y:
        transform = Matrix44.translate(0.0, offset_y, 0.0)
        for entity in added:
            transformer = getattr(entity, "transform", None)
            if callable(transformer):
                transformer(transform)
    drawing_bounds = union_bounds(drawing_bounds, (
        framed_bounds[0], framed_bounds[1] + offset_y,
        framed_bounds[2], framed_bounds[3] + offset_y,
    ))
    height = max(1.0, page_bounds[3] - page_bounds[1])
    return page_bounds[1] + offset_y - height * 0.2, drawing_bounds



def _write_checkpoints(checkpoints: list[Path], temporary: Path, output: Path, pen_warnings) -> None:
    target = None
    next_top = None
    drawing_bounds = None
    for checkpoint in checkpoints:
        source = ezdxf.readfile(checkpoint)
        if target is None:
            target = ezdxf.new(dxfversion=source.dxfversion)
            target.units = source.units
            if "$INSUNITS" in source.header:
                target.header["$INSUNITS"] = source.header["$INSUNITS"]
            # Match page exports, where image frames are hidden.
            if target.dxfversion != "AC1009":
                target.set_raster_variables(frame=0, quality=1, units="mm")
        next_top, drawing_bounds = _append_checkpoint(
            source, target, checkpoint, output, next_top, drawing_bounds, pen_warnings
        )
        # Drawing entities point back to their source document. Release those
        # cycles before loading another potentially large page.
        del source
        gc.collect()
    frame_modelspace(target, drawing_bounds)
    target.saveas(temporary)


def _assemble_checkpoints(checkpoints: list[Path], output_path: str, *, pen_warnings=None) -> list[dict[str, str]]:
    if not checkpoints:
        return []
    output = Path(output_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.partial{output.suffix}")
    try:
        _write_checkpoints(checkpoints, temporary, output, pen_warnings if pen_warnings is not None else [])
        # The complete target must be collectible before a fresh DXF reader
        # verifies the serialization and its relative external image files.
        gc.collect()
        inventory = _dxf_asset_inventory(temporary, output.parent)
        gc.collect()
        os.replace(temporary, output)
        return inventory
    finally:
        temporary.unlink(missing_ok=True)


def _page_degraded_text_items(record: Dict[str, Any]) -> int:
    """Degraded or dropped text items on one checkpointed page."""
    return int((record.get("text_delivery") or {}).get("degraded_item_count") or 0)


def _degraded_text_block(page_records: list[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge the pages' bounded degraded-item listings into one bounded listing."""
    from librecad_pdf_importer.exporters.dxf_exporter import (
        TEXT_ITEMS_DEGRADED_REPORT_LIMIT,
    )

    items = [
        entry
        for record in page_records
        for entry in (record.get("text_delivery") or {}).get("degraded_items") or []
    ][:TEXT_ITEMS_DEGRADED_REPORT_LIMIT]
    total = sum(_page_degraded_text_items(record) for record in page_records)
    return {"items": items, "total": total, "truncated": total > len(items)}


def _search_text_block(page_records: list[Dict[str, Any]]) -> Dict[str, Any]:
    """The pages' hidden search-text companion blocks, merged into one block.

    ``layers`` are the page reports' names; the assembled drawing prefixes each
    with its ``page_NNNN$0$``.
    """
    blocks = [record.get("searchable_text_companions") or {} for record in page_records]
    return {
        "enabled": any(bool(block.get("enabled")) for block in blocks),
        **{
            key: sum(int(block.get(key) or 0) for block in blocks)
            for key in ("written", "not_representable", "failed", "mismatch")
        },
        "layers": sorted({str(name) for block in blocks for name in block.get("layers") or []}),
    }


def _r12_pictures_rows(page_records: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Pictures DXF R12 left out, one row per page, pages resumed included."""
    return [
        dict(row)
        for record in page_records
        for row in record.get("r12_pictures_omitted") or ()
    ]


def _pdf_repair_warning(page_records: list[Dict[str, Any]]) -> str:
    """The damaged-PDF line any page record carries ('' when none does)."""
    for record in page_records:
        warning = str(record.get("pdf_repair_warning") or "")
        if warning:
            return warning
    return ""


def _page_progress(position: int, total: int, record: Dict[str, Any]) -> str:
    """A checkpointed page is announced as certified only when all its text is."""
    degraded = _page_degraded_text_items(record)
    if not degraded:
        return f"Page {position}/{total} certified"
    return (
        f"Page {position}/{total} exported with {degraded} degraded text item(s) "
        "- NOT certified"
    )


def _checkpoint_dash_delivery(page_records: list[dict]) -> dict:
    totals = {"exact": 0, "approximate": 0, "mapping_disabled": 0}
    pages = []
    for record in page_records:
        counts = record.get("source_dash_counts")
        if counts:
            for mode in totals:
                totals[mode] += counts[mode]
        pages.append({
            "page": record["page_number"],
            "counts": counts or None,
            "report": record.get("import_report_path", ""),
        })
    return {
        "counts": totals,
        "per_page": pages,
        "scope": "Counts cover verified checkpoint dash measurements. Each page report lists "
                 "the individual source IDs. Null counts mean that checkpoint has no dash record.",
    }


def _write_resumable_summary(
    output_path: str,
    manifest: Dict[str, Any],
    selected_pages: list[int],
) -> str:
    from librecad_pdf_importer.core.document import (
        merge_clip_fill_deliveries,
        merge_glyph_code_deliveries,
    )
    from librecad_pdf_importer.importer import most_confident_scale

    output = Path(output_path).expanduser().resolve()
    summary_path = output.with_name(f"{output.stem}_import_report.json")
    completed = manifest.get("completed", {})
    page_records = [completed[str(page)] for page in selected_pages if str(page) in completed]
    # The report the operator is pointed at carries what the page reports carry.
    clip_fill_delivery = merge_clip_fill_deliveries(
        record.get("clip_fill_delivery") or {} for record in page_records
    )
    clip_fill_warnings = clip_fill_delivery["dropped"] + clip_fill_delivery["approximated"]
    # Text a font delivered as raw glyph codes: the same block and the same
    # warning term a single-shot run publishes, so an operator who resumed a
    # job is told exactly what one who did not would be.
    glyph_code_delivery = merge_glyph_code_deliveries(
        record.get("text_glyph_codes") or {} for record in page_records
    )
    glyph_code_warnings = int(glyph_code_delivery["unproven"])
    # A page with a degraded or dropped text item is exported, never certified,
    # and the report the operator is pointed at says so as loudly as its page report.
    degraded_text = _degraded_text_block(page_records)
    text_degrade_warnings = int(degraded_text["total"])
    search_text = _search_text_block(page_records)
    search_text_warnings = search_text["failed"] + search_text["mismatch"]
    # DXF R12 cannot hold pictures: each one left out is a step-down warning.
    r12_rows = _r12_pictures_rows(page_records)
    r12_pictures = sum(int(row.get("pictures") or 0) for row in r12_rows)
    # A damaged PDF MuPDF had to repair: one warning for the whole PDF.
    pdf_repair_note = _pdf_repair_warning(page_records)
    dash_delivery = _checkpoint_dash_delivery(page_records)
    pen_warnings = (manifest.get("assembled") or {}).get("native_linetype_warnings", [])
    payload = {
        "schema": "bcs.resumable_import_report/1.0",
        "result": "complete" if len(page_records) == len(selected_pages) else "cancelled",
        "input_sha256": manifest["source_sha256"],
        "options_sha256": manifest["options_sha256"],
        "pages_requested": [page + 1 for page in selected_pages],
        "pages_certified": [
            record["page_number"]
            for record in page_records
            if not _page_degraded_text_items(record)
        ],
        "pages_degraded": [
            record["page_number"]
            for record in page_records
            if _page_degraded_text_items(record)
        ],
        "text_items_degraded": degraded_text["items"],
        "text_items_degraded_total": degraded_text["total"],
        "text_items_degraded_truncated": degraded_text["truncated"],
        "page_reports": [record.get("import_report_path", "") for record in page_records],
        # Left-out / approximate clipped fills, degraded / dropped text items,
        # lost search-text companions and spans whose raw glyph codes nothing
        # proved.
        "warnings": (
            clip_fill_warnings + text_degrade_warnings + search_text_warnings
            + glyph_code_warnings + r12_pictures + (1 if pdf_repair_note else 0)
            + dash_delivery["counts"]["approximate"] + len(pen_warnings)
        ),
        "source_dash_delivery": dash_delivery,
        "native_linetype_warnings": pen_warnings,
        "pdf_repaired": bool(pdf_repair_note),
        "pdf_repair_note": pdf_repair_note,
        "clip_fill_delivery": clip_fill_delivery,
        "text_glyph_codes": glyph_code_delivery,
        # What a search-text warning is about; the page reports name the items.
        "searchable_text_companions": search_text,
        # The drawing scale read from the sheet (most confident page), as the
        # single-run report's extra.resolved_scale; null when none was found.
        "resolved_scale": most_confident_scale(
            record.get("resolved_scale") for record in page_records
        ),
        "pictures_omitted_r12": {"pictures": r12_pictures, "pages": r12_rows},
        "output": str(output),
    }
    _atomic_json(summary_path, payload)
    return str(summary_path)


def _ensure_assembled(
    checkpoints: list[Path],
    output_path: str,
    manifest: Dict[str, Any],
    manifest_path: Path,
) -> bool:
    """Build once, then trust only an exact checkpoint/output digest binding."""
    if not checkpoints:
        return False
    checkpoint_digests = [
        {"file": checkpoint.name, "sha256": _sha256(checkpoint)}
        for checkpoint in checkpoints
    ]
    identity = hashlib.sha256(
        json.dumps(checkpoint_digests, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    output = Path(output_path).expanduser().resolve()
    prior = manifest.get("assembled") or {}
    if (
        output.is_file()
        and prior.get("checkpoint_set_sha256") == identity
        and prior.get("output_sha256") == _sha256(output)
        and _asset_inventory_matches(prior.get("assets"), output.parent)
    ):
        return False
    pen_warnings = []
    inventory = _assemble_checkpoints(checkpoints, str(output), pen_warnings=pen_warnings)
    manifest["assembled"] = {
        "checkpoint_set_sha256": identity,
        "output_sha256": _sha256(output),
        "page_count": len(checkpoints),
        "assets": inventory,
        "native_linetype_warnings": pen_warnings,
    }
    _atomic_json(manifest_path, manifest)
    return True


def _convert_resumable(
    input_path: str,
    output_path: str,
    config: ImportConfig,
    dxf_version: str,
    progress_callback: Optional[Callable[[str], None]],
    cancel_requested: Optional[Callable[[], bool]],
    restart_on_resume_mismatch: bool,
    librecad_executable: Optional[str],
    searchable_text: bool = True,
    editable_text: bool = False,
) -> Dict[str, Any]:
    from librecad_pdf_importer.core.document import (
        clip_fill_warning_line,
        glyph_code_warning_line,
    )
    from librecad_pdf_importer.exporters.dxf_exporter import (
        r12_picture_warning_line,
        searchable_text_warning_line,
    )
    from librecad_pdf_importer.importer import most_confident_scale

    source = Path(input_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    session_dir = output.with_name(f"{output.stem}_resume")
    manifest_path = session_dir / "session.json"
    source_sha256 = _sha256(source)
    options_sha256, options = _resume_options_identity(
        config,
        dxf_version,
        librecad_executable,
        searchable_text,
        editable_text,
    )
    selected_pages = _selected_page_indices(str(source), config)
    manifest: Dict[str, Any] = {
        "schema": "bcs.librecad_resume/1.0",
        "source_sha256": source_sha256,
        "options_sha256": options_sha256,
        "options": options,
        "completed": {},
    }
    if manifest_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        source_mismatch = existing.get("source_sha256") != source_sha256
        options_mismatch = existing.get("options_sha256") != options_sha256
        if source_mismatch or options_mismatch:
            if not restart_on_resume_mismatch:
                mismatch = "PDF bytes" if source_mismatch else "options or importer bytes"
                raise ResumeMismatchError(
                    f"The existing resume session uses different {mismatch}; choose a new output path."
                )
            expected = output.with_name(f"{output.stem}_resume")
            if session_dir.resolve() != expected.resolve() or session_dir.parent != output.parent:
                raise RuntimeError("Refusing to reset an unexpected resume directory.")
            shutil.rmtree(session_dir)
            session_dir.mkdir(parents=True, exist_ok=False)
            _atomic_json(manifest_path, manifest)
        else:
            manifest = existing
    else:
        session_dir.mkdir(parents=True, exist_ok=True)
        _atomic_json(manifest_path, manifest)

    completed = manifest.setdefault("completed", {})
    resumed_pages = 0
    converted_pages = 0
    total = len(selected_pages)
    for position, page_index in enumerate(selected_pages, start=1):
        key = str(page_index)
        checkpoint = session_dir / f"page_{page_index + 1:04d}.dxf"
        record = completed.get(key)
        if (
            isinstance(record, dict)
            and checkpoint.is_file()
            and record.get("sha256") == _sha256(checkpoint)
            and _asset_inventory_matches(record.get("assets"), session_dir)
        ):
            resumed_pages += 1
            if progress_callback:
                progress_callback(f"{_page_progress(position, total, record)} (resumed)")
            continue
        completed.pop(key, None)
        if cancel_requested and cancel_requested():
            certified = [session_dir / completed[str(page)]["file"] for page in selected_pages if str(page) in completed]
            _ensure_assembled(certified, str(output), manifest, manifest_path)
            _write_resumable_summary(str(output), manifest, selected_pages)
            raise ConversionCancelled(len(certified), total, str(output))

        page_config = copy.deepcopy(config)
        page_config.pages = [page_index]
        try:
            page_stats = _convert_via_package(
                str(source),
                str(checkpoint),
                page_config,
                dxf_version,
                progress_callback,
                cancel_requested=cancel_requested,
                librecad_executable=librecad_executable,
                searchable_text=searchable_text,
                editable_text=editable_text,
            )
        except ActivePageCancelled as exc:
            checkpoint.unlink(missing_ok=True)
            certified = [
                session_dir / completed[str(page)]["file"]
                for page in selected_pages
                if str(page) in completed
            ]
            _ensure_assembled(certified, str(output), manifest, manifest_path)
            _write_resumable_summary(str(output), manifest, selected_pages)
            raise ConversionCancelled(len(certified), total, str(output)) from exc
        completed[key] = {
            "page_number": page_index + 1,
            "file": checkpoint.name,
            "sha256": _sha256(checkpoint),
            "entities": int(page_stats.get("entities", 0)),
            "text_items": int(page_stats.get("text_items", 0)),
            "import_report_path": str(page_stats.get("import_report_path", "")),
            "text_delivery": dict(page_stats.get("text_delivery") or {}),
            "clip_fill_delivery": dict(page_stats.get("clip_fill_delivery") or {}),
            "source_dash_counts": page_stats.get("source_dash_counts"),
            "text_glyph_codes": dict(page_stats.get("text_glyph_codes") or {}),
            "pdf_repair_warning": str(page_stats.get("pdf_repair_warning") or ""),
            "searchable_text_companions": dict(
                page_stats.get("searchable_text_companions") or {}
            ),
            # Older manifests lack it; such a page reads as "no scale found".
            "resolved_scale": page_stats.get("resolved_scale"),
            "r12_pictures_omitted": [
                dict(row) for row in page_stats.get("r12_pictures_omitted") or ()
            ],
            "assets": _dxf_asset_inventory(checkpoint, session_dir),
        }
        _atomic_json(manifest_path, manifest)
        converted_pages += 1
        if progress_callback:
            progress_callback(_page_progress(position, total, completed[key]))

    certified_paths = [session_dir / completed[str(page)]["file"] for page in selected_pages]
    _ensure_assembled(certified_paths, str(output), manifest, manifest_path)
    report_path = _write_resumable_summary(str(output), manifest, selected_pages)
    records = [completed[str(page)] for page in selected_pages]
    degraded_text = _degraded_text_block(records)
    deliveries = [record.get("text_delivery") or {} for record in records]
    delivered = {str(item.get("delivered") or "none") for item in deliveries}
    requested = {str(item.get("requested") or "none") for item in deliveries}
    return {
        "pages": total,
        "entities": sum(int(record.get("entities", 0)) for record in records),
        "text_items": sum(int(record.get("text_items", 0)) for record in records),
        "import_report_path": report_path,
        "resumed_pages": resumed_pages,
        "converted_pages": converted_pages,
        "source_dash_counts": _checkpoint_dash_delivery(records)["counts"],
        "native_linetype_warnings": (manifest.get("assembled") or {}).get("native_linetype_warnings", []),
        "text_delivery": {
            "requested": next(iter(requested)) if len(requested) == 1 else "mixed",
            "delivered": next(iter(delivered)) if len(delivered) == 1 else "mixed",
            "fallback_used": any(bool(item.get("fallback_used")) for item in deliveries),
            "item_count": sum(int(item.get("item_count", 0)) for item in deliveries),
            "editable_text_item_count": sum(
                int(item.get("editable_text_item_count", 0)) for item in deliveries
            ),
            "verified": all(item.get("verified", True) is True for item in deliveries),
            "degraded_item_count": degraded_text["total"],
            "degraded_items": degraded_text["items"],
            "degraded_items_truncated": degraded_text["truncated"],
            "report_path": report_path,
        },
        # One line for the conversion, pages certified by an earlier run included.
        "clip_fill_warning": clip_fill_warning_line(
            record.get("clip_fill_delivery") or {} for record in records
        ),
        "text_glyph_code_warning": glyph_code_warning_line(
            record.get("text_glyph_codes") or {} for record in records
        ),
        # The same PDF for every page: said once, pages resumed included.
        "pdf_repair_warning": _pdf_repair_warning(records),
        "searchable_text_warning": searchable_text_warning_line(_search_text_block(records)),
        # The drawing scale read from the sheet, pages resumed from an earlier run included.
        "resolved_scale": most_confident_scale(record.get("resolved_scale") for record in records),
        # The same counts a single-shot run returns, merged across the pages.
        "searchable_text_companions": _search_text_block(records),
        "r12_pictures_omitted": _r12_pictures_rows(records),
        "r12_picture_warning": r12_picture_warning_line(_r12_pictures_rows(records)),
        # Each page's own scale: sheets of one set often differ, and one Scale
        # value then draws only some of them at real size.
        "resolved_scales_by_page": [
            {
                "page": int(record.get("page_number") or page + 1),
                "resolved_scale": record.get("resolved_scale"),
            }
            for page, record in zip(selected_pages, records, strict=True)
        ],
    }


def _default_import_report_path(output_path: str) -> str:
    stem = Path(output_path).with_suffix("")
    return str(stem) + "_import_report.json"


def _convert_via_package(
    input_path: str,
    output_path: str,
    config: ImportConfig,
    dxf_version: str,
    progress_callback: Optional[Callable[[str], None]] = None,
    cancel_requested: Optional[Callable[[], bool]] = None,
    librecad_executable: Optional[str] = None,
    searchable_text: bool = True,
    editable_text: bool = False,
    output_publication_guard: Optional[Callable[[], None]] = None,
    output_must_not_exist: bool = False,
) -> Dict[str, Any]:
    """Full BCS-ARCH-001 pipeline (auto/raster/hybrid + raster pages)."""
    from librecad_pdf_importer.exporters.dxf_exporter import (
        DxfExportOptions,
        degraded_text_items,
        export_to_dxf,
        r12_picture_warning_line,
        searchable_text_warning_line,
        summarize_text_delivery,
    )
    from librecad_pdf_importer.core.document import pdf_repair_warning_line
    from librecad_pdf_importer.importer import (
        best_resolved_scale,
        failure_import_report_path,
        page_resolved_scales,
        run_import,
        terminal_failure_record,
        write_import_report,
    )

    def _log(msg: str) -> None:
        if progress_callback:
            progress_callback(msg)

    report_path = _default_import_report_path(output_path)
    overrides = {
        "user_scale": config.user_scale,
        "import_text": config.import_text,
        "text_mode": config.text_mode,
        "pages": config.pages,
        "ignore_images": config.ignore_images,
        "raster_fallback": config.raster_fallback,
        "raster_dpi": config.raster_dpi,
        "detect_arcs": config.detect_arcs,
        "arc_fit_tol_mm": config.arc_fit_tol_mm,
        "map_dashes": config.map_dashes,
        "import_report_path": report_path,
        "_cancel_requested": cancel_requested,
        "_progress_callback": progress_callback,
        "_output_publication_guard": output_publication_guard,
        "_output_must_not_exist": output_must_not_exist,
        # DXF R12 cannot hold pictures: Auto keeps a page's lines instead.
        "_pictures_supported": str(dxf_version or "").strip().upper() != "R12",
    }
    t0 = time.perf_counter()
    _log(f"Using package pipeline for mode={config.import_mode}...")
    check_cancel(cancel_requested, "before page extraction")
    t_phase = time.perf_counter()
    run = run_import(input_path, mode=config.import_mode, overrides=overrides)
    run_import_ms = (time.perf_counter() - t_phase) * 1000.0
    try:
        check_cancel(cancel_requested, "before DXF export")
        t_phase = time.perf_counter()
        try:
            export = export_to_dxf(
                run.extraction,
                output_path,
                DxfExportOptions(
                    include_text=bool(config.import_text),
        text_mode=str(config.text_mode or "text"),
                    include_images=not config.ignore_images,
                    group_by_page=True,
                    prefer_source_layers=True,
                    attach_metadata=True,
                    dxf_version=dxf_version,
                    map_dashes=bool(config.map_dashes),
                    librecad_executable=librecad_executable,
                    provenance_opts=run.config,
                    searchable_text=bool(searchable_text),
                    librecad_editable_text=bool(editable_text),
                ),
            )
        except ActivePageCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - every failed export leaves a report
            # One unverifiable text item no longer lands here: it degrades and
            # the sheet exports. A deliberate stop (ImportStopped) and an unexpected
            # failure both re-raise; the entry points tell them apart by type.
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            try:
                failure_path = failure_import_report_path(output_path, run)
                write_import_report(
                    run,
                    failure_path,
                    elapsed_ms=elapsed_ms,
                    performance_phases={
                        "run_import_ms": run_import_ms,
                        "export_dxf_ms": (time.perf_counter() - t_phase) * 1000.0,
                        "total_ms": elapsed_ms,
                    },
                    terminal_failure=terminal_failure_record(exc),
                )
            except Exception as report_exc:  # noqa: BLE001 - the ORIGINAL failure survives
                # Read-only folder, disk full: exactly when an export fails. Say so,
                # and keep the real cause and its exit code (2 deliberate, 3 otherwise).
                report_error = f"{type(report_exc).__name__}: {report_exc}"
                exc.failure_report_error = report_error
                report_note = f"the failure report could not be written: {report_error}"
            else:
                run.import_report_path = failure_path
                exc.failure_report_path = failure_path
                report_note = f"complete failure report: {failure_path}"
            stopped = isinstance(exc, ImportStopped)
            if stopped:
                # Only this family: str() of an unexpected type may ignore args.
                exc.args = (f"{exc}\n{report_note[0].upper()}{report_note[1:]}",)
            _log(f"Import {'stopped' if stopped else 'failed'}; {report_note}")
            raise
        export_dxf_ms = (time.perf_counter() - t_phase) * 1000.0
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        dash_counts: dict[str, int] = {}
        write_import_report(
            run,
            report_path,
            source_dash_counts=dash_counts,
            elapsed_ms=elapsed_ms,
            performance_phases={
                "run_import_ms": run_import_ms,
                "export_dxf_ms": export_dxf_ms,
                "total_ms": elapsed_ms,
            },
        )
        # A dropped item is in the report, not in the drawing: never a text item on
        # stdout or in the GUI log. The resumable page record sums this same count.
        dropped = int(degraded_text_items(export.text_deliveries)["dropped"])
        text_count = max(0, run.extraction.text_count - dropped) if config.import_text else 0
        text_delivery = summarize_text_delivery(
            str(config.text_mode or "none") if config.import_text else "none",
            export.text_deliveries,
            report_path=report_path,
        )
        _log(
            "Text delivery: requested={requested}; delivered={delivered}; "
            "fallback={fallback}; items={items}; report={report}".format(
                requested=text_delivery["requested"],
                delivered=text_delivery["delivered"],
                fallback="yes" if text_delivery["fallback_used"] else "no",
                items=text_delivery["item_count"],
                report=text_delivery["report_path"],
            )
        )
        return {
            "pages": len(run.extraction.pages),
            "entities": export.entity_count,
            "text_items": text_count,
            "import_report_path": report_path,
            "text_delivery": text_delivery,
            "source_dash_counts": dash_counts,
            # A damaged PDF MuPDF had to repair: delivered, but part of the
            # drawing may be missing ('' for an intact PDF).
            "pdf_repair_warning": pdf_repair_warning_line(run.extraction),
            # The caller shows the line once, at completion ('' when no visible
            # clipped fill was lost); a resumable run merges the blocks of its pages.
            "clip_fill_delivery": run.extraction.clip_fill_delivery(),
            "clip_fill_warning": run.extraction.clip_fill_warning(),
            # Text a font delivered as raw glyph codes: what was proven, by
            # which route, and what stayed exactly as the PDF delivered it.
            "text_glyph_codes": run.extraction.glyph_code_delivery(),
            "text_glyph_code_warning": run.extraction.glyph_code_warning(),
            # Hidden search-text companions: counts, and one line when any was lost.
            "searchable_text_companions": export.searchable_text_companions,
            "searchable_text_warning": searchable_text_warning_line(
                export.searchable_text_companions
            ),
            # The drawing scale read from the sheet; the report's extra.resolved_scale.
            "resolved_scale": best_resolved_scale(run.extraction.pages),
            # DXF R12 cannot hold pictures: what was left out, and one line.
            "r12_pictures_omitted": [dict(row) for row in export.r12_pictures_omitted],
            "r12_picture_warning": r12_picture_warning_line(export.r12_pictures_omitted),
            # Each page's own scale, for a set whose sheets differ.
            "resolved_scales_by_page": page_resolved_scales(run.extraction.pages),
        }
    finally:
        run.close()


def convert(
    input_path: str,
    output_path: str,
    config: Optional[ImportConfig] = None,
    dxf_version: str = "R2010",
    progress_callback: Optional[Callable[[str], None]] = None,
    *,
    resumable: bool = False,
    cancel_requested: Optional[Callable[[], bool]] = None,
    restart_on_resume_mismatch: bool = False,
    librecad_executable: Optional[str] = None,
    searchable_text: bool = True,
    editable_text: bool = False,
    output_publication_guard: Optional[Callable[[], None]] = None,
    output_must_not_exist: bool = False,
) -> Dict[str, Any]:
    """Convert a PDF file to DXF.

    Parameters
    ----------
    input_path:
        Path to the source PDF.
    output_path:
        Destination path for the DXF file.
    config:
        Import configuration.  Defaults to :meth:`ImportConfig.auto` (BCS-ARCH-001).
    dxf_version:
        Target DXF version (``"R12"`` through ``"R2018"``).
    progress_callback:
        Optional callable receiving status strings during processing.
    editable_text:
        "Editable text (LibreCAD font)": deliver visible words as native TEXT
        drawn in LibreCAD's own font instead of exact outlines. Off by default.

    Returns
    -------
    dict
        Statistics: ``pages``, ``entities``, ``text_items``.
    """
    ensure_output_is_not_source(input_path, output_path)
    if output_publication_guard:
        output_publication_guard()
    if output_must_not_exist and os.path.lexists(output_path):
        raise FileExistsError("The new PDF-only drawing filename already exists. Choose another output.")
    if config is None:
        config = ImportConfig.auto()

    canonical_modes = ("auto", "vector", "raster", "hybrid")
    if config.import_mode not in canonical_modes:
        raise ValueError(
            f"Unknown import mode: {config.import_mode!r}. "
            "Valid modes: auto, vector, raster, hybrid (BCS-ARCH-001)."
        )
    if resumable:
        if output_publication_guard or output_must_not_exist:
            raise ValueError("New drawing-copy publication cannot resume over an existing intermediate file.")
        return _convert_resumable(
            input_path,
            output_path,
            config,
            dxf_version,
            progress_callback,
            cancel_requested,
            restart_on_resume_mismatch,
            librecad_executable,
            searchable_text,
            editable_text,
        )
    return _convert_via_package(
        input_path,
        output_path,
        config,
        dxf_version,
        progress_callback,
        cancel_requested=cancel_requested,
        librecad_executable=librecad_executable,
        searchable_text=searchable_text,
        editable_text=editable_text,
        output_publication_guard=output_publication_guard,
        output_must_not_exist=output_must_not_exist,
    )
